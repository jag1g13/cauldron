"""smolvm backend: run each project in a persistent smol machine.

Mirrors the surface of :mod:`cauldron.podman` so the CLI can treat a smol
machine like a container. Machine operations drive the ``smolvm`` CLI through
subprocess (selectable for tests via ``CAULDRON_SMOLVM_PATH``); the project
image is built with the host builder (``podman`` or ``docker``) and handed to
smolvm as a ``docker save`` tar.

Notable CLI facts (validated by the spike):
- ``machine create``/``start``/``stop``/``delete`` manage a named machine.
- ``machine exec`` takes the machine as ``--name <n>`` (not a positional), and
  the command after ``--``.
- ``machine ls --json`` lists machines with name, state, image, labels and a
  port *count* (smolvm does not expose the host:guest mapping).
"""

import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import warnings

from cauldron import flexmounts, imagebuild
from cauldron.project import DEFAULT_CONTAINER_PREFIX

BASE_IMAGE = "docker.io/library/debian:trixie-slim"
CONTAINER_HOME = "/home/cauldron"
PROJECT_LABEL = "cauldron.project_dir"
KVM_DEVICE = "/dev/kvm"

_verbose = False


def set_verbose(verbose):
    """Enable or disable verbose mode for smolvm subcommands."""
    global _verbose
    _verbose = verbose


def _smolvm_bin():
    """Return the smolvm executable to invoke (overridable for tests)."""
    return os.environ.get("CAULDRON_SMOLVM_PATH", "smolvm")


def _stream_pipe(pipe, lines, file):
    for line in iter(pipe.readline, ""):
        lines.append(line)
        print(line, end="", file=file)
    pipe.close()


def _run(command, quiet=False, **kwargs):
    """Run a full command list; stream output in verbose mode.

    Returns a CompletedProcess, or one with returncode 1 if the binary is
    missing.
    """
    try:
        if _verbose and not quiet:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **kwargs,
            )
            stdout_lines, stderr_lines = [], []
            stdout_thread = threading.Thread(
                target=_stream_pipe, args=(process.stdout, stdout_lines, sys.stdout)
            )
            stderr_thread = threading.Thread(
                target=_stream_pipe, args=(process.stderr, stderr_lines, sys.stderr)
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
            args=command, returncode=1, stdout="", stderr="command not found"
        )


def _smolvm(args, quiet=False, **kwargs):
    """Run a ``smolvm`` subcommand and return the CompletedProcess."""
    return _run([_smolvm_bin(), *args], quiet=quiet, **kwargs)


# --------------------------------------------------------------------------
# Host builder (builds the project image; smolvm itself cannot build images)
# --------------------------------------------------------------------------


def _host_builder():
    """Return the host image builder to build with.

    Prefers the configured Podman path (``CAULDRON_PODMAN_PATH``) so a mounted
    ``podman-remote`` client is used, matching the Podman backend; then a local
    ``podman`` or ``docker`` on PATH.
    """
    podman_path = os.environ.get("CAULDRON_PODMAN_PATH")
    if podman_path:
        return podman_path
    if shutil.which("podman"):
        return "podman"
    if shutil.which("docker"):
        return "docker"
    return None


def _builder_build(tag, dockerfile, context, build_args=None, build_network=None):
    """Build an image with the host builder and tag it.

    ``build_network`` is an optional value for the builder's ``--network``
    flag (for example ``host``), accepted by both podman and docker.
    """
    builder = _host_builder()
    if builder is None:
        return subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="no host builder (podman or docker) found to build the project image",
        )
    args = [builder, "build", "-t", tag, "-f", str(dockerfile)]
    if build_network:
        args.extend(["--network", build_network])
    for key, value in (build_args or {}).items():
        args.extend(["--build-arg", f"{key}={value}"])
    args.append(str(context))
    return _run(args)


def _builder_save(tag, dest):
    """Save a built image to a docker-archive tar at ``dest``.

    The archive is written to a temporary sibling and renamed into place, so
    the export never targets an existing tar: podman/buildah refuse to append
    to a docker-archive and fail with "doesn't support modifying existing
    images".
    """
    builder = _host_builder()
    if builder is None:
        return subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="no host builder (podman or docker) found to export the project image",
        )
    dest = pathlib.Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp hands back a guaranteed-unique name but also creates the file;
    # remove it so `save -o` targets a path that does not yet exist (podman/
    # buildah refuse to append to an existing docker-archive), then rename the
    # export into place atomically and clean the temp up on failure.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent)
    )
    os.close(fd)
    tmp = pathlib.Path(tmp_name)
    tmp.unlink()
    try:
        result = _run([builder, "save", "-o", str(tmp), tag])
        if result.returncode == 0:
            os.replace(tmp, dest)
        return result
    finally:
        if tmp.exists():
            tmp.unlink()


def image_tar_path(tag):
    """Return the on-disk path for a built image's docker-save tar.

    Overridable via ``CAULDRON_SMOLTAR_DIR`` (used by tests).
    """
    directory = pathlib.Path(
        os.environ.get("CAULDRON_SMOLTAR_DIR", "~/.cache/cauldron/smoltar")
    ).expanduser()
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", tag)
    return directory / f"{safe}.tar"


def _default_path_from_tar(tag):
    """Return the default PATH read from a saved docker-save tar's image config.

    Returns "" if the tar is missing or the PATH cannot be read. Reading the
    config from the tar (the artifact smolvm actually receives) keeps PATH
    expansion working even when the host builder has pruned its copy of the
    image, as ``image_exists`` allows under ``--no-build``.
    """
    tar_path = image_tar_path(tag)
    if not tar_path.exists():
        return ""
    try:
        with tarfile.open(tar_path) as tar:
            manifest = next(
                (
                    name
                    for name in tar.getnames()
                    if name in ("manifest.json", "manifests.json")
                ),
                None,
            )
            if manifest is None:
                return ""
            entries = json.loads(tar.extractfile(manifest).read())
            config_name = (
                entries[0].get("Config") if isinstance(entries, list) else None
            )
            if not config_name:
                return ""
            config = json.loads(tar.extractfile(config_name).read())
            env_list = config.get("config", {}).get("Env", [])
            for item in env_list:
                if isinstance(item, str) and item.startswith("PATH="):
                    return item.split("=", 1)[1]
    except (tarfile.TarError, json.JSONDecodeError, KeyError, OSError, StopIteration):
        return ""
    return ""


def _image_default_path(tag):
    """Return the default PATH from an image's config.

    Prefers the image's saved docker-save tar (the artifact smolvm receives) so
    the value does not depend on the host builder still holding the image;
    falls back to the host builder's store.
    """
    path = _default_path_from_tar(tag)
    if path:
        return path
    builder = _host_builder()
    if builder is None:
        return ""
    # A bare docker build uses ``docker inspect``; podman (whether the on-PATH
    # binary or a configured CAULDRON_PODMAN_PATH client) uses ``image inspect``.
    if builder == "docker":
        result = _run(
            ["docker", "inspect", tag, "--format", "{{json .Config.Env}}"], quiet=True
        )
    else:
        result = _run(
            [builder, "image", "inspect", tag, "--format", "{{json .Config.Env}}"],
            quiet=True,
        )
    if result.returncode != 0:
        return ""
    try:
        env_list = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return ""
    for item in env_list:
        if isinstance(item, str) and item.startswith("PATH="):
            return item.split("=", 1)[1]
    return ""


# --------------------------------------------------------------------------
# Image operations
# --------------------------------------------------------------------------


def version():
    """Return True if ``smolvm --version`` succeeds."""
    return _smolvm(["--version"]).returncode == 0


def _path_writable(path):
    """Return True if this user can write ``path`` (ACL-aware check)."""
    return os.access(path, os.W_OK)


def kvm_check():
    """Verify that smolvm can use the KVM device on this machine.

    Returns ``(ok, hint)``. ``ok`` is False when the KVM device is missing or
    not writable by this user — microVMs cannot start in that case — and
    ``hint`` explains how to grant access.
    """
    if not os.path.exists(KVM_DEVICE):
        return (
            False,
            f"{KVM_DEVICE} is missing. The smolvm backend needs KVM: "
            "enable hardware virtualization in BIOS/UEFI and load the kvm module.",
        )
    if not _path_writable(KVM_DEVICE):
        return (
            False,
            f"{KVM_DEVICE} is not writable by this user, so smolvm cannot "
            "start microVMs. On the host, add this user to the kvm group, or "
            f"grant a named ACL: `sudo setfacl -m u:{os.getuid()}:rw "
            f"{KVM_DEVICE}`. Inside a container, group membership does not "
            "cross user namespaces — use the setfacl form instead.",
        )
    return True, ""


def image_exists(tag):
    """Return True if the built image's tar is present on disk."""
    return image_tar_path(tag).exists()


def _base_image_exists(base):
    """Return True if the base image is present in the host builder's store.

    Both ``podman`` and ``docker`` accept ``image inspect``, which succeeds
    only when the image is already present.
    """
    builder = _host_builder()
    if builder is None:
        return False
    return _run([builder, "image", "inspect", base], quiet=True).returncode == 0


def ensure_base_image(base_image=None):
    """Ensure the base image is available to the host builder (pull if needed).

    Mirrors the Podman backend: the image is pulled only when it is not already
    present in the host builder's local store, so a locally built base tag
    works and cached registry images are usable offline.
    """
    base = base_image or BASE_IMAGE
    builder = _host_builder()
    if builder is None:
        return False
    if _base_image_exists(base):
        return True
    return _run([builder, "pull", base]).returncode == 0


def run_test_container(base_image=None):
    """Run a throwaway machine from the base image to verify it boots.

    The base is exported to a temporary docker-save archive and passed to
    smolvm as ``--image <tar>`` — the same handoff the project image uses —
    rather than as a bare tag. smolvm reads a bare ``--image`` as a registry
    reference, so a locally built base (absent from any registry) would fail
    to pull; the tar exercises the real path. ``ensure_base_image`` places the
    base in the host builder first, so the export succeeds.
    """
    base = base_image or BASE_IMAGE
    builder = _host_builder()
    if builder is None:
        return False
    if not _base_image_exists(base) and _run([builder, "pull", base]).returncode != 0:
        return False
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="cauldron-basetest-"))
    dest = tmpdir / f"{re.sub(r'[^A-Za-z0-9._-]', '-', base)}.tar"
    try:
        if _builder_save(base, dest).returncode != 0:
            return False
        return (
            _smolvm(
                ["machine", "run", "--net", "--image", str(dest), "--", "echo", "ok"]
            ).returncode
            == 0
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def build_image(tag, dockerfile, context, build_args=None, build_network=None):
    """Build an image from a Dockerfile with the host builder and tag it.

    ``build_network`` is an optional value for the builder's ``--network``
    flag (for example ``host``).
    """
    return _builder_build(
        tag, dockerfile, context, build_args=build_args, build_network=build_network
    )


def build_project_image(
    tag, uid, gid, base_image=None, scripts=None, project_dir=None, build_network=None
):
    """Build the final project image and export it as a docker-save tar.

    The image is built with the host builder (base image supplied through the
    ``CAULDRON_BASE`` build argument) and then saved to :func:`image_tar_path`.
    ``build_network`` is an optional value for the builder's ``--network``
    flag (for example ``host``).
    Returns the ``CompletedProcess`` of the (last) step; check ``returncode``.
    """
    base = base_image or BASE_IMAGE
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = pathlib.Path(tmpdir)
        build_args = imagebuild.materialize_project_build(
            tmpdir, uid, gid, base, scripts, project_dir
        )
        result = _builder_build(
            tag,
            tmpdir / "Dockerfile",
            tmpdir,
            build_args=build_args,
            build_network=build_network,
        )
    if result.returncode == 0:
        result = _builder_save(tag, image_tar_path(tag))
    return result


# --------------------------------------------------------------------------
# Machine (container) state
# --------------------------------------------------------------------------


def _machines():
    """Return the parsed ``machine ls --json`` list (empty on failure)."""
    result = _smolvm(["machine", "ls", "--json"], quiet=True)
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    return data if isinstance(data, list) else []


def _field(entry, *names):
    """Return the first non-None value of ``names`` present in ``entry``."""
    for name in names:
        if name in entry and entry[name] is not None:
            return entry[name]
    return None


def container_exists(name):
    """Return True if a machine with the given name exists."""
    return any(_field(m, "name", "Name") == name for m in _machines())


def container_running(name):
    """Return True if the named machine is running."""
    for m in _machines():
        if _field(m, "name", "Name") == name:
            state = str(_field(m, "state", "State", "status", "Status", "")).lower()
            return state == "running"
    return False


def container_id(name):
    """Return the machine name if it exists, else None."""
    return name if container_exists(name) else None


def container_mounts(name):
    """Return the mount list for a machine.

    The smolvm backend does not use this (the /run/user repair is Podman-only);
    returns an empty list.
    """
    return []


# --------------------------------------------------------------------------
# Machine lifecycle
# --------------------------------------------------------------------------


def _format_volume(mount):
    """Format a normalized mount dict as a smolvm ``-v`` argument."""
    options = (mount.get("options") or "").split(",")
    suffix = ":ro" if "ro" in options else ""
    return f"{mount['source']}:{mount['target']}{suffix}"


def _format_socket_mount(mount):
    """Format a normalized mount dict as a smolvm ``--mount-socket`` argument.

    smolvm has no read-only form for socket mounts, so ``options`` are
    ignored.
    """
    return f"{mount['source']}:{mount['target']}"


def _format_port(port):
    """Translate a Podman ``-p`` spec to a smolvm ``host:guest[/proto]`` spec.

    Podman's ``host_ip:host:container`` host-IP binding is dropped (smolvm
    publishes on the default interfaces).
    """
    parts = port.split(":")
    proto = ""
    if "/" in parts[-1]:
        parts[-1], proto = parts[-1].split("/", 1)
    if len(parts) == 3:
        host, container = parts[1], parts[2]
    elif len(parts) == 2:
        host, container = parts[0], parts[1]
    else:
        host = container = parts[0]
    return f"{host}:{container}" + (f"/{proto}" if proto else "")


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
    """Create and start a named machine from the built image tar.

    ``image`` is the project image tag; it is resolved to its docker-save tar.
    ``devices``, ``network``, ``cap_add``, ``podman_socket`` and
    ``podman_client`` are Podman-specific and ignored. ``nested`` passes smolvm's ``--nested`` so
    the guest can run its own VMs on its own /dev/kvm, and after the start
    grants the workload user access to the guest's /dev/kvm. Configured mounts are
    classified by their source path: Unix sockets go through
    ``--mount-socket``, directories through virtiofs ``-v`` (honouring
    ``ro``), and anything else (plain files, missing paths) is skipped with
    a warning, as virtiofs cannot share them.

    Returns the ``CompletedProcess`` of the start; check ``returncode``.
    """
    tar = image_tar_path(image)

    args = ["machine", "create", "--name", name]
    args.extend(["-I", str(tar)])
    args.extend(["--label", f"{PROJECT_LABEL}={project_dir}"])
    args.append("--net")
    if nested:
        args.append("--nested")
    args.extend(["-u", f"{uid}:{gid}"])
    if workdir:
        args.extend(["-w", str(workdir)])

    args.extend(["-v", f"{project_dir}:{project_dir}"])
    for mount in mounts or []:
        source = pathlib.Path(mount["source"])
        if source.is_socket():
            args.extend(["--mount-socket", _format_socket_mount(mount)])
        elif source.is_dir():
            args.extend(["-v", _format_volume(mount)])
        else:
            warnings.warn(
                f"Skipping mount {mount['source']!r}: smolvm can only mount "
                "directories (virtiofs) and sockets"
            )
    for port in ports or []:
        args.extend(["-p", _format_port(port)])

    env = dict(env or {})
    if "PATH" in env and "${PATH}" in env["PATH"]:
        env["PATH"] = env["PATH"].replace("${PATH}", _image_default_path(image))
    for key, value in env.items():
        args.extend(["-e", f"{key}={value}"])

    # known_hosts: smolvm has no --add-host, so write each hostname->ip mapping
    # into the guest /etc/hosts before the workload starts, mirroring Podman's
    # create-time --add-host. Config entries are "hostname:ip"; hosts(5) lines
    # are "ip hostname". A failing --init fails the machine start, so a broken
    # mapping fails `cauldron up` instead of reporting success.
    for entry in known_hosts or []:
        hostname, _, ip = entry.partition(":")
        if hostname and ip:
            args.extend(
                [
                    "--init",
                    f"echo {shlex.quote(ip)} {shlex.quote(hostname)} >> /etc/hosts",
                ]
            )

    # The machine's long-lived workload keeps it running. When the image has a
    # custom entrypoint (from an ``entrypoint`` lifecycle script) it is used;
    # otherwise sleep so the machine stays up for exec/shell.
    if not entrypoint:
        args.extend(["--", "sleep", "infinity"])

    create = _smolvm(args)
    if create.returncode != 0:
        return create

    result = _smolvm(["machine", "start", "--name", name])
    if result.returncode != 0:
        # A created-but-never-started machine would look "existing" to the next
        # `cauldron up` and push it down the stop/start path instead of a
        # recreate; remove the orphan so the next attempt starts clean.
        remove_container(name, force=True)
        return result
    _grant_guest_kvm(name, nested)
    return result


def _grant_guest_kvm(name, nested):
    """Give the workload user access to the machine's ``/dev/kvm``.

    A nested machine's guest ``/dev/kvm`` is root-owned, so the unprivileged
    workload user cannot run smolvm inside the guest until it is granted
    access. Run once per boot as root after the machine starts; lifecycle
    hooks run as the workload user and cannot do this themselves.
    """
    if not nested:
        return
    if not exec_check(name, ["test", "-e", KVM_DEVICE], user="0"):
        # A nested-capable host should always expose it; absence is not an
        # error for the machine itself, only for nested workloads.
        warnings.warn(
            f"Nested machine {name} has no {KVM_DEVICE} in the guest; "
            "nested workloads will not be able to start VMs."
        )
        return
    if exec_check(name, ["which", "setfacl"], user="0"):
        grant = ["setfacl", "-m", f"u:{os.getuid()}:rw", KVM_DEVICE]
    else:
        # Images without the acl toolset fall back to open permissions; the
        # machine's boundary is the VM, not the node mode.
        grant = ["chmod", "666", KVM_DEVICE]
    if not exec_check(name, grant, user="0"):
        warnings.warn(
            f"Could not grant the workload user access to {KVM_DEVICE} "
            f"in machine {name}; nested workloads need it, e.g. "
            f"`smolvm machine exec --name {name} --user 0 -- "
            f"{shlex.join(grant)}`."
        )


def start_container(name, nested=False):
    """Start a stopped machine. Returns the ``CompletedProcess``."""
    result = _smolvm(["machine", "start", "--name", name])
    if result.returncode == 0:
        _grant_guest_kvm(name, nested)
    return result


def restart_container(name, nested=False):
    """Restart a machine. Returns the ``CompletedProcess``.

    A machine that is already stopped skips the stop (``machine stop`` rejects
    one that is not running) and is started directly, so ``cauldron up``
    recovers a machine left stopped by ``cauldron stop``.
    """
    if container_running(name):
        stop = _smolvm(["machine", "stop", "--name", name])
        if stop.returncode != 0:
            return stop
    result = _smolvm(["machine", "start", "--name", name])
    if result.returncode == 0:
        _grant_guest_kvm(name, nested)
    return result


def stop_container(name):
    """Stop a running machine. Returns True on success."""
    return _smolvm(["machine", "stop", "--name", name]).returncode == 0


def remove_container(name, force=False):
    """Remove a machine. Returns True on success.

    smolvm requires ``--force`` to delete non-interactively (even a stopped
    machine), but that same flag also deletes a *running* one. To preserve the
    backend contract shared with Podman, a running machine is refused unless the
    caller explicitly passes ``force``; the flag is still always sent to smolvm.
    """
    if not force and container_running(name):
        return False
    return _smolvm(["machine", "delete", "--name", name, "--force"]).returncode == 0


def container_shell(name, fallback="bash"):
    """Return the machine user's $SHELL, or fallback if unset or empty."""
    result = _smolvm(["machine", "exec", "--name", name, "--", "printenv", "SHELL"])
    if result.returncode != 0:
        return fallback
    shell = result.stdout.strip()
    return shell or fallback


# --------------------------------------------------------------------------
# Exec operations
# --------------------------------------------------------------------------


def exec_in_container(name, command, args=None, interactive=False, tty=False):
    """Run a command in a machine, attaching stdio to the terminal."""
    cmd = [_smolvm_bin(), "machine", "exec", "--name", name]
    if interactive:
        cmd.append("-i")
    if tty:
        cmd.append("-t")
    cmd.append("--")
    cmd.append(command)
    if args:
        cmd.extend(args)
    try:
        return subprocess.run(cmd).returncode
    except FileNotFoundError:
        return 1


def exec_hook_in_container(name, command):
    """Run a non-interactive lifecycle hook in a machine."""
    cmd = [_smolvm_bin(), "machine", "exec", "--name", name, "--", command]
    try:
        if _verbose:
            return subprocess.run(cmd).returncode
        return subprocess.run(cmd, capture_output=True, text=True).returncode
    except FileNotFoundError:
        return 1


def exec_check(name, command, user=None):
    """Return True if a command succeeds in the machine, False otherwise."""
    args = [_smolvm_bin(), "machine", "exec", "--name", name]
    if user:
        args.extend(["--user", user])
    args.extend(["--", *command])
    try:
        return subprocess.run(args, capture_output=True, text=True).returncode == 0
    except FileNotFoundError:
        return False


def exec_capture(name, command, user=None):
    """Run a command in a machine and return stdout, or None on failure."""
    args = [_smolvm_bin(), "machine", "exec", "--name", name]
    if user:
        args.extend(["--user", user])
    args.extend(["--", *command])
    try:
        result = subprocess.run(args, capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else None
    except FileNotFoundError:
        return None


def exec_with_stdin(name, command, input_text, user=None):
    """Run a command in a machine, feeding stdin. Returns True on success."""
    args = [_smolvm_bin(), "machine", "exec", "--name", name, "-i"]
    if user:
        args.extend(["--user", user])
    args.extend(["--", *command])
    try:
        result = subprocess.run(args, input=input_text, capture_output=True, text=True)
        return result.returncode == 0
    except FileNotFoundError:
        return False


# --------------------------------------------------------------------------
# Listing + port-conflict detection
# --------------------------------------------------------------------------


def list_containers(all_containers=False):
    """List Cauldron-managed machines.

    By default only running machines are listed; ``all_containers`` also includes
    stopped ones. Returns a list of dicts with keys: name, image, status, ports,
    host_ports, project_dir. Only machines named ``cauldron-<dir>`` are included.

    smolvm reports a port *count* rather than the host:guest mapping, so ``ports``
    is ``[str(count)]`` when ports are published and ``host_ports`` is empty.
    """
    result = []
    for m in _machines():
        name = _field(m, "name", "Name") or ""
        if not name.startswith(f"{DEFAULT_CONTAINER_PREFIX}-"):
            continue
        status = str(_field(m, "state", "State", "status", "Status") or "")
        if not all_containers and status.lower() != "running":
            continue
        labels = _field(m, "labels", "Labels") or {}
        port_count = _field(m, "ports", "Ports") or 0
        ports = [str(port_count)] if port_count else []
        result.append(
            {
                "name": name,
                "image": _field(m, "image", "Image") or "",
                "status": status,
                "ports": ports,
                "host_ports": [],
                "project_dir": labels.get(PROJECT_LABEL, "")
                if isinstance(labels, dict)
                else "",
            }
        )
    return result


def is_port_in_use_error(stderr):
    """Return True if ``stderr`` indicates a host port bind failure."""
    return bool(stderr) and any(
        token in stderr.lower()
        for token in (
            "address already in use",
            "in use",
            "already in use",
            "eaddrinuse",
        )
    )


def port_from_error(stderr):
    """Return the host port (int) from a port bind failure, or None.

    smolvm phrases the failure as ``cannot publish host TCP 127.0.0.1:<host>
    to guest TCP <guest>: ... in use``, with the guest port after the host
    port, so that shape is matched first. Other messages fall back to the
    last standalone number (not part of an IP address) before an "in use"
    phrase.
    """
    if not stderr:
        return None
    publish = re.search(r"publish host TCP (?:[\d.]+:)?(\d+)", stderr, re.IGNORECASE)
    if publish:
        return int(publish.group(1))
    phrase = re.search(r"(?:already in use|in use)", stderr, re.IGNORECASE)
    if not phrase:
        return None
    prefix = stderr[: phrase.start()]
    candidates = re.findall(r"(?<![.\d])(\d{1,5})(?![.\d])", prefix)
    if not candidates:
        return None
    return int(candidates[-1])


def find_port_owner(host_port):
    """Return the names of cauldron machines publishing ``host_port``.

    smolvm does not expose the host:guest port mapping, so a port cannot be
    attributed to a specific machine; this always returns an empty list. The
    port-conflict hint still works from the start error's own message.
    """
    return []


# --------------------------------------------------------------------------
# Flex mounts (native transport: smolvm `machine mount`)
# --------------------------------------------------------------------------

FLEX_REAPPLY_AT = "post-start"


def _flex_supported():
    """Return True if this smolvm provides the ``machine mount`` subcommand."""
    if shutil.which(_smolvm_bin()) is None:
        return False
    return _smolvm(["machine", "mount", "add", "--help"], quiet=True).returncode == 0


FLEX_SUPPORTED = _flex_supported


def _flex_volume(source, target, read_only):
    """Format the ``machine mount add --volume`` spec for an export."""
    return f"{source}:{target}" + (":ro" if read_only else "")


def flex_mount_add(container, name, source, read_only, target):
    """Hot-mount ``source`` at the guest ``target`` of a running machine.

    Returns ``"applied"`` when the mount went live, or ``"deferred"`` when
    the machine is stopped (``machine mount add`` refuses a stopped
    machine; the manifest entry lands at the next ``cauldron up``).
    """
    if not container_running(container):
        return "deferred"
    result = _smolvm(
        [
            "machine",
            "mount",
            "add",
            "--name",
            container,
            "--volume",
            _flex_volume(source, target, read_only),
        ]
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to mount {source} at {target}: {(result.stderr or '').strip()}"
        )
    return "applied"


def flex_mount_remove(container, name, read_only, target):
    """Unmount ``target`` from a running machine.

    A stopped machine reports the mount as not attached (mounts drop at
    machine stop), so there is nothing to reverse and the shared layer can
    simply forget the entry.
    """
    if not container_running(container):
        return None
    result = _smolvm(
        ["machine", "mount", "remove", "--name", container, "--target", target]
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to unmount {target}: {(result.stderr or '').strip()}"
        )
    return None


def flex_mount_list(container, entries):
    """Return ``{guest_target: active}`` from ``machine mount ls --json``.

    An entry is active when the live mount table lists its guest target
    with the matching read-only mode (shape recorded by spike S1:
    ``{"share", "source", "target", "readOnly"}``).
    """
    result = _smolvm(
        ["machine", "mount", "ls", "--name", container, "--json"], quiet=True
    )
    attached = []
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout or "[]")
        except json.JSONDecodeError:
            data = []
        if isinstance(data, dict):
            data = [data]
        if isinstance(data, list):
            attached = [m for m in data if isinstance(m, dict)]
    return {
        flexmounts.entry_target(e["name"], e["read_only"]): any(
            m.get("target") == flexmounts.entry_target(e["name"], e["read_only"])
            and bool(m.get("readOnly", False)) == bool(e["read_only"])
            for m in attached
        )
        for e in entries
    }


def flex_mount_reapply(container, entries, warn):
    """Re-attach all recorded exports to a running machine.

    Machine mounts drop at machine stop, so ``cauldron up`` re-applies
    every entry post-start. Warns (never raises) per entry.
    """
    if not container_running(container):
        return
    for entry in entries:
        target = flexmounts.entry_target(entry["name"], entry["read_only"])
        try:
            flex_mount_add(
                container, entry["name"], entry["source"], entry["read_only"], target
            )
        except RuntimeError as exc:
            warn(f"Failed to re-apply flex mount {entry['name']!r}: {exc}")


def flex_mount_cleanup(container, entries):
    """Best-effort unmount of all recorded exports from a running machine."""
    if not container_running(container):
        return
    for entry in entries:
        target = flexmounts.entry_target(entry["name"], entry["read_only"])
        try:
            flex_mount_remove(container, entry["name"], entry["read_only"], target)
        except RuntimeError:
            pass


# --------------------------------------------------------------------------
# Fuse transport (FEAT04 part 2): guest-side hooks called by cauldron.flexfuse
# --------------------------------------------------------------------------


def flex_fuse_mounts(container):
    """Creation-time mounts for the fuse transport.

    The agent socket goes through ``--mount-socket`` (re-resolved per
    connection, S4); a placeholder socket is primed so creation sees one.
    The client binary is hot-shared later (``machine mount add``) only when
    fuse mounts are actually used.
    """
    flexmounts.ensure_layout(container)
    from cauldron import flexfuse

    try:
        flexfuse.prime_socket(container)
    except OSError as exc:
        # AF_UNIX paths cap at 108 bytes; a deep data home disables the fuse
        # transport rather than failing the whole start. Only meaningful to
        # warn when a fuse mount is actually in use (native-only projects
        # never touch the transport; a later --via fuse reports its own error).
        if flexfuse.transport_in_use(container):
            warnings.warn(
                f"fuse transport unavailable (agent socket path rejected: {exc}); "
                "use --via native or set a shorter XDG_DATA_HOME"
            )
        return []
    return [
        {
            "source": str(flexfuse.agent_socket(container)),
            "target": flexfuse.GUEST_SOCKET_SMOLVM,
            "read_only": False,
        }
    ]


def _fuse_mount_targets(container):
    """Guest targets in the live machine mount table."""
    result = _smolvm(
        ["machine", "mount", "ls", "--name", container, "--json"], quiet=True
    )
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    return [m.get("target") for m in data if isinstance(m, dict) and m.get("target")]


def _fuse_share_client(container):
    """Hot-share the injected client directory once (S1: live add works)."""
    from cauldron import flexfuse

    if flexfuse.FLEXBIN_GUEST in _fuse_mount_targets(container):
        return
    result = _smolvm(
        [
            "machine",
            "mount",
            "add",
            "--name",
            container,
            "--volume",
            f"{flexfuse.client_dir(container)}:{flexfuse.FLEXBIN_GUEST}:ro",
        ]
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to share the FUSE client: {(result.stderr or '').strip()}"
        )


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

    if (
        exec_capture(container, ["test", "-S", flexfuse.GUEST_SOCKET_SMOLVM], user="0")
        is None
    ):
        raise RuntimeError(
            f"Machine {container} was created without the flex agent socket; "
            "recreate it (cauldron rm --force && cauldron up) to enable "
            "fuse mounts."
        )
    script = (
        f"mkdir -p {flexfuse.FUSE_MNT} && "
        f"setsid {flexfuse.FLEXBIN_GUEST}/9pfuse "
        f"-server unix://{flexfuse.GUEST_SOCKET_SMOLVM} "
        f"-mount {flexfuse.FUSE_MNT} -log /tmp/cauldron-9pfuse.log "
        f">/tmp/cauldron-9pfuse.out 2>&1 < /dev/null &"
    )
    if exec_capture(container, ["sh", "-c", script], user="0") is None:
        raise RuntimeError(
            f"Failed to start the flex FUSE client in {container}; check "
            "/tmp/cauldron-9pfuse.out inside the machine"
        )


def flex_fuse_entry_added(container, entry):
    """Hot-share the client, link the export, start the mount if needed."""
    from cauldron import flexfuse

    _fuse_share_client(container)
    mode = "ro" if entry["read_only"] else "rw"
    link = f"{flexmounts.MOUNTS_BASE}/{mode}/{entry['name']}"
    target = f"{flexfuse.FUSE_MNT}/{mode}/{entry['name']}"
    script = (
        f"mkdir -p {flexmounts.MOUNTS_BASE}/{mode} && "
        f"ln -sfn {shlex.quote(target)} {shlex.quote(link)}"
    )
    if exec_capture(container, ["sh", "-c", script], user="0") is None:
        raise RuntimeError(f"Failed to link flex mount {entry['name']!r}")
    if not _fuse_mounted(container):
        _fuse_start_client(container)


def flex_fuse_entry_removed(container, entry):
    """Drop the export's guest symlink."""
    mode = "ro" if entry["read_only"] else "rw"
    link = f"{flexmounts.MOUNTS_BASE}/{mode}/{entry['name']}"
    exec_capture(container, ["rm", "-f", link], user="0")


def flex_fuse_mount_active(container, entry):
    """The single FUSE mount carries every fuse export."""
    return _fuse_mounted(container)


def flex_fuse_reset(container):
    """Unmount the (possibly stale) in-guest FUSE mount after an agent restart.

    A client left attached to the previous, dead agent still appears in
    ``/proc/mounts`` yet fails every operation, so it is torn down before a
    fresh client is launched. Best-effort; the caller ignores errors.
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
    """Return the sshd ProxyCommand that reaches a machine's sshd via exec.

    Mirrors the validated spike form (machine exec takes ``--name``). The
    machine name is quoted: OpenSSH runs ProxyCommand through a shell, so a
    user-supplied name containing shell metacharacters must not inject commands.
    """
    return (
        f"{shlex.quote(_smolvm_bin())} machine exec --name {shlex.quote(container)}"
        " --user 0 -i --"
        " /usr/sbin/sshd -i -o UsePAM=no -o PasswordAuthentication=no"
    )
