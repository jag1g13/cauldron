// flexagent is the spike implementation of the FEAT04 part-2 host-side
// agent: one unix socket, one in-target FUSE mount, dynamic per-export
// ro/rw exposure with kernel-enforced export-root containment.
//
// Containment: the export root is pinned via os.OpenRoot and every open
// goes through openat2(RESOLVE_BENEATH) on that dirfd, so ".." and symlink
// traversal cannot escape the export (kernel-enforced, no TOCTOU).
// Mutations take single-component names (the 9P walk contract).
//
// Manifest (JSON, re-read per operation for live add/remove):
//
//	{"exports": {"name": {"source": "/abs/path", "mode": "rw"|"ro"}}}
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net"
	"os"
	"path"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/hugelgupf/p9/fsimpl/templatefs"
	"github.com/hugelgupf/p9/p9"
	"golang.org/x/sys/unix"
)

type ExportSpec struct {
	Source string `json:"source"`
	Mode   string `json:"mode"`
}

type Manifest struct {
	Exports map[string]ExportSpec `json:"exports"`
}

type agent struct {
	manifestPath string
	audit        *os.File
	auditMu      sync.Mutex

	rootsMu sync.Mutex
	roots   map[string]int // "name\x00source" -> pinned O_PATH dirfd
}

// getRootFd returns a process-lifetime O_PATH dirfd for the export source,
// opened once per (name, source) and reused by all fids.
func (a *agent) getRootFd(name, source string) (int, error) {
	key := name + "\x00" + source
	a.rootsMu.Lock()
	defer a.rootsMu.Unlock()
	if fd, ok := a.roots[key]; ok {
		return fd, nil
	}
	fd, err := unix.Open(source, unix.O_PATH|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return -1, err
	}
	if a.roots == nil {
		a.roots = make(map[string]int)
	}
	a.roots[key] = fd
	return fd, nil
}

func (a *agent) manifest() (*Manifest, error) {
	b, err := os.ReadFile(a.manifestPath)
	if err != nil {
		return nil, err
	}
	var m Manifest
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	return &m, nil
}

func (a *agent) logf(format string, args ...any) {
	line := fmt.Sprintf("%s %s\n", time.Now().Format(time.RFC3339), fmt.Sprintf(format, args...))
	a.auditMu.Lock()
	defer a.auditMu.Unlock()
	a.audit.WriteString(line)
}

// Attach implements p9.Attacher.
func (a *agent) Attach() (p9.File, error) {
	syscall.Umask(0)
	return &fid{agent: a, root: true}, nil
}

// fid is a p9.File: either the virtual root (listing export names) or a
// node inside one export, addressed by rel path under the export root.
type fid struct {
	p9.DefaultWalkGetAttr
	templatefs.NoopFile
	templatefs.XattrUnimplemented
	templatefs.NotLockable

	agent  *agent
	root   bool
	name   string // export name (export fids)
	rel    string // "." or path relative to export root
	rootFd int    // pinned export-root dirfd (agent-cached)
	file   *os.File
	mode   p9.OpenFlags
}

var _ p9.File = &fid{}

func (f *fid) spec() (ExportSpec, error) {
	m, err := f.agent.manifest()
	if err != nil {
		return ExportSpec{}, err
	}
	e, ok := m.Exports[f.name]
	if !ok {
		return ExportSpec{}, unix.ENOENT
	}
	return e, nil
}

func (f *fid) writable() error {
	e, err := f.spec()
	if err != nil {
		return err
	}
	if e.Mode != "rw" {
		return unix.EROFS
	}
	return nil
}

func validateName(name string) error {
	if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "/\x00") {
		return unix.EINVAL
	}
	return nil
}

// openRel opens rel beneath the export root via openat2(RESOLVE_BENEATH).
func (f *fid) openRel(rel string, flags int, perm uint32) (int, error) {
	if rel == "" {
		rel = "."
	}
	return unix.Openat2(f.rootFd, rel, &unix.OpenHow{
		Flags:   uint64(flags),
		Mode:    uint64(perm),
		Resolve: unix.RESOLVE_BENEATH,
	})
}

func qidFromStat(st *unix.Stat_t) p9.QID {
	return p9.QID{Type: p9.FileMode(st.Mode).QIDType(), Path: st.Ino, Version: uint32(st.Mtim.Sec)}
}

func (f *fid) statRel(rel string) (p9.QID, unix.Stat_t, error) {
	var st unix.Stat_t
	fd, err := f.openRel(rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
	if err != nil {
		return p9.QID{}, st, err
	}
	defer unix.Close(fd)
	err = unix.Fstat(fd, &st)
	return qidFromStat(&st), st, err
}

func (f *fid) info() (p9.QID, unix.Stat_t, error) {
	if f.root {
		return p9.QID{Type: p9.TypeDir, Path: 1, Version: 0}, unix.Stat_t{Mode: unix.S_IFDIR | 0555, Nlink: 2, Size: 0, Blksize: 4096}, nil
	}
	if f.file != nil {
		var st unix.Stat_t
		if err := unix.Fstat(int(f.file.Fd()), &st); err != nil {
			return p9.QID{}, st, err
		}
		return qidFromStat(&st), st, nil
	}
	return f.statRel(f.rel)
}

func (f *fid) Walk(names []string) ([]p9.QID, p9.File, error) {
	if f.root {
		return f.walkRoot(names)
	}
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
		q, _, err := f.statRel(cur)
		if err != nil {
			return nil, nil, err
		}
		qids = append(qids, q)
	}
	return qids, &fid{agent: f.agent, name: f.name, rel: cur, rootFd: f.rootFd}, nil
}

func (f *fid) walkRoot(names []string) ([]p9.QID, p9.File, error) {
	for _, name := range names {
		if name == "" {
			continue
		}
		if err := validateName(name); err != nil {
			return nil, nil, err
		}
		e, err := f.lookupExport(name)
		if err != nil {
			return nil, nil, err
		}
		rootFd, err := f.agent.getRootFd(name, e.Source)
		if err != nil {
			return nil, nil, err
		}
		exportFid := &fid{agent: f.agent, name: name, rel: ".", rootFd: rootFd}
		q, _, err := exportFid.info()
		if err != nil {
			return nil, nil, err
		}
		// Continue the remaining names inside the export.
		rest := remaining(names, name)
		if len(rest) == 0 {
			return []p9.QID{q}, exportFid, nil
		}
		qs, nf, err := exportFid.Walk(rest)
		if err != nil {
			return nil, nil, err
		}
		return append([]p9.QID{q}, qs...), nf, nil
	}
	return nil, &fid{agent: f.agent, root: true}, nil
}

func remaining(names []string, first string) []string {
	for i, n := range names {
		if n == first {
			return names[i+1:]
		}
	}
	return nil
}

func (f *fid) lookupExport(name string) (ExportSpec, error) {
	m, err := f.agent.manifest()
	if err != nil {
		return ExportSpec{}, err
	}
	e, ok := m.Exports[name]
	if !ok {
		return ExportSpec{}, unix.ENOENT
	}
	return e, nil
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
	if f.root {
		if mode.Mode() == p9.ReadOnly {
			return p9.QID{Type: p9.TypeDir, Path: 1}, 0, nil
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
	fd, err := f.openRel(f.rel, int(mode), 0)
	if err != nil {
		return qid, 0, err
	}
	f.file = os.NewFile(uintptr(fd), f.rel)
	f.mode = mode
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
	if int(f.mode)&os.O_APPEND != 0 {
		return f.file.Write(p)
	}
	return f.file.WriteAt(p, off)
}

func (f *fid) Create(name string, mode p9.OpenFlags, permissions p9.FileMode, _ p9.UID, _ p9.GID) (p9.File, p9.QID, uint32, error) {
	if f.root {
		return nil, p9.QID{}, 0, unix.EPERM
	}
	if err := f.writable(); err != nil {
		f.agent.logf("DENY create export=%s path=%s/%s (ro)", f.name, f.rel, name)
		return nil, p9.QID{}, 0, err
	}
	if err := validateName(name); err != nil {
		return nil, p9.QID{}, 0, err
	}
	rel := path.Join(f.rel, name)
	fd, err := f.openRel(rel, int(mode)|os.O_CREATE|os.O_EXCL|unix.O_NOFOLLOW, uint32(permissions.OSMode()))
	if err != nil {
		return nil, p9.QID{}, 0, err
	}
	nf := &fid{agent: f.agent, name: f.name, rel: rel, rootFd: f.rootFd,
		file: os.NewFile(uintptr(fd), name), mode: mode}
	qid, _, err := nf.info()
	if err != nil {
		nf.Close()
		return nil, p9.QID{}, 0, err
	}
	f.agent.logf("create export=%s path=%s", f.name, rel)
	return nf, qid, 0, nil
}

func (f *fid) Mkdir(name string, permissions p9.FileMode, _ p9.UID, _ p9.GID) (p9.QID, error) {
	if f.root {
		return p9.QID{}, unix.EPERM
	}
	if err := f.writable(); err != nil {
		return p9.QID{}, err
	}
	if err := validateName(name); err != nil {
		return p9.QID{}, err
	}
	pfd, err := f.openRel(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return p9.QID{}, err
	}
	defer unix.Close(pfd)
	if err := unix.Mkdirat(pfd, name, uint32(permissions.OSMode())); err != nil {
		return p9.QID{}, err
	}
	f.agent.logf("mkdir export=%s path=%s/%s", f.name, f.rel, name)
	q, _, err := f.statRel(path.Join(f.rel, name))
	return q, err
}

func (f *fid) Symlink(oldname string, newname string, _ p9.UID, _ p9.GID) (p9.QID, error) {
	if f.root {
		return p9.QID{}, unix.EPERM
	}
	if err := f.writable(); err != nil {
		return p9.QID{}, err
	}
	if err := validateName(newname); err != nil {
		return p9.QID{}, err
	}
	pfd, err := f.openRel(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return p9.QID{}, err
	}
	defer unix.Close(pfd)
	if err := unix.Symlinkat(oldname, pfd, newname); err != nil {
		return p9.QID{}, err
	}
	f.agent.logf("symlink export=%s path=%s/%s -> %s", f.name, f.rel, newname, oldname)
	q, _, err := f.statRel(path.Join(f.rel, newname))
	return q, err
}

func (f *fid) Readlink() (string, error) {
	if f.root {
		return "", unix.EINVAL
	}
	fd, err := f.openRel(f.rel, unix.O_PATH|unix.O_NOFOLLOW, 0)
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
	if f.root {
		return unix.EPERM
	}
	if err := f.writable(); err != nil {
		return err
	}
	if err := validateName(name); err != nil {
		return err
	}
	pfd, err := f.openRel(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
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
	if f.root {
		return unix.EPERM
	}
	if err := f.writable(); err != nil {
		return err
	}
	nd, ok := newDir.(*fid)
	if !ok || nd.root || nd.name != f.name {
		return unix.EXDEV
	}
	if err := validateName(oldName); err != nil {
		return err
	}
	if err := validateName(newName); err != nil {
		return err
	}
	pfd, err := f.openRel(f.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer unix.Close(pfd)
	npfd, err := nd.openRel(nd.rel, unix.O_PATH|unix.O_DIRECTORY, 0)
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
	if f.root {
		m, err := f.agent.manifest()
		if err != nil {
			return nil, err
		}
		var names []string
		for name := range m.Exports {
			names = append(names, name)
		}
		sort.Strings(names)
		var dirents p9.Dirents
		for i := int(offset); i < len(names) && uint64(len(dirents)) < uint64(count); i++ {
			e := m.Exports[names[i]]
			q := p9.QID{Type: p9.TypeDir, Path: uint64(i + 2)}
			if fd, err := unix.Open(e.Source, unix.O_PATH|unix.O_NOFOLLOW, 0); err == nil {
				var st unix.Stat_t
				if unix.Fstat(fd, &st) == nil {
					q = qidFromStat(&st)
				}
				unix.Close(fd)
			}
			dirents = append(dirents, p9.Dirent{QID: q, Type: p9.TypeDir, Name: names[i], Offset: uint64(i + 1)})
		}
		return dirents, nil
	}
	fd, err := f.openRel(f.rel, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW, 0)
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
		q, _, err := f.statRel(path.Join(f.rel, entries[i].Name()))
		if err != nil {
			continue
		}
		dirents = append(dirents, p9.Dirent{QID: q, Type: q.Type, Name: entries[i].Name(), Offset: uint64(i + 1)})
	}
	return dirents, nil
}

func (f *fid) SetAttr(valid p9.SetAttrMask, attr p9.SetAttr) error {
	if f.root {
		return unix.EPERM
	}
	if err := f.writable(); err != nil {
		f.agent.logf("DENY setattr export=%s path=%s (ro)", f.name, f.rel)
		return err
	}
	fd, err := f.openRel(f.rel, unix.O_PATH, 0)
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	if valid.Size {
		wfd, err := f.openRel(f.rel, unix.O_WRONLY|unix.O_LARGEFILE, 0)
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
		var ts [2]unix.Timespec
		now := time.Now()
		ts[0] = unix.Timespec{Sec: now.Unix(), Nsec: int64(now.Nanosecond())}
		ts[1] = ts[0]
		if valid.ATime && valid.ATimeNotSystemTime {
			ts[0] = unix.Timespec{Sec: int64(attr.ATimeSeconds), Nsec: int64(attr.ATimeNanoSeconds)}
		}
		if valid.MTime && valid.MTimeNotSystemTime {
			ts[1] = unix.Timespec{Sec: int64(attr.MTimeSeconds), Nsec: int64(attr.MTimeNanoSeconds)}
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
		// fchmod(2) rejects O_PATH fds; reopen without O_PATH.
		cfd, err := f.openRel(f.rel, unix.O_RDONLY|unix.O_NOFOLLOW, 0)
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
	if f.root {
		fd, err = unix.Open("/tmp", unix.O_PATH, 0)
	} else {
		fd, err = f.openRel(".", unix.O_PATH, 0)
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
	manifest := flag.String("manifest", "", "manifest json path (required)")
	auditPath := flag.String("audit", "", "audit log path (required)")
	flag.Parse()
	if *socket == "" || *manifest == "" || *auditPath == "" {
		log.Fatal("-socket, -manifest and -audit are required")
	}
	os.Remove(*socket) // stale socket from a previous run
	audit, err := os.OpenFile(*auditPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0644)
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
	srv := p9.NewServer(a)
	a.logf("agent listening on %s", *socket)
	if err := srv.Serve(ln); err != nil {
		log.Fatal(err)
	}
}
