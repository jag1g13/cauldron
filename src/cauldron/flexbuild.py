"""On-demand build of the vendored flex transport components.

The fuse transport (FEAT04 part 2) needs two Go binaries from
``tools/flex/``: the host agent and the in-target FUSE client. They are
built on first use into a content-addressed cache under
``$XDG_CACHE_HOME/cauldron/flex/``, so installing Cauldron never requires
Go; using the fuse transport does, once. A missing toolchain raises
:class:`FlexBuildError` with the install remedy.
"""

import hashlib
import os
import pathlib
import shutil
import subprocess

GO_MIN_VERSION = (1, 22)


class FlexBuildError(Exception):
    """A vendored flex component could not be built."""


def tools_dir():
    """Return the vendored tools/flex directory, or None if not present.

    The directory ships with the source tree; an installed package built
    without data files will not have it.
    """
    root = pathlib.Path(__file__).resolve().parents[2] / "tools" / "flex"
    return root if root.is_dir() else None


def cache_base():
    """Return the flex build cache directory."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = pathlib.Path(xdg) if xdg else pathlib.Path.home() / ".cache"
    return base / "cauldron" / "flex"


def _source_hash(component_dir):
    digest = hashlib.sha256()
    for path in sorted(component_dir.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(component_dir)).encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()[:16]


def _find_go():
    go = shutil.which("go")
    if not go:
        raise FlexBuildError(
            "The fuse transport needs the Go toolchain to build its vendored "
            f"components (Go >= {'.'.join(map(str, GO_MIN_VERSION))}). "
            "Install Go (https://go.dev/dl/ or your package manager, e.g. "
            "`apt install golang` / `dnf install golang`) and retry."
        )
    return go


def _run(cmd, cwd):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _version_tuple(output):
    # "go version go1.24.10 linux/amd64" -> (1, 24, 10)
    token = output.split()[2] if len(output.split()) > 2 else ""
    if not token.startswith("go"):
        return (0,)
    parts = token[2:].split("-")[0].split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return (0,)


def ensure_component(name):
    """Build a vendored component and return its binary path.

    ``name`` is "agent" or "client". Builds are cached under
    ``cache_base()/<name>-<source-hash>/``; a hit returns immediately.
    """
    if name not in ("agent", "client"):
        raise ValueError(f"unknown flex component {name!r}")
    tools = tools_dir()
    if tools is None:
        raise FlexBuildError(
            "Vendored flex components (tools/flex) are not available in this "
            "installation; the fuse transport requires a source checkout or a "
            "wheel that bundles them."
        )
    component = tools / name
    out_name = "flexagent" if name == "agent" else "9pfuse"
    final = cache_base() / f"{name}-{_source_hash(component)}" / out_name
    if final.is_file():
        return final

    go = _find_go()
    proc = _run([go, "version"], component)
    if proc.returncode != 0 or _version_tuple(proc.stdout) < GO_MIN_VERSION:
        found = proc.stdout.strip() or proc.stderr.strip() or "unknown"
        raise FlexBuildError(
            f"Go >= {'.'.join(map(str, GO_MIN_VERSION))} is required to build "
            f"the flex transport components (found: {found}). Install or update "
            "Go and retry."
        )

    tmp = final.parent.with_name(final.parent.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    proc = _run([go, "build", "-o", str(tmp / out_name), "."], component)
    if proc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise FlexBuildError(
            f"Building {name} from {component} failed:\n{proc.stderr.strip()}"
        )
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        final.unlink()
    os.replace(tmp / out_name, final)
    shutil.rmtree(tmp, ignore_errors=True)
    return final


def ensure_binaries():
    """Return (agent_path, client_path), building them if needed."""
    return ensure_component("agent"), ensure_component("client")
