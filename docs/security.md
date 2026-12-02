# Security

Cauldron reduces the blast radius of untrusted development tools and AI
agents; it is not a hard security boundary against kernel or runtime
vulnerabilities. Project containers run rootless as the host user's UID, which
limits the privileges available to code inside them.

## Secure defaults

- Containers are unprivileged by default.
- The host Podman socket is not mounted in unless you opt in
  (`[container] podman_socket = true`). Socket access is equivalent to full
  control of your rootless Podman on the host — it can bind-mount host paths
  and start privileged containers. Enable it only where that is acceptable.
- Mount host credentials (SSH agent sockets, Git/cloud credentials) only when
  required, and prefer `ro` mounts for anything that must be visible.
- Project containers are disposable; rebuild from trusted base images after
  running untrusted code.

The project directory is intentionally mounted read/write, so code inside the
container can modify your checkout. Use a separate checkout for untrusted
work.

## Flex mounts are access-granting, not isolation

`cauldron mount` extends the target's view of the host filesystem. Whatever
you export is reachable by arbitrary code running inside the project, on every
backend, at the exported mode — there is no per-file policy and no
containment beyond the export list.

- Export the narrowest directory that works, and prefer the read-only root
  (`--read-only`).
- On the Podman backend, adds are host `mount --bind` operations and run with
  `sudo` (unless Cauldron already runs as root): the exporting user needs
  `sudo` mount privileges. On the smolvm backend, exports use smolvm's
  unprivileged `machine mount`.
- Recorded exports persist in
  `~/.local/share/cauldron/flex-mounts/<container>/mounts.toml` and are
  re-applied on every `cauldron up`; `cauldron rm` unmounts them and deletes
  the flex directory.
- Inside a single-user target, any target process can use the mounts — treat
  flex mounts as widening host access for the whole project, not as a
  grant to one process.

### The fuse transport's host agent

`--via fuse` (or `[container] flex_transport = "fuse"`) replaces per-mount host
binds / `machine mount` calls with a single Cauldron-vendored **9P agent that
runs on the host** as your user, serving the whole export list to a client
injected into the target. This adds a host-side service to the trust picture:

- **The export list is the whole authorization.** Anything running inside the
  target can reach the socket and therefore every export, at its recorded
  mode. There is no per-process or per-file policy — the same access-granting
  caveat as the native transport, now mediated by one host process.
- **Containment is enforced server-side.** Each export is served through a
  pinned parent directory descriptor and every open goes through
  `openat2(RESOLVE_BENEATH)` with `O_NOFOLLOW`, so `..` and symlinks cannot
  escape the exported tree. Read-only exports return `EROFS` from the agent, not
  just from the client, so a hostile in-target client cannot write through them.
- **Socket exposure.** The agent socket is `0777` so any uid inside the target
  can connect (the injected client mounts directly as root, and the workload
  user needs access), but it lives inside a per-container `0700` host directory,
  so only the Cauldron user on the host can reach or replace it. Reaching the
  socket is equivalent to reaching every export — treat the flex directory as
  sensitive.
- **Extra container capability.** Podman targets created while the fuse
  transport is wired receive `--device /dev/fuse` and `--cap-add sys_admin` so
  the injected root client can mount directly; this widens that container's
  capability set. The wiring is unconditional so switching a mount to fuse never
  needs a recreate.
- **Audit log.** The agent appends every open, create, mkdir, symlink, unlink,
  rename, setattr and denial to
  `~/.local/share/cauldron/flex-mounts/<container>/agent.log` (mode `0600`),
  recording export name, relative path and mode — metadata only, never file
  contents. It still reveals what the project touched; it is removed with the
  flex directory on `cauldron rm`.
- **On-demand build.** The agent and client are compiled on first use from
  [`tools/flex/`](../tools/flex/README.md) (pinned upstream provenance) into
  `$XDG_CACHE_HOME/cauldron/flex/`, which requires a Go toolchain on the host.

## Nested workloads

Devices passed through with `[container] devices` (for example `/dev/kvm`) and
nested virtualization (`[backend.smolvm] nested`) expose host capabilities to
the guest; the access is governed by host device permissions, not by how the
device reaches the guest. Grant access narrowly (ownership or a named ACL),
and enable nested support only where needed.
