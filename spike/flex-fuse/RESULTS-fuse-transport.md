# S6 — end-to-end proof (FUSE-over-socket flex transport)

Date: 2026-11-30. Prototypes (in `agent-src/`, build with the Go toolchain
in `/tmp` per README):

- `flexagent.go` — host-side agent: one unix socket, per-export ro/rw from
  a JSON manifest re-read per operation, kernel-enforced containment
  (`openat2(RESOLVE_BENEATH)` on a pinned export-root dirfd), audit log of
  opens/mutations/denials. Built on `hugelgupf/p9` v0.3.0 (same version the
  guest client pins).
- `agenttest.go` — direct p9-level assertion suite (same client library as
  the guest mount), covering errno fidelity the FUSE client flattens.
- Guest/container client: vendored `homura guest/9pfuse` with the S3
  `DirectMount` and S4 `unix://` patches.

## Verdict: every S6 item PASSES on both backends.

### Live add/remove without remount — PASS

Manifest re-read per operation. smolvm guest with one mount at
`/mnt/y1`: initial `ls` = `ro rw`; after adding `extra` to the manifest,
`ls` shows `extra` within ~1s; after removing `ro`, `ls` no longer lists it
and `ls /mnt/y1/ro/` / `cat` return ENOENT (no stale dentries observed at
go-fuse default timeouts). Root readdir showed `[ro rw]` then
`[extra rw]` server-side too. Same effect in the rootless container.

### rw round-trips; ro enforcement — PASS

- rw: create/write/chmod via client visible on the host (and vice versa)
  with correct content, in both the smolvm guest (`user_id=0`) and the
  non-root container (`user_id=1000`, via `fusermount3`).
- ro (agenttest, exact errno since the FUSE client flattens errors to EIO):
  `create`, `open(O_WRONLY)`, `truncate`, `mkdir`, `unlink` on the ro export
  → **EROFS**; `open(O_RDONLY)` + read allowed. Audit shows the `DENY …(ro)`
  lines. (Vendoring note: homura's `fuse.go` maps every p9 error to EIO;
  the vendored build must propagate the errno.)

### Export-root containment — PASS

Export `rw` contained `hostlink -> /tmp/opencode/s6-outside/secret.txt`
(the leak target, outside every export):

- `open` of the symlink (and of a guest-created `/etc/passwd` symlink) via
  the agent → blocked (`openat2 RESOLVE_BENEATH` rejects traversal out of
  the export; guest saw no secret anywhere — leak grep over mount + audit:
  0 hits).
- `..`-based walk escapes → rejected (per-component validation +
  kernel-enforced `..` refusal beneath the root).
- Symlink *creation* inside the export is allowed (targets stored as
  strings); only *following* out is blocked — matching virtfs
  `security_model=none`-minus-the-hole semantics.
- Duplicate-name and mode-root rules are enforced one layer up, by the
  part 1 manifest layer (`flexmounts.py`), already unit-tested there; the
  agent consumes Cauldron's manifest verbatim.

Caveats recorded: the p9 `openat2`-based containment is spike-grade but
structurally sound; production implementation should keep RESOLVE_BENEATH
and consider RESOLVE_NO_XDEV, and extend auditing to failed opens.

### Audit log — PASS

Every open (mode), create/mkdir/symlink/unlink/rename/setattr, and every
ro denial is logged with timestamp, export and path. Log sits in an agent-
owned dir. Privacy note for implementation: audit records *paths guests
touched* — put it with the agent's state dir (0700) and mention it in
`docs/security.md` at implementation time.

### Indicative performance — adequacy confirmed

| Path | 256 MiB bulk read (dd bs=1M, smolvm guest) |
|---|---|
| flex-fuse (flexagent, unix socket, msize 64 KB) | **93.8 MB/s** |
| native virtiofs (`machine mount`) | 342 MB/s |

~3.6× slower than native but well above anything the flex use case needs
(config/scratch/share directories, editors traversing them); matches S4's
~53–60 MB/s single-stream figure (warm vs cold page cache accounts for the
difference). Bulk writes not separately measured; S4's in-flight reads
completed at comparable rates.

### Non-root podman container — PASS

Container (`fuse3` + client in image, `--device /dev/fuse
--cap-add sys_admin`, parent-dir bind for the socket, uid 1000): mount
served by the same agent; rw round-trip verified host-side; ro/containment
as above. **Operational finding: the agent must `chmod 0777` its socket** —
rootless containers reach the host socket as subuid-mapped peers, so the
same-uid model cannot gate the socket (security is server-side anyway;
smolvm also publishes its guest socket 0777).

## Environment notes

- smolvm machine `cauldron-spike-s6` (`--net`, `--mount-socket
  /tmp/opencode/s6/agent.sock:/run/agent.sock`); `machine exec -u 0` for
  mounts. Guest socket must be the path given at `machine create`.
- Host daemons in this container get reaped between tool calls; every test
  batch started its own agent (and mounts are started `setsid` in-guest).
- Kernel dmesg shows `VFS: Mount too revealing` from smolvm's share
  plumbing — unrelated to the agent; noted for future debugging.
