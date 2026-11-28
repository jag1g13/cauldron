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

## Nested workloads

Devices passed through with `[container] devices` (for example `/dev/kvm`) and
nested virtualization (`[backend.smolvm] nested`) expose host capabilities to
the guest; the access is governed by host device permissions, not by how the
device reaches the guest. Grant access narrowly (ownership or a named ACL),
and enable nested support only where needed.
