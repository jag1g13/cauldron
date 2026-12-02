import pytest
from unittest.mock import patch

from cauldron import config


def test_load_config_returns_empty_when_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    with patch("cauldron.config.pathlib.Path.cwd", return_value=tmp_path):
        assert config.load_config() == {}


def test_load_config_reads_global_file(tmp_path, monkeypatch):
    global_file = tmp_path / "cauldron.toml"
    global_file.write_text("""
[env]
PATH = "/global/bin:${PATH}"
""")
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    with patch("cauldron.config.pathlib.Path.cwd", return_value=tmp_path / "project"):
        loaded = config.load_config()
    assert loaded["env"]["PATH"] == "/global/bin:${PATH}"


def test_load_config_project_env_overrides_global(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[env]
PATH = "/global/bin:${PATH}"
EDITOR = "vim"
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[env]
PATH = "/project/bin:${PATH}"
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir)
    assert loaded["env"]["PATH"] == "/project/bin:${PATH}"
    assert loaded["env"]["EDITOR"] == "vim"


def test_load_config_merges_container_table(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
base_image = "global/base:latest"
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
base_image = "project/base:latest"
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir)
    assert loaded["container"]["base_image"] == "project/base:latest"


def test_base_image_returns_configured_value():
    cfg = {"container": {"base_image": "astral/uv:python3.14-trixie"}}
    assert config.base_image(cfg) == "astral/uv:python3.14-trixie"


def test_base_image_returns_none_when_missing():
    assert config.base_image({}) is None


def test_container_env_extracts_strings():
    cfg = {"env": {"PATH": "/extra/bin:${PATH}", "EDITOR": "vim"}}
    assert config.container_env(cfg) == {
        "PATH": "/extra/bin:${PATH}",
        "EDITOR": "vim",
    }


def test_container_env_converts_non_strings():
    cfg = {"env": {"PORT": 8080}}
    assert config.container_env(cfg) == {"PORT": "8080"}


def test_container_env_returns_empty_without_env_section():
    assert config.container_env({}) == {}


def test_load_config_merges_container_mounts_by_target(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
mounts = [
  {source = "/global/src", target = "/shared", options = "ro"},
  {source = "/global/only", target = "/global-only", options = "ro"},
]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
mounts = [
  {source = "/project/src", target = "/shared", options = "rw"},
]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir, warn=lambda _msg: None)

    mounts = loaded["container"]["mounts"]
    by_target = {m["target"]: m for m in mounts}
    assert by_target["/shared"]["source"] == "/project/src"
    assert by_target["/shared"]["options"] == "rw"
    assert by_target["/global-only"]["source"] == "/global/only"


def test_load_config_warns_on_mount_target_overlap(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
mounts = [
  {source = "/global/src", target = "/shared", options = "ro"},
]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
mounts = [
  {source = "/project/src", target = "/shared", options = "rw"},
]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")

    warnings = []
    config.load_config(project_dir, warn=warnings.append)
    assert any("overrides global mount" in w for w in warnings)


def test_load_config_accepts_mount_strings(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
mounts = [
  "/host:/container:ro,Z",
]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    with patch("cauldron.config.pathlib.Path.cwd", return_value=tmp_path / "project"):
        loaded = config.load_config(warn=lambda _msg: None)

    mount = loaded["container"]["mounts"][0]
    assert mount["source"] == "/host"
    assert mount["target"] == "/container"
    assert mount["options"] == "ro,Z"


def test_container_mounts_returns_normalized_mounts():
    cfg = {
        "container": {
            "mounts": [
                {"source": "/a", "target": "/b", "options": "ro"},
                "/c:/d:rw,Z",
            ]
        }
    }
    mounts = config.container_mounts(cfg)
    assert mounts == [
        {"source": "/a", "target": "/b", "options": "ro"},
        {"source": "/c", "target": "/d", "options": "rw,Z"},
    ]


def test_container_mounts_returns_empty_when_missing():
    assert config.container_mounts({}) == []


def test_container_mounts_expands_host_vars(monkeypatch):
    monkeypatch.setenv("HOME", "/home/deck")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/keyring/ssh")
    cfg = {
        "container": {
            "mounts": [
                {
                    "source": "$HOME/.gitconfig",
                    "target": "/home/cauldron/.gitconfig",
                    "options": "ro,Z",
                },
                {
                    "source": "$SSH_AUTH_SOCK",
                    "target": "$SSH_AUTH_SOCK",
                    "options": "ro",
                },
            ]
        }
    }
    mounts = config.container_mounts(cfg)
    assert mounts[0]["source"] == "/home/deck/.gitconfig"
    assert mounts[0]["target"] == "/home/cauldron/.gitconfig"
    assert mounts[1]["source"] == "/run/user/1000/keyring/ssh"
    assert mounts[1]["target"] == "/run/user/1000/keyring/ssh"


def test_container_env_expands_host_vars(monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/keyring/ssh")
    cfg = {"env": {"SSH_AUTH_SOCK": "$SSH_AUTH_SOCK", "EDITOR": "vim"}}
    assert config.container_env(cfg) == {
        "SSH_AUTH_SOCK": "/run/user/1000/keyring/ssh",
        "EDITOR": "vim",
    }


def test_container_env_does_not_expand_path(monkeypatch):
    monkeypatch.setenv("PATH", "/host/bin")
    cfg = {"env": {"PATH": "/home/cauldron/.local/bin:${PATH}"}}
    assert config.container_env(cfg) == {"PATH": "/home/cauldron/.local/bin:${PATH}"}


def test_load_config_merges_container_ports(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
ports = ["8080:8080", "3000:3000"]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
ports = ["8080:8081"]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir, warn=lambda _msg: None)

    ports = loaded["container"]["ports"]
    assert "8080:8081" in ports
    assert "3000:3000" in ports
    assert "8080:8080" not in ports


def test_container_ports_returns_configured_ports():
    cfg = {"container": {"ports": ["8080:8080", "127.0.0.1:3000:3000"]}}
    assert config.container_ports(cfg) == ["8080:8080", "127.0.0.1:3000:3000"]


def test_container_ports_returns_empty_when_missing():
    assert config.container_ports({}) == []


def test_load_config_merges_devices(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
devices = ["/dev/kvm", "/dev/dri"]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
devices = ["/dev/kvm:rwm"]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir, warn=lambda _msg: None)

    devices = loaded["container"]["devices"]
    assert "/dev/kvm:rwm" in devices
    assert "/dev/dri" in devices
    assert "/dev/kvm" not in devices


def test_load_config_warns_on_device_overlap(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
devices = ["/dev/kvm"]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
devices = ["/dev/kvm:rwm"]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")

    warnings = []
    config.load_config(project_dir, warn=warnings.append)
    assert any("overrides global device" in w for w in warnings)


def test_load_config_rejects_non_string_device(tmp_path, monkeypatch):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
devices = ["/dev/kvm", 3]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    with pytest.raises(ValueError, match="Device must be a string"):
        config.load_config(project_dir, warn=lambda _msg: None)


def test_container_devices_returns_configured_devices():
    cfg = {"container": {"devices": ["/dev/kvm", "/dev/dri"]}}
    assert config.container_devices(cfg) == ["/dev/kvm", "/dev/dri"]


def test_container_devices_returns_empty_when_missing():
    assert config.container_devices({}) == []


def test_container_build_network_returns_configured_value():
    cfg = {"container": {"build_network": "host"}}
    assert config.container_build_network(cfg) == "host"


def test_container_build_network_defaults_to_none():
    assert config.container_build_network({}) is None
    assert config.container_build_network({"container": {}}) is None
    assert config.container_build_network({"container": {"build_network": ""}}) is None


def test_container_network_returns_configured_value():
    cfg = {"container": {"network": "host"}}
    assert config.container_network(cfg) == "host"


def test_container_network_defaults_to_none():
    assert config.container_network({}) is None
    assert config.container_network({"container": {}}) is None
    assert config.container_network({"container": {"network": ""}}) is None


def test_load_config_merges_known_hosts_by_hostname(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
known_hosts = ["my-service.local:127.0.0.1", "registry.internal:10.0.0.5"]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
known_hosts = ["my-service.local:192.168.1.1"]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir, warn=lambda _msg: None)

    hosts = loaded["container"]["known_hosts"]
    assert "my-service.local:192.168.1.1" in hosts
    assert "registry.internal:10.0.0.5" in hosts
    assert "my-service.local:127.0.0.1" not in hosts


def test_load_config_warns_on_known_host_overlap(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
known_hosts = ["my-service.local:127.0.0.1"]
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[container]
known_hosts = ["my-service.local:192.168.1.1"]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")

    warnings = []
    config.load_config(project_dir, warn=warnings.append)
    assert any("overrides global known host" in w for w in warnings)


def test_load_config_rejects_known_host_without_colon(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[container]
known_hosts = ["invalid-entry"]
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    with pytest.raises(ValueError, match="Invalid known host entry"):
        config.load_config(warn=lambda _msg: None)


def test_container_known_hosts_returns_configured_entries():
    cfg = {"container": {"known_hosts": ["my-service.local:127.0.0.1"]}}
    assert config.container_known_hosts(cfg) == ["my-service.local:127.0.0.1"]


def test_container_known_hosts_returns_empty_when_missing():
    assert config.container_known_hosts({}) == []


def test_set_base_image_updates_project_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    config_file = cauldron_dir / "cauldron.toml"
    config_file.write_text(
        "[container]\n"
        'base_image = "ghcr.io/devcontainers/templates/typescript-node:5.0.0"\n'
        '# base_image = "should-not-change"\n'
    )

    updated = config.set_base_image(
        tmp_path, "mcr.microsoft.com/devcontainers/typescript-node:5.0-24"
    )

    assert updated == config_file
    content = config_file.read_text()
    assert (
        'base_image = "mcr.microsoft.com/devcontainers/typescript-node:5.0-24"'
        in content
    )
    assert "should-not-change" in content
    assert "5.0.0" not in content


def test_set_base_image_falls_back_to_global(tmp_path, monkeypatch):
    global_file = tmp_path / "global.toml"
    global_file.write_text(
        "[container]\n"
        'base_image = "ghcr.io/devcontainers/templates/typescript-node:5.0.0"\n'
    )
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".cauldron").mkdir()
    (project_dir / ".cauldron" / "cauldron.toml").write_text('[env]\nFOO = "bar"\n')

    updated = config.set_base_image(
        project_dir, "mcr.microsoft.com/devcontainers/typescript-node:5.0-24"
    )

    assert updated == global_file
    assert "5.0-24" in global_file.read_text()


def test_set_base_image_returns_none_when_not_defined(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".cauldron").mkdir()
    (project_dir / ".cauldron" / "cauldron.toml").write_text('[env]\nFOO = "bar"\n')

    updated = config.set_base_image(
        project_dir, "mcr.microsoft.com/devcontainers/typescript-node:5.0-24"
    )

    assert updated is None


def test_set_base_image_preserves_other_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    cauldron_dir = tmp_path / ".cauldron"
    cauldron_dir.mkdir()
    config_file = cauldron_dir / "cauldron.toml"
    config_file.write_text(
        "[container]\n"
        'base_image = "ghcr.io/devcontainers/templates/typescript-node:5.0.0"\n'
        'known_hosts = ["my-service.local:127.0.0.1"]\n\n'
        '[env]\nEDITOR = "vim"\n'
    )

    config.set_base_image(
        tmp_path, "mcr.microsoft.com/devcontainers/typescript-node:5.0-24"
    )

    content = config_file.read_text()
    assert 'EDITOR = "vim"' in content
    assert "my-service.local:127.0.0.1" in content
    assert "5.0-24" in content


def test_container_podman_socket_returns_configured_value():
    assert (
        config.container_podman_socket({"container": {"podman_socket": True}}) is True
    )


def test_container_podman_socket_returns_false_when_missing():
    assert config.container_podman_socket({}) is False


def test_container_scripts_returns_configured_scripts():
    cfg = {
        "scripts": {
            "post_build": "post_build.sh",
            "post_start": "post-start.sh",
            "entrypoint": "entrypoint.sh",
        }
    }
    assert config.container_scripts(cfg) == cfg["scripts"]


def test_container_scripts_returns_empty_when_missing():
    assert config.container_scripts({}) == {}


def test_load_config_merges_scripts_project_over_global(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[scripts]
post_build = "global-build.sh"
post_start = "global-start.sh"
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[scripts]
post_build = "project-build.sh"
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir)

    assert loaded["scripts"]["post_build"] == "project-build.sh"
    assert loaded["scripts"]["post_start"] == "global-start.sh"


def test_load_config_warns_on_unknown_script_hook(tmp_path, monkeypatch):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[scripts]
unknown_hook = "echo bad"
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")

    warnings = []
    loaded = config.load_config(project_dir, warn=warnings.append)
    assert any("Unknown script hook" in w for w in warnings)
    assert "unknown_hook" not in loaded.get("scripts", {})


def test_resolve_script_prefers_project_script(tmp_path, monkeypatch):
    global_dir = tmp_path / "home" / ".config" / "cauldron"
    global_dir.mkdir(parents=True)
    global_config = global_dir / "cauldron.toml"
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_config)

    project_dir = tmp_path / "project"
    project_scripts = project_dir / ".cauldron"
    project_scripts.mkdir(parents=True)
    project_script = project_scripts / "setup.sh"
    project_script.write_text("project")
    (global_dir / "setup.sh").write_text("global")

    assert config.resolve_script("setup.sh", project_dir) == project_script


def test_resolve_script_falls_back_to_global_script(tmp_path, monkeypatch):
    global_dir = tmp_path / "home" / ".config" / "cauldron"
    global_dir.mkdir(parents=True)
    global_config = global_dir / "cauldron.toml"
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_config)

    project_dir = tmp_path / "project"
    (project_dir / ".cauldron").mkdir(parents=True)
    global_script = global_dir / "setup.sh"
    global_script.write_text("global")

    assert config.resolve_script("setup.sh", project_dir) == global_script


def test_resolve_script_rejects_paths(tmp_path):
    with pytest.raises(ValueError, match="must be a filename"):
        config.resolve_script(".cauldron/setup.sh", tmp_path)


def test_backend_type_defaults_to_podman():
    assert config.backend_type({}) == "podman"
    assert config.backend_type({"backend": {}}) == "podman"


def test_backend_type_returns_configured_value():
    assert config.backend_type({"backend": {"type": "smolvm"}}) == "smolvm"


def test_backend_smolvm_returns_table():
    assert config.backend_smolvm({"backend": {"smolvm": {"cpus": 2}}}) == {"cpus": 2}


def test_backend_smolvm_returns_empty_when_missing():
    assert config.backend_smolvm({}) == {}
    assert config.backend_smolvm({"backend": {"type": "smolvm"}}) == {}


def test_backend_smolvm_nested_defaults_to_false():
    assert config.backend_smolvm_nested({}) is False
    assert config.backend_smolvm_nested({"backend": {"smolvm": {}}}) is False


def test_backend_smolvm_nested_reads_flag():
    cfg = {"backend": {"smolvm": {"nested": True}}}
    assert config.backend_smolvm_nested(cfg) is True


def test_load_config_merges_backend_table(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text("""
[backend]
type = "podman"

[backend.smolvm]
cpus = 4
memory = 4096
""")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project_file = project_dir / "cauldron.toml"
    project_file.write_text("""
[backend]
type = "smolvm"

[backend.smolvm]
memory = 8192
""")

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir, warn=lambda _msg: None)

    assert loaded["backend"]["type"] == "smolvm"
    # nested provider table merges key-by-key: project overrides memory,
    # global's cpus is preserved
    assert loaded["backend"]["smolvm"] == {"cpus": 4, "memory": 8192}


def test_load_config_backend_absent_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", tmp_path / "missing.toml")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "cauldron.toml").write_text('[env]\nEDITOR = "vim"\n')

    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    loaded = config.load_config(project_dir)

    assert "backend" not in loaded
    assert config.backend_type(loaded) == "podman"


def test_load_config_warns_on_backend_type_override(tmp_path, monkeypatch):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir()
    global_file.write_text('[backend]\ntype = "podman"\n')

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "cauldron.toml").write_text('[backend]\ntype = "smolvm"\n')

    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")

    warnings = []
    config.load_config(project_dir, warn=warnings.append)
    assert any("backend type" in w and "overrides global" in w for w in warnings)


def _write_network_configs(tmp_path, monkeypatch, global_text, project_text):
    global_file = tmp_path / "home" / "cauldron.toml"
    global_file.parent.mkdir(parents=True, exist_ok=True)
    global_file.write_text(global_text)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    (project_dir / "cauldron.toml").write_text(project_text)
    monkeypatch.setattr(config, "CONFIG_GLOBAL_PATH", global_file)
    monkeypatch.setattr(config, "CONFIG_PROJECT_PATH", "cauldron.toml")
    return project_dir


def test_network_absent_means_no_policy(tmp_path, monkeypatch):
    project_dir = _write_network_configs(tmp_path, monkeypatch, "", '[env]\nX = "1"\n')
    loaded = config.load_config(project_dir)
    assert config.network_policy(loaded) is None


def test_network_empty_table_means_no_policy(tmp_path, monkeypatch):
    project_dir = _write_network_configs(tmp_path, monkeypatch, "", "[network]\n")
    loaded = config.load_config(project_dir)
    assert config.network_policy(loaded) is None


def test_network_policy_defaults_and_rules(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        "",
        """
[network]
allowed = [
  "registry.npmjs.org",
  { pypi.org = "open" },
  { docs.example.ac.uk = "readonly" },
  { ".gitlab.kcl.ac.uk" = "readonly" },
]
""",
    )
    policy = config.network_policy(config.load_config(project_dir))
    assert policy["mode"] == "steer"
    assert policy["inject_env"] is True
    assert policy["dns"] == []
    assert policy["allowed"] == {
        "registry.npmjs.org": "open",
        "pypi.org": "open",
        "docs.example.ac.uk": "readonly",
        ".gitlab.kcl.ac.uk": "readonly",
    }


def test_network_scalars_project_overrides_global(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        """
[network]
mode = "steer"
inject_env = false
dns = ["9.9.9.9"]
""",
        """
[network]
mode = "enforce"
""",
    )
    policy = config.network_policy(config.load_config(project_dir))
    assert policy["mode"] == "enforce"
    assert policy["inject_env"] is False
    assert policy["dns"] == ["9.9.9.9"]


def test_network_allowed_merges_by_domain(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        """
[network]
allowed = ["a.example", { b.example = "readonly" }]
""",
        """
[network]
allowed = [{ b.example = "open" }, "c.example"]
""",
    )
    warns = []
    loaded = config.load_config(project_dir, warn=warns.append)
    policy = config.network_policy(loaded)
    assert policy["allowed"] == {
        "a.example": "open",
        "b.example": "open",
        "c.example": "open",
    }
    assert any("overrides global" in w and "b.example" in w for w in warns)


def test_network_duplicate_global_rule_warns(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        """
[network]
allowed = ["a.example", "a.example"]
""",
        "",
    )
    warns = []
    config.load_config(project_dir, warn=warns.append)
    assert any("Duplicate global network rule" in w for w in warns)


def test_network_invalid_kind_names_entry(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        "",
        """
[network]
allowed = [ { a.example = "maybe" } ]
""",
    )
    with pytest.raises(ValueError, match="maybe"):
        config.load_config(project_dir)


def test_network_allowed_string_rejected(tmp_path, monkeypatch):
    # A bare string must not fold into per-character rules.
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        "",
        """
[network]
allowed = "localhost"
""",
    )
    with pytest.raises(ValueError, match="list of rules"):
        config.load_config(project_dir)


def test_network_allowed_global_string_rejected(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        """
[network]
allowed = "localhost"
""",
        "",
    )
    with pytest.raises(ValueError, match="list of rules"):
        config.load_config(project_dir)


def test_network_allowed_table_rejected(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        "",
        """
[network]
allowed = { a.example = "open" }
""",
    )
    with pytest.raises(ValueError, match="list of rules"):
        config.load_config(project_dir)


def test_network_multi_key_rule_rejected(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        "",
        """
[network]
allowed = [ { a.example = "open", b.example = "open" } ]
""",
    )
    with pytest.raises(ValueError, match="one domain"):
        config.load_config(project_dir)


def test_network_glob_rejected(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path,
        monkeypatch,
        "",
        """
[network]
allowed = [ "*.example" ]
""",
    )
    with pytest.raises(ValueError, match="glob"):
        config.load_config(project_dir)


def test_network_bad_mode_rejected(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path, monkeypatch, "", '[network]\nmode = "block"\n'
    )
    with pytest.raises(ValueError, match="mode"):
        config.load_config(project_dir)


def test_network_inject_env_must_be_bool(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path, monkeypatch, "", '[network]\ninject_env = "yes"\n'
    )
    with pytest.raises(ValueError, match="inject_env"):
        config.load_config(project_dir)


def test_network_dns_must_be_addresses(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path, monkeypatch, "", '[network]\ndns = ["not-an-address"]\n'
    )
    with pytest.raises(ValueError, match="not-an-address"):
        config.load_config(project_dir)


def test_network_dns_accepts_v6(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path, monkeypatch, "", '[network]\ndns = ["2001:db8::1", "1.1.1.1"]\n'
    )
    policy = config.network_policy(config.load_config(project_dir))
    assert policy["dns"] == ["2001:db8::1", "1.1.1.1"]


def test_network_unknown_key_warns(tmp_path, monkeypatch):
    project_dir = _write_network_configs(
        tmp_path, monkeypatch, "", "[network]\nproxyport = 3129\n"
    )
    warns = []
    config.load_config(project_dir, warn=warns.append)
    assert any("Unknown [network] key" in w for w in warns)
