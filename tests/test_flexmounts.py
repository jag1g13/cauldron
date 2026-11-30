"""Tests for the transport-agnostic flex-mount shared layer.

The backend surface is exercised through a recording fake backend module
injected into ``cauldron.backend`` — no in-process mocking of external
CLIs, no real mounts. Native transports have their own tests in
``test_podman.py`` and ``test_smolvm.py``.
"""

import os

import pytest

from cauldron import backend, flexmounts


class FakeBackend:
    """A recording stand-in for the backend flex-mount surface."""

    FLEX_SUPPORTED = True
    FLEX_REAPPLY_AT = "pre-start"

    def __init__(self):
        self.added = []
        self.removed = []
        self.reapplied = []
        self.cleanups = []
        self.running = True
        self.live = {}
        self.add_outcome = "applied"
        self.add_error = None
        self.remove_error = None

    def flex_mount_add(self, container, name, source, read_only, target):
        if self.add_error:
            raise RuntimeError(self.add_error)
        self.added.append((container, name, source, read_only, target))
        return self.add_outcome

    def flex_mount_remove(self, container, name, read_only, target):
        if self.remove_error:
            raise RuntimeError(self.remove_error)
        self.removed.append((container, name, read_only, target))

    def flex_mount_list(self, container, entries):
        return {
            flexmounts.entry_target(e["name"], e["read_only"]): self.live.get(
                e["name"], False
            )
            for e in entries
        }

    def flex_mount_reapply(self, container, entries, warn):
        self.reapplied.append([e["name"] for e in entries])

    def flex_mount_cleanup(self, container, entries):
        self.cleanups.append([e["name"] for e in entries])

    def container_running(self, container):
        return self.running


@pytest.fixture
def fake_backend():
    """Inject a FakeBackend as the active backend; return it."""
    fake = FakeBackend()
    backend._current = fake
    return fake


@pytest.fixture
def source_dir(tmp_path):
    source = tmp_path / "data"
    source.mkdir()
    return source


def _mounts_dir(flex_home, container="c1"):
    return flex_home / "cauldron" / "flex-mounts" / container


# ---------------------------------------------------------------------------
# names, targets, layout
# ---------------------------------------------------------------------------


def test_validate_name_accepts_plain_segment():
    assert flexmounts.validate_name("my-dir") == "my-dir"


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", None, 5])
def test_validate_name_rejects_bad_segments(bad):
    with pytest.raises(ValueError):
        flexmounts.validate_name(bad)


def test_entry_target_uses_two_root_layout():
    assert flexmounts.entry_target("share", False) == "/home/cauldron/mounts/rw/share"
    assert flexmounts.entry_target("share", True) == "/home/cauldron/mounts/ro/share"


def test_ensure_layout_creates_roots_and_manifest(flex_home):
    root = flexmounts.ensure_layout("c1")
    assert (root / "rw").is_dir()
    assert (root / "ro").is_dir()
    assert (root / "mounts.toml").exists()


# ---------------------------------------------------------------------------
# manifest load/save and malformed handling
# ---------------------------------------------------------------------------


def test_manifest_round_trip(flex_home, source_dir):
    entries = [
        {"name": "a", "source": str(source_dir / "a"), "read_only": False},
        {"name": "b", "source": str(source_dir / "b"), "read_only": True},
    ]
    flexmounts.save_manifest("c1", entries)
    assert flexmounts.load_manifest("c1") == entries


def test_load_manifest_missing_is_empty(flex_home):
    assert flexmounts.load_manifest("nobody") == []


@pytest.mark.parametrize(
    "content, match",
    [
        ("not toml [[", "Invalid flex mount manifest"),
        ("mount = 5", "'mount' must be a list"),
        ('mount = ["x"]', "entries must be tables"),
        ("[[mount]]\nname = 'a'\n", "missing key 'source'"),
        ('[[mount]]\nname = "a"\nsource = "/a"\nread_only = "yes"\n', "boolean"),
    ],
)
def test_malformed_manifest_raises(flex_home, content, match):
    path = _mounts_dir(flex_home) / "mounts.toml"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    with pytest.raises(ValueError, match=match):
        flexmounts.load_manifest("c1")


# ---------------------------------------------------------------------------
# capability and reapply-point surface
# ---------------------------------------------------------------------------


def test_flex_supported_constant_probe_and_missing():
    assert flexmounts.flex_supported(type("M", (), {"FLEX_SUPPORTED": True}))
    assert not flexmounts.flex_supported(type("M", (), {"FLEX_SUPPORTED": False}))
    assert flexmounts.flex_supported(
        type("M", (), {"FLEX_SUPPORTED": staticmethod(lambda: True)})
    )
    assert not flexmounts.flex_supported(type("M", (), {}))


def test_flex_reapply_at_reads_and_defaults():
    assert (
        flexmounts.flex_reapply_at(type("M", (), {"FLEX_REAPPLY_AT": "post-start"}))
        == "post-start"
    )
    assert flexmounts.flex_reapply_at(type("M", (), {})) == "pre-start"
    assert (
        flexmounts.flex_reapply_at(type("M", (), {"FLEX_REAPPLY_AT": "nonsense"}))
        == "pre-start"
    )


# ---------------------------------------------------------------------------
# add: apply-then-record, rollback, deferred, validation
# ---------------------------------------------------------------------------


def test_add_mount_applies_then_records(flex_home, fake_backend, source_dir):
    entry, outcome = flexmounts.add_mount("c1", source_dir)
    assert outcome == "applied"
    assert entry == {"name": "data", "source": str(source_dir), "read_only": False}
    assert fake_backend.added == [
        ("c1", "data", str(source_dir), False, "/home/cauldron/mounts/rw/data")
    ]
    assert flexmounts.load_manifest("c1") == [entry]


def test_add_mount_deferred_is_recorded_and_reported(
    flex_home, fake_backend, source_dir
):
    fake_backend.add_outcome = "deferred"
    entry, outcome = flexmounts.add_mount("c1", source_dir, read_only=True)
    assert outcome == "deferred"
    assert len(flexmounts.load_manifest("c1")) == 1


def test_add_mount_rollback_when_manifest_write_fails(
    flex_home, fake_backend, source_dir, monkeypatch
):
    def boom(container, entries):
        raise OSError("disk on fire")

    monkeypatch.setattr(flexmounts, "save_manifest", boom)
    with pytest.raises(RuntimeError, match="Failed to record"):
        flexmounts.add_mount("c1", source_dir)
    # the live application was reversed, and nothing was recorded
    assert fake_backend.removed == [
        ("c1", "data", False, "/home/cauldron/mounts/rw/data")
    ]
    assert flexmounts.load_manifest("c1") == []


def test_add_mount_no_rollback_when_application_was_deferred(
    flex_home, fake_backend, source_dir, monkeypatch
):
    fake_backend.add_outcome = "deferred"
    monkeypatch.setattr(
        flexmounts, "save_manifest", lambda *a, **k: (_ for _ in ()).throw(OSError)
    )
    with pytest.raises(RuntimeError, match="Failed to record"):
        flexmounts.add_mount("c1", source_dir)
    assert fake_backend.removed == []


def test_add_mount_backend_failure_records_nothing(flex_home, fake_backend, source_dir):
    fake_backend.add_error = "mount exploded"
    with pytest.raises(RuntimeError, match="mount exploded"):
        flexmounts.add_mount("c1", source_dir)
    assert flexmounts.load_manifest("c1") == []


def test_add_mount_rejects_missing_source(flex_home, fake_backend, tmp_path):
    with pytest.raises(FileNotFoundError):
        flexmounts.add_mount("c1", tmp_path / "nope")
    assert fake_backend.added == []


def test_add_mount_rejects_duplicate_within_mode_root(
    flex_home, fake_backend, source_dir
):
    flexmounts.add_mount("c1", source_dir)
    with pytest.raises(ValueError, match="already exists in the rw root"):
        flexmounts.add_mount("c1", source_dir)
    # the same name may exist in the other root
    entry, _ = flexmounts.add_mount("c1", source_dir, read_only=True)
    assert entry["read_only"] is True
    names = [(e["name"], e["read_only"]) for e in flexmounts.load_manifest("c1")]
    assert names == [("data", False), ("data", True)]


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


def test_remove_mount_unmounts_then_forgets(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    entry = flexmounts.remove_mount("c1", "data")
    assert entry["name"] == "data"
    assert fake_backend.removed == [
        ("c1", "data", False, "/home/cauldron/mounts/rw/data")
    ]
    assert flexmounts.load_manifest("c1") == []


def test_remove_unknown_entry_raises(flex_home, fake_backend):
    with pytest.raises(FileNotFoundError):
        flexmounts.remove_mount("c1", "ghost")


def test_remove_ambiguous_name_requires_mode(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    flexmounts.add_mount("c1", source_dir, read_only=True)
    with pytest.raises(ValueError, match="both"):
        flexmounts.remove_mount("c1", "data")
    # selecting a mode works and leaves the other
    flexmounts.remove_mount("c1", "data", read_only=True)
    assert [e["read_only"] for e in flexmounts.load_manifest("c1")] == [False]


def test_remove_backend_failure_keeps_entry(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    fake_backend.remove_error = "busy"
    with pytest.raises(RuntimeError, match="busy"):
        flexmounts.remove_mount("c1", "data")
    assert len(flexmounts.load_manifest("c1")) == 1


# ---------------------------------------------------------------------------
# list: merging manifest with live state and reasons
# ---------------------------------------------------------------------------


def _rows(rows):
    return [(r["name"], r["active"], r["reason"]) for r in rows]


def test_list_empty(flex_home, fake_backend):
    assert flexmounts.list_mounts("c1") == []


def test_list_active_and_inactive(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    assert _rows(flexmounts.list_mounts("c1")) == [("data", False, "not mounted")]
    fake_backend.live = {"data": True}
    assert _rows(flexmounts.list_mounts("c1")) == [("data", True, "")]


def test_list_reason_target_stopped(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    fake_backend.running = False
    fake_backend.live = {"data": True}  # ignored while stopped
    assert _rows(flexmounts.list_mounts("c1")) == [("data", False, "target stopped")]


def test_list_reason_source_missing(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    fake_backend.live = {"data": True}
    os.rmdir(source_dir)
    assert _rows(flexmounts.list_mounts("c1")) == [("data", False, "source missing")]


def test_list_reason_transport_unavailable(flex_home, source_dir):
    backend._current = type("M", (), {"FLEX_SUPPORTED": False})()
    # record an entry without a working backend (write the manifest directly)
    flexmounts.save_manifest(
        "c1", [{"name": "data", "source": str(source_dir), "read_only": False}]
    )
    assert _rows(flexmounts.list_mounts("c1")) == [
        ("data", False, "transport unavailable")
    ]


def test_list_rows_carry_target(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir, read_only=True)
    row = flexmounts.list_mounts("c1")[0]
    assert row["target"] == "/home/cauldron/mounts/ro/data"


# ---------------------------------------------------------------------------
# reapply and cleanup dispatch
# ---------------------------------------------------------------------------


def test_reapply_dispatches_entries_with_warn(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    warnings = []
    flexmounts.reapply("c1", warn=warnings.append)
    assert fake_backend.reapplied == [["data"]]
    assert warnings == []


def test_reapply_warns_on_malformed_manifest(flex_home, fake_backend):
    path = _mounts_dir(flex_home) / "mounts.toml"
    path.parent.mkdir(parents=True)
    path.write_text("garbage [[")
    warnings = []
    flexmounts.reapply("c1", warn=warnings.append)
    assert any("Invalid flex mount manifest" in w for w in warnings)
    assert fake_backend.reapplied == []


def test_reapply_no_entries_skips_backend(flex_home, fake_backend):
    flexmounts.ensure_layout("c1")
    flexmounts.reapply("c1", warn=lambda m: pytest.fail(m))
    assert fake_backend.reapplied == []


def test_reapply_backend_exception_becomes_warning(flex_home, source_dir):
    class Boom(FakeBackend):
        def flex_mount_reapply(self, container, entries, warn):
            raise RuntimeError("transport down")

    fake = Boom()
    backend._current = fake
    flexmounts.save_manifest(
        "c1", [{"name": "data", "source": str(source_dir), "read_only": False}]
    )
    warnings = []
    flexmounts.reapply("c1", warn=warnings.append)
    assert any("transport down" in w for w in warnings)


def test_cleanup_calls_backend_and_removes_dir(flex_home, fake_backend, source_dir):
    flexmounts.add_mount("c1", source_dir)
    root = _mounts_dir(flex_home)
    assert root.exists()
    flexmounts.cleanup("c1", warn=lambda m: pytest.fail(m))
    assert fake_backend.cleanups == [["data"]]
    assert not root.exists()


def test_cleanup_tolerates_malformed_manifest_and_backend_errors(flex_home, source_dir):
    class Boom(FakeBackend):
        def flex_mount_cleanup(self, container, entries):
            raise RuntimeError("nope")

    fake = Boom()
    backend._current = fake
    path = _mounts_dir(flex_home) / "mounts.toml"
    path.parent.mkdir(parents=True)
    path.write_text("garbage [[")
    warnings = []
    flexmounts.cleanup("c1", warn=warnings.append)
    assert not _mounts_dir(flex_home).exists()
    assert any("Invalid flex mount manifest" in w for w in warnings)
    assert fake.cleanups == []


def test_cleanup_missing_flex_dir_is_noop(flex_home, fake_backend):
    flexmounts.cleanup("nobody")
    assert fake_backend.cleanups == []


# ---------------------------------------------------------------------------
# fuse transport dispatch
# ---------------------------------------------------------------------------


class FakeFuse:
    """A recording stand-in for cauldron.flexfuse."""

    def __init__(self):
        self.added = []
        self.removed = []
        self.reapplied = []
        self.cleaned = False
        self.active = True
        self.add_error = None

    def mount_add(self, container, entry, target):
        if self.add_error:
            raise RuntimeError(self.add_error)
        self.added.append((container, entry["name"], entry.get("kind", "dir")))
        rt = backend._current
        if not rt.container_running(container):
            return flexmounts.DEFERRED
        return flexmounts.APPLIED

    def mount_remove(self, container, entry):
        self.removed.append(entry["name"])

    def reapply(self, container, entries, warn):
        self.reapplied.append([e["name"] for e in entries])

    def mount_active(self, container, entry):
        return self.active

    def cleanup(self, container):
        self.cleaned = True


@pytest.fixture
def fake_fuse(monkeypatch):
    import importlib

    importlib.import_module("cauldron.flexfuse")
    fake = FakeFuse()
    monkeypatch.setattr("cauldron.flexfuse", fake)
    return fake


@pytest.fixture
def source_file(tmp_path):
    source = tmp_path / "single.conf"
    source.write_text("a = 1\n")
    return source


def test_add_mount_file_via_native_is_refused(flex_home, fake_backend, source_file):
    with pytest.raises(ValueError) as excinfo:
        flexmounts.add_mount("c1", source_file, via=flexmounts.NATIVE)
    assert "fuse" in str(excinfo.value)


def test_add_mount_missing_source_is_file_not_found(flex_home, fake_backend, tmp_path):
    with pytest.raises(FileNotFoundError):
        flexmounts.add_mount("c1", tmp_path / "nope")


def test_add_mount_file_via_fuse_records_kind(
    flex_home, fake_backend, fake_fuse, source_file
):
    entry, outcome = flexmounts.add_mount(
        "c1", source_file, via=flexmounts.FUSE
    )
    assert outcome == "applied"
    assert entry["kind"] == "file" and entry["via"] == "fuse"
    assert fake_fuse.added == [("c1", "single.conf", "file")]
    assert fake_backend.added == []
    text = flexmounts.manifest_path("c1").read_text()
    assert 'via = "fuse"' in text and 'kind = "file"' in text


def test_add_mount_dir_via_fuse(flex_home, fake_backend, fake_fuse, source_dir):
    entry, outcome = flexmounts.add_mount("c1", source_dir, via=flexmounts.FUSE)
    assert outcome == "applied"
    assert "kind" not in entry and entry["via"] == "fuse"
    assert fake_backend.added == []


def test_add_mount_fuse_deferred_when_stopped(
    flex_home, fake_backend, fake_fuse, source_dir
):
    fake_backend.running = False
    entry, outcome = flexmounts.add_mount("c1", source_dir, via=flexmounts.FUSE)
    assert outcome == "deferred"
    assert fake_fuse.added == [("c1", "data", "dir")]


def test_add_mount_fuse_rollback_on_manifest_failure(
    flex_home, fake_backend, fake_fuse, source_dir, monkeypatch
):
    def boom(container, entries):
        raise OSError("disk full")

    monkeypatch.setattr(flexmounts, "save_manifest", boom)
    with pytest.raises(RuntimeError):
        flexmounts.add_mount("c1", source_dir, via=flexmounts.FUSE)
    assert fake_fuse.removed == ["data"]


def test_remove_mount_fuse_dispatches(
    flex_home, fake_backend, fake_fuse, source_dir
):
    flexmounts.add_mount("c1", source_dir, via=flexmounts.FUSE)
    entry = flexmounts.remove_mount("c1", "data")
    assert entry["via"] == "fuse"
    assert fake_fuse.removed == ["data"]
    assert fake_backend.removed == []


def test_list_mounts_mixed_transports(flex_home, fake_backend, fake_fuse, source_dir, tmp_path):
    native = tmp_path / "native-src"
    native.mkdir()
    flexmounts.add_mount("c1", native)
    flexmounts.add_mount("c1", source_dir, via=flexmounts.FUSE)
    fake_backend.live = {"native-src": True}
    rows = {r["name"]: r for r in flexmounts.list_mounts("c1")}
    assert rows["native-src"]["active"] is True
    assert "via" not in rows["native-src"] or rows["native-src"].get("via") == "native"
    assert rows["data"]["active"] is True
    assert rows["data"]["via"] == "fuse"
    fake_fuse.active = False
    rows = {r["name"]: r for r in flexmounts.list_mounts("c1")}
    assert rows["data"]["active"] is False
    assert rows["data"]["reason"] == "not mounted"


def test_list_mounts_fuse_source_missing(flex_home, fake_backend, fake_fuse, source_file):
    flexmounts.add_mount("c1", source_file, via=flexmounts.FUSE)
    source_file.unlink()
    rows = {r["name"]: r for r in flexmounts.list_mounts("c1")}
    assert rows["single.conf"]["active"] is False
    assert rows["single.conf"]["reason"] == "source missing"


def test_reapply_splits_by_transport(flex_home, fake_backend, fake_fuse, source_dir, tmp_path):
    native = tmp_path / "native-src"
    native.mkdir()
    flexmounts.add_mount("c1", native)
    flexmounts.add_mount("c1", source_dir, via=flexmounts.FUSE)
    warnings_seen = []
    flexmounts.reapply("c1", warn=warnings_seen.append)
    assert fake_backend.reapplied == [["native-src"]]
    assert fake_fuse.reapplied == [["data"]]


def test_cleanup_stops_agent_always(flex_home, fake_backend, fake_fuse, source_dir):
    flexmounts.add_mount("c1", source_dir)
    flexmounts.cleanup("c1", warn=lambda msg: None)
    assert fake_fuse.cleaned is True
