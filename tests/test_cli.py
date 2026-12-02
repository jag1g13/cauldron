"""CLI tests driven through the recording fake podman executable.

Running the whole CLI against the fake exercises the real command construction
and control flow without in-process mocks of ``cauldron.podman``. Tests that
need a live engine live in ``test_cli_integration.py``.
"""

import json
import os
import subprocess
from contextlib import ExitStack
from unittest.mock import patch

from click.testing import CliRunner

from cauldron import flexmounts
from cauldron import podman as podman_module
from cauldron import podman_remote
from cauldron import smolvm as smolvm_module
from cauldron import ssh
from cauldron.cli import _tty_flags, cli


def invoke(args):
    return CliRunner().invoke(cli, args)


def containers_exist(fake, returncode=0):
    fake.respond(["container", "exists"], returncode=returncode)


def container_is_running(fake, running=True):
    fake.respond(
        ["container", "inspect", "-f", "{{.State.Running}}"],
        stdout="true\n" if running else "false\n",
    )


def container_mounts_are(fake, mounts):
    fake.respond(
        ["container", "inspect", "-f", "{{json .Mounts}}"],
        stdout=json.dumps(mounts) + "\n",
    )


def build_calls(fake):
    return [call for call in fake.calls() if call and call[0] == "build"]


def _ok():
    """A successful build result (CompletedProcess with returncode 0)."""
    return subprocess.CompletedProcess(args=[], returncode=0)


def _failed(stderr):
    """A failed build result (CompletedProcess with returncode 1)."""
    return subprocess.CompletedProcess(args=[], returncode=1, stderr=stderr)


TEMPLATE_STDERR = (
    "Error: error creating build container: error preparing image configuration: "
    "error converting image ... Unknown media type during manifest conversion: "
    '"application/vnd.devcontainers.layer.v1+tar"'
)
TEMPLATE_REF = "ghcr.io/devcontainers/templates/typescript-node:5.0.0"
MCR_REF = "mcr.microsoft.com/devcontainers/typescript-node:5.0-24"


def _write_template_project(tmp_path):
    """Create a project dir with a template base_image and a Dockerfile."""
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        f'[container]\nbase_image = "{TEMPLATE_REF}"\n'
    )
    (cauldron_dir / "Dockerfile").write_text(
        "ARG CAULDRON_BASE\nFROM ${CAULDRON_BASE}\nRUN echo hi\n"
    )


def _common_up_patches(tmp_path):
    """Return context managers patching the non-build up() dependencies."""
    return (
        patch("cauldron.podman.container_exists", return_value=False),
        patch("cauldron.podman.image_exists", return_value=False),
        patch("cauldron.podman.ensure_base_image", return_value=True),
        patch(
            "cauldron.podman.run_container",
            return_value=subprocess.CompletedProcess(args=[], returncode=0),
        ),
        patch("cauldron.podman.container_running", return_value=True),
        patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
        patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
    )


def _invoke_up(
    tmp_path,
    build_image_patch=None,
    build_project_patch=None,
    resolve=None,
    args=None,
    input=None,
):
    """Run `cauldron up --build` with standard patches and return the result."""
    with ExitStack() as stack:
        for p in _common_up_patches(tmp_path):
            stack.enter_context(p)
        if build_image_patch is not None:
            stack.enter_context(build_image_patch)
        if build_project_patch is not None:
            stack.enter_context(build_project_patch)
        if resolve is not None:
            stack.enter_context(resolve)
        runner = CliRunner()
        return runner.invoke(cli, args or ["up", "--build"], input=input)


def test_up_recovers_template_base_intermediate(tmp_path):
    _write_template_project(tmp_path)

    calls = {"n": 0}

    def build_side_effect(*a, **k):
        calls["n"] += 1
        return _failed(TEMPLATE_STDERR) if calls["n"] == 1 else _ok()

    result = _invoke_up(
        tmp_path,
        build_image_patch=patch(
            "cauldron.podman.build_image", side_effect=build_side_effect
        ),
        build_project_patch=patch(
            "cauldron.podman.build_project_image", return_value=_ok()
        ),
        resolve=patch("cauldron.devcontainers.resolve_mcr_image", return_value=MCR_REF),
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert "Suggested replacement" in result.output
    assert "Updated base_image" in result.output
    assert calls["n"] == 2
    content = (tmp_path / ".cauldron" / "cauldron.toml").read_text()
    assert MCR_REF in content
    assert TEMPLATE_REF not in content


def test_up_recovers_template_base_without_dockerfile(tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        f'[container]\nbase_image = "{TEMPLATE_REF}"\n'
    )

    calls = {"n": 0}

    def build_side_effect(*a, **k):
        calls["n"] += 1
        return _failed(TEMPLATE_STDERR) if calls["n"] == 1 else _ok()

    result = _invoke_up(
        tmp_path,
        build_project_patch=patch(
            "cauldron.podman.build_project_image", side_effect=build_side_effect
        ),
        resolve=patch("cauldron.devcontainers.resolve_mcr_image", return_value=MCR_REF),
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert "Updated base_image" in result.output
    assert calls["n"] == 2
    content = (tmp_path / ".cauldron" / "cauldron.toml").read_text()
    assert MCR_REF in content


def test_up_template_recovery_declined(tmp_path):
    _write_template_project(tmp_path)

    result = _invoke_up(
        tmp_path,
        build_image_patch=patch(
            "cauldron.podman.build_image", return_value=_failed(TEMPLATE_STDERR)
        ),
        build_project_patch=patch(
            "cauldron.podman.build_project_image", return_value=_ok()
        ),
        resolve=patch("cauldron.devcontainers.resolve_mcr_image", return_value=MCR_REF),
        input="n\n",
    )

    assert result.exit_code != 0
    assert "Failed to build intermediate image" in result.output
    content = (tmp_path / ".cauldron" / "cauldron.toml").read_text()
    assert TEMPLATE_REF in content
    assert MCR_REF not in content


def test_up_template_recovery_no_suggestion(tmp_path):
    _write_template_project(tmp_path)

    result = _invoke_up(
        tmp_path,
        build_image_patch=patch(
            "cauldron.podman.build_image", return_value=_failed(TEMPLATE_STDERR)
        ),
        build_project_patch=patch(
            "cauldron.podman.build_project_image", return_value=_ok()
        ),
        resolve=patch("cauldron.devcontainers.resolve_mcr_image", return_value=None),
        input="y\n",
    )

    assert result.exit_code != 0
    assert "Could not verify" in result.output
    assert "Failed to build intermediate image" in result.output
    content = (tmp_path / ".cauldron" / "cauldron.toml").read_text()
    assert TEMPLATE_REF in content


def test_up_non_template_build_failure_is_not_recovered(tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "Dockerfile").write_text(
        "ARG CAULDRON_BASE\nFROM ${CAULDRON_BASE}\nRUN echo hi\n"
    )
    # No base_image in config -> default Debian base (not a template).

    result = _invoke_up(
        tmp_path,
        build_image_patch=patch(
            "cauldron.podman.build_image",
            return_value=_failed("Error: something else went wrong"),
        ),
        build_project_patch=patch(
            "cauldron.podman.build_project_image", return_value=_ok()
        ),
        input="y\n",
    )

    assert result.exit_code != 0
    assert "Failed to build intermediate image" in result.output
    assert "Suggested replacement" not in result.output
    assert "something else went wrong" in result.output


def test_cli_without_command_prints_help():
    result = invoke([])
    assert result.exit_code == 0
    assert "Commands:" in result.output
    assert "check" in result.output


def test_verbose_flag_enables_podman_verbose():
    import cauldron.podman as podman_module

    result = invoke(["--verbose"])
    assert result.exit_code == 0
    assert podman_module._verbose is True


def test_check_succeeds_when_all_steps_pass(fake_podman):
    result = invoke(["check"])
    assert result.exit_code == 0
    assert "All checks passed." in result.output


def test_check_fails_when_podman_not_installed(fake_podman):
    fake_podman.respond(["version"], returncode=1)
    result = invoke(["check"])
    assert result.exit_code != 0
    assert "Check failed: podman is installed" in result.output


def test_check_skips_socket_check_when_disabled(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    result = invoke(["check"])
    assert result.exit_code == 0
    assert "host Podman socket" not in result.output


def test_check_reports_not_running_in_cauldron(fake_podman, monkeypatch):
    with patch("cauldron.podman_remote.running_in_remote", return_value=False):
        result = invoke(["check"])
    assert result.exit_code == 0
    assert "Not running inside a cauldron." in result.output


def test_check_reports_running_in_cauldron(fake_podman, monkeypatch):
    with patch("cauldron.podman_remote.running_in_remote", return_value=True):
        result = invoke(["check"])
    assert result.exit_code == 0
    assert "Running inside an existing cauldron" in result.output


def test_check_reports_socket_when_available(fake_podman, monkeypatch, tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text("[container]\npodman_socket = true\n")
    monkeypatch.chdir(tmp_path)

    with (
        patch("cauldron.podman_remote.running_in_remote", return_value=False),
        patch(
            "cauldron.podman_remote.ensure_socket",
            return_value="/run/user/1000/podman/podman.sock",
        ),
    ):
        result = invoke(["check"])

    assert result.exit_code == 0
    assert "Checking host Podman socket... ok" in result.output
    assert "All checks passed." in result.output


def test_check_warns_but_passes_when_socket_unavailable(
    fake_podman, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text("[container]\npodman_socket = true\n")
    monkeypatch.chdir(tmp_path)

    with (
        patch("cauldron.podman_remote.running_in_remote", return_value=False),
        patch(
            "cauldron.podman_remote.ensure_socket",
            side_effect=podman_remote.RemoteError("no socket"),
        ),
    ):
        result = invoke(["check"])

    assert result.exit_code == 0
    assert "Checking host Podman socket... unavailable" in result.output
    assert "warning: no socket" in result.output
    assert "All checks passed." in result.output


def test_check_verifies_kvm_access_for_smolvm_backend(
    fake_smolvm, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text('[backend]\ntype = "smolvm"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("cauldron.smolvm.KVM_DEVICE", "/dev/null")
    monkeypatch.setattr("cauldron.smolvm.ensure_base_image", lambda base=None: True)
    monkeypatch.setattr("cauldron.smolvm.run_test_container", lambda base=None: True)

    result = invoke(["check"])

    assert result.exit_code == 0
    assert "Checking KVM device is available and writable... ok" in result.output
    assert "All checks passed." in result.output


def test_invalid_backend_type_is_a_clean_error(tmp_path, monkeypatch):
    # A typo'd backend type must surface as a clean configuration error, not an
    # uncaught traceback out of the group callback.
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text('[backend]\ntype = "smolvmx"\n')
    monkeypatch.chdir(tmp_path)

    result = invoke([])

    assert result.exit_code != 0
    assert "Unknown backend type" in result.output
    assert "smolvmx" in result.output
    assert "Traceback" not in result.output


def test_check_reports_kvm_permission_hint_for_smolvm_backend(
    fake_smolvm, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text('[backend]\ntype = "smolvm"\n')
    monkeypatch.chdir(tmp_path)
    device = tmp_path / "kvm"
    device.write_text("")
    monkeypatch.setattr("cauldron.smolvm.KVM_DEVICE", str(device))
    monkeypatch.setattr("cauldron.smolvm._path_writable", lambda path: False)
    monkeypatch.setattr("cauldron.smolvm.ensure_base_image", lambda base=None: True)

    result = invoke(["check"])

    assert result.exit_code != 0
    assert "Checking KVM device is available and writable... failed" in result.output
    assert f"sudo setfacl -m u:{os.getuid()}:rw {device}" in result.output


def test_up_rejects_conflicting_build_flags():
    result = invoke(["up", "--build", "--no-build"])
    assert result.exit_code != 0
    assert "cannot be used together" in result.output


def test_up_restarts_existing_running_container(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert "Restarting container" in result.output
    assert any(call[0] == "restart" for call in fake_podman.calls())


def _ps_json(entries):
    """Render a podman ps JSON list from ``(name, host_port)`` entries."""
    import json as _json

    return _json.dumps(
        [
            {
                "Names": [name],
                "Image": f"{name}:latest",
                "State": "running",
                "Ports": [
                    {
                        "host_ip": "0.0.0.0",
                        "host_port": port,
                        "container_port": port,
                        "protocol": "tcp",
                    }
                ],
            }
            for name, port in entries
        ]
    )


PORT_BIND_STDERR = (
    "Error: rootlessport listen tcp 0.0.0.0:8000: bind: address already in use"
)


def test_up_restart_reports_cauldron_port_owner(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(["restart"], returncode=1, stderr=PORT_BIND_STDERR)
    fake_podman.respond(["ps"], stdout=_ps_json([("cauldron-cauldron", 8000)]))

    result = invoke(["up"])

    assert result.exit_code != 0
    assert "Failed to restart container" in result.output
    assert (
        "Port 8000 is already in use by cauldron container cauldron-cauldron"
        in result.output
    )


def test_up_restart_reports_port_in_use_by_non_cauldron(
    fake_podman, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(["restart"], returncode=1, stderr=PORT_BIND_STDERR)
    fake_podman.respond(["ps"], stdout=_ps_json([("cauldron-solar", 8501)]))

    result = invoke(["up"])

    assert result.exit_code != 0
    assert "Port 8000 is already in use" in result.output
    assert "no cauldron container holds it" in result.output


def test_up_restart_no_hint_for_non_port_failure(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(
        ["restart"], returncode=1, stderr="Error: failed to talk to pid 1"
    )

    result = invoke(["up"])

    assert result.exit_code != 0
    assert "Failed to restart container" in result.output
    assert "address already in use" not in result.output
    assert "Port " not in result.output


def test_up_run_reports_cauldron_port_owner(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    fake_podman.respond(["run"], returncode=1, stderr=PORT_BIND_STDERR)
    fake_podman.respond(["ps"], stdout=_ps_json([("cauldron-cauldron", 8000)]))

    result = invoke(["up"])

    assert result.exit_code != 0
    assert "Failed to start container" in result.output
    assert (
        "Port 8000 is already in use by cauldron container cauldron-cauldron"
        in result.output
    )


def test_exec_start_reports_cauldron_port_owner(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(
        ["container", "inspect", "-f", "{{.State.Running}}"],
        stdout="false\n",
        times=1,
    )
    fake_podman.respond(["start"], returncode=1, stderr=PORT_BIND_STDERR)
    fake_podman.respond(["ps"], stdout=_ps_json([("cauldron-cauldron", 8000)]))

    result = invoke(["exec", "pwd"])

    assert result.exit_code != 0
    assert "Failed to start container" in result.output
    assert (
        "Port 8000 is already in use by cauldron container cauldron-cauldron"
        in result.output
    )


def test_up_build_rebuilds_and_replaces_existing_container(
    fake_podman, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["up", "--build"])

    assert result.exit_code == 0
    assert "Stopping and removing" in result.output
    calls = fake_podman.calls()
    assert any(call[0] == "stop" for call in calls)
    assert any(call[0] == "rm" for call in calls)
    assert build_calls(fake_podman)
    assert any(call[0] == "run" for call in calls)


def test_up_no_build_fails_when_image_missing(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)

    result = invoke(["up", "--no-build"])

    assert result.exit_code != 0
    assert "missing" in result.output


def test_up_builds_and_starts_container_when_image_missing(
    fake_podman, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert "is running" in result.output
    assert build_calls(fake_podman)
    assert any(call[0] == "run" for call in fake_podman.calls())


def test_up_uses_configured_base_image(fake_podman, monkeypatch, tmp_path):
    (tmp_path / ".cauldron").mkdir()
    (tmp_path / ".cauldron" / "cauldron.toml").write_text(
        '[container]\nbase_image = "astral/uv:python3.14-trixie"\n'
    )
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert any(
        "CAULDRON_BASE=astral/uv:python3.14-trixie" in call
        for call in fake_podman.calls()
    )


def test_up_skips_build_when_image_exists(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert build_calls(fake_podman) == []


def test_up_sets_up_remote_ssh(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    with patch("cauldron.ssh.ensure_remote_ssh") as mock_ssh:
        result = invoke(["up"])

    assert result.exit_code == 0
    mock_ssh.assert_called_once()
    assert mock_ssh.call_args.args[0].startswith("cauldron-")


def test_up_succeeds_when_remote_ssh_fails(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    with patch("cauldron.ssh.ensure_remote_ssh", side_effect=ssh.SSHError("boom")):
        result = invoke(["up"])

    assert result.exit_code == 0
    assert "Remote-SSH setup skipped" in result.output


def test_up_builds_intermediate_when_dockerfile_exists(
    fake_podman, monkeypatch, tmp_path
):
    dockerfile = tmp_path / ".cauldron" / "Dockerfile"
    dockerfile.parent.mkdir()
    dockerfile.write_text("ARG CAULDRON_BASE\nFROM ${CAULDRON_BASE}\nRUN echo hi\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)
    container_is_running(fake_podman)

    result = invoke(["up", "--build"])

    assert result.exit_code == 0
    builds = build_calls(fake_podman)
    assert len(builds) == 2
    assert any(any("-intermediate:latest" in arg for arg in call) for call in builds)


def test_stop_fails_when_container_missing(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)

    result = invoke(["stop"])

    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_stop_stops_container(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)

    result = invoke(["stop"])

    assert result.exit_code == 0
    assert "stopped" in result.output
    assert any(call[0] == "stop" for call in fake_podman.calls())


def test_rm_fails_when_container_missing(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)

    result = invoke(["rm"])

    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_rm_fails_when_container_running_without_force(
    fake_podman, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["rm"])

    assert result.exit_code != 0
    assert "is running" in result.output


def test_rm_force_removes(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["rm", "--force"])

    assert result.exit_code == 0
    assert "removed" in result.output
    rm_calls = [call for call in fake_podman.calls() if call[0] == "rm"]
    assert rm_calls and "-f" in rm_calls[0]


def test_ps_shows_no_containers_message(fake_podman):
    fake_podman.respond(["ps"], stdout="[]")

    result = invoke(["ps"])

    assert result.exit_code == 0
    assert "No Cauldron containers" in result.output


def test_ps_lists_containers(fake_podman):
    fake_podman.respond(
        ["ps"],
        stdout=(
            '[{"Names": ["cauldron-foo"], "Image": "cauldron-foo:latest", '
            '"State": "running", '
            '"Ports": [{"host_ip": "0.0.0.0", "host_port": 2222, '
            '"container_port": 22, "protocol": "tcp"}], '
            '"Labels": {"cauldron.project_dir": "/home/deck/projects/foo"}}]'
        ),
    )

    result = invoke(["ps"])

    assert result.exit_code == 0
    assert "cauldron-foo" in result.output
    assert "0.0.0.0:2222->22/tcp" in result.output
    assert "/home/deck/projects/foo" in result.output


def test_ps_shows_placeholder_for_containers_without_ports(fake_podman):
    fake_podman.respond(
        ["ps"],
        stdout=(
            '[{"Names": ["cauldron-foo"], "Image": "cauldron-foo:latest", '
            '"State": "running", '
            '"Labels": {"cauldron.project_dir": "/home/deck/projects/foo"}}]'
        ),
    )

    result = invoke(["ps"])

    assert result.exit_code == 0
    assert "PORTS" in result.output.splitlines()[0]
    assert "-" in result.output


def test_tty_flags_detects_interactive_terminal():
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
    ):
        assert _tty_flags() == (True, True)


def test_tty_flags_detects_non_interactive():
    with (
        patch("sys.stdin.isatty", return_value=False),
        patch("sys.stdout.isatty", return_value=False),
    ):
        assert _tty_flags() == (False, False)


def test_exec_runs_command_in_running_container(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["exec", "ls", "-la"])

    assert result.exit_code == 0
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert exec_calls[-1][-2:] == ["ls", "-la"]


def test_exec_options_enable_interactive_without_tty(
    fake_podman, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["exec", "--interactive", "--no-tty", "opencode", "acp"])

    assert result.exit_code == 0
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert "-i" in exec_calls[-1]
    assert "-t" not in exec_calls[-1]
    assert exec_calls[-1][-2:] == ["opencode", "acp"]


def test_exec_options_disable_interactive_and_tty(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["exec", "--no-interactive", "--no-tty", "sh"])

    assert result.exit_code == 0
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert "-i" not in exec_calls[-1]
    assert "-t" not in exec_calls[-1]


def test_exec_propagates_nonzero_exit_code(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)
    fake_podman.respond(["exec"], returncode=42)

    result = invoke(["exec", "false"])

    assert result.exit_code == 42


def test_exec_opens_default_shell_when_no_command(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)
    fake_podman.respond(["exec"], stdout="/bin/zsh\n")

    result = invoke(["exec"])

    assert result.exit_code == 0
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert exec_calls[0][-2:] == ["printenv", "SHELL"]
    assert exec_calls[1][-1] == "/bin/zsh"


def test_exec_auto_starts_container_when_not_exists(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_is_running(fake_podman)

    result = invoke(["exec", "whoami"])

    assert result.exit_code == 0
    calls = fake_podman.calls()
    assert any(call[0] == "run" for call in calls)
    assert any(call[0] == "exec" for call in calls)


def test_exec_starts_container_when_stopped(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(
        ["container", "inspect", "-f", "{{.State.Running}}"],
        stdout="false\n",
        times=1,
    )
    container_is_running(fake_podman)

    result = invoke(["exec", "pwd"])

    assert result.exit_code == 0
    assert any(call[0] == "start" for call in fake_podman.calls())
    assert any(call[0] == "exec" for call in fake_podman.calls())


def test_up_runs_post_start_but_not_post_build_in_container(
    fake_podman, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        '[scripts]\npost_build = "post_build.sh"\npost_start = "post-start.sh"\n'
    )
    (cauldron_dir / "post_build.sh").write_text("#!/bin/bash\necho build\n")
    (cauldron_dir / "post-start.sh").write_text("#!/bin/bash\necho start\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert len(exec_calls) == 1
    assert exec_calls[0][-1] == "/usr/local/share/cauldron/post_start.sh"


def test_exec_runs_post_start_when_starting_stopped_container(
    fake_podman, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text('[scripts]\npost_start = "x.sh"\n')
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(
        ["container", "inspect", "-f", "{{.State.Running}}"],
        stdout="false\n",
        times=1,
    )
    container_is_running(fake_podman)

    result = invoke(["exec", "whoami"])

    assert result.exit_code == 0
    assert any(call[0] == "start" for call in fake_podman.calls())
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert any(
        call[-1] == "/usr/local/share/cauldron/post_start.sh" for call in exec_calls
    )


def test_up_runs_post_start_when_restarting_container(
    fake_podman, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text('[scripts]\npost_start = "x.sh"\n')
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert any(call[0] == "restart" for call in fake_podman.calls())
    exec_calls = [call for call in fake_podman.calls() if call[0] == "exec"]
    assert len(exec_calls) == 1
    assert exec_calls[0][-1] == "/usr/local/share/cauldron/post_start.sh"


def _runtime_dir_mounts(uid):
    """A fake ``.Mounts`` response with a target under /run/user/<uid>."""
    return [
        {
            "Source": f"/run/user/{uid}/keyring/ssh",
            "Destination": f"/run/user/{uid}/keyring/ssh",
            "Type": "bind",
            "RW": False,
        }
    ]


def test_up_repairs_runtime_dir_when_mount_under_it(fake_podman, monkeypatch, tmp_path):
    uid, gid = str(os.getuid()), str(os.getgid())
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        '[scripts]\npost_start = "post-start.sh"\n'
    )
    (cauldron_dir / "post-start.sh").write_text("#!/bin/bash\necho start\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_mounts_are(fake_podman, _runtime_dir_mounts(uid))
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    calls = fake_podman.calls()
    repairs = [call for call in calls if call[:3] == ["exec", "-u", "0"]]
    assert len(repairs) == 1
    assert repairs[0][-1] == (
        f"mkdir -p /run/user/{uid} && chown {uid}:{gid} /run/user/{uid}"
        f" && chmod 700 /run/user/{uid}"
    )
    post_start = next(
        i
        for i, call in enumerate(calls)
        if call and call[-1] == "/usr/local/share/cauldron/post_start.sh"
    )
    assert calls.index(repairs[0]) < post_start


def test_up_no_runtime_dir_repair_for_unrelated_mounts(
    fake_podman, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_mounts_are(
        fake_podman, [{"Source": "/data", "Destination": "/data", "RW": True}]
    )
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert not any(call[:3] == ["exec", "-u", "0"] for call in fake_podman.calls())


def test_up_no_runtime_dir_repair_when_runtime_dir_is_mount_point(
    fake_podman, monkeypatch, tmp_path
):
    uid = str(os.getuid())
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_mounts_are(
        fake_podman,
        [
            {
                "Source": "/some/data",
                "Destination": f"/run/user/{uid}",
                "Type": "bind",
                "RW": True,
            }
        ],
    )
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert not any(call[:3] == ["exec", "-u", "0"] for call in fake_podman.calls())


def test_up_no_runtime_dir_repair_when_ancestor_mounts_runtime_dir(
    fake_podman, monkeypatch, tmp_path
):
    uid = str(os.getuid())
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_mounts_are(
        fake_podman,
        [
            {
                "Source": "/some/data",
                "Destination": "/run/user",
                "Type": "bind",
                "RW": True,
            },
            *(_runtime_dir_mounts(uid)),
        ],
    )
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    assert not any(call[:3] == ["exec", "-u", "0"] for call in fake_podman.calls())


def test_up_repairs_runtime_dir_beneath_tmpfs_ancestor(
    fake_podman, monkeypatch, tmp_path
):
    uid, gid = str(os.getuid()), str(os.getgid())
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_mounts_are(
        fake_podman,
        [
            {"Source": "tmpfs", "Destination": "/run", "Type": "tmpfs"},
            *(_runtime_dir_mounts(uid)),
        ],
    )
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    repairs = [call for call in fake_podman.calls() if call[:3] == ["exec", "-u", "0"]]
    assert len(repairs) == 1
    assert f"chown {uid}:{gid} /run/user/{uid}" in repairs[0][-1]


def test_up_fails_when_runtime_dir_repair_fails(fake_podman, monkeypatch, tmp_path):
    uid = str(os.getuid())
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_mounts_are(fake_podman, _runtime_dir_mounts(uid))
    container_is_running(fake_podman)
    fake_podman.respond(["exec", "-u", "0"], returncode=1)

    result = invoke(["up"])

    assert result.exit_code != 0
    assert "Failed to fix ownership" in result.output


def test_exec_repairs_runtime_dir_on_running_container(
    fake_podman, monkeypatch, tmp_path
):
    uid = str(os.getuid())
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_mounts_are(fake_podman, _runtime_dir_mounts(uid))
    container_is_running(fake_podman)

    result = invoke(["exec", "pwd"])

    assert result.exit_code == 0
    calls = fake_podman.calls()
    assert len([call for call in calls if call[:3] == ["exec", "-u", "0"]]) == 1
    assert not any(call[0] in ("restart", "start", "run") for call in calls)


def test_exec_repairs_runtime_dir_when_starting_stopped_container(
    fake_podman, monkeypatch, tmp_path
):
    uid = str(os.getuid())
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    fake_podman.respond(
        ["container", "inspect", "-f", "{{.State.Running}}"],
        stdout="false\n",
        times=1,
    )
    container_mounts_are(fake_podman, _runtime_dir_mounts(uid))
    container_is_running(fake_podman)

    result = invoke(["exec", "pwd"])

    assert result.exit_code == 0
    calls = fake_podman.calls()
    assert any(call[0] == "start" for call in calls)
    assert len([call for call in calls if call[:3] == ["exec", "-u", "0"]]) == 1


def test_up_passes_entrypoint_flag_when_entrypoint_configured(
    fake_podman, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        '[scripts]\nentrypoint = "entrypoint.sh"\n'
    )
    (cauldron_dir / "entrypoint.sh").write_text('#!/bin/bash\nexec "$@"\n')
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)
    container_is_running(fake_podman)

    result = invoke(["up"])

    assert result.exit_code == 0
    run_calls = [call for call in fake_podman.calls() if call[0] == "run"]
    assert "sleep" not in run_calls[0]


def test_up_mounts_podman_socket(fake_podman, monkeypatch, tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text("[container]\npodman_socket = true\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_is_running(fake_podman)

    with (
        patch("cauldron.podman_remote.running_in_remote", return_value=False),
        patch(
            "cauldron.podman_remote.ensure_socket",
            return_value="/run/user/1000/podman/podman.sock",
        ),
        patch("cauldron.podman_remote.ensure_client", return_value="/cache/podman"),
    ):
        result = invoke(["up"])

    assert result.exit_code == 0
    run_calls = [call for call in fake_podman.calls() if call[0] == "run"]
    assert "/run/user/1000/podman:/run/podman-host" in run_calls[0]
    assert "CONTAINER_HOST=unix:///run/podman-host/podman.sock" in run_calls[0]


def test_up_nested_reuses_host_socket_and_client(fake_podman, monkeypatch, tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text("[container]\npodman_socket = true\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_is_running(fake_podman)

    with (
        patch("cauldron.podman_remote.running_in_remote", return_value=True),
        patch(
            "cauldron.podman_remote.host_backend_paths",
            return_value=(
                "/run/user/1000/podman/podman.sock",
                "/home/host/.cache/cauldron/podman-remote/5.4.2/podman",
            ),
        ),
        patch("cauldron.podman_remote.host_sibling_mounts", return_value=[]),
    ):
        result = invoke(["up"])

    assert result.exit_code == 0
    run_calls = [call for call in fake_podman.calls() if call[0] == "run"]
    assert "/run/user/1000/podman:/run/podman-host" in run_calls[0]
    assert (
        "/home/host/.cache/cauldron/podman-remote/5.4.2/podman"
        ":/usr/local/bin/cauldron-podman:ro" in run_calls[0]
    )
    assert "CONTAINER_HOST=unix:///run/podman-host/podman.sock" in run_calls[0]


def test_up_nested_reuses_host_mounts_and_applies_project_env(
    fake_podman, monkeypatch, tmp_path
):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        "[container]\n"
        "podman_socket = true\n"
        "\n"
        "[env]\n"
        'SSH_AUTH_SOCK = "$SSH_AUTH_SOCK"\n'
        'EDITOR = "vim"\n'
    )
    monkeypatch.chdir(tmp_path)
    # Simulates the real host value already inherited from the parent cauldron.
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/keyring/ssh")
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_is_running(fake_podman)

    with (
        patch("cauldron.podman_remote.running_in_remote", return_value=True),
        patch(
            "cauldron.podman_remote.host_backend_paths",
            return_value=(
                "/run/user/1000/podman/podman.sock",
                "/home/host/.cache/cauldron/podman-remote/5.4.2/podman",
            ),
        ),
        patch(
            "cauldron.podman_remote.host_sibling_mounts",
            return_value=[
                {
                    "source": "/home/host/.gitconfig",
                    "target": "/home/cauldron/.gitconfig",
                    "options": "ro",
                }
            ],
        ),
    ):
        result = invoke(["up"])

    assert result.exit_code == 0
    run_calls = [call for call in fake_podman.calls() if call[0] == "run"]
    # Host mounts are reused from the parent ...
    assert "/home/host/.gitconfig:/home/cauldron/.gitconfig:ro" in run_calls[0]
    # ... and the env is the requested project's own config, with host-resource
    # values resolving to the inherited host path.
    assert "SSH_AUTH_SOCK=/run/user/1000/keyring/ssh" in run_calls[0]
    assert "EDITOR=vim" in run_calls[0]


def test_up_reports_missing_podman_socket(fake_podman, monkeypatch, tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text("[container]\npodman_socket = true\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)

    with (
        patch("cauldron.podman_remote.running_in_remote", return_value=False),
        patch(
            "cauldron.podman_remote.ensure_socket",
            side_effect=podman_remote.RemoteError("no socket"),
        ),
    ):
        result = invoke(["up"])

    assert result.exit_code != 0
    assert "no socket" in result.output
    assert not any(call[0] == "run" for call in fake_podman.calls())


def test_up_fails_when_post_build_image_build_fails(fake_podman, monkeypatch, tmp_path):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        '[scripts]\npost_build = "post_build.sh"\n'
    )
    (cauldron_dir / "post_build.sh").write_text("#!/bin/bash\necho build\n")
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=1)
    fake_podman.respond(["build"], returncode=1)

    result = invoke(["up"])

    assert result.exit_code != 0
    assert "Failed to build project image" in result.output


def test_code_fails_when_code_cli_missing(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    with patch("cauldron.vscode.code_available", return_value=False):
        result = invoke(["code"])

    assert result.exit_code != 0
    assert "VSCode CLI" in result.output


def test_code_opens_project_in_vscode(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    with (
        patch("cauldron.vscode.code_available", return_value=True),
        patch("cauldron.ssh.ensure_keypair"),
        patch("cauldron.ssh.ensure_container_ssh"),
        patch("cauldron.ssh.ensure_ssh_config"),
        patch("cauldron.vscode.open_in_code", return_value=0) as mock_open,
    ):
        result = invoke(["code"])

    assert result.exit_code == 0
    mock_open.assert_called_once()
    args, _kwargs = mock_open.call_args
    assert "cauldron-" in args[0]


def test_code_propagates_nonzero_exit_code(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    with (
        patch("cauldron.vscode.code_available", return_value=True),
        patch("cauldron.ssh.ensure_keypair"),
        patch("cauldron.ssh.ensure_container_ssh"),
        patch("cauldron.ssh.ensure_ssh_config"),
        patch("cauldron.vscode.open_in_code", return_value=1),
    ):
        result = invoke(["code"])

    assert result.exit_code == 1


def test_code_auto_starts_container_when_not_exists(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    fake_podman.respond(["image", "exists"], returncode=0)
    container_is_running(fake_podman)

    with (
        patch("cauldron.vscode.code_available", return_value=True),
        patch("cauldron.ssh.ensure_keypair"),
        patch("cauldron.ssh.ensure_container_ssh"),
        patch("cauldron.ssh.ensure_ssh_config"),
        patch("cauldron.vscode.open_in_code", return_value=0) as mock_open,
    ):
        result = invoke(["code"])

    assert result.exit_code == 0
    assert any(call[0] == "run" for call in fake_podman.calls())
    mock_open.assert_called_once()


def test_code_fails_when_ssh_setup_errors(fake_podman, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman)
    container_is_running(fake_podman)

    with (
        patch("cauldron.vscode.code_available", return_value=True),
        patch(
            "cauldron.ssh.ensure_remote_ssh",
            side_effect=ssh.SSHError("test error"),
        ),
    ):
        result = invoke(["code"])

    assert result.exit_code != 0
    assert "test error" in result.output


def test_init_creates_cauldron_directory_and_templates():
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["init"])
        assert result.exit_code == 0
        assert "Created .cauldron/Dockerfile" in result.output
        assert "Created .cauldron/cauldron.toml" in result.output
        assert "Created .cauldron/post_build.sh" in result.output

        import pathlib

        dockerfile = pathlib.Path(".cauldron/Dockerfile")
        assert dockerfile.exists()
        content = dockerfile.read_text()
        assert "ARG CAULDRON_BASE" in content
        assert "FROM ${CAULDRON_BASE}" in content

        config_file = pathlib.Path(".cauldron/cauldron.toml")
        assert config_file.exists()
        content = config_file.read_text()
        assert "[env]" in content
        assert "mounts" in content
        assert "ports" in content
        assert "known_hosts" in content
        assert "# podman_socket = true" in content
        assert ".gitconfig" in content
        assert "SSH_AUTH_SOCK" in content

        script = pathlib.Path(".cauldron/post_build.sh")
        assert script.read_text() == (
            "#!/bin/bash\n"
            "# Add commands required to prepare the project image here.\n"
            "set -euxo pipefail\n"
        )
        assert script.stat().st_mode & 0o111


def test_init_keeps_existing_files():
    runner = CliRunner()
    with runner.isolated_filesystem():
        import pathlib

        pathlib.Path(".cauldron").mkdir()
        pathlib.Path(".cauldron/Dockerfile").write_text("FROM custom\n")
        pathlib.Path(".cauldron/cauldron.toml").write_text('[env]\nFOO = "bar"\n')
        pathlib.Path(".cauldron/post_build.sh").write_text("custom\n")

        result = runner.invoke(cli, ["init"])
        assert result.exit_code == 0
        assert "Keeping existing .cauldron/Dockerfile" in result.output
        assert "Keeping existing .cauldron/cauldron.toml" in result.output
        assert "Keeping existing .cauldron/post_build.sh" in result.output
        assert pathlib.Path(".cauldron/Dockerfile").read_text() == "FROM custom\n"
        assert (
            pathlib.Path(".cauldron/cauldron.toml").read_text()
            == '[env]\nFOO = "bar"\n'
        )
        assert pathlib.Path(".cauldron/post_build.sh").read_text() == "custom\n"


# ---------------------------------------------------------------------------
# Flex mounts (transport-agnostic CLI)
# ---------------------------------------------------------------------------


def _write_flex_project(tmp_path, monkeypatch, backend=None):
    """Create a flex-enabled project (optionally on the smolvm backend)."""
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir(parents=True, exist_ok=True)
    text = "[container]\nflex_mounts = true\n"
    if backend:
        text += f'[backend]\ntype = "{backend}"\n'
    (cauldron_dir / "cauldron.toml").write_text(text)
    monkeypatch.chdir(tmp_path)


def _recorded_entry(flex_home, tmp_path, container, name="data", read_only=False):
    """Record a manifest entry backed by a real source dir; return the entry."""
    source = tmp_path / name
    source.mkdir(exist_ok=True)
    entries = flexmounts.load_manifest(container)
    flexmounts.save_manifest(
        container,
        entries + [{"name": name, "source": str(source), "read_only": read_only}],
    )
    return {"name": name, "source": str(source), "read_only": read_only}


def _project_container(tmp_path):
    return f"cauldron-{tmp_path.name}"


def test_mount_requires_flex_mounts_enabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "src"
    source.mkdir()
    result = invoke(["mount", str(source)])
    assert result.exit_code != 0
    assert "not enabled" in result.output


def test_mount_applies_live_and_records(fake_mount, flex_home, tmp_path, monkeypatch):
    _write_flex_project(tmp_path, monkeypatch)
    source = tmp_path / "src"
    source.mkdir()
    result = invoke(["mount", str(source)])
    assert result.exit_code == 0, result.output
    assert f"Mounted {source} at /home/cauldron/mounts/rw/src." in result.output
    assert fake_mount.calls()[0][:2] == ["mount", "--bind"]
    assert flexmounts.load_manifest(_project_container(tmp_path)) == [
        {"name": "src", "source": str(source), "read_only": False}
    ]


def test_mount_reports_deferred_for_stopped_smolvm(
    fake_smolvm, flex_home, tmp_path, monkeypatch
):

    _write_flex_project(tmp_path, monkeypatch, backend="smolvm")
    fake_smolvm.respond(
        ["machine", "ls", "--json"],
        stdout=json.dumps([{"name": _project_container(tmp_path), "state": "stopped"}]),
    )
    source = tmp_path / "src"
    source.mkdir()
    result = invoke(["mount", str(source)])
    assert result.exit_code == 0, result.output
    assert "deferred to the next cauldron up" in result.output
    assert not any(
        call[:3] == ["machine", "mount", "add"] and "--volume" in call
        for call in fake_smolvm.calls()
    )
    entries = flexmounts.load_manifest(_project_container(tmp_path))
    assert [e["name"] for e in entries] == ["src"]


def test_mount_rejects_duplicate(fake_mount, flex_home, tmp_path, monkeypatch):
    _write_flex_project(tmp_path, monkeypatch)
    source = tmp_path / "src"
    source.mkdir()
    assert invoke(["mount", str(source)]).exit_code == 0
    result = invoke(["mount", str(source)])
    assert result.exit_code != 0
    assert "already exists" in result.output


def test_umount_removes_mount_and_entry(fake_mount, flex_home, tmp_path, monkeypatch):
    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    result = invoke(["umount", "data", "--name", container])
    assert result.exit_code == 0, result.output
    assert "Unmounted data (rw)" in result.output
    assert flexmounts.load_manifest(container) == []


def test_umount_stopped_smolvm_record_only(
    fake_smolvm, flex_home, tmp_path, monkeypatch
):
    _write_flex_project(tmp_path, monkeypatch, backend="smolvm")
    container = _project_container(tmp_path)
    fake_smolvm.respond(
        ["machine", "ls", "--json"],
        stdout=json.dumps([{"name": container, "state": "stopped"}]),
    )
    _recorded_entry(flex_home, tmp_path, container)
    result = invoke(["umount", "data", "--name", container])
    assert result.exit_code == 0, result.output
    assert flexmounts.load_manifest(container) == []
    assert not any(
        call[:3] == ["machine", "mount", "remove"] for call in fake_smolvm.calls()
    )


def test_umount_unknown_entry_fails(fake_mount, flex_home, tmp_path, monkeypatch):
    _write_flex_project(tmp_path, monkeypatch)
    result = invoke(["umount", "ghost"])
    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_mounts_shows_inactive_with_reason(
    flex_home, fake_podman, tmp_path, monkeypatch
):
    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    container_is_running(fake_podman, running=False)
    result = invoke(["mounts", "--name", container])
    assert result.exit_code == 0, result.output
    assert "inactive" in result.output
    assert "target stopped" in result.output


def test_mounts_shows_active(flex_home, fake_podman, tmp_path, monkeypatch):
    import os

    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    container_is_running(fake_podman, running=True)
    monkeypatch.setattr(os.path, "ismount", lambda path: True)
    result = invoke(["mounts", "--name", container])
    assert result.exit_code == 0, result.output
    assert "active" in result.output
    assert "inactive" not in result.output


def test_mounts_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = invoke(["mounts"])
    assert result.exit_code == 0
    assert "No flex mounts" in result.output


def test_mount_refuses_unsupported_platform(flex_home, tmp_path, monkeypatch):
    _write_flex_project(tmp_path, monkeypatch)
    monkeypatch.setattr(podman_module, "FLEX_SUPPORTED", lambda: False)
    source = tmp_path / "src"
    source.mkdir()
    result = invoke(["mount", str(source)])
    assert result.exit_code != 0
    assert "not supported" in result.output


def test_umount_refuses_unsupported_platform(flex_home, tmp_path, monkeypatch):
    _write_flex_project(tmp_path, monkeypatch)
    monkeypatch.setattr(podman_module, "FLEX_SUPPORTED", lambda: False)
    result = invoke(["umount", "data"])
    assert result.exit_code != 0
    assert "not supported" in result.output


def test_up_warns_and_continues_when_unsupported(
    fake_podman, flex_home, tmp_path, monkeypatch
):
    _write_flex_project(tmp_path, monkeypatch)
    monkeypatch.setattr(podman_module, "FLEX_SUPPORTED", lambda: False)
    containers_exist(fake_podman, returncode=1)
    container_is_running(fake_podman)
    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    assert "not supported on this platform/backend" in result.output
    runs = [c for c in fake_podman.calls() if c[:1] == ["run"]]
    assert runs and not any("/home/cauldron/mounts" in arg for arg in runs[0])


def test_up_adds_flex_root_mounts_at_creation(
    fake_podman, flex_home, tmp_path, monkeypatch
):
    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    containers_exist(fake_podman, returncode=1)
    container_is_running(fake_podman)
    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    root = flex_home / "cauldron" / "flex-mounts" / container
    run = next(c for c in fake_podman.calls() if c[:1] == ["run"])
    assert f"{root}/rw:/home/cauldron/mounts/rw:rw,slave" in run
    assert f"{root}/ro:/home/cauldron/mounts/ro:ro,slave" in run


def test_up_without_toggle_adds_no_flex_mounts(
    fake_podman, flex_home, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    containers_exist(fake_podman, returncode=1)
    container_is_running(fake_podman)
    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    run = next(c for c in fake_podman.calls() if c[:1] == ["run"])
    assert not any("/home/cauldron/mounts" in arg for arg in run)


def test_up_podman_reapplies_pre_start(
    fake_podman, fake_mount, flex_home, tmp_path, monkeypatch
):
    """Recorded binds land before the container is created (pre-start)."""
    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    containers_exist(fake_podman, returncode=1)
    container_is_running(fake_podman)

    order = []
    real_reapply = flexmounts.reapply
    monkeypatch.setattr(
        flexmounts,
        "reapply",
        lambda *a, **k: (
            order.append("reapply:" + str(k.get("phase"))),
            real_reapply(*a, **k),
        )[1],
    )
    real_run = podman_module.run_container

    def record_run(*args, **kwargs):
        order.append("run")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(podman_module, "run_container", record_run)

    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    # Native binds are re-applied pre-start (before the container exists);
    # the fuse reapply is always dispatched post-start (a no-op here since the
    # only recorded entry is a native bind), so a restart re-establishes it.
    assert order == ["reapply:pre-start", "run", "reapply:post-start"]
    binds = [c for c in fake_mount.calls() if c[:2] == ["mount", "--bind"]]
    assert binds and binds[0][2].endswith("/data")


def test_up_smolvm_reapplies_post_start(fake_smolvm, flex_home, tmp_path, monkeypatch):
    """Machine mounts are re-applied after the machine has started."""
    _write_flex_project(tmp_path, monkeypatch, backend="smolvm")
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    fake_smolvm.respond(["machine", "exists"], returncode=1)
    monkeypatch.setattr(smolvm_module, "container_exists", lambda name: False)
    monkeypatch.setattr(smolvm_module, "image_exists", lambda tag: True)
    monkeypatch.setattr(smolvm_module, "container_running", lambda name: True)

    order = []
    real_reapply = flexmounts.reapply
    monkeypatch.setattr(
        flexmounts,
        "reapply",
        lambda *a, **k: (
            order.append("reapply:" + str(k.get("phase"))),
            real_reapply(*a, **k),
        )[1],
    )

    def record_run(*args, **kwargs):
        order.append("run")
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr(smolvm_module, "run_container", record_run)

    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    # smolvm advertises post-start, so native (and fuse) reapply happen once,
    # after the machine has run.
    assert order == ["run", "reapply:post-start"]
    adds = [
        c
        for c in fake_smolvm.calls()
        if c[:3] == ["machine", "mount", "add"] and "--volume" in c
    ]
    assert adds and adds[0][-1].endswith("/home/cauldron/mounts/rw/data")


def test_up_warn_without_abort_on_reapply_failure(
    fake_podman, fake_mount, flex_home, tmp_path, monkeypatch
):
    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    containers_exist(fake_podman, returncode=1)
    container_is_running(fake_podman)
    fake_mount.respond(["mount", "--bind"], stderr="boom", returncode=32)
    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    assert "Warning:" in result.output
    assert "Failed to re-apply flex mount 'data'" in result.output


def test_rm_cleans_flex_state(
    fake_podman, fake_mount, flex_home, tmp_path, monkeypatch
):
    _write_flex_project(tmp_path, monkeypatch)
    container = _project_container(tmp_path)
    _recorded_entry(flex_home, tmp_path, container)
    containers_exist(fake_podman, returncode=0)
    container_is_running(fake_podman, running=False)
    result = invoke(["rm", "--name", container])
    assert result.exit_code == 0, result.output
    assert not flexmounts.flex_root(container).exists()
