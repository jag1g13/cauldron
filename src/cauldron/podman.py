import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import warnings

from cauldron import flexmounts, imagebuild
from cauldron.project import DEFAULT_CONTAINER_PREFIX

BASE_IMAGE = "docker.io/library/debian:trixie-slim"
CONTAINER_HOME = "/home/cauldron"
PROJECT_LABEL = "cauldron.project_dir"
PODMAN_CLIENT_PATH = "/usr/local/bin/cauldron-podman"
PODMAN_ALIAS_PATH = "/usr/local/bin/podman"

_verbose = False


def set_verbose(verbose):
    """Enable or disable verbose mode for podman subcommands."""
    global _verbose
    _verbose = verbose


def _podman_bin():
    """Return the Podman executable to invoke.

    ``CAULDRON_PODMAN_PATH`` lets a container use a mounted static client that
    talks to the host's Podman service instead of a locally installed Podman.
    """
    return os.environ.get("CAULDRON_PODMAN_PATH", "podman")


def _stream_pipe(pipe, lines, file):
    """Read lines from a pipe, append to lines, and print to file."""
    for line in iter(pipe.readline, ""):
        lines.append(line)
        print(line, end="", file=file)
    pipe.close()


def _run(args, quiet=False, **kwargs):
    """Run a podman subcommand and return the CompletedProcess.

    Returns a CompletedProcess with a non-zero returncode if podman is not
    installed or the command fails. In verbose mode, stdout and stderr are
    streamed to the terminal in real time while still being captured, unless
    ``quiet`` is set. ``quiet`` is used for commands whose output is parsed
    programmatically (for example ``inspect --format json``) so their raw output
    does not flood the terminal.
    """
    command = [_podman_bin(), *args]
    try:
        if _verbose and not quiet:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **kwargs,
            )
            stdout_lines = []
            stderr_lines = []
            stdout_thread = threading.Thread(
                target=_stream_pipe,
                args=(process.stdout, stdout_lines, sys.stdout),
            )
            stderr_thread = threading.Thread(
                target=_stream_pipe,
                args=(process.stderr, stderr_lines, sys.stderr),
            )
            stdout_thread.start()
            stderr_thread.start()
            returncode = process.wait()
            stdout_thread.join()
            stderr_thread.join()
            return subprocess.CompletedProcess(
                args=command,
                returncode=returncode,
                stdout="".join(stdout_lines),
                stderr="".join(stderr_lines),
            )

        return subprocess.run(command, capture_output=True, text=True, **kwargs)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            args=command, returncode=1, stdout="", stderr="podman not found"
        )


def version():
    """Return True if `podman version` succeeds."""
    return _run(["version"]).returncode == 0


def pull(image):
    """Pull an image from a registry."""
    return _run(["pull", image]).returncode == 0


def tag(source, target):
    """Tag a local image."""
    return _run(["tag", source, target]).returncode == 0


def image_exists(image):
    """Return True if the image exists locally."""
    return _run(["image", "exists", image]).returncode == 0


def image_id(image):
    """Return the image ID, or None if the image is not found."""
    result = _run(["image", "inspect", image, "-f", "{{.Id}}"])
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def image_env(image):
    """Return environment variables defined in an image's config.

    Returns a dict mapping variable names to values.
    """
    result = _run(
        ["image", "inspect", image, "--format", "{{json .Config.Env}}"], quiet=True
    )
    if result.returncode != 0:
        return {}

    try:
        env_list = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return {}

    env = {}
    for item in env_list:
        if isinstance(item, str) and "=" in item:
            key, value = item.split("=", 1)
            env[key] = value
    return env


def ensure_base_image(base_image=None):
    """Ensure the base image exists locally, pulling it if necessary.

    If ``base_image`` is provided, it is used instead of the default base
    image. The image is no longer re-tagged as ``cauldron-base:latest``; the
    original image reference is used directly and passed to builds via the
    ``CAULDRON_BASE`` build argument.
    """
    base = base_image or BASE_IMAGE
    if image_exists(base):
        return True
    return pull(base)


def run_test_container(base_image=None):
    """Run a throwaway container from the base image to verify it works."""
    base = base_image or BASE_IMAGE
    return _run(["run", "--rm", base, "echo", "cauldron-check-ok"]).returncode == 0


def build_image(tag, dockerfile, context, build_args=None, build_network=None):
    """Build an image from a Dockerfile and tag it.

    ``build_args`` is an optional dictionary of build arguments passed to
    Podman as ``--build-arg key=value``. ``build_network`` is an optional
    value for Podman's ``--network`` flag (for example ``host``).

    Returns the ``subprocess.CompletedProcess``; check ``result.returncode``.
    The captured ``result.stderr`` lets callers inspect build failures.
    """
    args = [
        "build",
        "-t",
        tag,
        "-f",
        str(dockerfile),
    ]
    if build_network:
        args.extend(["--network", build_network])
    for key, value in (build_args or {}).items():
        args.extend(["--build-arg", f"{key}={value}"])
    args.append(str(context))
    return _run(args)


def build_project_image(
    tag, uid, gid, base_image=None, scripts=None, project_dir=None, build_network=None
):
    """Build the final project image with the host user configured.

    The base image is supplied through the ``CAULDRON_BASE`` build argument.
    The resulting image creates a user matching the host UID/GID and sets
    HOME to /home/cauldron.

    If ``scripts`` is provided, each named Bash script is copied into the image
    as an executable script at ``/usr/local/share/cauldron/<hook>.sh``. Project
    scripts take precedence over global scripts. The ``post_build`` hook runs
    as the final build step as the ``cauldron`` user. If an ``entrypoint`` hook
    is present, the image entrypoint is set to run it. ``build_network`` is an
    optional value for Podman's ``--network`` flag (for example ``host``).

    Returns the ``subprocess.CompletedProcess``; check ``result.returncode``.
    """
    base = base_image or BASE_IMAGE

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = pathlib.Path(tmpdir)
        build_args = imagebuild.materialize_project_build(
            tmpdir, uid, gid, base, scripts, project_dir
        )
        return build_image(
            tag,
            tmpdir / "Dockerfile",
            tmpdir,
            build_args=build_args,
            build_network=build_network,
        )


def container_exists(name):
    """Return True if a container with the given name exists."""
    return _run(["container", "exists", name]).returncode == 0


def container_running(name):
    """Return True if the named container is running."""
    result = _run(
        [
            "container",
            "inspect",
            "-f",
            "{{.State.Running}}",
            name,
        ]
    )
    if result.returncode != 0:
        return False
    return result.stdout.strip().lower() == "true"


def _selinux_enabled():
    """Return True if SELinux is installed and currently enforcing/permissive."""
    try:
        result = subprocess.run(["selinuxenabled"], capture_output=True, text=True)
        return result.returncode == 0
    except FileNotFoundError:
        return False


def _has_selinux_option(options):
    """Return True if options contains an SELinux relabel option (z or Z)."""
    return any(opt in ("z", "Z") for opt in options.split(","))


def _format_mount_spec(mount):
    """Format a normalized mount dict as a Podman -v argument."""
    options = mount.get("options", "")
    if options:
        return f"{mount['source']}:{mount['target']}:{options}"
    return f"{mount['source']}:{mount['target']}"


def run_container(
    name,
    image,
    workdir,
    project_dir,
    uid,
    gid,
    env=None,
    mounts=None,
    ports=None,
    known_hosts=None,
    devices=None,
    podman_socket=None,
    podman_client=None,
    entrypoint=False,
    nested=False,
    network=None,
    cap_add=None,
):
    """Create and start a detached container with the standard mounts.

    The optional ``env`` dict sets extra environment variables. If a PATH
    value contains ``${PATH}``, it is expanded with the image's default PATH.

    ``mounts`` is a list of dicts with ``source``, ``target`` and ``options``.
    ``ports`` is a list of strings in Podman's ``-p`` syntax.
    ``known_hosts`` is a list of strings in ``hostname:ip`` format, passed to
    Podman's ``--add-host`` flag.
    ``devices`` is a list of strings in Podman's ``--device`` syntax (for
    example ``/dev/kvm``) for host device passthrough.
    ``podman_socket`` and ``podman_client`` mount the host's Podman socket and
    a matching static Podman client into the container, and point the container
    at the host service through ``CONTAINER_HOST``. This lets the container use
    the host's images and build cache without nested Podman.
    ``network`` is an optional value for Podman's ``--network`` flag (for
    example ``host``). Note that Podman discards ``ports`` in host network
    mode, warning as it starts the container.
    ``nested`` is smolvm-specific and ignored.

    When ``entrypoint`` is True, the image's configured entrypoint is used and
    no default ``sleep infinity`` command is appended. This is used when the
    user has configured a custom ``entrypoint`` lifecycle script.

    Git configuration and SSH agent forwarding are no longer handled here;
    add them as ordinary mounts and environment variables in the config file.

    Returns the podman ``CompletedProcess``; check ``returncode``.
    """
    args = [
        "run",
        "-d",
        "--name",
        name,
        "--label",
        f"{PROJECT_LABEL}={project_dir}",
        "--user",
        f"{uid}:{gid}",
        "--userns",
        "keep-id",
        "-w",
        str(workdir),
        "-v",
        f"{project_dir}:{project_dir}:rw,Z",
    ]

    args.extend(["-e", f"HOME={CONTAINER_HOME}"])

    if network:
        args.extend(["--network", network])

    podman_socket_url = None
    if podman_socket and podman_client:
        socket_dir = pathlib.Path(podman_socket).parent
        socket_name = pathlib.Path(podman_socket).name
        podman_socket_url = f"unix:///run/podman-host/{socket_name}"
        # The host socket is not relabelled for the container's security
        # context, so connecting to it fails under SELinux unless labelling is
        # disabled (as the podman-system-service documentation requires).
        args.extend(["--security-opt", "label=disable"])
        args.extend(["-v", f"{socket_dir}:/run/podman-host"])
        args.extend(["-v", f"{podman_client}:{PODMAN_CLIENT_PATH}:ro"])
        # Also expose the client as `podman` on PATH so the documented
        # `podman build` workflow uses the matching client, not the image's.
        args.extend(["-v", f"{podman_client}:{PODMAN_ALIAS_PATH}:ro"])

    selinux = _selinux_enabled()
    for mount in mounts or []:
        spec = _format_mount_spec(mount)
        args.extend(["-v", spec])
        if selinux and not _has_selinux_option(mount.get("options", "")):
            warnings.warn(
                f"Mount {mount['target']!r} has no SELinux relabel option "
                "(z/Z); add it to options if files are not accessible"
            )

    for port in ports or []:
        args.extend(["-p", port])

    for device in devices or []:
        args.extend(["--device", device])

    for cap in cap_add or []:
        args.extend(["--cap-add", cap])

    for entry in known_hosts or []:
        args.extend(["--add-host", entry])

    env = env or {}
    if podman_socket_url:
        env["CONTAINER_HOST"] = podman_socket_url
        env["CAULDRON_PODMAN_PATH"] = PODMAN_CLIENT_PATH
    if "PATH" in env and "${PATH}" in env["PATH"]:
        image_path = image_env(image).get("PATH", "")
        env["PATH"] = env["PATH"].replace("${PATH}", image_path)

    for key, value in env.items():
        args.extend(["-e", f"{key}={value}"])

    args.append(image)
    if not entrypoint:
        args.extend(["sleep", "infinity"])

    return _run(args)


def start_container(name, nested=False):
    """Start a stopped container. Returns the podman ``CompletedProcess``.

    ``nested`` is accepted for backend-interface parity and ignored.
    """
    return _run(["start", name])


def restart_container(name, nested=False):
    """Restart a container. Returns the podman ``CompletedProcess``.

    ``nested`` is accepted for backend-interface parity and ignored.
    """
    return _run(["restart", name])


def container_id(name):
    """Return the container ID for the named container, or None if not found."""
    result = _run(["container", "inspect", "-f", "{{.Id}}", name])
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def container_mounts(name):
    """Return the mount list for a container, or an empty list if unreadable.

    Each entry is a dict with ``Source`` (host path), ``Destination``
    (container path) and ``Type`` (e.g. ``bind``, ``tmpfs``, ``volume``),
    as reported by ``podman container inspect``.
    """
    result = _run(["container", "inspect", "-f", "{{json .Mounts}}", name], quiet=True)
    if result.returncode != 0:
        return []
    try:
        mounts = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(mounts, dict):
        mounts = [mounts]
    if not isinstance(mounts, list):
        return []
    return mounts


def stop_container(name):
    """Stop a running container. Returns True on success."""
    return _run(["stop", name]).returncode == 0


def container_shell(name, fallback="bash"):
    """Return the container user's $SHELL, or fallback if unset or empty."""
    result = _run(["exec", name, "printenv", "SHELL"])
    if result.returncode != 0:
        return fallback
    shell = result.stdout.strip()
    return shell or fallback


def exec_in_container(name, command, args=None, interactive=False, tty=False):
    """Run a command inside a container, attaching stdio to the terminal.

    Returns the command's exit code.
    """
    cmd = [_podman_bin(), "exec"]
    if interactive:
        cmd.append("-i")
    if tty:
        cmd.append("-t")
    cmd.append(name)
    cmd.append(command)
    if args:
        cmd.extend(args)

    try:
        return subprocess.run(cmd).returncode
    except FileNotFoundError:
        return 1


def exec_hook_in_container(name, command):
    """Run a non-interactive lifecycle hook inside a container.

    When verbose mode is enabled the hook's output is streamed to the
    terminal. Otherwise output is captured silently and only the exit code is
    returned.

    Returns the command's exit code.
    """
    cmd = [_podman_bin(), "exec", name, command]
    try:
        if _verbose:
            return subprocess.run(cmd).returncode
        return subprocess.run(cmd, capture_output=True, text=True).returncode
    except FileNotFoundError:
        return 1


def exec_check(name, command, user=None):
    """Return True if a command succeeds in the container, False otherwise.

    ``command`` is a list of arguments. ``user`` optionally overrides the
    container user (e.g. ``"0"`` for root).
    """
    args = [_podman_bin(), "exec"]
    if user:
        args.extend(["-u", user])
    args.append(name)
    args.extend(command)
    try:
        return subprocess.run(args, capture_output=True, text=True).returncode == 0
    except FileNotFoundError:
        return False


def exec_capture(name, command, user=None):
    """Run a command in a container and return stdout, or None on failure."""
    args = [_podman_bin(), "exec"]
    if user:
        args.extend(["-u", user])
    args.append(name)
    args.extend(command)
    try:
        result = subprocess.run(args, capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else None
    except FileNotFoundError:
        return None


def exec_with_stdin(name, command, input_text, user=None):
    """Run a command in a container, feeding stdin. Returns True on success."""
    args = [_podman_bin(), "exec", "-i"]
    if user:
        args.extend(["-u", user])
    args.append(name)
    args.extend(command)
    try:
        result = subprocess.run(args, input=input_text, capture_output=True, text=True)
        return result.returncode == 0
    except FileNotFoundError:
        return False


def remove_container(name, force=False):
    """Remove a container. Returns True on success."""
    args = ["rm"]
    if force:
        args.append("-f")
    args.append(name)
    return _run(args).returncode == 0


def list_containers(all_containers=False):
    """List Cauldron-managed containers.

    Returns a list of dictionaries with keys: name, image, status, ports,
    host_ports, project_dir. ``ports`` is a list of strings like
    ``"0.0.0.0:8080->22/tcp"``; ``host_ports`` is the matching list of host
    ports as integers.
    """
    args = [
        "ps",
        "--format",
        "json",
        "--filter",
        f"name=^{DEFAULT_CONTAINER_PREFIX}-",
    ]
    if all_containers:
        args.append("--all")

    result = _run(args, quiet=True)
    if result.returncode != 0:
        return []

    try:
        containers = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []

    if not isinstance(containers, list):
        containers = [containers]

    return [
        {
            "name": c.get("Names", [c.get("Id", "")])[0]
            if isinstance(c.get("Names"), list)
            else c.get("Names", ""),
            "image": c.get("Image", ""),
            "status": c.get("State", c.get("Status", "")),
            "ports": _format_ports(c.get("Ports") or []),
            "host_ports": _host_ports(c.get("Ports") or []),
            "project_dir": c.get("Labels", {}).get(PROJECT_LABEL, ""),
        }
        for c in containers
    ]


def _format_ports(ports):
    """Render podman ps port mappings as strings like '0.0.0.0:8080->22/tcp'."""
    formatted = []
    for p in ports:
        if not isinstance(p, dict):
            continue
        container_port = p.get("container_port", p.get("containerPort"))
        host_port = p.get("host_port", p.get("hostPort"))
        if container_port is None or host_port is None:
            continue
        host_ip = p.get("host_ip", p.get("hostIp")) or "0.0.0.0"
        protocol = p.get("protocol", "tcp")
        formatted.append(f"{host_ip}:{host_port}->{container_port}/{protocol}")
    return formatted


def _host_ports(ports):
    """Return the host ports (ints) for a list of podman ps port mappings."""
    hosts = []
    for p in ports:
        if not isinstance(p, dict):
            continue
        host_port = p.get("host_port", p.get("hostPort"))
        try:
            hosts.append(int(host_port))
        except (TypeError, ValueError):
            continue
    return hosts


_PORT_BIND_ERROR = re.compile(r":(\d+): bind: address already in use")


def is_port_in_use_error(stderr):
    """Return True if ``stderr`` indicates a host port bind failure."""
    return bool(stderr) and "address already in use" in stderr


def port_from_error(stderr):
    """Return the host port (int) from a port bind failure, or None.

    Matches podman's ``... <addr>:<port>: bind: address already in use``
    message, capturing the port number.
    """
    if not stderr:
        return None
    match = _PORT_BIND_ERROR.search(stderr)
    return int(match.group(1)) if match else None


def find_port_owner(host_port):
    """Return the names of running cauldron containers publishing ``host_port``.

    Only running containers are considered, since only they hold a port on the
    host. Returns a list of container names (typically zero or one).
    """
    if host_port is None:
        return []
    try:
        port = int(host_port)
    except (TypeError, ValueError):
        return []
    return [c["name"] for c in list_containers() if port in c.get("host_ports", [])]


# --------------------------------------------------------------------------
# Flex mounts (native transport: host bind + slave propagation)
# --------------------------------------------------------------------------

FLEX_REAPPLY_AT = "pre-start"


def _flex_supported():
    """Return True: flex mounts rely on Linux mount propagation."""
    return sys.platform.startswith("linux")


FLEX_SUPPORTED = _flex_supported


def _mount_bin():
    """Return the mount executable to invoke (overridable for tests)."""
    return os.environ.get("CAULDRON_MOUNT_PATH", "mount")


def _umount_bin():
    """Return the umount executable to invoke (overridable for tests)."""
    return os.environ.get("CAULDRON_UMOUNT_PATH", "umount")


def _sudo_prefix():
    """Return the privilege prefix for host mount operations."""
    return [] if os.geteuid() == 0 else ["sudo"]


def flex_mount_argv(source, destination):
    """Build the host command that bind mounts ``source`` to ``destination``."""
    return [*_sudo_prefix(), _mount_bin(), "--bind", str(source), str(destination)]


def flex_umount_argv(destination):
    """Build the host command that unmounts ``destination``."""
    return [*_sudo_prefix(), _umount_bin(), str(destination)]


def _run_host(args):
    """Run a plain host command; return a CompletedProcess (rc 1 if missing)."""
    try:
        return subprocess.run(args, capture_output=True, text=True)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            args=args, returncode=1, stdout="", stderr=f"{args[0]} not found"
        )


def propagation(path):
    """Return the mount propagation of the filesystem containing ``path``.

    Returns a value such as ``"private"``, ``"shared"``, or ``"slave"``, or
    None when it cannot be determined (for example, ``findmnt`` is missing).
    """
    result = _run_host(["findmnt", "-n", "-o", "PROPAGATION", "--target", str(path)])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def flex_root_mounts(container):
    """Return the flex roots as creation-time mounts for the container.

    The two host roots are mounted at the two-root layout with ``slave``
    (not ``rslave``) propagation, so container-side mounts never propagate
    back to the host.
    """
    return [
        {
            "source": str(flexmounts.root_dir(container, False)),
            "target": flexmounts.CONTAINER_RW,
            "options": "rw,slave",
        },
        {
            "source": str(flexmounts.root_dir(container, True)),
            "target": flexmounts.CONTAINER_RO,
            "options": "ro,slave",
        },
    ]


def _flex_destination(container, name, read_only):
    return flexmounts.root_dir(container, read_only) / name


def flex_mount_add(container, name, source, read_only, target):
    """Bind ``source`` into the container's host flex root (always live).

    A host bind lands whether or not the container is running: a stopped
    container sees it at its next start, because the flex root itself is a
    creation-time mount. Returns ``"applied"``.
    """
    destination = _flex_destination(container, name, read_only)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir(parents=True, exist_ok=True)
    result = _run_host(flex_mount_argv(source, destination))
    if result.returncode != 0:
        try:
            destination.rmdir()
        except OSError:
            pass
        raise RuntimeError(
            f"Failed to bind mount {source} to {destination}: "
            f"{(result.stderr or '').strip()}"
        )
    return "applied"


def flex_mount_remove(container, name, read_only, target):
    """Unmount a recorded export from the host flex root."""
    destination = _flex_destination(container, name, read_only)
    if destination.exists() and os.path.ismount(destination):
        result = _run_host(flex_umount_argv(destination))
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to unmount {destination}: {(result.stderr or '').strip()}"
            )
    if destination.exists():
        try:
            destination.rmdir()
        except OSError:
            pass


def flex_mount_list(container, entries):
    """Return ``{guest_target: active}`` from host mount-table presence."""
    return {
        flexmounts.entry_target(e["name"], e["read_only"]): os.path.ismount(
            _flex_destination(container, e["name"], e["read_only"])
        )
        for e in entries
    }


def flex_mount_reapply(container, entries, warn):
    """Re-bind recorded exports that are not currently mounted (host-side).

    Warns (never raises) per entry, and once when the host filesystem
    holding the flex roots is ``private`` (propagation then cannot deliver
    new binds into running containers).
    """
    prop = propagation(flexmounts.flex_root(container))
    if prop == "private":
        warn(
            "the host mount containing the flex directory is private, so "
            "mounts may not propagate into the container. Make it shared on "
            "the host (for example: sudo mount --make-shared /)"
        )
    for entry in entries:
        destination = _flex_destination(container, entry["name"], entry["read_only"])
        if os.path.ismount(destination):
            continue
        source = pathlib.Path(entry["source"])
        if not source.is_dir():
            warn(f"Flex mount source is missing: {source}")
            continue
        destination.mkdir(parents=True, exist_ok=True)
        result = _run_host(flex_mount_argv(source, destination))
        if result.returncode != 0:
            warn(
                f"Failed to re-apply flex mount {entry['name']!r}: "
                f"{(result.stderr or '').strip()}"
            )


def flex_mount_cleanup(container, entries):
    """Best-effort unmount of all recorded exports (host side)."""
    for entry in entries:
        destination = _flex_destination(container, entry["name"], entry["read_only"])
        if destination.exists() and os.path.ismount(destination):
            _run_host(flex_umount_argv(destination))


# --------------------------------------------------------------------------
# Fuse transport (FEAT04 part 2): guest-side hooks called by cauldron.flexfuse
# --------------------------------------------------------------------------


def flex_fuse_mounts(container):
    """Creation-time mounts for the fuse transport.

    Only the two subtrees the in-guest client actually needs are exposed, and
    read-only: the agent socket directory and the injected client binary
    directory. The whole flex directory is deliberately NOT bound — it also
    holds ``mounts.toml`` (the manifest the agent serves); a writable bind
    would let the workload user rewrite the manifest and make the agent export
    arbitrary host paths (or flip a read-only export to writable). Binding the
    agent *directory* (not the socket file) still keeps socket rotation visible
    to the container (S4). The native rw/ro roots are bound separately by
    :func:`flex_root_mounts`, so nothing else leaks through here.
    """
    from cauldron import flexfuse

    flexmounts.ensure_layout(container)
    flexfuse.ensure_layout(container)
    return [
        {
            "source": str(flexfuse.agent_dir(container)),
            "target": f"{flexfuse.AGENT_BIND}/agent",
            "options": "ro",
        },
        {
            "source": str(flexfuse.client_dir(container)),
            "target": f"{flexfuse.AGENT_BIND}/bin",
            "options": "ro",
        },
    ]


def flex_fuse_devices():
    """/dev/fuse for in-container FUSE mounts (S5)."""
    from cauldron import flexfuse

    return [flexfuse.FUSE_DEVICE]


def flex_fuse_capabilities():
    """CAP_SYS_ADMIN so the root in-guest client can mount directly (S5)."""
    return ["sys_admin"]


def _fuse_guest_socket():
    from cauldron import flexfuse

    return f"{flexfuse.AGENT_BIND}/agent/agent.sock"


def _fuse_mounted(container):
    from cauldron import flexfuse

    return (
        exec_capture(
            container,
            ["grep", "-q", f"{flexfuse.FUSE_MNT} ", "/proc/mounts"],
            user="0",
        )
        is not None
    )


def _fuse_start_client(container):
    from cauldron import flexfuse

    script = (
        f"mkdir -p {flexfuse.FUSE_MNT} && "
        f"setsid {flexfuse.CLIENT_PATH} -server unix://{_fuse_guest_socket()} "
        f"-mount {flexfuse.FUSE_MNT} -log /tmp/cauldron-9pfuse.log "
        f">/tmp/cauldron-9pfuse.out 2>&1 < /dev/null &"
    )
    if exec_capture(container, ["sh", "-c", script], user="0") is None:
        raise RuntimeError(
            f"Failed to start the flex FUSE client in {container}; check "
            "/tmp/cauldron-9pfuse.out inside the container"
        )


def _fuse_symlink(container, entry, add):
    from cauldron import flexfuse

    mode = "ro" if entry["read_only"] else "rw"
    link = flexmounts.root_dir(container, entry["read_only"]) / entry["name"]
    if link.is_symlink() or link.exists():
        link.unlink()
    if add:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(f"{flexfuse.FUSE_MNT}/{mode}/{entry['name']}")


def flex_fuse_entry_added(container, entry):
    """Create the export's symlink (visible through the host-dir bind) and
    start the in-container FUSE mount if it is not up."""
    _fuse_symlink(container, entry, add=True)
    if not _fuse_mounted(container):
        _fuse_start_client(container)


def flex_fuse_entry_removed(container, entry):
    """Drop the export's symlink."""
    _fuse_symlink(container, entry, add=False)


def flex_fuse_mount_active(container, entry):
    """The single FUSE mount carries every fuse export."""
    return _fuse_mounted(container)


def flex_fuse_reset(container):
    """Unmount the (possibly stale) in-guest FUSE mount.

    Called by :func:`cauldron.flexfuse.ensure_ready` after the host agent is
    (re)started: a client left attached to the previous, dead agent still shows
    in ``/proc/mounts`` yet fails every operation, so it must be torn down
    before a fresh client is launched. Best-effort; the caller ignores errors.
    """
    from cauldron import flexfuse

    exec_capture(
        container,
        [
            "sh",
            "-c",
            f"fusermount3 -u {flexfuse.FUSE_MNT} 2>/dev/null || "
            f"fusermount -u {flexfuse.FUSE_MNT} 2>/dev/null || "
            f"umount {flexfuse.FUSE_MNT} 2>/dev/null || true",
        ],
        user="0",
    )


# --------------------------------------------------------------------------
# VSCode Remote-SSH proxy
# --------------------------------------------------------------------------


def ssh_proxy_command(container):
    """Return the sshd ProxyCommand that reaches a container's sshd via exec.

    The container name is quoted: OpenSSH runs ProxyCommand through a shell, so
    a user-supplied name containing shell metacharacters must not inject commands.
    """
    return (
        f"{shlex.quote(_podman_bin())} exec -u 0 -i {shlex.quote(container)}"
        " /usr/sbin/sshd -i -o UsePAM=no -o PasswordAuthentication=no"
    )
