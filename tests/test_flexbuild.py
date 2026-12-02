"""Tests for the on-demand build of the vendored flex components.

The Go toolchain is stubbed by a shell script on PATH; no real builds
run here (the real build is exercised by the live integration tests).
"""

import stat

import pytest

from cauldron import flexbuild


def _stub_go(tmp_path, version="go1.24.10", calls_file=None):
    """Install a fake `go` on PATH; `go build -o X .` creates X.

    Returns the bin dir. When calls_file is given, each build appends a
    line so tests can count invocations (cache-hit checks).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "go"
    calls = calls_file or tmp_path / "unused-calls"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "version" ]; then echo "go version '
        + version
        + ' linux/amd64"; exit 0; fi\n'
        'if [ "$1" = "build" ]; then\n'
        '  while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then shift; : > "$1"; chmod +x "$1"; fi; shift; done\n'
        f"  echo build >> {calls}\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


@pytest.fixture
def cache_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path / "cache" / "cauldron" / "flex"


def test_missing_go_raises(cache_env, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(flexbuild.FlexBuildError) as excinfo:
        flexbuild.ensure_component("agent")
    message = str(excinfo.value)
    assert "Go" in message and "retry" in message


def test_old_go_raises(cache_env, tmp_path, monkeypatch):
    bin_dir = _stub_go(tmp_path, version="go1.21.5")
    monkeypatch.setenv("PATH", str(bin_dir))
    with pytest.raises(flexbuild.FlexBuildError) as excinfo:
        flexbuild.ensure_component("agent")
    assert "1.21.5" in str(excinfo.value)


def test_build_then_cache_hit(cache_env, tmp_path, monkeypatch):
    bin_dir = _stub_go(tmp_path, calls_file=tmp_path / "calls")
    monkeypatch.setenv("PATH", str(bin_dir))
    agent = flexbuild.ensure_component("agent")
    client = flexbuild.ensure_component("client")
    assert agent.is_file() and client.is_file()
    assert agent.name == "flexagent" and client.name == "9pfuse"
    assert str(cache_env) in str(agent)
    assert len((tmp_path / "calls").read_text().splitlines()) == 2
    # Second calls are cache hits: no new builds.
    assert flexbuild.ensure_component("agent") == agent
    assert flexbuild.ensure_component("client") == client
    assert len((tmp_path / "calls").read_text().splitlines()) == 2


def test_source_change_invalidates_cache(cache_env, tmp_path, monkeypatch):
    bin_dir = _stub_go(tmp_path, calls_file=tmp_path / "calls")
    monkeypatch.setenv("PATH", str(bin_dir))
    first = flexbuild.ensure_component("agent")
    tools = flexbuild.tools_dir()
    manifest = tools / "agent" / "go.mod"
    original = manifest.read_text()
    try:
        manifest.write_text(original + "\n// touched\n")
        second = flexbuild.ensure_component("agent")
    finally:
        manifest.write_text(original)
    assert first != second
    assert second.is_file()


def test_build_failure_raises(cache_env, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "go"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "version" ]; then echo "go version go1.24.0 linux/amd64"; exit 0; fi\n'
        'if [ "$1" = "build" ]; then echo "compile error: boom" >&2; exit 1; fi\n'
        "exit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(bin_dir))
    with pytest.raises(flexbuild.FlexBuildError) as excinfo:
        flexbuild.ensure_component("agent")
    assert "boom" in str(excinfo.value)
    if cache_env.exists():
        assert list(cache_env.iterdir()) == []


def test_unknown_component_rejected(cache_env):
    with pytest.raises(ValueError):
        flexbuild.ensure_component("nope")
