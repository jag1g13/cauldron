# FEAT04: Portable flex mounts

## Status

Revised after review. Split into two parts with separate gates:

- **Part 1 — backend interface + native transports** (Podman bind/propagation,
  smolvm `machine mount`): proposed. Ready to implement once spikes S1 and S2
  are done (see [Spikes](#spikes)) and the podman-only pilot on
  `feat/dynamic-mounts` is rebased onto current `main` — part 1 supersedes the
  pilot's branch-local spec `FEAT02-flex-mounts.md` and reuses its machinery.
- **Part 2 — FUSE-over-socket portable transport**: **activated
  2026-11-30**. Spikes S3–S6 passed (`spike/flex-fuse/`): the component pair
  is `hugelgupf/p9` (host agent) + `homura guest/9pfuse` (in-target FUSE
  client), vendored under `tools/flex/`. Activated for testing and for the
  capability the native transports lack: single-file mounts. The host-side
  server component question was resolved by spike S3.

## Summary

Flex mounts let a running project see new host directories without being
recreated or restarted. The mechanisms differ per backend: Podman propagates a
host bind mount into the container (single kernel, Linux-only, `sudo`);
smolvm has its own `machine mount` (per-directory, dropped at machine stop).
This feature makes flex mounts portable in two steps:

- **Part 1** introduces a transport-agnostic backend interface plus shared
  machinery (CLI, manifest, name validation, reapply, teardown), with native
  transports for both existing backends. This is the whole feature for today's
  users.
- **Part 2** (deferred) adds a FUSE-over-socket transport for backends with no
  first-class hot-mount, plus the central audit/access-control point that only
  such a transport enables. It also removes the host `sudo` requirement on any
  backend that can pass in a socket.

The user-facing contract is identical regardless of transport: the commands
(`cauldron mount` / `umount` / `mounts`), the manifest (`mounts.toml`), and
the layout inside the target, which the podman pilot already presents and
every transport must present:

```text
/home/cauldron/mounts/rw/<name>   read/write exports
/home/cauldron/mounts/ro/<name>   read-only exports
```

### Transport selection

The transport is selected per mount, with a project-level default:

- `[container] flex_transport = "native" | "fuse"` in the project config
  (default `native`).
- `cauldron mount ... --via native|fuse` overrides the default for one
  mount. The choice is recorded in the manifest entry (`via`), so
  reapply/umount/list work per entry without re-consulting config; a
  project may mix transports.
- Directory sources may use either transport. **File sources require
  `via = fuse`** (the native transports cannot hot-attach single files);
  `mount` with a file source and `--via native` (explicit or defaulted)
  fails with the remediation "use --via fuse". `mounts` displays the
  transport of each entry.

## Motivation

The current backends reach the same goal by incompatible mechanisms:

- **Podman** can propagate a `mount --bind` into a container because the
  container runs on the host kernel in a separate mount namespace. This needs
  `sudo` for the bind and `slave` propagation on the container mount, and it is
  Linux-only.
- **smolvm** runs a microVM. Host bind mounts do not cross the VM boundary
  (see [Prior investigation](#prior-investigation)), so the podman approach
  cannot work there. smolvm's own `machine mount` is live and unprivileged, but
  per-directory, dropped when the machine stops, and exposes the whole
  directory.

Two problems follow: each backend currently re-derives the feature from
scratch (CLI, manifest, lifecycle), and a future backend (Podman Machine,
Lima, a cloud microVM) would have to do so again. Part 1 fixes the sharing.
Part 2 then gives the residual case — no native hot-mount — one mechanism
that every future backend inherits, one place for access control and audit,
and no `sudo`.

## Prior investigation

Empirical findings from validating the building blocks (smolvm 1.37.7, x86_64;
Podman 5.4.2 rootless). These constrain the design. The `machine mount`
subcommand help is not yet captured in `spike/`; spike S1 records it and the
probes behind these rows.

| Mechanism | Works in smolvm guest? | Notes |
|-----------|------------------------|-------|
| Host `mount --bind` + `slave` propagation | **No** | Propagation is a single-kernel feature; it does not cross the VM boundary. |
| Symlink (absolute or escaping) to an out-of-root host dir | **No** | The guest resolves the target in its own namespace, where the host path does not exist. In-tree relative symlinks work. |
| Hardlink to a directory | **No** | The kernel refuses: `hard link not allowed for directory`. Hardlinks also cannot cross filesystems. |
| virtiofs (`-v`) live file updates | **Yes** | A new host subdirectory appears in the guest without restart; its files are readable/writable. But virtiofs mount points are fixed at machine creation. |
| smolvm `machine mount` (add/remove/ls) | **Yes** | Native hot-mount of a host dir into a running machine. Runs as the unprivileged host user (no `sudo`), is live, is read/write, auto-creates the guest parent, and unmounts cleanly. Persists only until machine stop. Exact CLI forms to be recorded by S1. |
| smolvm `machine create --init <CMD>` | **Yes** | A create-time root hook: each `--init` command runs once on the machine's **first** boot, as root, before the workload; a failing command fails `machine start`. Suitable for first-boot root setup only — not for per-boot actions. |
| FUSE in the smolvm guest | **Yes** | `fuse`/`fusectl` are registered in `/proc/filesystems` and `/dev/fuse` (`10,229`) opens successfully. |
| Guest → host network reachability under `--net` | **Yes** | A listener on the host was reachable from the guest; useful as an alternate channel. |

Consequences:

- The podman mechanism cannot be reused for smolvm; each backend needs a
  backend-appropriate transport behind a shared contract.
- The native mechanisms are per-directory and expose the whole directory at a
  single mode; the access-control delta of Part 2 over native is audit logging,
  possible subpath scoping (directories only for now), and a single
  enforcement point on every future backend — nothing more. See
  [Security](#security).
- FUSE is available in the smolvm guest and in any container backend (shared
  kernel), so a FUSE-based transport is viable where a socket can be passed.

## Portable contract

The shared layer (`cauldron/flexmounts.py`, from the pilot) owns everything
transport-independent:

- name derivation: `name = basename(SOURCE)`; single-segment validation (not
  empty, not `.` or `..`, no path separator); a name collision within the same
  mode root is an error (the same name may exist in both `rw` and `ro`);
- the manifest: `$XDG_DATA_HOME/cauldron/flex-mounts/<container>/mounts.toml`
  (else `~/.local/share/cauldron/flex-mounts/<container>/mounts.toml`), each
  entry recording `name`, `source`, `read_only`;
- `up` reconciliation (warn, do not abort) and `rm` teardown;
- `mounts` output.

Each backend module provides a small duck-typed surface — module-level
functions, matching the existing module-based backend selection in
`src/cauldron/backend.py` (no `Protocol` classes; the contract is the module):

```python
FLEX_SUPPORTED = True          # capability constant, or a probe function
FLEX_REAPPLY_AT = "pre-start"  # "pre-start" | "post-start"

def flex_mount_add(container, name, source, read_only): ...     # -> "applied" | "deferred"
def flex_mount_remove(container, name, read_only): ...         # -> None
def flex_mount_list(container): ...        # live state for the recorded entries
def flex_mount_reapply(container, entries): ...   # called by `up` at FLEX_REAPPLY_AT
def flex_mount_cleanup(container): ...           # called by `rm`
```

Rules:

- The shared layer validates and derives everything (names, modes, targets)
  before calling a backend. Backends never re-derive names or touch the
  manifest.
- **Apply, then record.** Mutating commands validate, call the backend, then
  update the manifest. If the manifest write fails after a successful backend
  operation, Cauldron best-effort reverses the backend operation and fails.
  There are no ghost entries.
- **`active` is runtime state.** `flex_mount_list` returns, per recorded
  entry, `active` plus a short reason when inactive ("target stopped",
  "source missing", "transport unavailable"). It is never persisted; the
  `mounts` command merges the manifest with this live state.
- **Deferred adds are first-class.** `flex_mount_add` reports what happened,
  and the CLI says so: applied live, or recorded and deferred to the next
  `cauldron up`.
- Every transport must present the two-root layout above; the guest path of
  an export is always `/home/cauldron/mounts/<rw|ro>/<name>`.

### When `mount` / `umount` can run

| Transport | Target stopped | Target running |
|-----------|----------------|----------------|
| podman native | Applied host-side; visible at next start | Applied live |
| smolvm native | Recorded, deferred to next `up` | Applied live (`machine mount`) |
| FUSE-over-socket (part 2) | Registered with the agent; visible on next connect | Applied live |

### Reapply points on `up`

| Backend | Point | Why |
|---------|-------|-----|
| podman | pre-start | Host-side binds land before the container starts |
| smolvm | post-start | `machine mount` requires a running machine |
| FUSE-over-socket (part 2) | post-start | The agent and in-guest FUSE mount are established after start |

## Part 1: Native transports

### Podman

Carried over unchanged from the pilot (branch `feat/dynamic-mounts`, spec
superseded by this file), now expressed through the interface:

- Host layout per container (`<container>` = container name, override with
  `--name`):

```text
~/.local/share/cauldron/flex-mounts/<container>/
├── rw/             # read/write flex root
├── ro/             # read-only flex root
└── mounts.toml     # manifest
```

- The two roots are mounted into the container at creation, at
  `/home/cauldron/mounts/rw` (`rw,slave`) and `/home/cauldron/mounts/ro`
  (`ro,slave`).
- Add: `sudo mount --bind <source> <flex-root>/<mode>/<name>` (no `sudo` when
  running as root); remove: `sudo umount`. `slave` (not `rslave`) propagation
  keeps container-side mounts from propagating back to the host.
- Requirements carried from the pilot's open questions, closed by spike S2:
  host mount propagation must be shared/slave (most systemd hosts are), real
  rootless-host behaviour, stop/start and reboot pickup, and SELinux
  interaction (late binds receive no relabel; the `label=disable` fallback
  decision).

### smolvm

- Add: `smolvm machine mount` mapping `<source>` to guest target
  `/home/cauldron/mounts/<mode>/<name>`; remove and list via the same
  subcommand. The exact add/remove/ls syntax, read-only (`:ro`) support for
  runtime mounts, stopped-machine behaviour, and the shape of `ls` output
  (needed by `flex_mount_list`) are recorded by **spike S1** before
  implementation. Do not hard-code syntax from this spec.
- Machine mounts drop at machine stop (investigation), so `up` re-applies all
  recorded entries post-start; `stop` leaves the manifest alone; `rm` removes
  the flex directory and manifest.
- A machine cannot be mounted while stopped: `mount`/`umount` on a stopped
  machine record (or remove) the manifest entry and report it deferred.

### CLI

The pilot's commands, now transport-agnostic:

```text
cauldron mount SOURCE [--read-only] [--name NAME]
cauldron umount NAME  [--read-only] [--name NAME]
cauldron mounts       [--name NAME]
```

- `mount` validates that `flex_mounts` is enabled and `SOURCE` is an existing
  directory, derives and validates the name, rejects duplicates within the
  mode root, calls `flex_mount_add`, then records the entry. Output states
  whether the mount is live or deferred.
- `umount` calls `flex_mount_remove`, then drops the entry.
- `mounts` lists name, source, mode, and live/deferred state with reason.

### Configuration

Flex mounts stay opt-in:

```toml
[container]
flex_mounts = true
```

The default is `false`; project overrides global per the existing
`[container]` merge rules. Flex roots are creation-time mounts, so enabling or
disabling the toggle on an existing container takes effect at the next
recreation (`cauldron up --build`), never on a live container.

### Platform and backend support

On a platform or backend without flex-mount support (macOS propagation,
Podman Machine, a backend whose `FLEX_SUPPORTED` probe fails), `up` warns and
continues without flex mounts, and `mount`/`umount` refuse with a clear
message. Cauldron never silently pretends a transport is available.

### Failure behavior

`mount` fails with the underlying error when the source is missing or not a
directory, the toggle is disabled, the name is a duplicate, or the backend
operation fails (nothing is recorded). `umount` fails when the entry is
unknown or the backend cannot remove it. Reapply failures during `up` warn
and do not abort the start. A malformed `mounts.toml` raises a clear error
rather than dropping entries.

### Testing requirements

Tests must verify (house patterns: recording fakes for external CLIs, no
in-process mocking, skips when facilities are absent):

- name validation, duplicate rejection, and malformed-manifest handling in the
  shared layer;
- apply-then-record ordering and the manifest-rollback path;
- `FLEX_REAPPLY_AT` dispatch: podman reapply pre-start, smolvm reapply
  post-start;
- the podman native path builds the expected `sudo mount --bind` / `umount`
  and root-mount arguments (recording fake);
- the smolvm native path builds the expected `machine mount`
  add/remove/ls invocations (`CAULDRON_SMOLVM_PATH` recording fake);
- deferred add/remove against a stopped machine (record-only);
- `mounts` merging manifest and live state, with inactive reasons;
- `up` warn-without-abort on reapply failure, and `rm` teardown;
- unsupported platform/backend: warn-and-continue on `up`, refusal on
  `mount`/`umount`.

## Part 2 (activated 2026-11-30): FUSE-over-socket transport

Spikes S3–S6 passed (`spike/flex-fuse/`; prototypes in
`spike/flex-fuse/agent-src/`; only the S5 SELinux sub-item deferred to a
Fedora/RHEL host). The activation trigger is the owner's request for a
testable alternative transport plus the capability the native transports
lack — single-file mounts. The agent described here is also the
audit/access-control point of the feature; native transports do not benefit
from it (see [Security](#security)).

### Architecture

```text
host (Cauldron, unprivileged)
  +- flex agent (one per project, supervised by Cauldron)
  |    +- listens on a unix socket inside an owned, 0700 directory
  |    +- serves exports (per-export ro/rw) over a pluggable protocol
  |    +- enforces export-root containment and writes an access log
  |
  +- control channel passed into the target ONCE, at creation:
         podman : -v <agent-dir>:/run/cauldron (the directory, not the socket)
                 plus --device /dev/fuse and --cap-add sys_admin
                 (S5: non-root mounts need the cap and fusermount3 in the image)
         smolvm : --mount-socket <agent-socket>:<guest path>
  |
  +- target
       +- FUSE client mounted by Cauldron post-start (podman exec / machine
          exec) at /home/cauldron/mounts, presenting the rw/ and ro/ subtrees
            +- one entry per export; appears/disappears live over the socket
```

Design points:

- **Serve the socket from its own directory and pass the directory.** A bind
  mount of a socket *file* pins the inode: if the agent ever recreates its
  socket, the target keeps a dead endpoint (S4 confirmed this failure mode
  live with podman). Mounting the socket's parent directory makes inode
  rotation invisible; smolvm's `--mount-socket` re-resolves the host path
  per connection, so rotation is visible there too (S4).
- **Cauldron owns the agent lifecycle.** `up` starts the agent, `stop` and `rm`
  stop it; a supervisor restarts it if it crashes while the target runs.
- **Cauldron owns the in-guest FUSE mount**, performed post-start, so the
  feature works out of the box. User lifecycle scripts (`entrypoint`,
  `post_start`) are not load-bearing for it. `machine create --init` is used
  only for first-boot root setup (e.g. `/dev/fuse` access for the workload
  user); the per-boot FUSE mount never relies on it, because `--init` runs on
  the first boot only.
- **Agent restart does not silently heal.** A FUSE mount does not survive an
  agent restart without remount. If the supervisor restarts the agent,
  Cauldron re-runs the in-guest mount; if it cannot, the target sees I/O
  errors under `/home/cauldron/mounts` and the documented remedy is
  `cauldron up`. Reconnect-behaviour and hang symptoms are recorded by S4.
- **The protocol is pluggable and must not leak.** The candidate is 9P with an
  off-the-shelf FUSE client. S3 identified the pair (see
  `spike/flex-fuse/RESULTS-s3-protocol-components.md`): host-side server
  `hugelgupf/p9` (vendored binary, 9P2000.L) and in-guest client
  `lun-4/homura guest/9pfuse` (vendored), with live interop proven; no
  custom protocol is needed. No shared code may depend on the choice.
- **Image requirements are explicit, verified, not silent — and minimal.**
  The FUSE client binary is **injected by Cauldron** (from the shared flex
  directory, executed detached as root in the target with
  `allow_other`), so target images need only a usable `/dev/fuse`;
  `cauldron check` verifies it and warns (does not fail) when
  `fusermount3` is absent, since the non-root fallback is the only path
  that needs it. (Amended from the original client-in-image plan: the
  spike showed injection works on both backends and spares every user
  image from bundling a Cauldron-vendored binary.)
- **Wiring is unconditional.** Containers and machines are created with the
  fuse prerequisites always: podman `-v <flex-dir>:/run/cauldron
  --device /dev/fuse --cap-add sys_admin`, smolvm `--mount-socket
  <agent-socket>:<guest path>` plus a runtime share of the flex `bin/`
  directory for the client. Wiring is cheap and idempotent; making it
  conditional would strand targets created before fuse was first used
  (recreating a smolvm machine destroys its rootfs). `--cap-add sys_admin`
  confines its effect to the container's own namespaces; see
  [Security](#security).
- **The agent consumes the Cauldron manifest directly** (the same file the
  shared layer writes), re-read per operation: live add/remove is a
  manifest edit, and no separate registration protocol exists. Manifest
  entries carry `kind: dir | file`; a file export is presented as a leaf
  file, opened `openat2(RESOLVE_BENEATH)` from its pinned parent directory.
- **Vendored components build on demand.** `tools/flex/` holds the agent
  and client sources; first use of the fuse transport runs `go build` into
  `~/.cache/cauldron/flex/` (cached by source hash); a missing Go toolchain
  fails with the install remedy. No Go dependency at install time.

### Security

Threat model: the target runs arbitrary developer code. Flex mounts are
access-granting, not isolating: whatever the local user exports is reachable
by target code, on every transport, at the exported mode. Native transports
expose the whole exported directory exactly as recorded — a whitelist already
enforced by the shared layer. The agent's genuine additions over native are:

- **audit**: a per-export access log at
  `$XDG_DATA_HOME/cauldron/flex-mounts/<container>/agent.log` (exact format
  at implementation; note that logging file access records user paths — the
  log must be documented and easy to disable);
- **subpath scoping**: single-file exports (one file, not its directory),
  served as a leaf with `openat2(RESOLVE_BENEATH)` from its pinned parent;
  deeper subpath policies may come later;
- **one enforcement point** that backends without a native hot-mount inherit.

The agent must treat the socket peer as untrusted: defensive protocol
parsing, path walks clamped to export roots (kernel-enforced
`openat2(RESOLVE_BENEATH)` in the vendored agent — S6 proved symlink and
`..` escapes fail), per-export ro/rw enforced server-side (EROFS), and an
agent socket mode of `0777` (rootless containers reach the host socket as
subuid-mapped peers, so the same-uid model cannot gate it; the boundary is
the server, and smolvm publishes its guest socket 0777 too). The host socket
directory is `0700`, owned by the project user, not reachable by other
local users. Container creation adds `--cap-add sys_admin` unconditionally
(podman); it is confined to the container's own user/mount namespaces and
does not weaken the host boundary. Inside the single-user target the socket
is reachable by any target process — accepted, and the same trust posture as
the podman-native `sudo` bind and as world-writable mounted sockets
(`--mount-socket`). The security documentation must state that flex mounts
extend host access to the project and are not isolation.

### Performance

Native paths (smolvm virtiofs, podman bind) are kernel-optimised and
preferred for heavy I/O. The FUSE-over-socket transport adds a user-space
round trip per operation and is sized for the flex-mount use case
(exploratory, intermittent access), not for general high-throughput
filesystem work. S6 records indicative numbers against the native path.

### Testing requirements (part 2 gate)

In addition to part 1's requirements, applied to the new transport: wiring of
the control channel and `--device /dev/fuse`; agent start/supervise/stop
lifecycle; post-start in-guest mount invocation builds; refusal and actionable
errors when image requirements are missing; and an integration test that runs
the transport against a real smolvm machine and a real rootless container
(live add/remove, rw/ro enforcement, export-root containment, audit log),
skipping cleanly when facilities are absent.

## Spikes

Results are recorded under `spike/` following the smolvm-backend spike
conventions; the actionable breakdown lives in
[FEAT04-tasks.md](FEAT04-tasks.md).

- **S1 — `machine mount` recording** (part 1 gate): capture the subcommand
  help and probe add/remove/ls against a live machine: exact syntax, `:ro`
  support, stopped-machine behaviour, persistence across stop/start,
  guest-parent auto-creation, name-conflict handling, and `ls` output shape.
- **S2 — podman pilot revalidation** (part 1 gate): on a real rootless host,
  close the pilot's open questions: propagation without `podman unshare` or
  `--make-shared`; is `sudo` required; stop/start and reboot pickup; SELinux
  and the `label=disable` fallback.
- **S3 — protocol component identification** (part 2 gate): name a maintained
  host-side server and FUSE client (or decide on a custom minimal protocol);
  9P flavour and message-size implications; unix-socket vs loopback-TCP
  bridging.
- **S4 — control-channel semantics** (part 2): podman bind-directory vs
  bind-socket under inode rotation; smolvm `--mount-socket` re-resolution on
  agent restart; failure and hang symptoms seen in-guest when the agent dies.
- **S5 — FUSE in a rootless podman container** (part 2): `--device /dev/fuse`
  plus `fusermount3`/client in the image; non-root FUSE mount works; SELinux
  interaction.
- **S6 — end-to-end proof** (part 2): live add/remove, rw/ro round-trips,
  export-root containment, audit log, and indicative performance versus the
  native paths, on a real smolvm machine and a real rootless container.

## Open questions

- ~~Which host-side server and FUSE client (S3)~~ — resolved by S3:
  `hugelgupf/p9` server + `homura guest/9pfuse` client, 9P2000.L, vendored
  (see `spike/flex-fuse/`).
- ~~Whether smolvm's `--mount-socket` re-resolves a recreated host socket, and
  what a guest observes when the agent dies (S4)~~ — resolved by S4: it
  re-resolves per connection; a dead agent yields EIO (never a hang), and
  restart + remount heals (see `spike/flex-fuse/RESULTS-control-channel.md`).
- macOS / Podman Machine: can a host socket be passed into the guest at all
  (S4, when that backend lands).
- FUSE-less future VM guests would need the native path or a third transport.
- Performance ceiling of the socket transport (S6).

## Scope

Part 1 covers: the backend interface for flex mounts; the shared CLI, manifest,
name validation, reapply, and teardown; native transports for Podman and
smolvm; the `flex_mounts` toggle.

Part 2 (activated) covers: the FUSE-over-socket transport, its host-side
agent with audit and containment, the control-channel wiring, `check`
verification of image requirements, transport selection (project default +
per-mount `--via`), and single-file sources (fuse transport only).

Neither part covers: nested mounts below the top level of a flex mount;
per-file policy; a general-purpose host file server or
networked filesystem; host device passthrough; Windows behaviour.
