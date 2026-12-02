# Cauldron Configuration Specification

Cauldron reads optional TOML configuration files. Project settings override global settings.

- Global config: `~/.config/cauldron/cauldron.toml`
- Project config: `.cauldron/cauldron.toml`

When both files exist, Cauldron merges them. The `[env]` table is merged at the key level, the `[container]` table is merged key-by-key, and `mounts`, `ports`, `known_hosts`, and `devices` are merged by their natural identifiers so that project values override global values without discarding unrelated entries.

## Top-level sections

### `[backend]` — runtime backend

`type` selects the runtime for the project's development environment. The
default is `podman` (rootless Podman container); `smolvm` runs it in a smol
microVM instead (see the README's "Runtime backend" and
`docs/nested-cauldron.md`).

```toml
[backend]
type = "smolvm"
```

The `[backend.smolvm]` table carries smolvm-specific settings and applies
only under the smolvm backend:

#### `nested`

```toml
[backend.smolvm]
nested = true
```

Passes smolvm's `--nested` on `machine create`, giving the guest its own
`/dev/kvm` so it can run VMs itself (for example a Cauldron inside the
machine using the smolvm backend). Off by default; the host must support
nested KVM or smolvm fails the machine start cleanly. The guest's workload
user is unprivileged and cannot open `/dev/kvm` until it is granted access,
so do that after the machine starts, as root, with a command into the guest —
for example `smolvm machine exec --name <machine> --user 0 -- sh -c
'setfacl -m u:$(id -u cauldron):rw /dev/kvm'` (or `chmod`/group the node if
the image lacks `setfacl`).

### `[container]` — container runtime options

The `[container]` table customises the image and runtime behaviour of the project's container.

#### `base_image`

Override the default Debian base image. The configured image is passed to the build as the `CAULDRON_BASE` build argument, so custom Dockerfiles can use `FROM ${CAULDRON_BASE}`.

```toml
[container]
base_image = "astral/uv:python3.14-trixie"
```

Use a pre-built container image, not a Dev Container *template*. Templates (e.g. `ghcr.io/devcontainers/templates/...`) are OCI artifacts whose layers use a media type that Podman cannot build from, so `podman build` fails with `Unknown media type during manifest conversion`. The equivalent pre-built images live at `mcr.microsoft.com/devcontainers/...` (see <https://github.com/devcontainers/images>) and build correctly. When Cauldron detects this failure, it offers to rewrite `base_image` to the matching pre-built image and retry the build.

#### `build_network`

Set the network used for image builds by passing the builder's `--network`
flag (for example `host`). Unset by default, in which case the builder's own
default is used. Useful when the builder's default container networking cannot
resolve names or reach the network — for example building inside a microVM or
container whose userland networking is degraded, where `--network host` runs
the build steps in the host's own network namespace.

```toml
[container]
build_network = "host"
```

#### `network`

Set the network of the project container itself by passing the container
runtime's `--network` flag (for example `host`). Unset by default, in which
case the runtime's own default is used — typically a private bridge with NAT
(DNS in that mode is provided by the runtime, and works wherever the runtime's
own networking works). `host` runs the container in the host's own network
namespace instead, sharing the host's resolver and interfaces: the fix for
environments where the runtime's container networking is degraded (for
example inside microVMs whose nested containers cannot resolve names). Note
that ports published via `ports` are discarded in host networking mode (the
runtime warns as it starts the container), and that when running against a
remote Podman service (`podman_socket`) `host` refers to that host's network
namespace. The smolvm backend ignores this key (machines are always created
with `--net`).

```toml
[container]
network = "host"
```

#### `podman_socket`

Use the host's Podman service from inside the container through its socket. The
default is `false`.

```toml
[container]
podman_socket = true
```

When enabled, Cauldron reads the host's Podman version, downloads a matching
static `podman-remote` client (checksum-verified and cached under
`~/.cache/cauldron/podman-remote/<version>`), mounts it and the host's rootless
socket into the container, and sets `CONTAINER_HOST`. Podman commands in the
container then operate on the host's Podman, sharing images and build cache.

 The host must expose its socket, for example with
 `systemctl --user enable --now podman.socket`. Containers created from inside
 the container are siblings on the host rather than children of the project
 container, so the project directory must also exist on the host at the same
 absolute path; projects that live only inside the container cannot be
 bind-mounted. `cauldron up` can itself be run from inside such a container; it
 reuses the host socket, client, mounts, and environment already set on the
 current container for the new sibling, so `source`/`env` values like `$HOME`
 and `$SSH_AUTH_SOCK` resolve to the same host resources as before rather than
 re-expanding to paths inside the container.

This grants the container full control of the host user's rootless Podman, so
only enable it where that is acceptable. See
`docs/spec/features/FEAT03-podman-remote.md` for the full design.

#### `mounts`

Mount additional files or directories into the container. Each entry can be either an inline table or a Docker short-syntax string.

Inline table form:

```toml
[container]
mounts = [
  {source = "/home/deck/.aws", target = "/home/cauldron/.aws", options = "ro"},
  {source = "/var/cache", target = "/cache", options = "rw"},
]
```

Docker short-syntax form:

```toml
[container]
mounts = [
  "/home/deck/.aws:/home/cauldron/.aws:ro",
  "/var/cache:/cache:rw",
]
```

- `source` — the path on the host.
- `target` — the path inside the container.
- `options` — Podman mount options, for example `ro`, `rw`, `Z`, `z`, `rw,Z`. Optional.

Host environment variables (e.g. `$HOME`, `$SSH_AUTH_SOCK`) are expanded in both `source` and `target` paths, so config files can use portable paths without hard-coding the user's home directory or UID.

Global and project mounts are merged by `target`. If a project mount has the same target as a global one, the project mount wins and Cauldron emits a warning. Duplicates within the same file are also warned about.

When SELinux is installed and enabled on the host, Cauldron warns if a mount's options do not include the `z` or `Z` relabel option. This is a warning, not an error; if the container cannot access the mounted files, add `Z` (private unshared) or `z` (shared) to the options.

Under the smolvm backend, mounts are classified by their source path, because smolvm's virtiofs share only accepts directories: Unix sockets (e.g. `$SSH_AUTH_SOCK`) are passed with `--mount-socket` (there is no read-only form, so `ro` is ignored), directories are shared with `-v` (honouring `ro`), and anything else (plain files, missing paths) is skipped with a warning.

#### `ports`

Publish container ports to the host.

```toml
[container]
ports = [
  "8080:8080",
  "127.0.0.1:3000:3000",
  "8080-8090:8080-8090",
]
```

Each entry is a string in Podman's `-p` syntax. Global and project ports are merged by host port. If a project port maps the same host port as a global port, the project port wins and Cauldron emits a warning.

#### `devices`

Pass host device nodes into the container. Each entry is a string in Podman's `--device` syntax.

```toml
[container]
devices = [
  "/dev/kvm",
  "/dev/dri:/dev/dri:rwm",
]
```

The short form is a host device path (e.g. `/dev/kvm`); the long form is `host-path:container-path:permissions`, where permissions are `r`, `w`, and `m` combinations. Entries are passed to Podman's `--device` flag. Global and project devices are merged by host path: a project entry for the same host path overrides the global one and Cauldron emits a warning.

Access to a device node is governed by its permissions on the host (ownership plus any named ACL), not by how it reaches the container: under rootless Podman `--device` and a plain bind mount behave the same way. Grant the container user access on the host first — for example by adding it to the relevant group or setting a named ACL (`setfacl -m u:<uid>:rw /dev/kvm`) — and use `devices` rather than a `mounts` entry to make the node available.

#### `known_hosts`

Append entries to the container's `/etc/hosts` file for custom domain resolution.

```toml
[container]
known_hosts = [
  "my-service.local:127.0.0.1",
  "registry.internal:10.0.0.5",
]
```

Each entry is a string in `hostname:ip` format, passed to Podman's `--add-host` flag. Global and project known hosts are merged by hostname. If a project entry has the same hostname as a global one, the project entry wins and Cauldron emits a warning.

#### Git and SSH agent passthrough

Git configuration and SSH agent forwarding are configured as ordinary mounts and environment variables, not as hard-coded behaviour.

Host environment variables are expanded in mount paths and env values, so you can use `$HOME` and `$SSH_AUTH_SOCK` instead of hard-coding paths:

```toml
[container]
mounts = [
  {source = "$HOME/.gitconfig", target = "/home/cauldron/.gitconfig", options = "ro,Z"},
  {source = "$SSH_AUTH_SOCK", target = "$SSH_AUTH_SOCK", options = "ro"},
]

[env]
SSH_AUTH_SOCK = "$SSH_AUTH_SOCK"
```

`cauldron init` writes a reference `.cauldron/cauldron.toml` with commented examples for these mounts. Uncomment them to enable passthrough.

When a mount target sits under `/run/user/<uid>` (the usual location of `$SSH_AUTH_SOCK`), Podman auto-creates the missing parent directories as root-owned when the container is created. That leaves the container user's `XDG_RUNTIME_DIR` unwritable, so anything writing a socket or pid file there fails with `EACCES`. Cauldron detects this on every start or exec and restores `/run/user/<uid>` to a user-owned `0700` directory. The repair is skipped when `/run/user/<uid>` itself or any ancestor of it is a mount point other than a container-local tmpfs (for example a bind or volume mount at `/run/user`), since chown/chmod through such a mount would change the host filesystem or fail on a read-only mount.

### `[network]` — egress control

Restrict which HTTP(S) endpoints the project environment may reach. An
absent or empty `[network]` table means unrestricted (the default). The
feature is specified in `docs/spec/features/FEAT05-egress-control.md`;
this section documents the table itself.

```toml
[network]
mode = "steer"                  # "steer" (default) | "enforce"
dns = ["1.1.1.1", "8.8.8.8"]    # gateway's upstream resolvers; default: the host's
inject_env = true               # inject proxy/DNS/CA settings into the target
allowed = [
  "registry.npmjs.org",               # bare string = "open"
  { pypi.org = "open" },
  { docs.example.ac.uk = "readonly" },
  { ".gitlab.kcl.ac.uk" = "readonly" },  # leading dot: domain and subdomains
]
```

- `mode` — `steer` injects the proxy/CA/DNS settings so cooperating tools
  route through the gateway; it is best-effort and **not** a security
  boundary. `enforce` additionally attaches the target to a private network
  whose only route out is the gateway (Podman) or applies the backend's
  native hostname allowlist (smolvm). `enforce` fails cleanly, before
  creating anything, where the transport is unavailable.
- `dns` — resolver addresses for the gateway's own upstream lookups;
  entries must be address-shaped strings.
- `inject_env` — when `false`, Cauldron still runs and reconciles the
  gateway but injects nothing; the user wires proxy/DNS/CA settings into
  the target themselves.
- `allowed` — rules are bare domain strings (`open`) or single-key tables
  mapping a domain to `open` or `readonly`. A leading dot matches the
  domain and all subdomains; `*` globs are rejected. `readonly` additionally
  filters methods (GET/HEAD only) inside intercepted TLS.

#### Merge and validation

Scalars merge by key (project wins). `allowed` merges by domain: a project
rule overrides a global rule for the same domain with a warning, mirroring
`known_hosts`. Bad values fail at config load naming the offending entry:
unknown rule kinds or modes, non-boolean `inject_env`, malformed `dns`
entries, `*` globs, and empty domains.

#### Contradictory options

`mode = "enforce"` together with `[container] podman_socket = true` (or
`network = "host"` on the Podman backend) is refused at `up` — both bypass
the gateway. Under `steer` they only warn. Builds are out of policy in
either mode: image builds run on the user's builder with unrestricted
network.

### `[env]` — environment variables

Set environment variables inside the container.

```toml
[env]
PATH = "/home/cauldron/.opencode/bin:${PATH}"
EDITOR = "vim"
PORT = 8080
```

Values are passed as strings. `PATH` values may use `${PATH}` as a placeholder; Cauldron expands it to the image's default `PATH` when starting the container. Host environment variables (e.g. `$HOME`, `$SSH_AUTH_SOCK`) are expanded in all other env values. Project env values override global env values at the key level.

### `[scripts]` — lifecycle scripts

Configure the Bash scripts used at lifecycle points:

```toml
[scripts]
post_build = "post_build.sh"
post_start = "post-start.sh"
entrypoint = "entrypoint.sh"
```

Script names are resolved from the project's `.cauldron/` directory first, then
the global `~/.config/cauldron/` directory. `post_build` runs during image build
as the `cauldron` user; `post_start` and `entrypoint` run in the container.

## Example project config

```toml
# .cauldron/cauldron.toml

[container]
base_image = "astral/uv:python3.14-trixie"

mounts = [
  {source = "/home/deck/.aws", target = "/home/cauldron/.aws", options = "ro,Z"},
  {source = "/var/cache", target = "/cache", options = "rw"},
]

ports = [
  "8080:8080",
  "127.0.0.1:3000:3000",
]

known_hosts = [
  "my-service.local:127.0.0.1",
]

[env]
PATH = "/home/cauldron/.opencode/bin:${PATH}"
EDITOR = "vim"
```

## Example global config

```toml
# ~/.config/cauldron/cauldron.toml

[container]
mounts = [
  {source = "/home/deck/.ssh", target = "/home/cauldron/.ssh", options = "ro,Z"},
]

ports = [
  "3000:3000",
]

known_hosts = [
  "registry.internal:10.0.0.5",
]

[env]
EDITOR = "nano"
```

With the project config above, the effective configuration is:

- `base_image` from project: `astral/uv:python3.14-trixie`
- Mounts:
  - `/home/deck/.ssh` → `/home/cauldron/.ssh` (global, unless the project also targets `/home/cauldron/.ssh`)
  - `/home/deck/.aws` → `/home/cauldron/.aws` (project)
  - `/var/cache` → `/cache` (project)
- Ports:
  - `8080:8080` (project)
  - `127.0.0.1:3000:3000` (project overrides the global `3000:3000`)
- Known hosts:
  - `my-service.local:127.0.0.1` (project)
  - `registry.internal:10.0.0.5` (global)
- Environment:
  - `EDITOR = "vim"` (project overrides global)
  - `PATH = "/home/cauldron/.opencode/bin:${PATH}"`

## Validation and error handling

- A mount must have `source` and `target`. Missing keys raise an error when the config is loaded.
- A port must be a string. Non-string port entries raise an error when the config is loaded.
- A device must be a string. Non-string device entries raise an error when the config is loaded.
- A known-hosts entry must be a string in `hostname:ip` format. Entries without a colon raise an error when the config is loaded.
- Overlapping mount targets, host ports, device paths, or known-hosts hostnames are allowed but produce a warning; the last defined value wins.
- Invalid TOML continues to raise the same TOML parsing error as before.

## Scope

This specification covers configuration keys that are currently supported. Cauldron does not support arbitrary Podman run arguments, Docker Compose-style long mount syntax, or env-file loading at this time.
