# S5 — FUSE in a rootless podman container

Date: 2026-11-30. Environment as before (rootless podman 5.4.2 inside this
Debian trixie container; `--network=none` — no `/dev/net/tun`, irrelevant
here). Server side: `p9ufs --unix` on `/tmp/opencode/agentdir5/agent.sock`
(parent-dir bind, per S4). Client: vendored `9pfuse` build from S3/S4.
Images: `localhost/cauldron-cauldron:latest` (default user uid 1000) and a
throwaway test image adding `fuse3` (`apt-get install fuse3`; fusermount3 is
Debian setuid-root 4755).

## Matrix (container as uid 1000, non-root — cauldron's model)

| Container flags | Image | Result |
|---|---|---|
| `--device /dev/fuse` | no `fuse3` | FAIL — `exec: "/bin/fusermount": no such file or directory` (go-fuse only DirectMounts at euid 0) |
| `--device /dev/fuse` | with `fuse3` | FAIL — `fusermount3: mount failed: Operation not permitted` (podman default caps `0x800405fb` **exclude `CAP_SYS_ADMIN`**; setuid does not restore it in a rootless userns) |
| `--device /dev/fuse --cap-add sys_admin` | with `fuse3` | **PASS** — `fuse.9pfuse … user_id=1000,group_id=1000,max_read=131072` in `/proc/mounts`; reads serve; **writes round-trip to the host export** (file created in-guest visible host-side with correct content) |
| `--device /dev/fuse --cap-add sys_admin` | no `fuse3` | FAIL — non-root mount cannot proceed without the helper even with the cap |

Conclusions for implementation (confirming the spec's explicit image
requirement):

1. **Both parts of the image requirement are load-bearing**: the target
   image needs the client binary **and** `fusermount3`; the cap alone is not
   enough, nor the helper alone. `cauldron check` must verify both (plus
   `/dev/fuse`).
2. Container creation for FUSE-transport targets needs
   `--device /dev/fuse` **and** `--cap-add sys_admin` (extends the part 2
   wiring task, which listed only `--device /dev/fuse`). `sys_admin` inside
   the container's own mount/user namespaces lets it mount in-container
   only; the host is not affected — but note it in `docs/security.md` at
   implementation.
3. Start the in-guest client detached (`setsid … < /dev/null`), as in S4.
4. Vendoring notes found here: the homura client logs to a hardcoded
   `/tmp/9pfuse.log` and its `-mount` flag has no per-instance log option —
   our vendored build should add `-log` (multiple exports = multiple
   clients) and drop the hardcoded path.
5. `machine exec`-style session teardown does not apply to `podman exec`;
   but as in S4, use `setsid` so the mount survives the launching exec.

## SELinux — not testable here (deferred)

This kernel has no SELinux (`/sys/fs/selinux` absent, no `getenforce`), so
the SELinux sub-item stays **open**: needs a Fedora/RHEL host, same
host-bucket as the outstanding S2 live revalidation. Open question carried:
whether `:Z`/`label=disable` handling is needed for the agent socket's
parent-directory bind specifically.
