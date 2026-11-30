package main

// agenttest exercises the flex agent directly at the p9 level (same p9
// version as the guest client), verifying errno fidelity, ro/rw gating,
// containment and live manifest reload. Run -setup DIR first, then start
// the agent, then run -socket SOCK -dir DIR.

import (
	"flag"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"syscall"

	"github.com/hugelgupf/p9/p9"
)

var failures int

func errnoIs(err error, target error) bool {
	return err != nil && target != nil && err.Error() == target.Error()
}

func check(name string, cond bool, detail ...any) {
	status := "PASS"
	if !cond {
		status = "FAIL"
		failures++
	}
	fmt.Printf("%-6s %s %v\n", status, name, detail)
}

func manifestBody(dir string) string {
	return fmt.Sprintf(`[[mount]]
name = "shared"
source = %q
read_only = false
via = "fuse"
kind = "dir"

[[mount]]
name = "pub"
source = %q
read_only = true
via = "fuse"
kind = "dir"

[[mount]]
name = "conf"
source = %q
read_only = true
via = "fuse"
kind = "file"
`, filepath.Join(dir, "shared"), filepath.Join(dir, "pub"), filepath.Join(dir, "secret", "single.conf"))
}

func setup(dir string) {
	must(os.MkdirAll(filepath.Join(dir, "shared"), 0755))
	must(os.MkdirAll(filepath.Join(dir, "pub"), 0755))
	must(os.MkdirAll(filepath.Join(dir, "secret"), 0700))
	must(os.WriteFile(filepath.Join(dir, "pub", "readme.txt"), []byte("public"), 0644))
	must(os.WriteFile(filepath.Join(dir, "secret", "single.conf"), []byte("TOPSECRET-CONF"), 0600))
	must(os.WriteFile(filepath.Join(dir, "mounts.toml"), []byte(manifestBody(dir)), 0600))
}

func extraBody(dir string) string {
	return manifestBody(dir) + fmt.Sprintf("\n[[mount]]\nname = \"extra\"\nsource = %q\nread_only = false\nvia = \"fuse\"\nkind = \"dir\"\n", filepath.Join(dir, "shared"))
}

func must(err error) {
	if err != nil {
		fmt.Println("setup:", err)
		os.Exit(1)
	}
}

func walk(root p9.File, names ...string) (p9.File, error) {
	_, f, err := root.Walk(names)
	return f, err
}

func readdir(root p9.File, names ...string) ([]string, error) {
	f, err := walk(root, names...)
	if err != nil {
		return nil, err
	}
	if _, _, err := f.Open(p9.ReadOnly); err != nil {
		return nil, err
	}
	ds, err := f.Readdir(0, 100)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, d := range ds {
		out = append(out, d.Name)
	}
	return out, nil
}

func main() {
	setupDir := flag.String("setup", "", "create fixtures and manifest under this dir, then exit")
	socket := flag.String("socket", "", "agent unix socket")
	dir := flag.String("dir", "", "fixture dir")
	flag.Parse()
	if *setupDir != "" {
		setup(*setupDir)
		return
	}

	conn, err := net.Dial("unix", *socket)
	must(err)
	client, err := p9.NewClient(conn)
	must(err)
	root, err := client.Attach("/")
	must(err)

	names, err := readdir(root)
	check("root-listing", err == nil && len(names) == 2 && names[0] == "rw" && names[1] == "ro", names, err)

	rwNames, err := readdir(root, "rw")
	check("rw-listing", err == nil && fmt.Sprint(rwNames) == "[shared]", rwNames, err)
	roNames, err := readdir(root, "ro")
	check("ro-listing", err == nil && fmt.Sprint(roNames) == "[conf pub]", roNames, err)

	// rw round-trip.
	created := func() bool {
		d, err := walk(root, "rw", "shared")
		if err != nil {
			return false
		}
		nf, _, _, err := d.Create("hello.txt", p9.WriteOnly, 0644, 0, 0)
		if err != nil {
			return false
		}
		_, werr := nf.WriteAt([]byte("hello flex"), 0)
		return werr == nil
	}()
	check("create+write", created)
	rf, err := walk(root, "rw", "shared", "hello.txt")
	check("create-walk", err == nil, err)
	if err == nil {
		_, _, err = rf.Open(p9.ReadOnly)
	}
	buf := make([]byte, 32)
	n, rerr := rf.ReadAt(buf, 0)
	check("read-back", err == nil && rerr == nil && string(buf[:n]) == "hello flex", err, n, rerr)

	// rw delete.
	d, err := walk(root, "rw", "shared")
	must(err)
	check("unlink", d.UnlinkAt("hello.txt", 0) == nil)

	// ro enforcement.
	rd, err := walk(root, "ro", "pub")
	must(err)
	_, _, _, cerr := rd.Create("nope", p9.WriteOnly, 0644, 0, 0)
	check("ro-create-EROFS", errnoIs(cerr, syscall.EROFS), cerr)
	oerr := func() error {
		x, err := walk(root, "ro", "pub", "readme.txt")
		if err != nil {
			return err
		}
		_, _, err = x.Open(p9.WriteOnly)
		return err
	}()
	check("ro-openwrite-EROFS", errnoIs(oerr, syscall.EROFS), oerr)
	check("ro-mkdir-EROFS", errnoIs(func() error { _, err := rd.Mkdir("nope", 0755, 0, 0); return err }(), syscall.EROFS))
	check("ro-unlink-EROFS", errnoIs(rd.UnlinkAt("readme.txt", 0), syscall.EROFS))
	pf, err := walk(root, "ro", "pub", "readme.txt")
	if err == nil {
		check("ro-truncate-EROFS", errnoIs(pf.SetAttr(p9.SetAttrMask{Size: true}, p9.SetAttr{Size: 0}), syscall.EROFS))
	}
	pf, err = walk(root, "ro", "pub", "readme.txt")
	must(err)
	_, _, err = pf.Open(p9.ReadOnly)
	must(err)

	// ro read works.
	buf = make([]byte, 32)
	n, err = pf.ReadAt(buf, 0)
	check("ro-read", err == nil && string(buf[:n]) == "public", n, err)

	// Containment: symlink to host file inside rw export must not open.
	sd, err := walk(root, "rw", "shared")
	must(err)
	if _, err := sd.Symlink("/etc/passwd", "hostlink", 0, 0); err != nil {
		check("symlink-create", false, err)
	} else {
		hl, err := walk(root, "rw", "shared", "hostlink")
		if err == nil {
			_, _, oerr := hl.Open(p9.ReadOnly)
			content := ""
			if oerr == nil {
				b := make([]byte, 64)
				hn, _ := hl.ReadAt(b, 0)
				content = string(b[:hn])
			}
			check("symlink-escape-blocked", oerr != nil && content == "", oerr, content)
		} else {
			check("symlink-escape-blocked", true, "walk failed:", err)
		}
		sd.UnlinkAt("hostlink", 0)
	}

	// File export: content via ro/pub/conf... conf is under ro/.
	cf, err := walk(root, "ro", "conf")
	must(err)
	_, _, err = cf.Open(p9.ReadOnly)
	must(err)
	buf = make([]byte, 64)
	n, err = cf.ReadAt(buf, 0)
	check("file-export-read", err == nil && string(buf[:n]) == "TOPSECRET-CONF", n, err)
	cfw, err := walk(root, "ro", "conf")
	must(err)
	werr2 := func() error { _, _, err := cfw.Open(p9.WriteOnly); return err }()
	check("file-export-write-EROFS", errnoIs(werr2, syscall.EROFS), werr2)
	_, err = walk(root, "ro", "conf", "x")
	check("file-export-notdir", err != nil, err)
	_, err = walk(root, "ro", "conf", "..", "..", "..", "etc")
	check("file-export-escape-blocked", err != nil, err)

	// Secret never reachable.
	_, err = walk(root, "rw", "secret")
	check("secret-enoent", errnoIs(err, syscall.ENOENT), err)
	_, err = walk(root, "rw", "shared", "..", "secret", "single.conf")
	check("dotdot-escape-blocked", err != nil, err)

	// chmod gating.
	hf, err := func() (p9.File, error) {
		d, err := walk(root, "rw", "shared")
		must(err)
		nf, _, _, err := d.Create("mode.txt", p9.WriteOnly, 0600, 0, 0)
		return nf, err
	}()
	must(err)
	check("chmod-rw", hf.SetAttr(p9.SetAttrMask{Permissions: true}, p9.SetAttr{Permissions: 0644}) == nil)
	check("chmod-ro-EROFS", errnoIs(pf.SetAttr(p9.SetAttrMask{Permissions: true}, p9.SetAttr{Permissions: 0600}), syscall.EROFS))
	d.UnlinkAt("mode.txt", 0)

	// Live manifest reload.
	must(os.WriteFile(filepath.Join(*dir, "mounts.toml"), []byte(extraBody(*dir)), 0600))
	rwNames, err = readdir(root, "rw")
	check("live-add", err == nil && fmt.Sprint(rwNames) == "[extra shared]", rwNames, err)
	must(os.WriteFile(filepath.Join(*dir, "mounts.toml"), []byte(manifestBody(*dir)), 0600))
	_, err = walk(root, "rw", "extra")
	check("live-remove", errnoIs(err, syscall.ENOENT), err)

	if failures > 0 {
		fmt.Printf("%d FAILURES\n", failures)
		os.Exit(1)
	}
	fmt.Println("ALL PASS")
}
