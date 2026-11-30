package main

// agenttest exercises flexagent directly at the p9 level (same p9 version
// as the guest client), verifying per-op errno fidelity and containment.

import (
	"fmt"
	"net"
	"os"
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

func main() {
	conn, err := net.Dial("unix", os.Args[1])
	if err != nil {
		fmt.Println("dial:", err)
		os.Exit(1)
	}
	client, err := p9.NewClient(conn)
	if err != nil {
		fmt.Println("client:", err)
		os.Exit(1)
	}
	root, err := client.Attach("/")
	if err != nil {
		fmt.Println("attach:", err)
		os.Exit(1)
	}

	// Root lists exports.
	_, rf, err := root.Walk(nil)
	if err != nil {
		fmt.Println("walk root:", err)
		os.Exit(1)
	}
	if _, _, err := rf.Open(p9.ReadOnly); err != nil {
		check("root-open", false, err)
	}
	dirents, err := rf.Readdir(0, 100)
	names := []string{}
	for _, d := range dirents {
		names = append(names, d.Name)
	}
	check("root-readdir", err == nil && len(names) == 2, names)

	// rw file read.
	_, rwfile, err := root.Walk([]string{"rw", "a.txt"})
	check("walk rw/a.txt", err == nil, err)
	if err == nil {
		_, _, err = rwfile.Open(p9.ReadOnly)
		check("open rw/a.txt", err == nil, err)
		buf := make([]byte, 32)
		n, err := rwfile.ReadAt(buf, 0)
		check("read rw/a.txt", err == nil && string(buf[:n]) == "rw seed\n", err)
	}

	// rw create + write + chmod.
	_, rwdir, err := root.Walk([]string{"rw"})
	check("walk rw", err == nil, err)
	nf, _, _, err := rwdir.Create("agenttest.txt", p9.ReadWrite, 0644, 0, 0)
	check("create rw/agenttest.txt", err == nil, err)
	if err == nil {
		_, err = nf.WriteAt([]byte("hello from p9 client\n"), 0)
		check("write rw/agenttest.txt", err == nil, err)
		err = nf.SetAttr(p9.SetAttrMask{Permissions: true}, p9.SetAttr{Permissions: 0600})
		check("chmod rw/agenttest.txt", err == nil, err)
		nf.Close()
	}

	// ro enforcement: create must be EROFS.
	_, rodir, err := root.Walk([]string{"ro"})
	if os.Getenv("EXPECT_RO_GONE") != "1" {
		check("walk ro", err == nil, err)
	}
	if err == nil {
		_, _, _, err := rodir.Create("nope.txt", p9.ReadWrite, 0644, 0, 0)
		check("create ro DENIED EROFS", errnoIs(err, syscall.EROFS), err)
		_, rofile, err := root.Walk([]string{"ro", "c.txt"})
		if err == nil {
			_, _, err = rofile.Open(p9.WriteOnly)
			check("open ro write DENIED EROFS", errnoIs(err, syscall.EROFS), err)
			_, _, err = rofile.Open(p9.ReadOnly)
			check("open ro read allowed", err == nil, err)
			err = rofile.SetAttr(p9.SetAttrMask{Size: true}, p9.SetAttr{Size: 0})
			check("truncate ro DENIED EROFS", errnoIs(err, syscall.EROFS), err)
		}
		_, err = rodir.Mkdir("nodir", 0755, 0, 0)
		check("mkdir ro DENIED EROFS", errnoIs(err, syscall.EROFS), err)
		err = rodir.UnlinkAt("c.txt", 0)
		check("unlink ro DENIED EROFS", errnoIs(err, syscall.EROFS), err)
	}

	// Containment.
	_, hl, err := root.Walk([]string{"rw", "hostlink"})
	check("walk rw/hostlink", err == nil, err)
	if err == nil {
		_, _, err := hl.Open(p9.ReadOnly)
		check("open hostlink ESCAPE BLOCKED", err != nil, err)
	}
	_, esc, err := root.Walk([]string{"rw", "..", "..", "..", "etc", "passwd"})
	check("walk escape via .. BLOCKED", err != nil, err)
	if err == nil {
		_, _, oerr := esc.Open(p9.ReadOnly)
		check("open escape BLOCKED", oerr != nil, oerr)
	}
	// Symlink creation is allowed, but following it out must be blocked.
	_, rwdir2, _ := root.Walk([]string{"rw"})
	_, err = rwdir2.Symlink("/etc/passwd", "agentesc", 0, 0)
	check("symlink create allowed", err == nil, err)
	_, ae, err := root.Walk([]string{"rw", "agentesc"})
	if err == nil {
		_, _, oerr := ae.Open(p9.ReadOnly)
		check("open agentesc ESCAPE BLOCKED", oerr != nil, oerr)
	}

	// Live removal from manifest (ro was removed by caller before this test).
	_, _, err = root.Walk([]string{"ro"})
	if os.Getenv("EXPECT_RO_GONE") == "1" {
		check("removed export gone (ENOENT)", errnoIs(err, syscall.ENOENT), err)
	}

	// Live addition.
	if os.Getenv("EXPECT_EXTRA") == "1" {
		_, _, err = root.Walk([]string{"extra"})
		check("added export present", err == nil, err)
	}

	if failures > 0 {
		fmt.Printf("RESULT: %d FAILURES\n", failures)
		os.Exit(1)
	}
	fmt.Println("RESULT: ALL PASS")
}
