import json
import os
import pathlib
import shutil
import subprocess
import sys
import tomllib
import warnings

MANIFEST_NAME = "mounts.toml"
CONTAINER_RW = "/home/cauldron/mounts/rw"
CONTAINER_RO = "/home/cauldron/mounts/ro"

RW = "rw"
RO = "ro"
_ROOTS = (RW, RO)


def is_supported():
    """Return True if the host platform supports mount propagation.

    Flex mounts rely on Linux mount propagation. Podman Machine and similar
    virtualised runtimes share the host filesystem in a way that cannot
    propagate nested mounts, so the feature is unavailable there.
    """
    return sys.platform.startswith("linux")


def _data_home():
    """Return the Cauldron data directory ($XDG_DATA_HOME or ~/.local/share)."""
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return pathlib.Path(xdg)
    return pathlib.Path.home() / ".local" / "share"


def flex_base():
    """Return the directory holding all containers' flex directories."""
    return _data_home() / "cauldron" / "flex-mounts"


def flex_root(container):
    """Return the flex directory for a container."""
    return flex_base() / container


def root_dir(container, read_only):
    """Return the flex root directory for the given mode."""
    return flex_root(container) / (RO if read_only else RW)


def manifest_path(container):
    """Return the path to a container's flex mount manifest."""
    return flex_root(container) / MANIFEST_NAME


def ensure_layout(container):
    """Create the flex directories and an empty manifest if missing.

    Returns the container's flex root. Existing files are left untouched.
    """
    root = flex_root(container)
    root_dir(container, False).mkdir(parents=True, exist_ok=True)
    root_dir(container, True).mkdir(parents=True, exist_ok=True)
    manifest = manifest_path(container)
    if not manifest.exists():
        manifest.write_text("")
    return root


def validate_name(name):
    """Validate and return a flex mount name.

    A name must be a single, non-empty path segment so it cannot escape the
    flex root.
    """
    if not isinstance(name, str) or not name:
        raise ValueError("Flex mount name must be a non-empty string")
    if name in (".", "..") or os.sep in name or "/" in name:
        raise ValueError(f"Flex mount name must be a single path segment, got {name!r}")
    return name


def _validate_source(source):
    if not isinstance(source, str) or not source:
        raise ValueError("Flex mount source must be a non-empty string")
    if not os.path.isabs(source):
        raise ValueError(f"Flex mount source must be an absolute path, got {source!r}")
    return source


def _entry(name, source, read_only):
    return {
        "name": validate_name(name),
        "source": _validate_source(source),
        "read_only": bool(read_only),
    }


def load_manifest(container):
    """Return the flex mount entries for a container.

    A malformed manifest raises ``ValueError`` rather than being ignored.
    """
    path = manifest_path(container)
    if not path.exists():
        return []
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid flex mount manifest {path}: {exc}") from exc

    raw = data.get("mount", [])
    if not isinstance(raw, list):
        raise ValueError(f"Invalid flex mount manifest {path}: 'mount' must be a list")
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(
                f"Invalid flex mount manifest {path}: entries must be tables"
            )
        try:
            name = item["name"]
            source = item["source"]
        except KeyError as exc:
            raise ValueError(
                f"Invalid flex mount manifest {path}: missing key {exc.args[0]!r}"
            ) from exc
        read_only = item.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ValueError(
                f"Invalid flex mount manifest {path}: 'read_only' must be a boolean"
            )
        entries.append(_entry(name, source, read_only))
    return entries


def save_manifest(container, entries):
    """Write flex mount entries to a container's manifest."""
    ensure_layout(container)
    lines = []
    for entry in entries:
        lines.append("[[mount]]")
        lines.append(f"name = {json.dumps(entry['name'])}")
        lines.append(f"source = {json.dumps(entry['source'])}")
        lines.append(f"read_only = {'true' if entry['read_only'] else 'false'}")
        lines.append("")
    manifest_path(container).write_text("\n".join(lines))


def _run(command):
    """Run a host command, returning a CompletedProcess-like result."""
    try:
        return subprocess.run(command, capture_output=True, text=True)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            args=command,
            returncode=1,
            stdout="",
            stderr=f"{command[0]} not found",
        )


def _mount_command(source, destination):
    prefix = [] if os.geteuid() == 0 else ["sudo"]
    return [*prefix, "mount", "--bind", str(source), str(destination)]


def _umount_command(destination):
    prefix = [] if os.geteuid() == 0 else ["sudo"]
    return [*prefix, "umount", str(destination)]


def is_mounted(destination):
    """Return True if the destination is currently a mount point."""
    return os.path.ismount(destination)


def propagation(path):
    """Return the mount propagation of the filesystem containing ``path``.

    Returns a value such as ``"private"``, ``"shared"``, or ``"slave"``, or
    None when it cannot be determined (for example, ``findmnt`` is missing).
    """
    result = _run(["findmnt", "-n", "-o", "PROPAGATION", "--target", str(path)])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _bind(source, destination):
    """Bind mount ``source`` to ``destination``. Returns True on success."""
    return _run(_mount_command(source, destination)).returncode == 0


def _unbind(destination):
    """Unmount ``destination``. Returns True on success."""
    return _run(_umount_command(destination)).returncode == 0


def container_mounts(container):
    """Return the flex roots as mount dicts for the container runtime."""
    if not is_supported():
        return []
    return [
        {
            "source": str(root_dir(container, False)),
            "target": CONTAINER_RW,
            "options": "rw,slave",
        },
        {
            "source": str(root_dir(container, True)),
            "target": CONTAINER_RO,
            "options": "ro,slave",
        },
    ]


def _find(entries, name, read_only=None):
    for entry in entries:
        if entry["name"] != name:
            continue
        if read_only is None or entry["read_only"] == read_only:
            return entry
    return None


def add_mount(container, source, read_only=False):
    """Bind mount a host directory into a container's flex root.

    Creates the destination directory, performs the host bind mount, and
    records the entry in the manifest. Raises ``ValueError`` or
    ``FileNotFoundError`` on invalid input, and ``RuntimeError`` if the mount
    fails.
    """
    source_path = pathlib.Path(_validate_source(str(source))).resolve()
    if not source_path.is_dir():
        raise FileNotFoundError(f"Flex mount source is not a directory: {source_path}")

    name = validate_name(source_path.name)
    entries = load_manifest(container)
    if _find(entries, name, read_only) is not None:
        raise ValueError(
            f"Flex mount {name!r} already exists in the {RO if read_only else RW} root"
        )

    ensure_layout(container)
    destination = root_dir(container, read_only) / name
    if destination.exists():
        raise ValueError(f"Flex mount destination already exists: {destination}")

    destination.mkdir(parents=True)
    result = _run(_mount_command(source_path, destination))
    if result.returncode != 0:
        destination.rmdir()
        raise RuntimeError(
            f"Failed to bind mount {source_path} to {destination}: "
            f"{(result.stderr or '').strip()}"
        )

    entry = _entry(name, str(source_path), read_only)
    entries.append(entry)
    save_manifest(container, entries)
    return entry


def remove_mount(container, name, read_only=None):
    """Unmount and forget a flex mount. Returns the removed entry."""
    validate_name(name)
    entries = load_manifest(container)
    entry = _find(entries, name, read_only)
    if entry is None:
        raise FileNotFoundError(f"Flex mount {name!r} does not exist")

    destination = root_dir(container, entry["read_only"]) / name
    if destination.exists() and is_mounted(destination):
        result = _run(_umount_command(destination))
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to unmount {destination}: {(result.stderr or '').strip()}"
            )
    if destination.exists():
        try:
            destination.rmdir()
        except OSError:
            pass

    entries = [e for e in entries if e is not entry]
    save_manifest(container, entries)
    return entry


def list_mounts(container):
    """Return manifest entries annotated with their current mount status."""
    result = []
    for entry in load_manifest(container):
        destination = root_dir(container, entry["read_only"]) / entry["name"]
        result.append({**entry, "active": is_mounted(destination)})
    return result


def reapply(container, warn=None):
    """Re-apply recorded flex mounts, warning (not failing) on errors."""
    if warn is None:
        warn = warnings.warn
    if not is_supported():
        return
    try:
        entries = load_manifest(container)
    except ValueError as exc:
        warn(str(exc))
        return

    for entry in entries:
        destination = root_dir(container, entry["read_only"]) / entry["name"]
        if is_mounted(destination):
            continue
        source = pathlib.Path(entry["source"])
        if not source.is_dir():
            warn(f"Flex mount source is missing: {source}")
            continue
        destination.mkdir(parents=True, exist_ok=True)
        result = _run(_mount_command(source, destination))
        if result.returncode != 0:
            warn(
                f"Failed to re-apply flex mount {entry['name']!r}: "
                f"{(result.stderr or '').strip()}"
            )


def cleanup(container):
    """Unmount all flex mounts for a container and remove its flex directory."""
    if not is_supported():
        return
    try:
        entries = load_manifest(container)
    except ValueError:
        entries = []

    for entry in entries:
        destination = root_dir(container, entry["read_only"]) / entry["name"]
        if destination.exists() and is_mounted(destination):
            _run(_umount_command(destination))

    shutil.rmtree(flex_root(container), ignore_errors=True)
