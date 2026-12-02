"""Fuse-over-socket flex transport (FEAT04 part 2).

The shared layer (:mod:`cauldron.flexmounts`) owns the manifest; this module
owns everything fuse-specific: the host agent lifecycle (started on demand,
one per container, serving the manifest over 9P2000.L) and the single
in-target FUSE mount at ``/run/cauldron-flex`` through which exports appear
at ``/home/cauldron/mounts/<rw|ro>/<name>`` (a symlink per export, managed
by the backend hooks below).

Because the agent re-reads the manifest per operation, adding or removing
an export is a manifest edit plus (first mount only) establishing the
in-guest FUSE mount. Backends provide the target-specific hooks:

- ``flex_fuse_entry_added(container, entry)`` — ensure the in-guest mount
  is live and create the export's symlink;
- ``flex_fuse_entry_removed(container, entry)`` — drop the export's symlink;
- ``flex_fuse_mount_active(container, entry)`` — cheap liveness answer;
- ``flex_fuse_cleanup(container)`` — stop the agent and drop target-side
  state.

The two Go components are built on demand by :mod:`cauldron.flexbuild`; a
missing Go toolchain surfaces as an actionable ``FlexBuildError``.
"""

import filecmp
import os
import shutil
import signal
import socket
import subprocess
import time

from cauldron import flexbuild

# Guest paths (part 2 contract). The FUSE client mounts the agent's rw/
# and ro/ trees here; exports are symlinked from the two-root layout into
# it, so native and fuse entries coexist without shadowing each other.
FUSE_MNT = "/run/cauldron-flex"
FUSE_DEVICE = "/dev/fuse"
# Podman binds the container-side host flex directory here; the injected
# client binary lives in its bin/ subdirectory.
AGENT_BIND = "/run/cauldron"
CLIENT_PATH = f"{AGENT_BIND}/bin/9pfuse"
# smolvm receives the agent socket as a virtiofs unix socket at this path.
GUEST_SOCKET_SMOLVM = "/run/cauldron-agent.sock"
# smolvm hot-shares the injected client directory at this guest path.
FLEXBIN_GUEST = "/opt/cauldron-flex"


def _flex_backend():
    from cauldron import backend

    return backend.active()


def agent_dir(container):
    """Return the container's 0700 agent directory (socket, audit, pid)."""
    from cauldron import flexmounts

    return flexmounts.flex_root(container) / "agent"


def agent_socket(container):
    return agent_dir(container) / "agent.sock"


def agent_pidfile(container):
    return agent_dir(container) / "agent.pid"


def audit_log(container):
    from cauldron import flexmounts

    return flexmounts.flex_root(container) / "agent.log"


def client_dir(container):
    """Host directory injected into the target holding the client binary."""
    from cauldron import flexmounts

    return flexmounts.flex_root(container) / "bin"


def _hook(rt, name, container, *args):
    hook = getattr(rt, name, None)
    if hook is None:
        raise RuntimeError(
            "The active backend does not support the fuse transport; "
            "use --via native or update cauldron."
        )
    return hook(container, *args)


def _await_mount(rt, container, entry, timeout=5.0):
    """Wait (bounded) for the in-guest FUSE mount to become visible.

    The client is started detached (``setsid``), so the guest ``/proc/mounts``
    entry can lag the spawn by a moment on slower targets (notably smolvm's
    ``machine exec``). Polling keeps ``mount_add``/``reapply`` from reporting
    APPLIED while the export is not yet readable; best-effort on timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if _hook(rt, "flex_fuse_mount_active", container, entry):
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def mount_add(container, entry, target):
    """Register a fuse export; returns APPLIED or DEFERRED.

    Raises ``RuntimeError`` if the in-guest mount never becomes ready, after
    reversing the provisional symlink, so the caller records no broken export.
    """
    from cauldron import flexmounts

    rt = _flex_backend()
    if not rt.container_running(container):
        return flexmounts.DEFERRED
    ensure_ready(container)
    _hook(rt, "flex_fuse_entry_added", container, entry)
    if not _await_mount(rt, container, entry):
        try:
            _hook(rt, "flex_fuse_entry_removed", container, entry)
        except Exception:
            pass
        raise RuntimeError(
            f"flex FUSE mount did not become ready for export {entry['name']!r}; "
            "check /tmp/cauldron-9pfuse.out inside the target"
        )
    return flexmounts.APPLIED


def mount_remove(container, entry):
    """Drop a fuse export (the manifest edit itself is the shared layer's)."""
    rt = _flex_backend()
    if rt.container_running(container):
        _hook(rt, "flex_fuse_entry_removed", container, entry)


def reapply(container, entries, warn):
    """Re-establish fuse mounts post-start (agent + in-guest mount + links)."""
    rt = _flex_backend()
    if not rt.container_running(container):
        warn("Fuse flex mounts deferred: target is not running.")
        return
    try:
        ensure_ready(container)
        for entry in entries:
            _hook(rt, "flex_fuse_entry_added", container, entry)
            if not _await_mount(rt, container, entry):
                warn(
                    f"flex FUSE mount did not become ready for "
                    f"{entry['name']!r}; check /tmp/cauldron-9pfuse.out inside "
                    "the target"
                )
    except Exception as exc:
        warn(f"Fuse flex mount re-apply failed: {exc}")


def mount_active(container, entry):
    """Cheap liveness answer for `cauldron mounts`."""
    try:
        rt = _flex_backend()
        if not rt.container_running(container):
            return False
        if not agent_alive(container):
            return False
        return bool(_hook(rt, "flex_fuse_mount_active", container, entry))
    except Exception:
        return False


def cleanup(container):
    """Stop the agent (called by `cauldron rm`; rmtree is the shared layer's)."""
    stop_agent(container)


def ensure_ready(container):
    """Build binaries if needed and make sure the agent serves the manifest."""
    ensure_layout(container)
    agent_binary, client_binary = flexbuild.ensure_binaries()
    _inject_client(container, client_binary)
    if not agent_alive(container):
        start_agent(container, agent_binary)
        # A freshly (re)started agent is a new server generation: any in-guest
        # FUSE mount from the previous (dead) agent is stale — it still shows
        # in /proc/mounts but every op fails. Drop it so the next entry_added
        # brings up a client bound to the new agent (optional backend hook).
        _reset_guest_mount(container)


def _reset_guest_mount(container):
    """Best-effort unmount of the in-guest FUSE mount after an agent restart.

    Optional backend hook (``flex_fuse_reset``): absent on backends that do
    not implement it, and failures are swallowed so startup is never blocked.
    """
    rt = _flex_backend()
    reset = getattr(rt, "flex_fuse_reset", None)
    if reset is None:
        return
    try:
        reset(container)
    except Exception:
        pass


def ensure_layout(container):
    """Create the agent directory (0700) and injected client dir (0755)."""
    d = agent_dir(container)
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    client_dir(container).mkdir(parents=True, exist_ok=True)
    client_dir(container).chmod(0o755)


def transport_in_use(container):
    """True when the manifest already routes a mount over the fuse transport.

    Used to decide whether a creation-time fuse prerequisite failure is worth
    warning about: native-only projects never exercise the fuse path, so a
    disabled transport there is not a problem the user needs to hear about
    (and a later ``--via fuse`` mount surfaces the error on its own).
    """
    from cauldron import flexmounts

    try:
        entries = flexmounts.load_manifest(container)
    except ValueError:
        return True  # malformed manifest: let the warning surface
    return any(e.get("via") == flexmounts.FUSE for e in entries)


def prime_socket(container):
    """Bind a placeholder socket so creation-time wiring sees a socket path.

    smolvm's ``--mount-socket`` needs the host path to be a socket when the
    machine is created; the agent unlinks and rebinds it on start (rotation
    is invisible per S4).
    """
    ensure_layout(container)
    sock = agent_socket(container)
    if sock.exists():
        sock.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.close()
    os.chmod(sock, 0o777)


def _inject_client(container, client_binary):
    """Copy the built client into the per-target shared directory.

    Identity is decided by content, not size: two same-sized rebuilds must
    still replace the injected file. The swap is atomic (write a sibling temp
    then ``os.replace``) so a target that is mid-mount never observes a
    half-written client.
    """
    target = client_dir(container) / "9pfuse"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and filecmp.cmp(client_binary, target, shallow=False):
        return
    tmp = target.parent / f"9pfuse.new.{os.getpid()}"
    try:
        shutil.copyfile(client_binary, tmp)
        tmp.chmod(0o755)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def agent_alive(container):
    """True if a live agent accepts connections on its unix socket."""
    sock = agent_socket(container)
    if not sock.is_socket():
        return False
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(2.0)
        conn.connect(str(sock))
        conn.close()
        return True
    except OSError:
        return False


def start_agent(container, agent_binary):
    """Spawn the host agent detached (setsid), recording its pid."""
    d = agent_dir(container)
    sock = agent_socket(container)
    pidfile = agent_pidfile(container)
    log = audit_log(container)
    from cauldron import flexmounts

    manifest = flexmounts.manifest_path(container)
    if sock.is_socket():
        sock.unlink()
    proc = subprocess.Popen(
        [
            str(agent_binary),
            "-socket",
            str(sock),
            "-manifest",
            str(manifest),
            "-audit",
            str(log),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    pidfile.write_text(str(proc.pid))
    os.chmod(d, 0o700)
    for _ in range(40):  # up to ~2s for the socket to appear
        if agent_alive(container) or proc.poll() is not None:
            break
        time.sleep(0.05)
    if not agent_alive(container):
        raise RuntimeError(
            f"flex agent failed to start on {sock} "
            f"(path too long for AF_UNIX? see {audit_log(container)})"
        )
    return proc


def stop_agent(container):
    """Terminate the agent if a pidfile records one; clean stale socket."""
    pidfile = agent_pidfile(container)
    sock = agent_socket(container)
    if pidfile.is_file():
        try:
            pid = int(pidfile.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
        except (ValueError, ProcessLookupError, PermissionError):
            pass
        pidfile.unlink(missing_ok=True)
    if sock.exists():
        sock.unlink(missing_ok=True)
