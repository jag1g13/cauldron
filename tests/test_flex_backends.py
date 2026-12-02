"""Backend-side fuse transport hook tests (podman + smolvm), argv level."""

import itertools
import os
import pathlib
import shutil
import warnings

import pytest

from cauldron import flexfuse, flexmounts, podman, smolvm


def _entry(name="data", read_only=False, kind="dir"):
    return {
        "name": name,
        "source": "/host/data",
        "read_only": read_only,
        "via": "fuse",
        "kind": kind,
    }


_seq = itertools.count()


@pytest.fixture(autouse=True)
def flex_home(monkeypatch):
    # Short paths: AF_UNIX socket names cap at 108 bytes.
    home = pathlib.Path("/tmp/opencode/tfb") / f"h{next(_seq)}-{os.getpid()}"
    monkeypatch.setenv("XDG_DATA_HOME", str(home))
    yield home
    shutil.rmtree(home, ignore_errors=True)


# ---------------------------------------------------------------------------
# podman
# ---------------------------------------------------------------------------


def test_podman_flex_fuse_mounts_binds_agent_and_bin(flex_home):
    """Only the socket dir and client dir are shared, read-only.

    The whole flex directory must NOT be bound: it also holds the manifest
    (mounts.toml), which the workload user must not be able to rewrite.
    """
    mounts = podman.flex_fuse_mounts("c1")
    assert mounts == [
        {
            "source": str(flexfuse.agent_dir("c1")),
            "target": "/run/cauldron/agent",
            "options": "ro",
        },
        {
            "source": str(flexfuse.client_dir("c1")),
            "target": "/run/cauldron/bin",
            "options": "ro",
        },
    ]
    assert flexmounts.flex_root("c1").is_dir()
    # The manifest must not be reachable through either shared path.
    assert flexmounts.manifest_path("c1").parent != flexfuse.agent_dir("c1")
    assert flexmounts.manifest_path("c1").parent != flexfuse.client_dir("c1")


def test_podman_flex_fuse_devices_and_caps():
    assert podman.flex_fuse_devices() == ["/dev/fuse"]
    assert podman.flex_fuse_capabilities() == ["sys_admin"]


def test_podman_entry_added_links_and_starts(flex_home, monkeypatch):
    execs = []

    def fake_exec(container, command, user=None):
        execs.append((command, user))
        if command[0] == "grep":
            return None  # not mounted yet
        return ""

    monkeypatch.setattr(podman, "exec_capture", fake_exec)
    podman.flex_fuse_entry_added("c1", _entry())
    link = flexmounts.root_dir("c1", False) / "data"
    assert link.is_symlink()
    assert link.readlink() == pathlib.Path("/run/cauldron-flex/rw/data")
    assert execs[0][0][0] == "grep"
    start = execs[-1]
    assert start[1] == "0"
    assert "setsid" in start[0][2] and "/run/cauldron/bin/9pfuse" in start[0][2]
    assert "unix:///run/cauldron/agent/agent.sock" in start[0][2]


def test_podman_entry_added_skips_start_when_mounted(flex_home, monkeypatch):
    def fake_exec(container, command, user=None):
        return ""  # grep succeeds: mounted

    monkeypatch.setattr(podman, "exec_capture", fake_exec)
    podman.flex_fuse_entry_added("c1", _entry("pub", read_only=True))
    link = flexmounts.root_dir("c1", True) / "pub"
    assert str(link.readlink()) == "/run/cauldron-flex/ro/pub"


def test_podman_entry_removed_unlinks(flex_home, monkeypatch):
    monkeypatch.setattr(podman, "exec_capture", lambda *a, **k: "")
    podman.flex_fuse_entry_added("c1", _entry())
    podman.flex_fuse_entry_removed("c1", _entry())
    assert not (flexmounts.root_dir("c1", False) / "data").exists()


def test_podman_mount_active_uses_grep(flex_home, monkeypatch):
    monkeypatch.setattr(podman, "exec_capture", lambda *a, **k: None)
    assert podman.flex_fuse_mount_active("c1", _entry()) is False
    monkeypatch.setattr(podman, "exec_capture", lambda *a, **k: "")
    assert podman.flex_fuse_mount_active("c1", _entry()) is True


def test_podman_start_client_failure_raises(flex_home, monkeypatch):
    monkeypatch.setattr(podman, "exec_capture", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="FUSE client"):
        podman._fuse_start_client("c1")


def test_run_container_cap_add(fake_podman):
    assert (
        podman.run_container(
            name="cauldron-foo",
            image="cauldron-foo:latest",
            workdir="/w",
            project_dir="/p",
            uid="1000",
            gid="1000",
            devices=["/dev/fuse"],
            cap_add=["sys_admin"],
        ).returncode
        == 0
    )
    args = fake_podman.calls()[0]
    i = args.index("--cap-add")
    assert args[i + 1] == "sys_admin"
    j = args.index("--device")
    assert args[j + 1] == "/dev/fuse"


# ---------------------------------------------------------------------------
# smolvm
# ---------------------------------------------------------------------------


def test_smolvm_flex_fuse_mounts_primes_socket(flex_home):
    mounts = smolvm.flex_fuse_mounts("c1")
    assert mounts == [
        {
            "source": str(flexfuse.agent_socket("c1")),
            "target": "/run/cauldron-agent.sock",
            "read_only": False,
        }
    ]
    assert flexfuse.agent_socket("c1").is_socket()


def test_smolvm_flex_fuse_mounts_silent_when_native_only(flex_home, monkeypatch):
    """A rejected socket path is not warned about when no mount uses fuse."""

    def boom(container):
        raise OSError("AF_UNIX path too long")

    monkeypatch.setattr(flexfuse, "prime_socket", boom)
    flexmounts.save_manifest("c1", [{"name": "d", "source": "/x", "read_only": False}])
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert smolvm.flex_fuse_mounts("c1") == []


def test_smolvm_flex_fuse_mounts_warns_when_fuse_in_use(flex_home, monkeypatch):
    """With a fuse entry present, the same failure must be surfaced."""

    def boom(container):
        raise OSError("AF_UNIX path too long")

    monkeypatch.setattr(flexfuse, "prime_socket", boom)
    flexmounts.save_manifest("c1", [_entry()])
    with pytest.warns(UserWarning, match="fuse transport unavailable"):
        assert smolvm.flex_fuse_mounts("c1") == []


def test_flexfuse_transport_in_use_reads_manifest(flex_home):
    assert flexfuse.transport_in_use("c1") is False
    flexmounts.save_manifest("c1", [{"name": "d", "source": "/x", "read_only": False}])
    assert flexfuse.transport_in_use("c1") is False
    flexmounts.save_manifest("c1", [_entry()])
    assert flexfuse.transport_in_use("c1") is True


def test_smolvm_entry_added_shares_links_and_starts(flex_home, monkeypatch):
    calls = []
    state = {"mounted": False}

    def fake_share(container):
        calls.append("share")

    def fake_exec(container, command, user=None):
        calls.append(tuple(command))
        if command[0] == "grep":
            return "" if state["mounted"] else None
        return ""

    def fake_start(container):
        calls.append("start")

    monkeypatch.setattr(smolvm, "_fuse_share_client", fake_share)
    monkeypatch.setattr(smolvm, "exec_capture", fake_exec)
    monkeypatch.setattr(smolvm, "_fuse_start_client", fake_start)
    smolvm.flex_fuse_entry_added("c1", _entry())
    assert calls[0] == "share"
    ln = next(c for c in calls if isinstance(c, tuple) and c[0] == "sh")
    assert "ln -sfn /run/cauldron-flex/rw/data" in ln[2]
    assert "/home/cauldron/mounts/rw/data" in ln[2]
    assert "start" in calls  # not mounted yet


def test_smolvm_start_client_requires_guest_socket(flex_home, monkeypatch):
    monkeypatch.setattr(
        smolvm,
        "exec_capture",
        lambda c, cmd, user=None: None if cmd[0] == "test" else "",
    )
    with pytest.raises(RuntimeError, match="recreate"):
        smolvm._fuse_start_client("c1")


def test_smolvm_share_client_skips_when_present(flex_home, monkeypatch):
    monkeypatch.setattr(smolvm, "_fuse_mount_targets", lambda c: ["/opt/cauldron-flex"])
    seen = []
    monkeypatch.setattr(smolvm, "_smolvm", lambda *a, **k: seen.append(a))
    smolvm._fuse_share_client("c1")
    assert seen == []


def test_smolvm_share_client_adds_volume(flex_home, monkeypatch):
    monkeypatch.setattr(smolvm, "_fuse_mount_targets", lambda c: [])
    seen = []

    class R:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(smolvm, "_smolvm", lambda args, **k: seen.append(args) or R())
    smolvm._fuse_share_client("c1")
    assert seen[0][:4] == ["machine", "mount", "add", "--name"]
    assert any(a.endswith(":ro") and "/opt/cauldron-flex" in a for a in seen[0])


# ---------------------------------------------------------------------------
# check wiring
# ---------------------------------------------------------------------------


def test_check_fuse_prerequisites_reports(flex_home, monkeypatch, capsys):
    from cauldron import cli, flexbuild, project

    class Rt:
        def container_running(self, c):
            return True

        def exec_check(self, c, cmd, user=None):
            return cmd[0] in ("test", "sh")

    monkeypatch.setattr(project, "container_name", lambda override=None: "c1")
    monkeypatch.setattr(
        flexmounts,
        "load_manifest",
        lambda c: [{"name": "x", "source": "/x", "read_only": False, "via": "fuse"}],
    )
    monkeypatch.setattr(flexbuild, "ensure_binaries", lambda: (None, None))
    cli._check_fuse_prerequisites({"container": {}}, Rt())
    out = capsys.readouterr().out
    assert "flex agent binaries" in out and "/dev/fuse" in out
    assert "failed" not in out


def test_check_fuse_prerequisites_missing_dev_fuse(flex_home, monkeypatch, capsys):
    import click

    from cauldron import cli, flexbuild, project

    class Rt:
        def container_running(self, c):
            return True

        def exec_check(self, c, cmd, user=None):
            return cmd[0] != "test"

    monkeypatch.setattr(project, "container_name", lambda override=None: "c1")
    monkeypatch.setattr(
        flexmounts,
        "load_manifest",
        lambda c: [{"name": "x", "source": "/x", "read_only": False, "via": "fuse"}],
    )
    monkeypatch.setattr(flexbuild, "ensure_binaries", lambda: (None, None))
    with pytest.raises(click.ClickException, match="/dev/fuse"):
        cli._check_fuse_prerequisites({"container": {}}, Rt())


def test_check_fuse_skipped_without_fuse_entries(flex_home, monkeypatch, capsys):
    from cauldron import cli, project

    monkeypatch.setattr(project, "container_name", lambda override=None: "c1")
    monkeypatch.setattr(flexmounts, "load_manifest", lambda c: [])
    cli._check_fuse_prerequisites({"container": {}}, object())
    assert capsys.readouterr().out == ""
