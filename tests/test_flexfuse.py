"""Tests for the fuse transport module: agent lifecycle and dispatch.

The Go binaries and the backend hooks are stubbed; agent liveness uses
real unix sockets in the test tmp dirs.
"""

import itertools
import os
import pathlib
import shutil
import socket

import pytest

from cauldron import backend, flexbuild, flexfuse


class FakeBackend:
    FLEX_SUPPORTED = True
    FLEX_REAPPLY_AT = "post-start"

    def __init__(self):
        self.running = True
        self.entry_added = []
        self.entry_removed = []
        self.active_answer = True

    def container_running(self, container):
        return self.running

    def flex_fuse_entry_added(self, container, entry):
        self.entry_added.append((container, entry["name"]))

    def flex_fuse_entry_removed(self, container, entry):
        self.entry_removed.append((container, entry["name"]))

    def flex_fuse_mount_active(self, container, entry):
        return self.active_answer


@pytest.fixture
def fake_backend():
    fake = FakeBackend()
    backend._current = fake
    return fake


@pytest.fixture
def built(monkeypatch, tmp_path):
    """Stub the on-demand build; return the fake binary paths."""
    agent = tmp_path / "flexagent"
    client = tmp_path / "9pfuse"
    agent.write_bytes(b"agent")
    client.write_bytes(b"client" * 100)
    monkeypatch.setattr(flexbuild, "ensure_binaries", lambda: (agent, client))
    return agent, client


_seq = itertools.count()


@pytest.fixture(autouse=True)
def flex_home(monkeypatch):
    # Keep paths short: AF_UNIX socket names have a 108-byte limit.
    home = pathlib.Path("/tmp/opencode/tf") / f"t{next(_seq)}-{os.getpid()}"
    monkeypatch.setenv("XDG_DATA_HOME", str(home))
    yield home
    shutil.rmtree(home, ignore_errors=True)


def _entry(name="data", kind="dir", read_only=False):
    return {
        "name": name,
        "source": "/host/data",
        "read_only": read_only,
        "via": "fuse",
        "kind": kind,
    }


def test_ensure_layout_permissions(flex_home):
    flexfuse.ensure_layout("c1")
    assert (flexfuse.agent_dir("c1")).stat().st_mode & 0o777 == 0o700
    assert (flexfuse.client_dir("c1")).stat().st_mode & 0o777 == 0o755


def test_inject_client_copies_binary(flex_home, built):
    _, client = built
    flexfuse._inject_client("c1", client)
    injected = flexfuse.client_dir("c1") / "9pfuse"
    assert injected.read_bytes() == client.read_bytes()
    assert injected.stat().st_mode & 0o111


def test_agent_alive_no_socket(flex_home):
    assert flexfuse.agent_alive("c1") is False


def test_agent_alive_true_with_listening_socket(flex_home):
    flexfuse.ensure_layout("c1")
    sock_path = flexfuse.agent_socket("c1")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_path))
    listener.listen(1)
    try:
        assert flexfuse.agent_alive("c1") is True
    finally:
        listener.close()


def test_mount_add_starts_agent_and_links(flex_home, fake_backend, built, monkeypatch):
    calls = []
    state = {"alive": False}

    class FakePopen:
        pid = 4242

        def __init__(self, cmd, **kwargs):
            calls.append(cmd)
            state["alive"] = True  # the fake agent binds its socket

        def poll(self):
            return None

    monkeypatch.setattr(flexfuse.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(flexfuse, "agent_alive", lambda c: state["alive"])
    flexfuse.ensure_layout("c1")

    outcome = flexfuse.mount_add("c1", _entry(), "/home/cauldron/mounts/rw/data")
    assert outcome == "applied"
    assert calls and calls[0][0].endswith("flexagent")
    assert "-socket" in calls[0] and "-manifest" in calls[0]
    assert fake_backend.entry_added == [("c1", "data")]
    assert flexfuse.agent_pidfile("c1").read_text() == "4242"


def test_mount_add_deferred_when_stopped(flex_home, fake_backend, built):
    fake_backend.running = False
    outcome = flexfuse.mount_add("c1", _entry(), "/home/cauldron/mounts/rw/data")
    assert outcome == "deferred"
    assert fake_backend.entry_added == []


def test_mount_remove_skipped_when_stopped(flex_home, fake_backend):
    fake_backend.running = False
    flexfuse.mount_remove("c1", _entry())
    assert fake_backend.entry_removed == []


def test_reapply_warns_when_stopped(flex_home, fake_backend):
    fake_backend.running = False
    seen = []
    flexfuse.reapply("c1", [_entry()], warn=seen.append)
    assert seen and "not running" in seen[0]


def test_reapply_establishes_mount_and_links(
    flex_home, fake_backend, built, monkeypatch
):
    class FakePopen:
        pid = 1

        def __init__(self, cmd, **kwargs):
            pass

        def poll(self):
            return None

    monkeypatch.setattr(flexfuse.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(flexfuse, "agent_alive", lambda c: True)
    seen = []
    flexfuse.reapply("c1", [_entry("a"), _entry("b", read_only=True)], warn=seen.append)
    assert seen == []
    assert fake_backend.entry_added == [("c1", "a"), ("c1", "b")]


def test_mount_active_requires_running_agent(flex_home, fake_backend):
    assert flexfuse.mount_active("c1", _entry()) is False  # not running
    fake_backend.running = True
    assert flexfuse.mount_active("c1", _entry()) is False  # agent dead
    flexfuse.ensure_layout("c1")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(flexfuse.agent_socket("c1")))
    listener.listen(1)
    try:
        assert flexfuse.mount_active("c1", _entry()) is True
    finally:
        listener.close()


def test_mount_active_swallows_hook_errors(flex_home, fake_backend):
    fake_backend.running = True
    flexfuse.ensure_layout("c1")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(flexfuse.agent_socket("c1")))
    listener.listen(1)

    def boom(container, entry):
        raise RuntimeError("guest exec failed")

    fake_backend.flex_fuse_mount_active = boom
    try:
        assert flexfuse.mount_active("c1", _entry()) is False
    finally:
        listener.close()


def test_missing_hook_raises_actionable(flex_home, fake_backend, built, monkeypatch):
    fake_backend.flex_fuse_entry_added = None
    monkeypatch.setattr(
        flexfuse,
        "ensure_ready",
        lambda container: None,
    )
    with pytest.raises(RuntimeError, match="does not support the fuse transport"):
        flexfuse.mount_add("c1", _entry(), "/home/cauldron/mounts/rw/data")


def test_stop_agent_signals_and_cleans(flex_home, monkeypatch):
    flexfuse.ensure_layout("c1")
    pidfile = flexfuse.agent_pidfile("c1")
    pidfile.write_text("999999")
    sock = flexfuse.agent_socket("c1")
    sock.write_text("")  # stale socket marker (regular file counts via unlink)

    signals = []

    def fake_kill(pid, sig):
        signals.append((pid, sig))
        if sig == 0:
            raise ProcessLookupError  # dead after SIGTERM

    monkeypatch.setattr(os, "kill", fake_kill)
    flexfuse.stop_agent("c1")
    assert signals and signals[0][0] == 999999
    assert not pidfile.exists()
    assert not sock.exists()


def test_stop_agent_without_pidfile_is_noop(flex_home):
    flexfuse.stop_agent("c1")  # must not raise
