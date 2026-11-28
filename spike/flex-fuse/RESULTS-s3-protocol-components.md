# S3 — protocol component identification (part 2 gate)

Date: 2026-11-28. Environment: this container (Debian trixie, unprivileged,
`/dev/fuse` 0666), smolvm 1.37.7, machine `cauldron-spike-9p` created from the
cached cauldron image tar, `--net -u 1000:1000`, commands via
`machine exec -u 0`. Go 1.24.10 downloaded to `/tmp/opencode` (spike sandbox
only; nothing added to the project or the system).

## Decision

**9P is viable end-to-end; no custom protocol needed.** The named pair:

- **Host-side server: `hugelgupf/p9`** (Go, Apache-2.0, active — pushed
  2026-11-24, 122 stars; the 9P2000.L stack extracted from gVisor). Its
  `cmd/p9ufs` is a ready local 9P2000.L server (TCP or `-unix`).
  Strategy: **vendored binary** built from the library (start from `p9ufs`,
  add per-export ro/rw + containment + audit at implementation).
- **Guest-side FUSE client: `lun-4/homura` `guest/9pfuse`** (Go, Unlicense,
  active — repo pushed 2026-11-09; ~1300 lines; full read-write 9P2000.L
  client over `hanwen/go-fuse/v2`: Lookup/Getattr/Open r+w/Create/Mkdir/
  Rename/Symlink/Readlink/Setattr…). Its README states it exists to
  "replace the kernel v9fs mount" — exactly our situation. Strategy:
  **vendor the `guest/9pfuse` subtree**; pin `hugelgupf/p9` to the same
  version as the server (homura pins p9 v0.3.0 — bump at vendoring).

Rejected alternatives:

- `aperezdc/9pfuse` (Plan 9 Port standalone, 35 stars, stale 2023-11):
  speaks the **legacy 9P2000** dialect, incompatible with the only
  maintained server; legacy-dialect servers (`dustmop/soup`, `neinp`) are
  all stale.
- `progrium/p9fuse` (Go, MIT, dormant 2024-04): speaks the right dialect
  via p9, but is **read-only**; homura's client is strictly better.
- NixOS/QEMU pattern (`virtualisation.sharedDirectories` in
  `qemu-vm.nix`): 9P server is QEMU's built-in `-virtfs local` device and
  the client is the **kernel v9fs driver** (`mount -t 9p -o
  trans=virtio,version=9P2000.L`). Reusable as design precedent only —
  smolvm has no virtio-9p device (virtiofs only) and no kernel client (see
  below). Same end-state as nixpkgs itself: they too moved `sharedDirectories`
  to virtiofs and keep 9P only for the read-only store share.
- WSL2: proprietary `wslserver` 9P superset; not reusable.

## Kernel 9P client ruled out (the decisive probe)

The NixOS-style "kernel client over TCP" path is dead for our targets:

- smolvm guest (`uname -r` = 6.18.60): `grep 9p /proc/filesystems` → **no
  9p entries** (but `fuse`, `fusectl`, `virtiofs` present); no `/lib/modules`,
  no `modprobe` → the driver cannot be loaded or added without rebuilding
  smolvm's kernel. `/dev/fuse` exists (0666).
- This container's (host) kernel likewise has no 9p registered.

FUSE-in-guest is therefore the only client side, matching the part 2 design.

## Live interop proof (all PASS)

Build: `go build ./cmd/p9ufs` (hugelgupf/p9@HEAD) and
`go build .` in `homura/guest/9pfuse` → static binaries in
`/tmp/opencode/bin`. Transferred into the guest via `machine mount add
--volume /tmp/opencode/bin:/opt/bin` (dogfoods the S1 hot-mount path).
Guest `9pfuse` needs one patch: `MountOptions.DirectMount: true`
(the guest has no `fusermount` helper and we run as root — see image
requirement note below).

Server: `p9ufs --root /tmp/opencode/9p-export 0.0.0.0:5640` (in this
container). Guest (root): `9pfuse -server 203.0.113.1:5640 -mount /mnt/test`
— the smolvm NAT gateway; guest reaches host listeners on the gateway IP
even though the guest has no default route.

- mount appears in `/proc/mounts` as `fuse.9pfuse rw,…,max_read=131072`;
- read path: `ls`, `cat` (top-level + nested), `readlink` — all correct,
  symlinks preserved;
- write path (guest → host, verified in the host dir): create file
  (content verified), `mkdir`, symlink, `rm`;
- freshness (host → guest): a host-created file visible via `cat` within 1s.

## Transport: direct unix-socket connect vs loopback-TCP

- `p9ufs` / the p9 library are `net.Conn`-agnostic and already support unix
  sockets (`-unix`);
- homura's client dials **TCP only** (`net.Dial("tcp", …)` + TCP keepalives).
  Direct unix connect is a ~10-line vendoring change (dial network parsed
  from the address; skip TCP-specific keepalive setup).
- Planned production channel stands: smolvm `--mount-socket
  <agent-sock>:<guest-sock>` gives the guest a unix socket at a fixed path,
  so the patched client connects **directly over unix** — no loopback-TCP
  bridge needed. TCP was used in this spike purely as the interop proof.
  Socket rotation semantics are S4.

## Dialect and message size

- Standardize on **9P2000.L** on both ends. The p9 library negotiates
  version strings `9P2000` / `9P2000.u` / `9P2000.L` (plus its
  `9P2000.L.Google.X` extension form), but its server File model and the
  homura client are L-centric; the legacy dialects are a dead end (see
  rejected alternatives).
- `msize` is negotiated in Tversion/Tattach and chosen by the library; no
  tuning knob was needed for the proof. FUSE-side read size observed
  `max_read=131072`. Record the exact negotiated msize when the agent
  binary is finalized (S6 perf baseline).

## Carried forward

- **S4 (control channel):** test the real `--mount-socket` unix path
  (requires `machine create` with the flag) + agent-restart inode rotation;
  observe in-guest EIO vs hang when the server process is killed mid-op.
- **S5 (rootless podman):** the spike used `DirectMount` as root; non-root
  mounts need `fusermount3` (setuid) in the image, or the
  `--device /dev/fuse` + userns approach. go-fuse falls back to the helper
  automatically — image must carry `fuse3` **and** the vendored client
  (matches the spec's explicit image requirements).
- **S6 (end-to-end):** single agent composing per-export roots (rw/ ro/
  tree), walk-clamping containment at each export root, **ro enforcement
  server-side** (p9ufs has no ro flag), audit log, mmap behaviour
  (homura's phase 2 is unfinished), and perf vs native transports.
- Implementation notes: client sets `NullPermissions: true` (permissions
  enforced host-side; agent runs as the project user so the same-UID model
  still applies end-to-end) and `DisableXAttrs: true` (no xattr need today;
  p9 has xattr support if it arises). Vendor both components from pinned
  upstream commits.
