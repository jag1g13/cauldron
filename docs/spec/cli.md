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
| [`mount`](#mount) | Export a host directory into the project's flex-mount roots. |
| [`umount`](#umount) | Remove a flex mount from a container. |
| [`mounts`](#mounts) | List a container's flex mounts. |
| [`ps`](#ps) | List Cauldron-managed containers. |
| [`exec`](#exec) | Open a shell or run a command in the project's container, starting it if needed. |
| [`code`](#code) | Open the project directory in VSCode via Remote-SSH, starting the container if needed. |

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

## `stop`

```text
cauldron stop [OPTIONS]
```

Stops the container for the current project directory.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Stop `NAME` instead of the default project container. |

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

By default, `rm` only removes a stopped container. Removing a container also unmounts any flex mounts of theirs and deletes the container's flex directory (`~/.local/share/cauldron/flex-mounts/<container>`).

## `mount`

```text
cauldron mount SOURCE [OPTIONS]
```

Exports a host directory (or, with `--via fuse`, a single file) into the project's flex-mount roots so it appears inside a running target without recreating it, at `/home/cauldron/mounts/rw/<name>` (or `ro/`). Requires `[container] flex_mounts = true` and a backend/platform with flex-mount support.

### Options

| Option | Description |
|---|---|
| `--read-only` | Place the export under the read-only root (`/home/cauldron/mounts/ro`) instead of the read/write root. |
| `--via {native,fuse}` | Transport override. Defaults to `[container] flex_transport`. `native` uses the backend's own live-mount mechanism (Podman host bind, smolvm `machine mount`); `fuse` routes the export through the host 9P agent and an in-target FUSE mount. `fuse` is **required** for single-file sources. |
| `--name NAME` | Use `NAME` instead of the default project container. |

### Behaviour

- `SOURCE` must be an existing path; the export name is its basename and must be unique within the chosen root (the same name may exist in both roots). A directory works on either transport; a **single-file** source requires `--via fuse` (the command refuses with this remedy otherwise).
- Apply, then record: the backend operation runs first and only then the entry is written to the container's `mounts.toml`; if the manifest write fails the backend operation is reversed. Nothing is recorded when the backend fails.
- **Applied vs deferred**: on the native transport the Podman host bind lands whether or not the container runs (output says `Mounted ...`). With the smolvm backend a stopped machine cannot be hot-mounted (and the fuse transport needs a live agent in the target), so the entry is recorded and the output says it is deferred to the next `cauldron up`.
- On a backend/platform without flex support (macOS Podman propagation, a smolvm without `machine mount`) the command refuses with a clear message.
- The fuse transport builds its vendored agent and client on demand into `$XDG_CACHE_HOME/cauldron/flex/` on first use; a missing or too-old Go toolchain is reported with a remedy rather than attempted silently.

## `umount`

```text
cauldron umount NAME [OPTIONS]
```

Removes a flex mount: the backend unmount runs first (a no-op when the target is not running, since nothing is attached there), then the manifest entry is dropped.

### Options

| Option | Description |
|---|---|
| `--read-only` / `--rw` | Restrict the lookup to the read-only or read/write root. Required when the same name exists in both. |
| `--name NAME` | Use `NAME` instead of the default project container. |

## `mounts`

```text
cauldron mounts [OPTIONS]
```

Lists a container's recorded flex mounts with name, mode (`rw`/`ro`), live state, source, and — when inactive — a reason (`target stopped`, `source missing`, `transport unavailable`, `not mounted`). Live state is queried from the backend at call time and never persisted.

### Options

| Option | Description |
|---|---|
| `--name NAME` | Use `NAME` instead of the default project container. |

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

# Export a host directory live (requires flex_mounts = true)
cauldron mount ~/projects/my-tool

# List and remove flex mounts
cauldron mounts
cauldron umount my-tool

# Stop and remove the container
cauldron stop
cauldron rm
```

## See also

- [Architecture and design](overview.md)
- [Configuration reference](config.md)
