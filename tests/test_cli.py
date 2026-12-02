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

from cauldron import podman_remote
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


def _egress_toml(mode="steer", container_extra=""):
    return f'[network]\nmode = "{mode}"\nallowed = ["example.com"]\n' + container_extra


def _write_egress_project(tmp_path, toml=None):
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    (cauldron_dir / "cauldron.toml").write_text(
        toml if toml is not None else _egress_toml()
    )


def _egress_spec(tmp_path):
    return {
        "key": "abc123abc123",
        "container": "cauldron-egress-abc123abc123",
        "network": "cauldron-egress-abc123abc123-net",
        "subnet": {
            "subnet": "10.89.9.0/24",
            "gateway_ip": "10.89.9.1",
            "container_ip": "10.89.9.2",
            "ip_range": "10.89.9.32-10.89.9.63",
        },
        "state_dir": tmp_path / "egress-state" / "proj",
        "image": "cauldron-egress:abc",
        "policy": {
            "mode": "steer",
            "dns": [],
            "inject_env": True,
            "allowed": {"example.com": "open"},
        },
        "interception": False,
        "dns": ["9.9.9.9"],
        "published_port": None,
        "squid_conf": "",
        "dnsmasq_conf": "",
        "hash": "hash-current",
        "backend_type": "podman",
        "changed": False,
    }


def _egress_settings():
    return {
        "networks": ["podman", "cauldron-egress-abc123abc123-net"],
        "dns": ["10.89.9.2"],
        "net_backend": None,
        "allow_hosts": [],
        "env": {"http_proxy": "http://10.89.9.2:3128"},
        "mounts": [
            {"source": "/trust", "target": "/etc/cauldron-egress", "options": "ro"}
        ],
    }


def _invoke_up_with_egress(tmp_path, extra_patches=(), run_container=None):
    """Run `cauldron up` with egress internals patched; capture run kwargs."""
    captured = {}
    if run_container is None:

        def run_container(**kwargs):
            captured.update(kwargs)
            return _ok()

    with ExitStack() as stack:
        for p in (
            patch("cauldron.podman.container_exists", return_value=False),
            patch("cauldron.podman.image_exists", return_value=True),
            patch("cauldron.podman.container_running", return_value=True),
            patch("cauldron.podman.run_container", side_effect=run_container),
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.ssh.ensure_remote_ssh"),
        ):
            stack.enter_context(p)
        for p in extra_patches:
            stack.enter_context(p)
        runner = CliRunner()
        result = runner.invoke(cli, ["up"])
    return result, captured


def test_up_injects_egress_settings(tmp_path):
    _write_egress_project(tmp_path)
    spec = _egress_spec(tmp_path)
    recorded = []
    started = []
    with ExitStack() as extra:
        patches = [
            patch("cauldron.egress.reconcile", return_value=spec),
            patch("cauldron.egress.ensure_network"),
            patch("cauldron.egress.target_settings", return_value=_egress_settings()),
            patch("cauldron.egress.applied_target_hash", return_value=None),
            patch("cauldron.egress.applied_hash", return_value="hash-current"),
            patch(
                "cauldron.egress.record_target_hash",
                side_effect=lambda s: recorded.append(s["hash"]),
            ),
            patch(
                "cauldron.egress.start_gateway", side_effect=lambda s: started.append(s)
            ),
        ]
        for p in patches:
            extra.enter_context(p)
        with extra:
            result, captured = _invoke_up_with_egress(tmp_path)
    assert result.exit_code == 0, result.output
    assert captured["networks"] == ["podman", "cauldron-egress-abc123abc123-net"]
    assert captured["dns"] == ["10.89.9.2"]
    assert captured["env"]["http_proxy"] == "http://10.89.9.2:3128"
    assert {"source": "/trust", "target": "/etc/cauldron-egress", "options": "ro"} in (
        captured["mounts"]
    )
    # Gateway already running and config unchanged: no restart.
    assert started == []
    assert recorded == ["hash-current"]


def test_up_enforce_refuses_podman_socket(tmp_path):
    _write_egress_project(
        tmp_path,
        _egress_toml("enforce", "[container]\npodman_socket = true\n"),
    )
    result, _ = _invoke_up_with_egress(tmp_path)
    assert result.exit_code != 0
    assert "podman_socket" in result.output
    assert "steer" in result.output


def test_up_enforce_refuses_host_network(tmp_path):
    _write_egress_project(
        tmp_path,
        _egress_toml("enforce", '[container]\nnetwork = "host"\n'),
    )
    result, _ = _invoke_up_with_egress(tmp_path)
    assert result.exit_code != 0
    assert "host" in result.output


def test_up_enforce_refuses_leaky_probe(tmp_path):
    _write_egress_project(tmp_path, _egress_toml("enforce"))
    spec = _egress_spec(tmp_path)
    spec["policy"] = {**spec["policy"], "mode": "enforce"}
    with ExitStack() as extra:
        for p in (
            patch("cauldron.egress.reconcile", return_value=spec),
            patch("cauldron.egress.ensure_network"),
            patch("cauldron.egress.probe_raw_egress", return_value="leak"),
        ):
            extra.enter_context(p)
        with extra:
            result, captured = _invoke_up_with_egress(tmp_path)
    assert result.exit_code != 0
    assert 'use mode = "steer"' in result.output
    assert captured == {}


def test_up_enforce_refuses_inconclusive_probe(tmp_path):
    _write_egress_project(tmp_path, _egress_toml("enforce"))
    spec = _egress_spec(tmp_path)
    spec["policy"] = {**spec["policy"], "mode": "enforce"}
    with ExitStack() as extra:
        for p in (
            patch("cauldron.egress.reconcile", return_value=spec),
            patch("cauldron.egress.ensure_network"),
            patch("cauldron.egress.probe_raw_egress", return_value="error"),
        ):
            extra.enter_context(p)
        with extra:
            result, captured = _invoke_up_with_egress(tmp_path)
    assert result.exit_code != 0
    assert "inconclusive" in result.output
    assert captured == {}


def test_up_warns_about_stale_target_settings(tmp_path):
    _write_egress_project(tmp_path)
    spec = _egress_spec(tmp_path)
    with ExitStack() as extra:
        for p in (
            patch("cauldron.egress.reconcile", return_value=spec),
            patch("cauldron.egress.ensure_network"),
            patch("cauldron.egress.target_settings", return_value=_egress_settings()),
            patch("cauldron.egress.applied_target_hash", return_value="hash-old"),
            patch("cauldron.egress.applied_hash", return_value="hash-current"),
            patch("cauldron.egress.record_target_hash"),
            patch("cauldron.podman.container_exists", return_value=True),
            patch(
                "cauldron.podman.restart_container",
                return_value=subprocess.CompletedProcess(args=[], returncode=0),
            ),
            patch("cauldron.podman.container_running", return_value=True),
            patch("cauldron.podman.container_mounts", return_value=[]),
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["up"])
    assert result.exit_code == 0, result.output
    assert "old injected settings" in result.output
    assert "cauldron up --build" in result.output


def test_stop_stops_gateway_in_steer_mode(tmp_path):
    _write_egress_project(tmp_path)
    stopped = []
    with ExitStack() as extra:
        for p in (
            patch("cauldron.podman.container_exists", return_value=True),
            patch("cauldron.podman.stop_container", return_value=True),
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.egress.render_state", return_value=_egress_spec(tmp_path)),
            patch(
                "cauldron.egress.stop_gateway", side_effect=lambda s: stopped.append(s)
            ),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["stop"])
    assert result.exit_code == 0, result.output
    assert len(stopped) == 1


def test_stop_leaves_enforce_gateway_up(tmp_path):
    _write_egress_project(tmp_path, _egress_toml("enforce"))
    with ExitStack() as extra:
        for p in (
            patch("cauldron.podman.container_exists", return_value=True),
            patch("cauldron.podman.stop_container", return_value=True),
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
        ):
            extra.enter_context(p)
        stop_gateway = extra.enter_context(patch("cauldron.egress.stop_gateway"))
        with extra:
            result = CliRunner().invoke(cli, ["stop"])
    assert result.exit_code == 0, result.output
    stop_gateway.assert_not_called()


def test_rm_tears_down_egress_state(tmp_path):
    _write_egress_project(tmp_path)
    state = tmp_path / "egress-state" / "proj"
    (state / "logs").mkdir(parents=True)
    torn = []
    with ExitStack() as extra:
        for p in (
            patch("cauldron.podman.container_exists", return_value=True),
            patch("cauldron.podman.remove_container", return_value=True),
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.egress.project_state_dir", return_value=state),
            patch(
                "cauldron.egress.teardown",
                side_effect=lambda d, purge_logs=False: torn.append(purge_logs),
            ),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["rm", "--purge-logs"])
    assert result.exit_code == 0, result.output
    assert torn == [True]


def test_rm_cleans_egress_when_target_absent(tmp_path):
    _write_egress_project(tmp_path)
    state = tmp_path / "egress-state" / "proj"
    (state / "logs").mkdir(parents=True)
    torn = []
    with ExitStack() as extra:
        for p in (
            patch("cauldron.podman.container_exists", return_value=False),
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.egress.project_state_dir", return_value=state),
            patch(
                "cauldron.egress.teardown",
                side_effect=lambda d, purge_logs=False: torn.append(purge_logs),
            ),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["rm", "--purge-logs"])
    # Gateway reclaimed even though the container was already gone...
    assert torn == [True]
    assert "Egress gateway and private network removed." in result.output
    # ...then the absent container is still reported.
    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_ps_counts_gateways_in_footer():
    rows = [
        {
            "name": "cauldron-proj",
            "image": "cauldron-proj:latest",
            "status": "running",
            "ports": [],
            "project_dir": "/p",
        },
        {
            "name": "cauldron-egress-abc123abc123",
            "image": "cauldron-egress:abc",
            "status": "running",
            "ports": [],
            "project_dir": "",
        },
    ]
    with patch("cauldron.podman.list_containers", return_value=rows):
        result = CliRunner().invoke(cli, ["ps"])
    assert result.exit_code == 0, result.output
    assert "cauldron-proj" in result.output
    assert "cauldron-egress-abc123abc123" not in result.output.split("\n")[0]
    assert "1 egress gateway(s): cauldron-egress-abc123abc123" in result.output


def test_ps_lists_host_gateways_under_smolvm():
    class SmolvmRuntime:
        def set_verbose(self, verbose):
            return None

        def list_containers(self, all_containers=False):
            # smolvm reports machines only; the gateway lives in host Podman.
            return [
                {
                    "name": "cauldron-proj",
                    "image": "cauldron-proj:latest",
                    "status": "running",
                    "ports": [],
                    "project_dir": "/p",
                }
            ]

    gateways = [
        {
            "name": "cauldron-egress-abc123abc123",
            "image": "cauldron-egress:abc",
            "status": "running",
            "ports": [],
            "project_dir": "",
        }
    ]
    with ExitStack() as extra:
        extra.enter_context(
            patch("cauldron.cli.backend.active", return_value=SmolvmRuntime())
        )
        extra.enter_context(
            patch("cauldron.podman.list_containers", return_value=gateways)
        )
        result = CliRunner().invoke(cli, ["ps"])
    assert result.exit_code == 0, result.output
    assert "cauldron-proj" in result.output
    assert "1 egress gateway(s): cauldron-egress-abc123abc123" in result.output


def test_ps_smolvm_reports_gateway_when_no_machines():
    class SmolvmRuntime:
        def set_verbose(self, verbose):
            return None

        def list_containers(self, all_containers=False):
            return []

    gateways = [
        {
            "name": "cauldron-egress-abc123abc123",
            "image": "cauldron-egress:abc",
            "status": "running",
            "ports": [],
            "project_dir": "",
        }
    ]
    with ExitStack() as extra:
        extra.enter_context(
            patch("cauldron.cli.backend.active", return_value=SmolvmRuntime())
        )
        extra.enter_context(
            patch("cauldron.podman.list_containers", return_value=gateways)
        )
        result = CliRunner().invoke(cli, ["ps"])
    assert result.exit_code == 0, result.output
    assert "No Cauldron containers." not in result.output
    assert "1 egress gateway(s): cauldron-egress-abc123abc123" in result.output


def test_egress_status_requires_policy(tmp_path):
    with ExitStack() as extra:
        for p in (
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["egress", "status"])
    assert result.exit_code != 0
    assert "No [network]" in result.output


def test_egress_status_prints_state(tmp_path):
    _write_egress_project(tmp_path)
    state = {
        "backend": "podman",
        "mode": "steer",
        "container": "cauldron-egress-x",
        "network": "cauldron-egress-x-net",
        "gateway_running": True,
        "network_exists": True,
        "image": "cauldron-egress:abc",
        "image_exists": True,
        "allowed_open": 1,
        "allowed_readonly": 0,
        "readonly_requested": False,
        "interception": False,
        "dns_injected": True,
        "proxy_address": "http://10.89.9.2:3128",
        "stale_policy": False,
        "state_dir": str(tmp_path / "state"),
    }
    with ExitStack() as extra:
        for p in (
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.egress.gateway_status", return_value=state),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["egress", "status"])
    assert result.exit_code == 0, result.output
    assert "steer is best-effort" in result.output
    assert "1 open, 0 readonly" in result.output
    assert "Proxy: http://10.89.9.2:3128" in result.output


def test_egress_status_warns_on_readonly_degradation(tmp_path):
    _write_egress_project(tmp_path, _egress_toml("enforce"))
    state = {
        "backend": "smolvm",
        "mode": "enforce",
        "container": "cauldron-egress-x",
        "network": "cauldron-egress-x-net",
        "gateway_running": False,
        "network_exists": False,
        "image": "cauldron-egress:abc",
        "image_exists": True,
        "allowed_open": 1,
        "allowed_readonly": 0,
        "readonly_requested": True,
        "interception": False,
        "dns_injected": False,
        "proxy_address": None,
        "stale_policy": False,
        "state_dir": str(tmp_path / "state"),
    }
    with ExitStack() as extra:
        for p in (
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.egress.gateway_status", return_value=state),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["egress", "status"])
    assert result.exit_code == 0, result.output
    assert "degraded to open" in result.output
    assert "smolvm native hostname allowlist" in result.output


def test_egress_logs_tails(tmp_path, monkeypatch):
    from cauldron import egress as egress_module

    monkeypatch.setenv("CAULDRON_EGRESS_DIR", str(tmp_path / "egress-state"))
    monkeypatch.chdir(tmp_path)
    logs = (
        tmp_path
        / "egress-state"
        / egress_module.project_state_dir(tmp_path).name
        / "logs"
    )
    logs.mkdir(parents=True)
    (logs / "access.log").write_text("line1\nline2\nline3\n")
    result = CliRunner().invoke(cli, ["egress", "logs", "-n", "2"])
    assert result.exit_code == 0, result.output
    assert "line1" not in result.output
    assert "line2" in result.output and "line3" in result.output


def test_egress_reload_reports_unchanged(tmp_path):
    _write_egress_project(tmp_path)
    spec = _egress_spec(tmp_path)
    with ExitStack() as extra:
        for p in (
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.egress.reconcile", return_value=spec),
            patch("cauldron.egress.applied_hash", return_value="hash-current"),
            patch("cauldron.podman.container_running", return_value=True),
        ):
            extra.enter_context(p)
        start_gateway = extra.enter_context(patch("cauldron.egress.start_gateway"))
        with extra:
            result = CliRunner().invoke(cli, ["egress", "reload"])
    assert result.exit_code == 0, result.output
    assert "unchanged" in result.output
    start_gateway.assert_not_called()


def test_check_reports_egress_mode(tmp_path):
    _write_egress_project(tmp_path)
    with ExitStack() as extra:
        for p in (
            patch("cauldron.project.pathlib.Path.cwd", return_value=tmp_path),
            patch("cauldron.config.CONFIG_GLOBAL_PATH", tmp_path / "missing.toml"),
            patch("cauldron.podman.version", return_value=True),
            patch("cauldron.podman.ensure_base_image", return_value=True),
            patch("cauldron.podman.run_test_container", return_value=True),
        ):
            extra.enter_context(p)
        with extra:
            result = CliRunner().invoke(cli, ["check"])
    assert result.exit_code == 0, result.output
    assert "steer is best-effort, not a security boundary" in result.output
