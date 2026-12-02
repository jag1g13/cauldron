"""Behaviour tests that run against a real Podman service.

These are skipped automatically when no Podman is reachable (see
``podman_service`` in ``conftest.py``). They exercise the wrapper end to end
instead of asserting the exact command line.
"""

import os
import shlex
import shutil
import time
import uuid

import pytest

from cauldron import backend, flexfuse, flexmounts, podman

pytestmark = pytest.mark.integration


def _has_go():
    from shutil import which

    return which("go") is not None


def _owner_ids(path):
    """Return the temp dir owner's ``(uid, gid)`` as strings.

    Deriving the IDs from the temp directory's owner (rather than a hardcoded
    1000) lets the live tests run on hosts where the test user is not
    uid/gid 1000: ``--userns keep-id`` maps the container user onto the host
    user that owns the mounted temp directory.
    """
    st = os.stat(path)
    return str(st.st_uid), str(st.st_gid)


def test_version_reports_success(podman_service):
    assert podman.version() is True


def test_image_lifecycle(fast_image, scratch):
    assert podman.image_exists(fast_image) is True
    assert podman.image_id(fast_image)
    assert isinstance(podman.image_env(fast_image), dict)

    target = scratch.image("tagged")
    assert podman.tag(fast_image, target) is True
    assert podman.image_exists(target) is True


def test_image_env_reads_config_and_handles_missing(base_image):
    # A real image's JSON env config is parsed into a dict...
    assert podman.image_env(base_image).get("PATH")
    # ...and inspecting a missing image fails, which must read as empty.
    assert podman.image_id("cauldron-no-such-image:latest") is None
    assert podman.image_env("cauldron-no-such-image:latest") == {}


def test_pull_returns_false_for_missing_image(podman_service, scratch):
    missing = "docker.io/library/cauldron-does-not-exist:latest"
    assert podman.pull(missing) is False


def test_build_image(fast_image, scratch, tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(f"FROM {fast_image}\nRUN echo cauldron-build-ok\n")
    tag = scratch.image("built")

    assert podman.build_image(tag, dockerfile, tmp_path).returncode == 0
    assert podman.image_exists(tag) is True


def test_build_project_image(base_image, scratch):
    tag = scratch.image("project")
    assert podman.build_project_image(tag, "1000", "1000", base_image=base_image)
    assert podman.image_exists(tag) is True


def test_container_lifecycle(base_image, scratch, tmp_path):
    name = scratch.container()
    uid, gid = _owner_ids(tmp_path)
    assert (
        podman.run_container(
            name=name,
            image=base_image,
            workdir=str(tmp_path),
            project_dir=str(tmp_path),
            uid=uid,
            gid=gid,
        ).returncode
        == 0
    )

    assert podman.container_exists(name) is True
    assert podman.container_id(name)
    assert podman.container_running(name) is True

    assert podman.stop_container(name) is True
    assert podman.container_running(name) is False

    assert podman.start_container(name).returncode == 0
    assert podman.container_running(name) is True

    assert podman.restart_container(name).returncode == 0
    assert podman.container_running(name) is True

    assert podman.remove_container(name, force=True) is True
    assert podman.container_exists(name) is False
    # Inspecting a removed container fails, which must read as absent.
    assert podman.container_running(name) is False
    assert podman.container_id(name) is None


def test_list_containers_includes_labelled_container(base_image, scratch, tmp_path):
    name = scratch.container()
    uid, gid = _owner_ids(tmp_path)
    podman.run_container(
        name=name,
        image=base_image,
        workdir=str(tmp_path),
        project_dir=str(tmp_path),
        uid=uid,
        gid=gid,
    )

    containers = podman.list_containers(all_containers=True)
    match = next((c for c in containers if c["name"] == name), None)
    assert match is not None
    assert match["project_dir"] == str(tmp_path)


def test_exec_helpers(base_image, scratch, tmp_path):
    name = scratch.container()
    uid, gid = _owner_ids(tmp_path)
    podman.run_container(
        name=name,
        image=base_image,
        workdir=str(tmp_path),
        project_dir=str(tmp_path),
        uid=uid,
        gid=gid,
    )

    assert podman.exec_check(name, ["true"]) is True
    assert podman.exec_check(name, ["false"]) is False
    assert podman.exec_capture(name, ["echo", "cauldron"]) == "cauldron"
    assert podman.exec_with_stdin(name, ["cat"], "hello") is True
    assert podman.exec_hook_in_container(name, "true") == 0
    assert podman.exec_hook_in_container(name, "false") == 1
    assert podman.container_shell(name)


def test_run_container_applies_environment(base_image, scratch, tmp_path):
    name = scratch.container()
    uid, gid = _owner_ids(tmp_path)
    podman.run_container(
        name=name,
        image=base_image,
        workdir=str(tmp_path),
        project_dir=str(tmp_path),
        uid=uid,
        gid=gid,
        env={"CAULDRON_TEST_VALUE": "hello"},
    )

    assert podman.exec_capture(name, ["printenv", "CAULDRON_TEST_VALUE"]) == "hello"


@pytest.mark.slow
@pytest.mark.skipif(
    not _has_go(), reason="fuse transport builds the agent/client (needs go)"
)
def test_fuse_transport_roundtrip(base_image, scratch, tmp_path, monkeypatch):
    """Integrated fuse transport on a real rootless container.

    Drives cauldron's own flexmounts/flexfuse/podman hooks (no fakes): the
    host 9P agent serves the manifest over the bound flex dir, the injected
    client mounts it in-container with ``allow_other``, and the keep-id
    workload user reaches each export through its symlink. Covers a read/write
    directory (write-back to host), a read-only directory (server-side
    ``EROFS``), a single file, and live add/remove without a remount.
    """
    data_home = f"/tmp/cfi-{uuid.uuid4().hex[:6]}"
    monkeypatch.setenv("XDG_DATA_HOME", data_home)
    monkeypatch.setattr(backend, "_current", podman)

    src = tmp_path / "exp"
    src.mkdir()
    (src / "hello.txt").write_text("rw-marker")
    ro_src = tmp_path / "roexp"
    ro_src.mkdir()
    (ro_src / "secret.txt").write_text("readonly-marker")
    single = tmp_path / "conf.toml"
    single.write_text("key = 1\n")

    name = scratch.container()
    uid, gid = _owner_ids(tmp_path)
    result = podman.run_container(
        name=name,
        image=base_image,
        workdir=str(tmp_path),
        project_dir=str(tmp_path),
        uid=uid,
        gid=gid,
        mounts=podman.flex_root_mounts(name) + podman.flex_fuse_mounts(name),
        devices=podman.flex_fuse_devices(),
        cap_add=podman.flex_fuse_capabilities(),
    )
    assert result.returncode == 0, result.stderr

    try:
        entry, outcome = flexmounts.add_mount(name, str(src), via="fuse")
        assert outcome == flexmounts.APPLIED
        assert flexfuse.agent_alive(name) is True
        link = f"{flexmounts.MOUNTS_BASE}/rw/{entry['name']}"
        assert "rw-marker" in podman.exec_capture(name, ["cat", f"{link}/hello.txt"])
        assert (
            podman.exec_check(name, ["sh", "-c", f"echo from-guest > {link}/new.txt"])
            is True
        )
        assert (src / "new.txt").read_text() == "from-guest\n"

        ro_entry, _ = flexmounts.add_mount(
            name, str(ro_src), read_only=True, via="fuse"
        )
        ro_link = f"{flexmounts.MOUNTS_BASE}/ro/{ro_entry['name']}"
        assert "readonly-marker" in podman.exec_capture(
            name, ["cat", f"{ro_link}/secret.txt"]
        )
        assert (
            podman.exec_check(name, ["sh", "-c", f"echo nope > {ro_link}/w.txt"])
            is False
        )

        file_entry, _ = flexmounts.add_mount(name, str(single), via="fuse")
        file_link = f"{flexmounts.MOUNTS_BASE}/rw/{file_entry['name']}"
        assert "key = 1" in podman.exec_capture(name, ["cat", file_link])

        # --- vendored-client regression coverage (real agent + client) -------
        # Non-ASCII name must survive the 9P walk verbatim (byte/string
        # re-encoding bug turned "café.txt" into "cafÃ©.txt").
        na = "café.txt"
        na_link = os.path.join(link, na)
        assert (
            podman.exec_check(name, ["sh", "-c", f"printf hi > {shlex.quote(na_link)}"])
            is True
        )
        assert na in os.listdir(src)
        assert (src / na).read_text() == "hi"
        assert podman.exec_capture(name, ["cat", na_link]) == "hi"

        # rmdir needs AT_REMOVEDIR: an empty dir must remove; a non-empty one
        # must fail (not be silently unlinked as a file).
        sub = os.path.join(link, "sub")
        assert (
            podman.exec_check(
                name,
                [
                    "sh",
                    "-c",
                    f"mkdir -p {shlex.quote(sub)} && printf x > "
                    f"{shlex.quote(os.path.join(sub, 'f.txt'))}",
                ],
            )
            is True
        )
        assert (src / "sub" / "f.txt").read_text() == "x"
        assert podman.exec_check(name, ["sh", "-c", f"rmdir {shlex.quote(sub)}"]) is (
            False  # not empty yet
        )
        assert (
            podman.exec_check(
                name,
                [
                    "sh",
                    "-c",
                    f"rm {shlex.quote(os.path.join(sub, 'f.txt'))} && "
                    f"rmdir {shlex.quote(sub)}",
                ],
            )
            is True
        )
        assert not (src / "sub").exists()

        # rename must leave the inode reachable at the NEW path through the
        # mount (cached-path staleness would walk the old host path and fail).
        a_link = os.path.join(link, "a.txt")
        b_link = os.path.join(link, "b.txt")
        assert (
            podman.exec_check(name, ["sh", "-c", f"printf R > {shlex.quote(a_link)}"])
            is True
        )
        assert (
            podman.exec_check(
                name, ["sh", "-c", f"mv {shlex.quote(a_link)} {shlex.quote(b_link)}"]
            )
            is True
        )
        assert (src / "b.txt").read_text() == "R"
        assert not (src / "a.txt").exists()
        assert podman.exec_capture(name, ["cat", b_link]) == "R"

        # touch -m changes only mtime; atime must be preserved (the shared
        # times path used to clobber the unrequested timestamp with "now").
        mt_link = os.path.join(link, "mt.txt")
        assert (
            podman.exec_check(name, ["sh", "-c", f"printf t > {shlex.quote(mt_link)}"])
            is True
        )
        podman.exec_check(
            name, ["sh", "-c", f"touch -a -t 200101010101 {shlex.quote(mt_link)}"]
        )
        podman.exec_check(
            name, ["sh", "-c", f"touch -m -t 200501010101 {shlex.quote(mt_link)}"]
        )
        mt_stat = (src / "mt.txt").stat()
        assert time.gmtime(mt_stat.st_atime).tm_year == 2001
        assert time.gmtime(mt_stat.st_mtime).tm_year == 2005

        flexmounts.remove_mount(name, file_entry["name"])
        assert podman.exec_capture(name, ["test", "-e", file_link]) is None
        assert "rw-marker" in podman.exec_capture(name, ["cat", f"{link}/hello.txt"])
    finally:
        flexfuse.stop_agent(name)
        shutil.rmtree(data_home, ignore_errors=True)
