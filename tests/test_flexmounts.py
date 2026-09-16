import subprocess
from unittest.mock import patch

import pytest

from cauldron import flexmounts


@pytest.fixture(autouse=True)
def data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path / "data"


def _ok():
    return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")


def _fail(stderr="boom"):
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stderr)


def test_flex_base_uses_xdg_data_home(data_home):
    assert flexmounts.flex_base() == data_home / "cauldron" / "flex-mounts"


def test_flex_base_falls_back_to_local_share(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(flexmounts.pathlib.Path, "home", lambda: tmp_path)
    assert (
        flexmounts.flex_base()
        == tmp_path / ".local" / "share" / "cauldron" / "flex-mounts"
    )


def test_root_dir_selects_rw_and_ro(data_home):
    rw = flexmounts.root_dir("cauldron-hermes", False)
    ro = flexmounts.root_dir("cauldron-hermes", True)
    assert rw.name == "rw"
    assert ro.name == "ro"
    assert rw.parent == ro.parent


def test_ensure_layout_creates_dirs_and_manifest(data_home):
    flexmounts.ensure_layout("cauldron-hermes")
    assert flexmounts.root_dir("cauldron-hermes", False).is_dir()
    assert flexmounts.root_dir("cauldron-hermes", True).is_dir()
    assert flexmounts.manifest_path("cauldron-hermes").is_file()


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "../escape"])
def test_validate_name_rejects_bad_names(name):
    with pytest.raises(ValueError):
        flexmounts.validate_name(name)


def test_validate_name_accepts_single_segment():
    assert flexmounts.validate_name("thunderbird-mcp") == "thunderbird-mcp"


def test_manifest_round_trip(data_home):
    entries = [
        {"name": "one", "source": "/host/one", "read_only": False},
        {"name": "two", "source": "/host/two", "read_only": True},
    ]
    flexmounts.save_manifest("c", entries)
    assert flexmounts.load_manifest("c") == entries


def test_load_manifest_missing_returns_empty(data_home):
    assert flexmounts.load_manifest("nope") == []


def test_load_manifest_malformed_raises(data_home):
    flexmounts.ensure_layout("c")
    flexmounts.manifest_path("c").write_text("not = [valid")
    with pytest.raises(ValueError):
        flexmounts.load_manifest("c")


def test_container_mounts_uses_slave_propagation(data_home):
    mounts = flexmounts.container_mounts("c")
    assert mounts[0]["target"] == flexmounts.CONTAINER_RW
    assert mounts[0]["options"] == "rw,slave"
    assert mounts[1]["target"] == flexmounts.CONTAINER_RO
    assert mounts[1]["options"] == "ro,slave"


def test_container_mounts_empty_when_unsupported(data_home):
    with patch("cauldron.flexmounts.is_supported", return_value=False):
        assert flexmounts.container_mounts("c") == []


def test_add_mount_binds_and_records(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()) as mock_run:
        entry = flexmounts.add_mount("c", source, read_only=False)

    assert entry["name"] == "project"
    assert entry["source"] == str(source)
    assert entry["read_only"] is False
    assert flexmounts.load_manifest("c") == [entry]
    destination = flexmounts.root_dir("c", False) / "project"
    assert destination.is_dir()
    command = mock_run.call_args.args[0]
    assert command[:2] == ["mount", "--bind"] or command[1:3] == ["mount", "--bind"]
    assert str(source) in command and str(destination) in command


def test_add_mount_rejects_missing_source(data_home, tmp_path):
    with pytest.raises(FileNotFoundError):
        flexmounts.add_mount("c", tmp_path / "missing")


def test_add_mount_rejects_duplicate(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()):
        flexmounts.add_mount("c", source)
    with pytest.raises(ValueError):
        flexmounts.add_mount("c", source)


def test_add_mount_reports_bind_failure(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_fail("permission denied")):
        with pytest.raises(RuntimeError, match="permission denied"):
            flexmounts.add_mount("c", source)
    assert flexmounts.load_manifest("c") == []


def test_remove_mount_unmounts_and_forgets(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()):
        flexmounts.add_mount("c", source)

    with patch("cauldron.flexmounts.is_mounted", return_value=True):
        with patch("cauldron.flexmounts._run", return_value=_ok()) as mock_run:
            entry = flexmounts.remove_mount("c", "project")

    assert entry["name"] == "project"
    assert flexmounts.load_manifest("c") == []
    assert "umount" in mock_run.call_args.args[0]


def test_remove_mount_missing_raises(data_home):
    with pytest.raises(FileNotFoundError):
        flexmounts.remove_mount("c", "nope")


def test_list_mounts_reports_active(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()):
        flexmounts.add_mount("c", source)

    with patch("cauldron.flexmounts.is_mounted", return_value=True):
        entries = flexmounts.list_mounts("c")
    assert entries[0]["active"] is True


def test_reapply_mounts_inactive_entries(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()):
        flexmounts.add_mount("c", source)

    with patch("cauldron.flexmounts.is_mounted", return_value=False):
        with patch("cauldron.flexmounts._run", return_value=_ok()) as mock_run:
            flexmounts.reapply("c", warn=lambda m: None)
    assert any("mount" in call.args[0] for call in mock_run.call_args_list)


def test_reapply_warns_when_source_missing(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()):
        flexmounts.add_mount("c", source)
    source.rmdir()

    warnings = []
    with patch("cauldron.flexmounts.is_mounted", return_value=False):
        flexmounts.reapply("c", warn=warnings.append)
    assert warnings and "missing" in warnings[0]


def test_cleanup_unmounts_and_removes(data_home, tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    with patch("cauldron.flexmounts._run", return_value=_ok()):
        flexmounts.add_mount("c", source)

    with patch("cauldron.flexmounts.is_mounted", return_value=True):
        with patch("cauldron.flexmounts._run", return_value=_ok()) as mock_run:
            flexmounts.cleanup("c")

    assert not flexmounts.flex_root("c").exists()
    assert "umount" in mock_run.call_args.args[0]


def test_propagation_parses_findmnt(data_home):
    result = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="private\n", stderr=""
    )
    with patch("cauldron.flexmounts._run", return_value=result):
        assert flexmounts.propagation("/x") == "private"


def test_propagation_returns_none_on_failure(data_home):
    with patch("cauldron.flexmounts._run", return_value=_fail()):
        assert flexmounts.propagation("/x") is None
