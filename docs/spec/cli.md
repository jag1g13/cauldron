# Cauldron CLI Specification

Cauldron is invoked as `cauldron [OPTIONS] COMMAND [ARGS...]`. Running `cauldron` without a command prints the command list and brief help.

## Global options

| Option | Description |
|---|---|
| `--help` | Show help message and exit. |
| `--version` | Show the version and exit. |

Options that apply to individual commands (for example `--name`) are listed under each command.

## Commands

| Command | Description |
|---|---|
| [`check`](#check) | Verify dependencies and that Podman can pull, build, and run images. |
| [`init`](#init) | Create a `.cauldron` directory with template files. |
| [`up`](#up) | Start or restart the project's container, building the image if needed. |
| [`stop`](#stop) | Stop the project's container. |
| [`rm`](#rm) | Remove the project's container. |
| [`ps`](#ps) | List Cauldron-managed containers. |
| [`exec`](#exec) | Open a shell or run a command in the project's container, starting it if needed. |
| [`code`](#code) | Open the project directory in VSCode via Remote-SSH, starting the container if needed. |
| [`egress`](#egress) | Inspect and manage egress control (gateway, logs, policy reload, CA). |

## `check`

```text
cauldron check
```

First, it reports whether it is running inside an existing cauldron (i.e. already
talking to the host's Podman through the mounted socket). This is informational
only and never affects the result.

Then it verifies that the environment is ready to use Cauldron:

1. Podman is installed and runnable (`podman version`).
2. The base image `debian:trixie-slim` can be pulled.
3. The base image is available locally.
4. A throwaway container from the base image can run a simple command (`echo cauldron-check-ok`).

If any step fails, the command exits with a non-zero status and prints the failure reason.

With the `smolvm` backend, `check` also verifies — right after confirming the
`smolvm` binary is installed, and before the image steps — that the KVM device
(`/dev/kvm`) exists and is writable by this user, since microVMs cannot start
without it. On failure it prints how to grant access: add this user to the host's
`kvm` group, or grant a named ACL (`sudo setfacl -m u:<uid>:rw /dev/kvm`).
Group permissions do not cross container user namespaces, so inside a cauldron
only the ACL form works.

When `podman_socket` is enabled, `check` additionally verifies the host's Podman
socket. This step only warns (and does not fail the check) if the socket is not
available, since `podman_socket` is optional; it is skipped entirely when
`podman_socket` is disabled, and reported as already in use when running inside
a cauldron that is itself using the host socket.

With an active `[network]` policy, `check` reports the egress transport verdict:
`steer` notes it is best-effort; `enforce` reports the backend's capability
(smolvm's native allowlist, or Podman's internal-network isolation verified by
a live raw-IP leak probe) and names the bypass when the policy contradicts
`podman_socket` or `network = "host"`. To make that Podman verdict, `check`
renders the gateway config and **builds the gateway image** (installing its
Squid/dnsmasq packages) before running the probe, so it can pull an image and
install packages as a side effect; an inconclusive probe is reported as
unavailable rather than enforced. The private network itself is still created
at `up`, not `check`.

## `init`

```text
cauldron init
```

Creates a `.cauldron` directory in the current project with template files:

- `.cauldron/Dockerfile` – a starting Dockerfile with `ARG CAULDRON_BASE` and `FROM ${CAULDRON_BASE}`.
- `.cauldron/cauldron.toml` – a starting configuration file with `[container]` and `[env]` sections, including commented examples for Git and SSH agent passthrough and known-hosts entries.
- `.cauldron/post_build.sh` – a Bash script template with `set -euxo pipefail` for image build setup.

If the files already exist, they are left untouched and a message is printed.

## `up`

```text
cauldron up [OPTIONS]
```

Ensures the project's container is running. If the container does not exist, the image is built (unless `--no-build` is used) and a new container is started. If the container already exists, it is restarted.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Use `NAME` instead of the default `cauldron-<project-dir-name>`. |
| `--build` | Force a rebuild of the project image and recreate the container. |
| `--no-build` | Never build; fail if the project image is missing. |

### Behaviour

- The project image is built from the custom Dockerfile (if any) on top of the configured base image, using the `CAULDRON_BASE` build argument.
- If a container with the chosen name already exists, it is restarted.
- With `--build`, the existing container is removed so it can be recreated from the rebuilt image.
- The current working directory is mounted read/write as described in the overview.
- Additional `[container] mounts`, `[container] ports`, and `[container] known_hosts` from the configuration are applied to the container, including any Git or SSH agent mounts declared by the user.
- With an active `[network]` policy, `up` first refuses contradictory options (`enforce` with `podman_socket` or, on Podman, `network = "host"`), reconciles the gateway, builds its image if stale, and — for Podman `enforce` — probes the private network for raw-IP leakage, refusing with the steer fallback named when the probe leaks. Any of these failing aborts before the target is created. The target is then created with the mode's transport (private-network attach and gateway DNS on Podman; `virtio-net` and the hostname allowlist on smolvm) and, unless `inject_env = false`, with injected `http_proxy`/`https_proxy` (and upper-case forms), `no_proxy`, CA-trust variables and the CA bundle mount; injected keys that override user `[env]` values warn. The egress CA is also baked into freshly built images. If the policy changed since the container was created, `up` warns that the running target still carries the old settings and to recreate with `up --build`.

## `stop`

```text
cauldron stop [OPTIONS]
```

Stops the container for the current project directory.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Stop `NAME` instead of the default project container. |

With an active `[network]` policy in `steer` mode, `stop` stops the project's
egress gateway with the target. In `enforce` mode the gateway and its private
network stay up until `cauldron rm`, mirroring the network ownership rule.

## `rm`

```text
cauldron rm [OPTIONS]
```

Removes the container for the current project directory.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Remove `NAME` instead of the default project container. |
| `--force` | Stop the container if it is running, then remove it. |
| `--purge-logs` | Also delete the egress gateway access logs for this project. |

By default, `rm` only removes a stopped container. If the project has egress
state, `rm` also removes the gateway container and its private network; logs
and the host CA survive unless `--purge-logs` is given.

## `ps`

```text
cauldron ps [OPTIONS]
```

Lists Cauldron-managed containers. Only containers whose names match Cauldron's naming convention are shown.

### Options

| Option | Description |
|---|---|
| `--all` | Include stopped containers. |

### Output columns

| Column | Description |
|---|---|
| `NAME` | Container name. |
| `IMAGE` | Image used by the container. |
| `STATUS` | Running, exited, etc. |
| `PORTS` | Published ports in `HOST->CONTAINER/PROTO` form (e.g. `0.0.0.0:8080->22/tcp`); `-` if none. |
| `PROJECT` | Host project directory. |

Egress gateway containers (`cauldron-egress-*`) are infrastructure rather
than projects: they are not listed as rows but counted in a trailing line
when present (for example `1 egress gateway(s): cauldron-egress-<key>`).

## `exec`

```text
cauldron exec [OPTIONS] [COMMAND] [ARGS...]
```

Runs a command inside the project's container. If the container is not running, it is started first.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Execute in `NAME` instead of the default project container. |
| `--interactive`, `--no-interactive` | Enable or disable stdin attachment. Defaults to whether stdin is a terminal. |
| `--tty`, `--no-tty` | Enable or disable pseudo-TTY allocation. Defaults to whether stdout is a terminal. |

### Behaviour

- If no `COMMAND` is given, an interactive shell is started.
- The shell is taken from the container user's `$SHELL` environment variable, falling back to `bash`.
- The command runs in the mounted project directory.

## `code`

```text
cauldron code [OPTIONS]
```

Opens the current project directory in VSCode using the Remote-SSH extension. If the container is not running, it is started first.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Connect to `NAME` instead of the default project container. |

### Requirements

- The `code` CLI is installed on the host.
- VSCode's Remote-SSH extension is installed.
- OpenSSH is installed on the host (`ssh-keygen` must be available).

Cauldron generates an ed25519 key pair at `~/.config/cauldron/ssh/`, installs the public key into the container, and writes an SSH config entry with a `ProxyCommand` that spawns `sshd -i` (inetd mode) inside the container via `podman exec`. No port allocation is needed. VSCode is launched with a `vscode-remote://ssh-remote+<container_name>/<workdir>` URI.

Existing images built before this feature lack openssh-server; rebuild with `cauldron up --build` before using `cauldron code`.

## `egress`

```text
cauldron egress COMMAND [ARGS...]
```

Manages the egress-control gateway described in
`docs/spec/features/FEAT05-egress-control.md`. Every subcommand requires a
`[network]` policy in the effective configuration (except where noted) and
operates on the current project directory. `cauldron up` runs and reconciles
the gateway automatically; these commands are for inspection and manual
control.

| Subcommand | Description |
|---|---|
| `status` | Print the effective policy and gateway state. |
| `logs` | Tail the gateway's access log (`-n/--lines`, default 50). |
| `reload` | Re-render the gateway config and restart it if it changed. |
| `rotate-ca` | Regenerate the host-wide egress CA (prompts; see below). |

### `status`

Prints the backend, mode (with a reminder that `steer` is best-effort), the
gateway container and private-network names with their running/created state,
the rule counts, whether TLS interception is active, the proxy address the
target receives, whether DNS is pointed at the gateway, the state directory,
and a stale-policy warning when the policy has changed since the gateway last
started (fix with `cauldron egress reload`). When `readonly` rules are present
but interception is unavailable on the current backend/mode, it warns that
those domains are degraded to `open`.

### `logs`

Prints the last N lines of the host-side access log. The log records allowed
and denied requests (including denied hostnames), so it is policy-visible data
kept under the user's `XDG_DATA_HOME`; `cauldron rm` keeps it and
`cauldron rm --purge-logs` deletes it.

### `reload`

Re-renders `squid.conf`/`dnsmasq.conf` from the current policy and restarts
the gateway if anything changed (or if it is not running). Prints
`unchanged` otherwise. It does not touch the target container; policy changes
that alter the target's injected settings need `cauldron up --build`.

### `rotate-ca`

Regenerates the host-wide egress CA after a confirmation prompt. Certificates
already baked into project images become invalid, so every project needs a
fresh `cauldron up --build` and a `cauldron egress reload`.

## Exit codes

Cauldron uses Click's default exit codes:

- `0` for success.
- `2` for usage errors (bad arguments, missing options, etc.).
- `1` or another non-zero value for runtime errors.

## Examples

```bash
# Verify the environment
cauldron check

# Start the project container
cauldron up

# Rebuild the image from scratch
cauldron up --build

# Open a shell
cauldron exec

# Run a one-off command
cauldron exec -- make test

# Run OpenCode's ACP server over stdin/stdout
cauldron exec --interactive --no-tty opencode acp

# Open the project in VSCode
cauldron code

# Stop and remove the container
cauldron stop
cauldron rm
```

## See also

- [Architecture and design](overview.md)
- [Configuration reference](config.md)
