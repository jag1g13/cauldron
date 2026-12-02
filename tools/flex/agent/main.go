// Command flexagent is the Cauldron flex-mount host agent (FEAT04 part 2):
// one unix socket per target, serving the Cauldron flex-mount manifest over
// 9P2000.L. Exports appear and disappear live (the manifest is re-read per
// operation); ro/rw and export-root containment are enforced server-side,
// and every open/mutation/denial is written to an audit log.
//
// Containment: directory exports are pinned to a process-lifetime O_PATH
// dirfd and every open goes through openat2(RESOLVE_BENEATH), so ".." and
// symlink traversal cannot escape the export (kernel-enforced, no TOCTOU).
// File exports pin the source's parent directory and open the leaf by name
// with O_NOFOLLOW under RESOLVE_BENEATH.
//
// The manifest is Cauldron's mounts.toml ([[mount]] tables); the agent is
// the sole reader, re-reading it on every operation so that live
// add/remove needs no registration protocol.
package main

import (
	"flag"
	"fmt"
	"log"
	"net"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/BurntSushi/toml"
	"github.com/hugelgupf/p9/fsimpl/templatefs"
	"github.com/hugelgupf/p9/p9"
	"golang.org/x/sys/unix"
)

type mountEntry struct {
	Name     string
	Source   string
	ReadOnly bool   `toml:"read_only"`
	Via      string
	Kind     string
}

type manifestFile struct {
	Mount []mountEntry
}

type agent struct {
	manifestPath string
	audit        *os.File
	auditMu      sync.Mutex

	rootsMu sync.Mutex
	roots   map[string]int // cache key -> pinned O_PATH dirfd
}

func (a *agent) manifest() (*manifestFile, error) {
	var m manifestFile
	b, err := os.ReadFile(a.manifestPath)
	if err != nil {
		return nil, err
	}
	if _, err := toml.Decode(string(b), &m); err != nil {
		return nil, err
	}
	return &m, nil
}

func (a *agent) entry(mode, name string) (mountEntry, error) {
	m, err := a.manifest()
	if err != nil {
		return mountEntry{}, err
	}
	for _, e := range m.Mount {
		if e.Name == name && (mode == "ro") == e.ReadOnly {
			return e, nil
		}
	}
	return mountEntry{}, unix.ENOENT
}

func (a *agent) logf(format string, args ...any) {
	line := fmt.Sprintf("%s %s\n", time.Now().Format(time.RFC3339), fmt.Sprintf(format, args...))
	a.auditMu.Lock()
	defer a.auditMu.Unlock()
	a.audit.WriteString(line)
}

// pinDir opens (and caches for the process lifetime) an O_PATH dirfd for a
// containment anchor.
func (a *agent) pinDir(key, dir string) (int, error) {
	a.rootsMu.Lock()
	defer a.rootsMu.Unlock()
	if fd, ok := a.roots[key]; ok {
		return fd, nil
	}
	fd, err := unix.Open(dir, unix.O_PATH|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return -1, err
	}
	if a.roots == nil {
		a.roots = make(map[string]int)
	}
	a.roots[key] = fd
	return fd, nil
}

// Attach implements p9.Attacher.
func (a *agent) Attach() (p9.File, error) {
	syscall.Umask(0)
	return &fid{agent: a, kind: kindRoot}, nil
}

type fidKind int

const (
	kindRoot fidKind = iota
	kindModeDir
	kindExportDir
	kindExportFile
)

// fid is a p9.File in one of the four node kinds. For export kinds, bfd is
// the pinned containment dirfd and rel is the path (dir export) or single
// leaf name (file export) beneath it.
type fid struct {
	p9.DefaultWalkGetAttr
	templatefs.NoopFile
	templatefs.XattrUnimplemented
	templatefs.NotLockable

	agent *agent
	kind  fidKind
	mode  string // "rw" | "ro" (mode dirs and exports)
	name  string // export name (export kinds)
	bfd   int    // pinned containment dirfd
	rel   string // rel path (dir export) / leaf name (file export)
	src   string // manifest source (export kinds)
	file  *os.File
	open  p9.OpenFlags
}

var _ p9.File = &fid{}

func (f *fid) entry() (mountEntry, error) {
	if f.kind != kindExportDir && f.kind != kindExportFile {
		return mountEntry{}, unix.EINVAL
	}
	return f.agent.entry(f.mode, f.name)
}

func (f *fid) writable() error {
	e, err := f.entry()
	if err != nil {
		return err
	}
	if e.ReadOnly {
		return unix.EROFS
	}
	return nil
}

func (f *fid) isDir() bool { return f.kind == kindRoot || f.kind == kindModeDir || f.kind == kindExportDir }

// leaf reports whether this fid addresses a non-directory file that must be
// opened before read/write.
func (f *fid) leaf() bool {
	if f.kind == kindExportFile {
		return true
	}
	if f.kind != kindExportDir || f.rel == "." {
		return false
	}
	fd, err := f.openAt(f.rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
	if err != nil {
		return true // let the subsequent open surface the error
	}
	defer unix.Close(fd)
	var st unix.Stat_t
	if unix.Fstat(fd, &st) != nil {
		return true
	}
	return st.Mode&unix.S_IFMT != unix.S_IFDIR
}

func validateName(name string) error {
	if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "/\x00") {
		return unix.EINVAL
	}
	return nil
}

// openAt opens rel beneath the pinned dirfd via openat2(RESOLVE_BENEATH).
func (f *fid) openAt(rel string, flags int, perm uint32) (int, error) {
	if rel == "" {
		rel = "."
	}
	return unix.Openat2(f.bfd, rel, &unix.OpenHow{
		Flags:   uint64(flags),
		Mode:    uint64(perm),
		Resolve: unix.RESOLVE_BENEATH,
	})
}

func qidFromStat(st *unix.Stat_t) p9.QID {
	return p9.QID{Type: p9.FileMode(st.Mode).QIDType(), Path: st.Ino, Version: uint32(st.Mtim.Sec)}
}

func (f *fid) statSelf() (p9.QID, unix.Stat_t, error) {
	var st unix.Stat_t
	switch f.kind {
	case kindRoot:
		return p9.QID{Type: p9.TypeDir, Path: 1}, unix.Stat_t{Mode: unix.S_IFDIR | 0555, Nlink: 2, Blksize: 4096}, nil
	case kindModeDir:
		var ino uint64 = 2
		if f.mode == "ro" {
			ino = 3
		}
		return p9.QID{Type: p9.TypeDir, Path: ino}, unix.Stat_t{Mode: unix.S_IFDIR | 0555, Nlink: 2, Blksize: 4096}, nil
	case kindExportFile:
		fd, err := f.openAt(f.rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
		if err != nil {
			return p9.QID{}, st, err
		}
		defer unix.Close(fd)
		err = unix.Fstat(fd, &st)
		return qidFromStat(&st), st, err
	default: // kindExportDir
		fd, err := f.openAt(f.rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
		if err != nil {
			return p9.QID{}, st, err
		}
		defer unix.Close(fd)
		err = unix.Fstat(fd, &st)
		return qidFromStat(&st), st, err
	}
}

func (f *fid) info() (p9.QID, unix.Stat_t, error) {
	if f.file != nil {
		var st unix.Stat_t
		if err := unix.Fstat(int(f.file.Fd()), &st); err != nil {
			return p9.QID{}, st, err
		}
		return qidFromStat(&st), st, nil
	}
	return f.statSelf()
}

func (f *fid) Walk(names []string) ([]p9.QID, p9.File, error) {
	switch f.kind {
	case kindRoot:
		return f.walkRoot(names)
	case kindModeDir:
		return f.walkMode(names)
	case kindExportDir:
		return f.walkExportDir(names)
	default:
		return nil, nil, unix.ENOTDIR
	}
}

func (f *fid) walkRoot(names []string) ([]p9.QID, p9.File, error) {
	skip := 0
	for skip < len(names) && names[skip] == "" {
		skip++
	}
	if skip == len(names) {
		return nil, &fid{agent: f.agent, kind: kindRoot}, nil
	}
	name := names[skip]
	if name != "rw" && name != "ro" {
		return nil, nil, unix.ENOENT
	}
	q := p9.QID{Type: p9.TypeDir, Path: 2}
	if name == "ro" {
		q.Path = 3
	}
	rest := names[skip+1:]
	mdf := &fid{agent: f.agent, kind: kindModeDir, mode: name}
	if len(rest) == 0 {
		return []p9.QID{q}, mdf, nil
	}
	qs, nf, err := mdf.Walk(rest)
	if err != nil {
		return nil, nil, err
	}
	return append([]p9.QID{q}, qs...), nf, nil
}

func (f *fid) walkMode(names []string) ([]p9.QID, p9.File, error) {
	skip := 0
	for skip < len(names) && names[skip] == "" {
		skip++
	}
	if skip == len(names) {
		return nil, &fid{agent: f.agent, kind: kindModeDir, mode: f.mode}, nil
	}
	name := names[skip]
	if err := validateName(name); err != nil {
		return nil, nil, err
	}
	e, err := f.agent.entry(f.mode, name)
	if err != nil {
		return nil, nil, err
	}
	rest := names[skip+1:]
	q, efid, err := f.exportFid(e)
	if err != nil {
		return nil, nil, err
	}
	if len(rest) == 0 {
		return []p9.QID{q}, efid, nil
	}
	if efid.kind == kindExportFile {
		return nil, nil, unix.ENOTDIR
	}
	qs, nf, err := efid.walkExportDir(rest)
	if err != nil {
		return nil, nil, err
	}
	return append([]p9.QID{q}, qs...), nf, nil
}

// exportFid builds the fid for the top of an export (dir or file leaf).
func (f *fid) exportFid(e mountEntry) (p9.QID, *fid, error) {
	if e.Kind == "file" {
		src := e.Source
		resolved, err := filepath.EvalSymlinks(src)
		if err == nil {
			src = resolved
		}
		parent, leaf := filepath.Dir(src), filepath.Base(src)
		pfd, err := f.agent.pinDir("parent\x00"+src, parent)
		if err != nil {
			return p9.QID{}, nil, err
		}
		ef := &fid{agent: f.agent, kind: kindExportFile, mode: f.mode, name: e.Name, bfd: pfd, rel: leaf, src: e.Source}
		q, _, err := ef.statSelf()
		if err != nil {
			return p9.QID{}, nil, err
		}
		return q, ef, nil
	}
	rfd, err := f.agent.pinDir("root\x00"+e.Source, e.Source)
	if err != nil {
		return p9.QID{}, nil, err
	}
	ef := &fid{agent: f.agent, kind: kindExportDir, mode: f.mode, name: e.Name, bfd: rfd, rel: ".", src: e.Source}
	q, _, err := ef.statSelf()
	if err != nil {
		return p9.QID{}, nil, err
	}
	return q, ef, nil
}

func (f *fid) walkExportDir(names []string) ([]p9.QID, p9.File, error) {
	var qids []p9.QID
	cur := f.rel
	for _, name := range names {
		if name == "" {
			continue
		}
		if name == ".." {
			if cur != "." {
				cur = path.Dir(cur)
			}
		} else {
			if err := validateName(name); err != nil {
				return nil, nil, err
			}
			cur = path.Join(cur, name)
		}
		fd, err := f.openAt(cur, unix.O_PATH|unix.O_NOFOLLOW, 0)
		if err != nil {
			return nil, nil, err
		}
		var st unix.Stat_t
		err = unix.Fstat(fd, &st)
		unix.Close(fd)
		if err != nil {
			return nil, nil, err
		}
		qids = append(qids, qidFromStat(&st))
	}
	nf := *f
	nf.rel = cur
	nf.file = nil
	return qids, &nf, nil
}

func (f *fid) WalkGetAttr(names []string) ([]p9.QID, p9.File, p9.AttrMask, p9.Attr, error) {
	qids, nf, err := f.Walk(names)
	if err != nil {
		return nil, nil, p9.AttrMask{}, p9.Attr{}, err
	}
	_, mask, attr, err := nf.GetAttr(p9.AttrMaskAll)
	return qids, nf, mask, attr, err
}

func (f *fid) GetAttr(req p9.AttrMask) (p9.QID, p9.AttrMask, p9.Attr, error) {
	qid, st, err := f.info()
	if err != nil {
		return qid, p9.AttrMask{}, p9.Attr{}, err
	}
	attr := p9.Attr{
		Mode: p9.FileMode(st.Mode), UID: p9.UID(st.Uid), GID: p9.GID(st.Gid),
		NLink: p9.NLink(st.Nlink), RDev: p9.Dev(st.Rdev), Size: uint64(st.Size),
		BlockSize: uint64(st.Blksize), Blocks: uint64(st.Blocks),
		ATimeSeconds: uint64(st.Atim.Sec), ATimeNanoSeconds: uint64(st.Atim.Nsec),
		MTimeSeconds: uint64(st.Mtim.Sec), MTimeNanoSeconds: uint64(st.Mtim.Nsec),
		CTimeSeconds: uint64(st.Ctim.Sec), CTimeNanoSeconds: uint64(st.Ctim.Nsec),
	}
	return qid, req, attr, nil
}

func (f *fid) Open(mode p9.OpenFlags) (p9.QID, uint32, error) {
	if f.kind == kindRoot || f.kind == kindModeDir {
		if mode.Mode() == p9.ReadOnly {
			q, _, _ := f.statSelf()
			return q, 0, nil
		}
		return p9.QID{}, 0, unix.EISDIR
	}
	if mode.Mode() != p9.ReadOnly {
		if err := f.writable(); err != nil {
			f.agent.logf("DENY open-write export=%s path=%s (ro)", f.name, f.rel)
			return p9.QID{}, 0, err
		}
	}
	qid, _, err := f.info()
	if err != nil {
		return qid, 0, err
	}
	if !f.leaf() {
		if mode.Mode() != p9.ReadOnly {
			return qid, 0, unix.EISDIR
		}
		return qid, 0, nil
	}
	fd, err := f.openAt(f.rel, int(mode)|unix.O_NOFOLLOW, 0)
	if err != nil {
		return qid, 0, err
	}
	f.file = os.NewFile(uintptr(fd), f.rel)
	f.open = mode
	f.agent.logf("open export=%s path=%s mode=%v", f.name, f.rel, mode)
	return qid, 0, nil
}

func (f *fid) Close() error {
	if f.file != nil {
		return f.file.Close()
	}
	return nil
}

func (f *fid) FSync() error {
	if f.file != nil {
		return f.file.Sync()
	}
	return nil
}

func (f *fid) ReadAt(p []byte, off int64) (int, error) {
	if f.file == nil {
		return 0, unix.EBADF
	}
	return f.file.ReadAt(p, off)
}

func (f *fid) WriteAt(p []byte, off int64) (int, error) {
	if f.file == nil {
		return 0, unix.EBADF
	}
	if err := f.writable(); err != nil {
		return 0, err
	}
	if int(f.open)&os.O_APPEND != 0 {
		return f.file.Write(p)
	}
	return f.file.WriteAt(p, off)
}

// inExportDir guards directory-mutation ops; file exports are leaves.
func (f *fid) dirGate() error {
	if f.kind != kindExportDir {
		return unix.EPERM
	}
	return f.writable()
}

func (f *fid) Create(name string, mode p9.OpenFlags, permissions p9.FileMode, _ p9.UID, _ p9.GID) (p9.File, p9.QID, uint32, error) {
	if err := f.dirGate(); err != nil {
		f.agent.logf("DENY create export=%s path=%s/%s (%v)", f.name, f.rel, name, err)
		return nil, p9.QID{}, 0, err
	}
	if err := validateName(name); err != nil {
		return nil, p9.QID{}, 0, err
	}
	rel := path.Join(f.rel, name)
	fd, err := f.openAt(rel, int(mode)|os.O_CREATE|os.O_EXCL|unix.O_NOFOLLOW, uint32(permissions.OSMode()))
	if err != nil {
		return nil, p9.QID{}, 0, err
	}
	nf := *f
	nf.rel = rel
	nf.file = os.NewFile(uintptr(fd), name)
	nf.open = mode
	qid, _, err := nf.info()
	if err != nil {
		nf.Close()
		return nil, p9.QID{}, 0, err
	}
	f.agent.logf("create export=%s path=%s", f.name, rel)
	return &nf, qid, 0, nil
}

func (f *fid) Mkdir(name string, permissions p9.FileMode, _ p9.UID, _ p9.GID) (p9.QID, error) {
	if err := f.dirGate(); err != nil {
		return p9.QID{}, err
	}
	if err := validateName(name); err != nil {
		return p9.QID{}, err
	}
	pfd, err := f.openAt(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return p9.QID{}, err
	}
	defer unix.Close(pfd)
	if err := unix.Mkdirat(pfd, name, uint32(permissions.OSMode())); err != nil {
		return p9.QID{}, err
	}
	f.agent.logf("mkdir export=%s path=%s/%s", f.name, f.rel, name)
	q, _, err := f.walkStat(path.Join(f.rel, name))
	return q, err
}

func (f *fid) walkStat(rel string) (p9.QID, unix.Stat_t, error) {
	fd, err := f.openAt(rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
	if err != nil {
		return p9.QID{}, unix.Stat_t{}, err
	}
	defer unix.Close(fd)
	var st unix.Stat_t
	err = unix.Fstat(fd, &st)
	return qidFromStat(&st), st, err
}

func (f *fid) Symlink(oldname string, newname string, _ p9.UID, _ p9.GID) (p9.QID, error) {
	if err := f.dirGate(); err != nil {
		return p9.QID{}, err
	}
	if err := validateName(newname); err != nil {
		return p9.QID{}, err
	}
	pfd, err := f.openAt(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return p9.QID{}, err
	}
	defer unix.Close(pfd)
	if err := unix.Symlinkat(oldname, pfd, newname); err != nil {
		return p9.QID{}, err
	}
	f.agent.logf("symlink export=%s path=%s/%s -> %s", f.name, f.rel, newname, oldname)
	q, _, err := f.walkStat(path.Join(f.rel, newname))
	return q, err
}

func (f *fid) Readlink() (string, error) {
	if f.kind == kindRoot || f.kind == kindModeDir {
		return "", unix.EINVAL
	}
	fd, err := f.openAt(f.rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
	if err != nil {
		return "", err
	}
	defer unix.Close(fd)
	buf := make([]byte, unix.PathMax)
	n, err := unix.Readlinkat(fd, "", buf)
	if err != nil {
		return "", err
	}
	return string(buf[:n]), nil
}

func (f *fid) UnlinkAt(name string, flags uint32) error {
	if err := f.dirGate(); err != nil {
		return err
	}
	if err := validateName(name); err != nil {
		return err
	}
	pfd, err := f.openAt(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer unix.Close(pfd)
	if err := unix.Unlinkat(pfd, name, int(flags)); err != nil {
		return err
	}
	f.agent.logf("unlink export=%s path=%s/%s", f.name, f.rel, name)
	return nil
}

func (f *fid) RenameAt(oldName string, newDir p9.File, newName string) error {
	if err := f.dirGate(); err != nil {
		return err
	}
	nd, ok := newDir.(*fid)
	if !ok || nd.kind != kindExportDir || nd.name != f.name || nd.mode != f.mode {
		return unix.EXDEV
	}
	if err := validateName(oldName); err != nil {
		return err
	}
	if err := validateName(newName); err != nil {
		return err
	}
	pfd, err := f.openAt(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer unix.Close(pfd)
	npfd, err := nd.openAt(nd.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer unix.Close(npfd)
	if err := unix.Renameat2(pfd, oldName, npfd, newName, 0); err != nil {
		return err
	}
	f.agent.logf("rename export=%s %s/%s -> %s/%s", f.name, f.rel, oldName, nd.rel, newName)
	return nil
}

func (f *fid) Readdir(offset uint64, count uint32) (p9.Dirents, error) {
	var names []string
	m, err := f.agent.manifest()
	if err != nil {
		return nil, err
	}
	switch f.kind {
	case kindRoot:
		names = []string{"rw", "ro"}
	case kindModeDir:
		for _, e := range m.Mount {
			if (f.mode == "ro") == e.ReadOnly {
				names = append(names, e.Name)
			}
		}
		sort.Strings(names)
	case kindExportDir:
		fd, err := f.openAt(f.rel, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW, 0)
		if err != nil {
			return nil, err
		}
		dir := os.NewFile(uintptr(fd), f.rel)
		defer dir.Close()
		entries, err := dir.ReadDir(-1)
		if err != nil {
			return nil, err
		}
		var dirents p9.Dirents
		for i := int(offset); i < len(entries) && uint64(len(dirents)) < uint64(count); i++ {
			q, _, err := f.walkStat(path.Join(f.rel, entries[i].Name()))
			if err != nil {
				continue
			}
			dirents = append(dirents, p9.Dirent{QID: q, Type: q.Type, Name: entries[i].Name(), Offset: uint64(i + 1)})
		}
		return dirents, nil
	default:
		return nil, unix.ENOTDIR
	}
	var dirents p9.Dirents
	for i := int(offset); i < len(names) && uint64(len(dirents)) < uint64(count); i++ {
		q := p9.QID{Type: p9.TypeDir}
		if f.kind == kindRoot {
			q.Path = uint64(i + 2)
		} else {
			e, err := f.agent.entry(f.mode, names[i])
			if err != nil {
				continue
			}
			var st unix.Stat_t
			if e.Kind == "file" {
				src := e.Source
				if r, err := filepath.EvalSymlinks(src); err == nil {
					src = r
				}
				if fd, err := unix.Open(src, unix.O_PATH|unix.O_NOFOLLOW, 0); err == nil {
					unix.Fstat(fd, &st)
					unix.Close(fd)
				}
			} else if fd, err := unix.Open(e.Source, unix.O_PATH|unix.O_NOFOLLOW, 0); err == nil {
				unix.Fstat(fd, &st)
				unix.Close(fd)
			}
			q = qidFromStat(&st)
		}
		dirents = append(dirents, p9.Dirent{QID: q, Type: q.Type, Name: names[i], Offset: uint64(i + 1)})
	}
	return dirents, nil
}

func (f *fid) SetAttr(valid p9.SetAttrMask, attr p9.SetAttr) error {
	if f.kind != kindExportDir && f.kind != kindExportFile {
		return unix.EPERM
	}
	if err := f.writable(); err != nil {
		f.agent.logf("DENY setattr export=%s path=%s (ro)", f.name, f.rel)
		return err
	}
	fd, err := f.openAt(f.rel, unix.O_PATH, 0)
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	if valid.Size {
		wfd, err := f.openAt(f.rel, unix.O_WRONLY|unix.O_LARGEFILE|unix.O_NOFOLLOW, 0)
		if err != nil {
			return err
		}
		err = unix.Ftruncate(wfd, int64(attr.Size))
		unix.Close(wfd)
		if err != nil {
			return err
		}
	}
	if valid.ATime || valid.MTime {
		// Default both fields to UTIME_OMIT so a request that changes only
		// one timestamp (e.g. touch -m) never clobbers the other.
		var ts [2]unix.Timespec
		ts[0] = unix.Timespec{Sec: 0, Nsec: unix.UTIME_OMIT}
		ts[1] = unix.Timespec{Sec: 0, Nsec: unix.UTIME_OMIT}
		if valid.ATime {
			if valid.ATimeNotSystemTime {
				ts[0] = unix.Timespec{Sec: int64(attr.ATimeSeconds), Nsec: int64(attr.ATimeNanoSeconds)}
			} else {
				ts[0] = unix.Timespec{Sec: 0, Nsec: unix.UTIME_NOW}
			}
		}
		if valid.MTime {
			if valid.MTimeNotSystemTime {
				ts[1] = unix.Timespec{Sec: int64(attr.MTimeSeconds), Nsec: int64(attr.MTimeNanoSeconds)}
			} else {
				ts[1] = unix.Timespec{Sec: 0, Nsec: unix.UTIME_NOW}
			}
		}
		if err := unix.UtimesNanoAt(fd, "", ts[:], unix.AT_EMPTY_PATH); err != nil {
			return err
		}
	}
	if valid.UID || valid.GID {
		uid, gid := -1, -1
		if valid.UID {
			uid = int(attr.UID)
		}
		if valid.GID {
			gid = int(attr.GID)
		}
		if err := unix.Fchownat(fd, "", uid, gid, unix.AT_EMPTY_PATH); err != nil {
			return err
		}
	}
	if valid.Permissions {
		cfd, err := f.openAt(f.rel, unix.O_RDONLY|unix.O_NOFOLLOW, 0)
		if err != nil {
			return err
		}
		err = unix.Fchmod(cfd, uint32(attr.Permissions.Permissions().OSMode()))
		unix.Close(cfd)
		if err != nil {
			return err
		}
	}
	f.agent.logf("setattr export=%s path=%s", f.name, f.rel)
	return nil
}

func (f *fid) StatFS() (p9.FSStat, error) {
	var st unix.Statfs_t
	var fd int
	var err error
	switch f.kind {
	case kindRoot, kindModeDir:
		fd, err = unix.Open("/tmp", unix.O_PATH, 0)
	default:
		fd, err = f.openAt(".", unix.O_PATH, 0)
	}
	if err != nil {
		return p9.FSStat{}, err
	}
	defer unix.Close(fd)
	if err := unix.Fstatfs(fd, &st); err != nil {
		return p9.FSStat{}, err
	}
	return p9.FSStat{
		BlockSize:       uint32(st.Bsize),
		Blocks:          st.Blocks,
		BlocksFree:      st.Bfree,
		BlocksAvailable: st.Bavail,
		Files:           st.Files,
		FilesFree:       st.Ffree,
		FSID:            uint64(st.Fsid.Val[0]),
		NameLength:      uint32(st.Namelen),
	}, nil
}

func main() {
	socket := flag.String("socket", "", "unix socket path (required)")
	manifest := flag.String("manifest", "", "mounts.toml path (required)")
	auditPath := flag.String("audit", "", "audit log path (required)")
	flag.Parse()
	if *socket == "" || *manifest == "" || *auditPath == "" {
		log.Fatal("-socket, -manifest and -audit are required")
	}
	os.Remove(*socket) // stale socket from a previous run
	audit, err := os.OpenFile(*auditPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0600)
	if err != nil {
		log.Fatal(err)
	}
	a := &agent{manifestPath: *manifest, audit: audit}
	ln, err := net.Listen("unix", *socket)
	if err != nil {
		log.Fatal(err)
	}
	// Reachable from rootless containers (subuid-mapped peers) and VM
	// guests alike; the security boundary is the server, not the socket.
	os.Chmod(*socket, 0777)
	srv := p9.NewServer(a, p9.WithServerLogger(log.Default()))
	a.logf("agent listening on %s", *socket)
	if err := srv.Serve(ln); err != nil {
		log.Fatal(err)
	}
}
