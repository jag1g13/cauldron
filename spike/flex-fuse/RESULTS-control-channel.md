# S4 — control-channel semantics

Date: 2026-11-28. Environment as in S3 (smolvm 1.37.7 machine
`cauldron-spike-s4` from the cauldron image tar, `--net -u 1000:1000`,
`machine exec -u 0`; rootless podman 5.4.2 with `--network=none` containers
from `localhost/cauldron-cauldron:latest` — no `/dev/net/tun` in this
environment, and S4 needs no container network). Helpers built in
`/tmp/opencode/bin`: patched `9pfuse` (unix dial via `unix://<path>`),
`probe` (dial + hello), `gensocket <GEN> <path>` (answers `gen<GEN>` so the
client can tell which agent generation served it).

## smolvm `--mount-socket HOST_PATH:GUEST_PATH`

- **Create/start with no host socket is allowed.** The guest path
  (`/run/agent.sock`) is created at boot (`srwxrwxrwx`, owned by root) even
  while the host socket does not exist.
- **Dial is lazy per-connection.** With no host backend, a guest connect
  succeeds against the guest socket and the first read returns
  `ECONNRESET` immediately ("read unix @->/run/smolvm/published-sockets/…:
  connection reset by peer") — no hang, no backlog filling.
- **Re-resolution: YES.** With the machine running, the host socket was
  unlinked and a *new* listener bound at the same path (old generation still
  alive holding the old inode); a fresh guest connection was served by the
  **new** generation (`gen2`). The host path is re-resolved per connection —
  agent restart is invisible to new connections. Established connections
  stay on the old endpoint (expected; the recovery path is a new connection,
  i.e. remount).
- Note the guest socket is world-connectable (0777): any guest process can
  reach the agent. Consistent with the part 2 threat model (target is
  trusted for what it exports; containment is enforced server-side).

## Guest symptoms when the agent dies mid-session

With a live `9pfuse` mount over the passed socket (`p9ufs --unix` serving the
export, host-side):

- **In-flight read**: `dd bs=64k iflag=direct` on a 1 GB file, server killed
  at t=3s → pending requests completed with **EIO** within ~2s
  (`error reading …: Input/output error`, rc=1). No indefinite hang.
- **Post-death operations**: `ls` → EIO immediately; `open()` sometimes
  reported ENOENT instead (both fast; errors on a dead FUSE mount are not
  perfectly uniform, but never hang).
- The dead mount lingers in `/proc/mounts` until `umount`.
- **Documented remedy verified end-to-end**: `umount` dead mount → restart
  agent → remount → full reads work (1 GB at 53.4 MB/s). Matches the spec's
  "agent restart requires remount; else I/O errors under
  `/home/cauldron/mounts` with remedy `cauldron up`".

## podman: bind the socket's parent directory vs the socket file

Two `--network=none` containers, one with the agent socket's **parent
directory** bound (`-v agentdir:/agentdir`, socket created after container
start), one with the **socket file** bound (`-v agentdir2/s:/agentsock`,
socket existed pre-start). Rotation = rebind the same host path with a new
generation while the old listener stays alive on the old inode.

| Bind mode | Before rotation | After rotation (old gen alive) | After rotation (old gen killed, healthy new agent on path) |
|---|---|---|---|
| parent directory | `gen1` | **`gen2`** — follows, transparent | **`gen2`** — still fine |
| socket file | `genA` | **`genA` — silently stale inode** | **ECONNREFUSED forever**, though a healthy new agent owns the path |

Decision implication: **bind the parent directory** (as the implementation
task already states); socket-file binding is a silent-failure trap — either
the target keeps talking to a dead generation, or the channel refuses
connections despite a healthy agent.

## Operational findings for implementation

- The agent must **unlink a stale socket file at startup** (`p9ufs` rebind
  on a leftover path fails with `bind: address already in use`).
- The in-guest mount must be started **detached** (`setsid` + stdin from
  `/dev/null`); a plain `nohup … &` mount was killed when the launching
  `machine exec` session exited.
- Indicative throughput (S6 baseline seed): ~53–60 MB/s single-stream
  through the smolvm socket proxy at client-requested msize 64 KB,
  `max_read=131072`.
- podman half used rootless containers on this container's kernel (no
  tun); results for socket semantics are network-independent. S5 (FUSE
  non-root in podman) and S6 (perf vs native, SELinux) remain open.
