"""Real-smolvm integration tests (slow).

Skipped automatically unless a real ``smolvm`` binary is resolvable and
``/dev/kvm`` is writable for this user; the default suite deselects them
(``-m not slow``). Mirrors ``test_podman_integration.py``: exercise the
wrapper end to end against a real machine instead of asserting exact command
lines. Runs both on a host and inside a cauldron (pytest's ``--basetemp``
sits inside the project, so the host builder and virtiofs see the same
absolute paths).

Run with:

    uv run pytest -m slow tests/test_smolvm_integration.py
"""

import os
import shutil
import socket
import uuid

import pytest

from cauldron import backend, flexfuse, flexmounts, smolvm

BASE_IMAGE = "docker.io/library/debian:trixie-slim"


def _smolvm_binary():
    """Return the resolvable smolvm path, or None if there is no real one."""
    candidate = os.environ.get("CAULDRON_SMOLVM_PATH", "smolvm")
    resolved = shutil.which(candidate) or candidate
    if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
        return resolved
    return None


def _kvm_usable():
    return os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.W_OK)


pytestmark = [
    pytest.mark.slow,
    pytest.mark.integration,
    pytest.mark.skipif(_smolvm_binary() is None, reason="no real smolvm binary found"),
    pytest.mark.skipif(not _kvm_usable(), reason="/dev/kvm is missing or not writable"),
    pytest.mark.skipif(
        shutil.which("go") is None,
        reason="fuse transport builds the vendored agent/client on demand (needs go)",
    ),
]


@pytest.fixture(scope="session")
def project_image(tmp_path_factory):
    """Build a tiny project image once and export its docker-save tar.

    The tar directory is session-local so the real cache is not disturbed.
    """
    previous = os.environ.get("CAULDRON_SMOLTAR_DIR")
    os.environ["CAULDRON_SMOLTAR_DIR"] = str(tmp_path_factory.mktemp("smoltar"))
    project_dir = tmp_path_factory.mktemp("slow-project")
    tag = f"cauldron-slow:{uuid.uuid4().hex[:8]}"
    try:
        result = smolvm.build_project_image(
            tag,
            "1000",
            "1000",
            base_image=BASE_IMAGE,
            project_dir=str(project_dir),
        )
        assert result.returncode == 0, result.stderr
        assert smolvm.image_exists(tag) is True
        yield tag
    finally:
        if previous is None:
            os.environ.pop("CAULDRON_SMOLTAR_DIR", None)
        else:
            os.environ["CAULDRON_SMOLTAR_DIR"] = previous


@pytest.fixture
def machine_name():
    """A unique machine name, force-removed afterwards even on failure."""
    name = f"cauldron-slow-{uuid.uuid4().hex[:8]}"
    yield name
    smolvm.remove_container(name, force=True)


def _owner_ids(path):
    """Return the temp dir owner's (uid, gid) as strings (keep-id mapping)."""
    st = os.stat(path)
    return str(st.st_uid), str(st.st_gid)


def test_machine_roundtrip(project_image, machine_name, tmp_path):
    uid, gid = _owner_ids(tmp_path)
    result = smolvm.run_container(
        name=machine_name,
        image=project_image,
        workdir=str(tmp_path),
        project_dir=str(tmp_path),
        uid=uid,
        gid=gid,
    )
    assert result.returncode == 0, result.stderr
    # machine ls parsing agrees the machine exists and is running
    assert smolvm.container_exists(machine_name) is True
    assert smolvm.container_running(machine_name) is True

    # exec runs as the keep-id user inside the mounted project dir
    assert smolvm.exec_check(machine_name, ["true"]) is True
    whoami = smolvm.exec_capture(machine_name, ["id"])
    assert f"uid={uid}" in whoami

    # stop, status reflects it, restart, then remove
    assert smolvm.stop_container(machine_name) is True
    assert smolvm.container_running(machine_name) is False
    assert smolvm.start_container(machine_name).returncode == 0
    assert smolvm.container_running(machine_name) is True
    # removing a running machine needs force (shared Podman contract)
    assert smolvm.remove_container(machine_name, force=True) is True
    assert smolvm.container_exists(machine_name) is False


def test_port_conflict_error_shape(project_image, machine_name, tmp_path):
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        uid, gid = _owner_ids(tmp_path)
        result = smolvm.run_container(
            name=machine_name,
            image=project_image,
            workdir=str(tmp_path),
            project_dir=str(tmp_path),
            uid=uid,
            gid=gid,
            ports=[f"{port}:3000"],
        )
        assert result.returncode != 0
        stderr = result.stderr or ""
        assert smolvm.is_port_in_use_error(stderr) is True
        # the host port, not the guest port the message also mentions
        assert smolvm.port_from_error(stderr) == port
    finally:
        holder.close()


def test_fuse_transport_roundtrip(project_image, machine_name, tmp_path, monkeypatch):
    """Integrated fuse transport on a real machine.

    Drives cauldron's own flexmounts/flexfuse/smolvm hooks (no fakes): the
    host 9P agent serves the manifest, the injected client mounts it in-guest
    with ``allow_other``, and the keep-id workload user reaches each export
    through its symlink. Covers a read/write directory (with write-back to the
    host), a read-only directory (server-side ``EROFS``), a single file (the
    capability the native transport lacks), and live add/remove without a
    remount.
    """
    # Short, isolated data home: the agent socket is
    # <XDG_DATA_HOME>/cauldron/flex-mounts/<container>/agent/agent.sock and
    # AF_UNIX paths cap at 108 bytes.
    data_home = f"/tmp/cfi-{uuid.uuid4().hex[:6]}"
    monkeypatch.setenv("XDG_DATA_HOME", data_home)
    # flexmounts dispatches through the active backend; drive the smolvm hooks.
    monkeypatch.setattr(backend, "_current", smolvm)

    src = tmp_path / "exp"
    src.mkdir()
    (src / "hello.txt").write_text("rw-marker")
    ro_src = tmp_path / "roexp"
    ro_src.mkdir()
    (ro_src / "secret.txt").write_text("readonly-marker")
    single = tmp_path / "conf.toml"
    single.write_text("key = 1\n")

    uid, gid = _owner_ids(tmp_path)
    result = smolvm.run_container(
        name=machine_name,
        image=project_image,
        workdir=str(tmp_path),
        project_dir=str(tmp_path),
        uid=uid,
        gid=gid,
        mounts=smolvm.flex_fuse_mounts(machine_name),
    )
    assert result.returncode == 0, result.stderr
    assert smolvm.container_running(machine_name) is True

    try:
        # read/write directory export, read by the keep-id workload user
        entry, outcome = flexmounts.add_mount(machine_name, str(src), via="fuse")
        assert outcome == flexmounts.APPLIED
        assert flexfuse.agent_alive(machine_name) is True
        link = f"{flexmounts.MOUNTS_BASE}/rw/{entry['name']}"
        assert "rw-marker" in smolvm.exec_capture(
            machine_name, ["cat", f"{link}/hello.txt"]
        )
        # writes propagate back to the host through the rw export
        assert (
            smolvm.exec_check(
                machine_name, ["sh", "-c", f"echo from-guest > {link}/new.txt"]
            )
            is True
        )
        assert (src / "new.txt").read_text() == "from-guest\n"

        # read-only export rejects writes at the agent (EROFS), not just the client
        ro_entry, _ = flexmounts.add_mount(
            machine_name, str(ro_src), read_only=True, via="fuse"
        )
        ro_link = f"{flexmounts.MOUNTS_BASE}/ro/{ro_entry['name']}"
        assert "readonly-marker" in smolvm.exec_capture(
            machine_name, ["cat", f"{ro_link}/secret.txt"]
        )
        assert (
            smolvm.exec_check(
                machine_name, ["sh", "-c", f"echo nope > {ro_link}/w.txt"]
            )
            is False
        )

        # single-file export (the native transport cannot do this)
        file_entry, _ = flexmounts.add_mount(machine_name, str(single), via="fuse")
        file_link = f"{flexmounts.MOUNTS_BASE}/rw/{file_entry['name']}"
        assert "key = 1" in smolvm.exec_capture(machine_name, ["cat", file_link])

        # live remove drops the guest symlink without remounting the others
        flexmounts.remove_mount(machine_name, file_entry["name"])
        assert smolvm.exec_capture(machine_name, ["test", "-e", file_link]) is None
        # the surviving exports are still served through the one fuse mount
        assert "rw-marker" in smolvm.exec_capture(
            machine_name, ["cat", f"{link}/hello.txt"]
        )
    finally:
        flexfuse.stop_agent(machine_name)
        shutil.rmtree(data_home, ignore_errors=True)
