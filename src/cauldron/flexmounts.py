"""Transport-agnostic flex-mount machinery.

Flex mounts let a running project see new host directories without being
recreated. This module owns everything transport-independent: name
derivation and validation, the per-container manifest, apply-then-record
ordering with rollback, the ``up`` reconciliation and ``rm`` teardown, and
merging the manifest with live state for ``cauldron mounts``.

Backends provide a small duck-typed module surface (see
``docs/spec/features/FEAT04-portable-flex-mounts.md``) reached through
:func:`cauldron.backend.active`:

- ``FLEX_SUPPORTED``: capability constant or zero-arg probe function;
- ``FLEX_REAPPLY_AT``: ``"pre-start"`` or ``"post-start"``;
- ``flex_mount_add(container, name, source, read_only, target)`` ->
  ``"applied" | "deferred"``;
- ``flex_mount_remove(container, name, read_only, target)`` -> ``None``;
- ``flex_mount_list(container, entries)`` -> ``{guest_target: active_bool}``;
- ``flex_mount_reapply(container, entries, warn)`` -> ``None``;
- ``flex_mount_cleanup(container, entries)`` -> ``None``.

Backends never re-derive names or touch the manifest; the shared layer
validates and derives everything (names, modes, guest targets) first.
"""

import json
import os
import pathlib
import shutil
import tomllib
import warnings

MANIFEST_NAME = "mounts.toml"

MOUNTS_BASE = "/home/cauldron/mounts"
CONTAINER_RW = f"{MOUNTS_BASE}/rw"
CONTAINER_RO = f"{MOUNTS_BASE}/ro"

RW = "rw"
RO = "ro"

NATIVE = "native"
FUSE = "fuse"
KIND_DIR = "dir"
KIND_FILE = "file"

APPLIED = "applied"
DEFERRED = "deferred"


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
    """Return the flex directory for a container.

    Holds the manifest for every transport, and (for the Podman transport)
    the two host flex roots that are mounted into the container.
    """
    return flex_base() / container


def root_dir(container, read_only):
    """Return the host flex root directory for the given mode."""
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


def entry_target(name, read_only):
    """Return the in-target guest path of an export.

    Every transport must present exports at this two-root layout.
    """
    validate_name(name)
    return f"{CONTAINER_RO if read_only else CONTAINER_RW}/{name}"


def _entry(name, source, read_only, via=NATIVE, kind=KIND_DIR):
    if via not in (NATIVE, FUSE):
        raise ValueError(f"Flex mount transport must be '{NATIVE}' or '{FUSE}'")
    if kind not in (KIND_DIR, KIND_FILE):
        raise ValueError(f"Flex mount kind must be '{KIND_DIR}' or '{KIND_FILE}'")
    return {
        "name": validate_name(name),
        "source": _validate_source(source),
        "read_only": bool(read_only),
        "via": via,
        "kind": kind,
    }


def _save_entry(entry):
    """Serialize one manifest entry (defaults omitted for readability)."""
    lines = [
        "[[mount]]",
        f"name = {json.dumps(entry['name'])}",
        f"source = {json.dumps(entry['source'])}",
        f"read_only = {'true' if entry['read_only'] else 'false'}",
    ]
    if entry.get("via", NATIVE) != NATIVE:
        lines.append(f"via = {json.dumps(entry['via'])}")
    if entry.get("kind", KIND_DIR) != KIND_DIR:
        lines.append(f"kind = {json.dumps(entry['kind'])}")
    lines.append("")
    return lines


def save_manifest(container, entries):
    """Write flex mount entries to a container's manifest."""
    ensure_layout(container)
    lines = []
    for entry in entries:
        lines.extend(_save_entry(entry))
    manifest_path(container).write_text("\n".join(lines))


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
        via = item.get("via", NATIVE)
        if via not in (NATIVE, FUSE):
            raise ValueError(
                f"Invalid flex mount manifest {path}: 'via' must be "
                f"'{NATIVE}' or '{FUSE}'"
            )
        kind = item.get("kind", KIND_DIR)
        if kind not in (KIND_DIR, KIND_FILE):
            raise ValueError(
                f"Invalid flex mount manifest {path}: 'kind' must be "
                f"'{KIND_DIR}' or '{KIND_FILE}'"
            )
        entry = _entry(name, source, read_only, via=via, kind=kind)
        # Keep the historical shape: transport/kind keys appear only when
        # they differ from the defaults (all consumers read them via
        # .get()).
        if "via" not in item:
            entry.pop("via")
        if "kind" not in item:
            entry.pop("kind")
        entries.append(entry)
    return entries


def _find(entries, name, read_only=None):
    """Return the matching entry, or None.

    When ``read_only`` is None the name must be unambiguous across the two
    mode roots (the same name may legitimately exist in both).
    """
    if read_only is None:
        matches = [e for e in entries if e["name"] == name]
        if len(matches) > 1:
            raise ValueError(
                f"Flex mount {name!r} exists in both the {RW} and {RO} roots; "
                f"select one explicitly (--read-only or --rw)"
            )
        return matches[0] if matches else None
    for entry in entries:
        if entry["name"] == name and entry["read_only"] == bool(read_only):
            return entry
    return None


def _flex_backend():
    """Return the active backend module (late import to avoid a cycle)."""
    from cauldron import backend

    return backend.active()


def _flexfuse():
    """Return the fuse-transport module (late import to avoid a cycle)."""
    from cauldron import flexfuse

    return flexfuse


def flex_supported(backend_module=None):
    """Return True if the backend advertises flex-mount support.

    ``FLEX_SUPPORTED`` may be a constant or a zero-argument probe function.
    """
    rt = _flex_backend() if backend_module is None else backend_module
    supported = getattr(rt, "FLEX_SUPPORTED", False)
    return bool(supported() if callable(supported) else supported)


def flex_reapply_at(backend_module=None):
    """Return when the backend wants recorded mounts re-applied on `up`."""
    rt = _flex_backend() if backend_module is None else backend_module
    point = getattr(rt, "FLEX_REAPPLY_AT", "pre-start")
    return point if point in ("pre-start", "post-start") else "pre-start"


def add_mount(container, source, read_only=False, via=NATIVE):
    """Apply a flex mount through the transport, then record it.

    Validates and derives everything first, calls the transport
    (backend hook for native entries, :mod:`cauldron.flexfuse` for fuse
    entries), and only then updates the manifest (apply-then-record). If
    the manifest write fails after a live application, the application is
    best-effort reversed so no ghost entry exists. Returns
    ``(entry, outcome)`` where outcome is ``"applied"`` or ``"deferred"``.
    Raises ``ValueError``/``FileNotFoundError`` on invalid input (single
    file sources require the fuse transport) and ``RuntimeError`` when the
    transport or manifest write fails.
    """
    if via not in (NATIVE, FUSE):
        raise ValueError(f"Flex mount transport must be '{NATIVE}' or '{FUSE}'")
    source_path = pathlib.Path(_validate_source(str(source))).resolve()
    if not source_path.is_dir():
        if source_path.is_file():
            if via == NATIVE:
                raise ValueError(
                    f"Flex mount source is a single file: {source_path}. "
                    "Single files require the fuse transport "
                    "(cauldron mount --via fuse, or flex_transport = 'fuse')."
                )
            kind = KIND_FILE
        else:
            raise FileNotFoundError(f"Flex mount source does not exist: {source_path}")
    else:
        kind = KIND_DIR

    name = validate_name(source_path.name)
    entries = load_manifest(container)
    if _find(entries, name, bool(read_only)) is not None:
        raise ValueError(
            f"Flex mount {name!r} already exists in the {RO if read_only else RW} root"
        )

    target = entry_target(name, read_only)
    entry = _entry(name, str(source_path), read_only, via=via, kind=kind)
    if via == NATIVE:
        entry.pop("via")
    if kind == KIND_DIR:
        entry.pop("kind")
    rt = _flex_backend()
    if via == NATIVE:
        outcome = rt.flex_mount_add(
            container, name, str(source_path), bool(read_only), target
        )
    else:
        outcome = _flexfuse().mount_add(container, entry, target)
    if outcome not in (APPLIED, DEFERRED):
        outcome = APPLIED

    try:
        save_manifest(container, entries + [entry])
    except OSError as exc:
        if outcome == APPLIED:
            try:
                if via == NATIVE:
                    rt.flex_mount_remove(container, name, bool(read_only), target)
                else:
                    _flexfuse().mount_remove(container, entry)
            except Exception:
                pass
        raise RuntimeError(
            f"Failed to record flex mount {name!r} in the manifest: {exc}"
        ) from exc
    return entry, outcome


def remove_mount(container, name, read_only=None):
    """Remove a flex mount through the backend, then forget it.

    Returns the removed entry. Raises ``ValueError`` for an unknown or
    ambiguous name and ``RuntimeError`` when the backend cannot remove a
    live mount. A backend that reports the mount as not attached (for
    example a stopped machine) removes the entry silently: nothing is
    attached to reverse, and the entry is gone either way.
    """
    validate_name(name)
    entries = load_manifest(container)
    entry = _find(entries, name, read_only)
    if entry is None:
        raise FileNotFoundError(f"Flex mount {name!r} does not exist")

    target = entry_target(entry["name"], entry["read_only"])
    if entry.get("via", NATIVE) == NATIVE:
        rt = _flex_backend()
        rt.flex_mount_remove(container, name, entry["read_only"], target)
    else:
        _flexfuse().mount_remove(container, entry)

    remaining = [e for e in entries if e is not entry]
    try:
        save_manifest(container, remaining)
    except OSError as exc:
        raise RuntimeError(
            f"Removed the backend mount for {name!r} but failed to update the "
            f"manifest {manifest_path(container)}: {exc}. Fix the manifest "
            f"manually to match (remove the {name!r} entry)."
        ) from exc
    return entry


def list_mounts(container):
    """Return manifest entries annotated with live state and reasons.

    Each row adds ``target``, ``active`` (bool) and ``reason`` (a short
    explanation when inactive). Live state is never persisted: the backend's
    ``flex_mount_list`` answers per recorded entry while the container runs,
    and the shared layer supplies the runtime-independent reasons
    (``"transport unavailable"``, ``"target stopped"``, ``"source missing"``).
    """
    entries = load_manifest(container)
    if not entries:
        return []

    rt = _flex_backend()
    rows = []
    if not flex_supported(rt):
        for entry in entries:
            rows.append(
                {
                    **entry,
                    "target": entry_target(entry["name"], entry["read_only"]),
                    "active": False,
                    "reason": "transport unavailable",
                }
            )
        return rows

    running = rt.container_running(container)
    native_entries = [e for e in entries if e.get("via", NATIVE) == NATIVE]
    fuse_entries = [e for e in entries if e.get("via", NATIVE) == FUSE]
    live = rt.flex_mount_list(container, native_entries) if running else {}
    fuse_live = (
        {
            entry_target(e["name"], e["read_only"]): _flexfuse().mount_active(
                container, e
            )
            for e in fuse_entries
        }
        if running
        else {}
    )
    for entry in entries:
        target = entry_target(entry["name"], entry["read_only"])
        if not running:
            active, reason = False, "target stopped"
        elif not _source_present(entry):
            active, reason = False, "source missing"
        elif entry.get("via", NATIVE) == FUSE:
            active = bool(fuse_live.get(target))
            reason = "" if active else "not mounted"
        else:
            active = bool(live.get(target))
            reason = "" if active else "not mounted"
        rows.append({**entry, "target": target, "active": active, "reason": reason})
    return rows


def _source_present(entry):
    source = pathlib.Path(entry["source"])
    if entry.get("kind", KIND_DIR) == KIND_FILE:
        return source.is_file()
    return source.is_dir()


def reapply(container, warn=None, *, phase=None):
    """Re-apply recorded flex mounts, warning (not failing) on errors.

    ``phase`` selects which transports to handle when the caller knows where
    it sits in the start sequence:

    - ``None`` (default): handle both transports unconditionally.
    - ``"pre-start"`` / ``"post-start"``: native binds are re-applied only at
      the backend's advertised :func:`flex_reapply_at` point (a host bind
      lands whether or not the target runs), while fuse mounts are re-applied
      **only** after the target has started, since establishing the in-guest
      FUSE mount requires a running target. This lets a stopped container's
      fuse exports be re-established at start instead of being skipped, and
      re-establishes a restarted container's client that the restart killed.
    """
    if warn is None:
        warn = warnings.warn
    try:
        entries = load_manifest(container)
    except ValueError as exc:
        warn(str(exc))
        return
    if not entries:
        return
    rt = _flex_backend()
    advertised = flex_reapply_at(rt)
    handle_native = phase is None or phase == advertised
    handle_fuse = phase is None or phase == "post-start"
    native_entries = [e for e in entries if e.get("via", NATIVE) == NATIVE]
    fuse_entries = [e for e in entries if e.get("via", NATIVE) == FUSE]
    if native_entries and handle_native:
        try:
            rt.flex_mount_reapply(container, native_entries, warn)
        except Exception as exc:
            warn(f"Flex mount re-apply failed: {exc}")
    if fuse_entries and handle_fuse:
        _flexfuse().reapply(container, fuse_entries, warn)


def cleanup(container, warn=None):
    """Remove all flex mounts for a container and its flex directory.

    Best-effort: backend removal errors warn rather than abort, and the flex
    directory is removed either way. Called by ``cauldron rm``.
    """
    if warn is None:
        warn = warnings.warn
    if not flex_root(container).exists():
        return
    try:
        entries = load_manifest(container)
    except ValueError as exc:
        warn(str(exc))
        entries = []
    rt = _flex_backend()
    native_entries = [e for e in entries if e.get("via", NATIVE) == NATIVE]
    if native_entries and flex_supported(rt):
        try:
            rt.flex_mount_cleanup(container, native_entries)
        except Exception as exc:
            warn(f"Flex mount cleanup failed: {exc}")
    try:
        _flexfuse().cleanup(container)
    except Exception as exc:
        warn(f"Fuse agent cleanup failed: {exc}")
    shutil.rmtree(flex_root(container), ignore_errors=True)
