"""Unit tests for the egress control plane (cauldron.egress).

Podman is replaced with a recording stub so the tests assert the commands
egress issues without touching a live service; pure renderers and the
policy/plumbing logic are tested directly.
"""

import shutil
import subprocess

import pytest

from cauldron import egress


class StubPodman:
    """Record egress's podman calls; answer with canned values."""

    DEFAULT_NETWORK = "podman"

    def __init__(self, running=False, image_present=True, leak=False):
        self.calls = []
        self.running = running
        self.image_present = image_present
        self.leak = leak
        self.networks = {}

    def _note(self, call, **kwargs):
        self.calls.append((call, kwargs))

    def image_exists(self, image):
        return self.image_present

    def purge_tree(self, path):
        self._note("purge_tree", path=str(path))
        shutil.rmtree(path, ignore_errors=True)
        return True

    def build_image(self, tag, dockerfile, context, build_network=None):
        self._note("build_image", tag=tag, build_network=build_network)
        return subprocess.CompletedProcess([], 0, "", "")

    def network_exists(self, network):
        return network in self.networks

    def network_create(
        self, network, internal=False, subnet=None, gateway=None, ip_range=None
    ):
        self._note(
            "network_create",
            network=network,
            internal=internal,
            subnet=subnet,
            gateway=gateway,
            ip_range=ip_range,
        )
        self.networks[network] = internal
        return subprocess.CompletedProcess([], 0, "", "")

    def network_remove(self, network):
        self._note("network_remove", network=network)
        self.networks.pop(network, None)
        return True

    def container_exists(self, name):
        return getattr(self, "existing", False)

    def container_running(self, name):
        return self.running

    def remove_container(self, name, force=False):
        self._note("remove_container", name=name, force=force)
        return True

    def stop_container(self, name):
        self._note("stop_container", name=name)
        self.running = False
        return True

    def run_gateway(self, name, image, networks, mounts=None, dns=None, publish=None):
        self._note(
            "run_gateway",
            name=name,
            image=image,
            networks=list(networks),
            mounts=list(mounts or []),
            dns=list(dns or []),
            publish=publish,
        )
        self.running = True
        return subprocess.CompletedProcess([], 0, "", "")

    def probe_egress(self, network, image, url):
        self._note("probe_egress", network=network, url=url)
        return "leak" if self.leak else "blocked"

    def names(self):
        return [name for name, _ in self.calls]

    def last(self, name):
        return next(kwargs for n, kwargs in reversed(self.calls) if n == name)


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CAULDRON_EGRESS_DIR", str(tmp_path / "egress-state"))
    return tmp_path / "egress-state"


@pytest.fixture
def stub_podman(monkeypatch):
    stub = StubPodman()
    monkeypatch.setattr(egress, "podman", stub)
    return stub


@pytest.fixture
def no_ca(monkeypatch):
    """Skip real openssl CA generation in unit tests."""
    monkeypatch.setattr(egress, "ensure_ca", lambda: egress.ca_dir())
    monkeypatch.setattr(egress, "refresh_trust", lambda: egress.trust_dir())


def make_policy(**overrides):
    policy = {
        "mode": "steer",
        "dns": ["9.9.9.9"],
        "inject_env": True,
        "allowed": {"example.com": "open"},
    }
    policy.update(overrides)
    return policy


def project_dir(tmp_path):
    directory = tmp_path / "myproject"
    directory.mkdir()
    return directory


class TestStateLayout:
    def test_state_dir_override(self, state_dir):
        assert egress.state_dir() == state_dir

    def test_state_dir_xdg(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CAULDRON_EGRESS_DIR", raising=False)
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        assert egress.state_dir() == tmp_path / "xdg" / "cauldron" / "egress"

    def test_project_key_stable_and_distinct(self, tmp_path):
        a = project_dir(tmp_path)
        b = tmp_path / "other"
        b.mkdir()
        assert egress.project_key(a) == egress.project_key(a)
        assert egress.project_key(a) != egress.project_key(b)

    def test_gateway_names(self):
        container, network = egress.gateway_names("abc123")
        assert container == "cauldron-egress-abc123"
        assert network == "cauldron-egress-abc123-net"

    def test_subnet_deterministic_in_range(self):
        first = egress.subnet_for("0" * 12)
        second = egress.subnet_for("0" * 12)
        assert first == second
        third = int(first["subnet"].split(".")[2])
        assert 1 <= third <= 250
        assert first["container_ip"].endswith(".2")
        assert first["gateway_ip"].endswith(".1")

    def test_published_port_range(self):
        port = egress.published_port("abcdefabcdef")
        assert 41000 <= port < 43000


class TestRenderers:
    def test_squid_conf_open_domains(self):
        policy = make_policy(allowed={"example.com": "open", "pypi.org": "open"})
        text = egress.render_squid_conf(policy, ["9.9.9.9"], False)
        assert "acl allowed_open dstdomain example.com pypi.org" in text
        assert "http_access allow allowed_open" in text
        assert "http_access deny all" in text
        assert "acl allowed_readonly" not in text
        assert "ssl_bump" not in text

    def test_squid_conf_readonly_method_order(self):
        policy = make_policy(allowed={"docs.example.com": "readonly"})
        text = egress.render_squid_conf(policy, ["9.9.9.9"], False)
        lines = text.splitlines()
        connect = lines.index("http_access allow CONNECT allowed_readonly")
        deny_method = lines.index("http_access deny !GET_HEAD allowed_readonly")
        allow = lines.index("http_access allow allowed_readonly")
        deny_all = lines.index("http_access deny all")
        assert connect < deny_method < allow < deny_all

    def test_squid_conf_interception(self):
        policy = make_policy(allowed={"docs.example.com": "readonly"})
        text = egress.render_squid_conf(policy, ["9.9.9.9"], True)
        assert "ssl-bump generate-host-certificates=on" in text
        assert f"cert={egress.GATEWAY_CA_MOUNT}/ca.crt" in text
        assert "ssl_bump bump allowed_readonly" in text
        assert "sslcrtd_program" in text

    def test_squid_conf_readonly_only_omits_open_splice(self):
        # An open-only splice rule would reference a never-defined ACL and
        # make Squid reject an otherwise-valid readonly-only config.
        policy = make_policy(allowed={"docs.example.com": "readonly"})
        text = egress.render_squid_conf(policy, ["9.9.9.9"], True)
        assert "ssl_bump splice allowed_open" not in text
        assert "ssl_bump bump allowed_readonly" in text
        assert "ssl_bump splice all" in text

    def test_squid_conf_interception_open_and_readonly(self):
        policy = make_policy(
            allowed={"example.com": "open", "docs.example.com": "readonly"}
        )
        text = egress.render_squid_conf(policy, ["9.9.9.9"], True)
        assert "ssl_bump splice allowed_open" in text
        assert "ssl_bump bump allowed_readonly" in text
        assert "ssl_bump splice all" in text

    def test_squid_conf_header_footer_and_constants(self):
        text = egress.render_squid_conf(
            make_policy(),
            ["9.9.9.9"],
            False,
            header="http_access allow localhost",
            footer="never_direct allow all",
        )
        assert text.index("# squid-header.conf") < text.index(
            "http_access allow allowed_open"
        )
        assert text.index("http_access deny all") < text.index("# squid-footer.conf")
        assert "pinger_enable off" in text
        assert "dns_nameservers 9.9.9.9" in text
        assert "readabletime" in text

    def test_squid_conf_empty_allow_list(self):
        policy = make_policy(allowed={})
        text = egress.render_squid_conf(policy, ["9.9.9.9"], False)
        assert "acl allowed_open" not in text
        assert "http_access allow allowed_open" not in text
        assert "http_access deny all" in text

    def test_dnsmasq_fake_ip(self):
        text = egress.render_dnsmasq_conf("10.89.5.2")
        assert "address=/#/10.89.5.2" in text
        assert "no-resolv" in text

    def test_policy_hash_changes_with_policy(self):
        base = egress.render_squid_conf(make_policy(), ["9.9.9.9"], False)
        other = egress.render_squid_conf(
            make_policy(allowed={"evil.com": "open"}), ["9.9.9.9"], False
        )
        dns = egress.render_dnsmasq_conf("10.89.1.2")
        first = egress.policy_hash(make_policy(), base, dns)
        again = egress.policy_hash(make_policy(), base, dns)
        changed = egress.policy_hash(make_policy(), other, dns)
        assert first == again
        assert first != changed


class TestBackendPolicy:
    def test_effective_policy_degrades_on_smolvm_enforce(self):
        policy = make_policy(
            mode="enforce", allowed={"a.com": "open", "b.com": "readonly"}
        )
        messages = []
        effective = egress.effective_policy(policy, "smolvm", warn=messages.append)
        assert set(effective["allowed"].values()) == {"open"}
        assert messages

    def test_effective_policy_keeps_podman(self):
        policy = make_policy(allowed={"b.com": "readonly"})
        assert egress.effective_policy(policy, "podman") is policy

    def test_interception_unavailable_on_smolvm_enforce(self):
        policy = make_policy(mode="enforce", allowed={"b.com": "readonly"})
        assert egress.interception_available(policy, "smolvm") is False
        assert egress.interception_available(policy, "podman") is True

    def test_allow_host_patterns(self):
        patterns = egress.allow_host_patterns(
            {".gitlab.kcl.ac.uk": "open", "example.com": "open"}
        )
        assert patterns == [
            "gitlab.kcl.ac.uk",
            "*.gitlab.kcl.ac.uk",
            "example.com",
        ]


class TestEnsureCa:
    def test_generates_and_chmods(self, state_dir, monkeypatch):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            directory = state_dir / "ca"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "ca.crt").write_text("crt")
            (directory / "ca.key").write_text("key")
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(egress.subprocess, "run", fake_run)
        directory = egress.ensure_ca()
        assert directory == state_dir / "ca"
        command = calls[0]
        assert command[:2] == ["openssl", "req"]
        assert "rsa:4096" in command and "3650" in command
        assert (directory / "ca.key").stat().st_mode & 0o777 == 0o600

    def test_idempotent(self, state_dir, monkeypatch):
        ca = state_dir / "ca"
        ca.mkdir(parents=True)
        (ca / "ca.crt").write_text("crt")
        (ca / "ca.key").write_text("key")
        monkeypatch.setattr(
            egress.subprocess,
            "run",
            lambda *a, **k: pytest.fail("openssl rerun"),
        )
        assert egress.ensure_ca() == ca


class TestReconcile:
    def test_writes_files_once(self, tmp_path, state_dir, stub_podman, no_ca):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        squid = spec["state_dir"] / "squid" / "squid.conf"
        assert squid.is_file()
        assert "acl allowed_open dstdomain example.com" in squid.read_text()
        assert spec["changed"] is True
        assert spec["image"].startswith("cauldron-egress:")

        again = egress.reconcile(base, make_policy(), "podman")
        assert again["changed"] is False

        changed = egress.reconcile(
            base, make_policy(allowed={"other.com": "open"}), "podman"
        )
        assert changed["changed"] is True

    def test_image_build_prefers_host_network(
        self, tmp_path, state_dir, no_ca, monkeypatch
    ):
        attempts = []

        class BuildRetry(StubPodman):
            def image_exists(self, image):
                return False

            def build_image(self, tag, dockerfile, context, build_network=None):
                attempts.append(build_network)
                rc = 0 if build_network is None else 1
                return subprocess.CompletedProcess([], rc, "", "boom" if rc else "")

        monkeypatch.setattr(egress, "podman", BuildRetry())
        base = project_dir(tmp_path)
        egress.reconcile(base, make_policy(), "podman")
        assert attempts == ["host", None]


class TestGatewayLifecycle:
    def test_start_steers_dual_homed(self, tmp_path, state_dir, stub_podman, no_ca):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)

        create = stub_podman.last("network_create")
        assert create["internal"] is True
        assert create["subnet"].startswith("10.89.")

        run = stub_podman.last("run_gateway")
        assert run["networks"][0] == "podman"
        assert run["networks"][1].endswith(f":ip={spec['subnet']['container_ip']}")
        targets = [m["target"] for m in run["mounts"]]
        assert "/etc/squid/squid.conf" in targets
        assert "/var/log/squid" in targets
        assert egress.GATEWAY_CA_MOUNT not in targets
        assert run["dns"] == ["9.9.9.9"]
        assert run["publish"] is None
        assert (spec["state_dir"] / "policy.hash").read_text().strip() == spec["hash"]

    def test_start_enforce_creates_internal_network(
        self, tmp_path, state_dir, stub_podman, no_ca
    ):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(mode="enforce", dns=[]), "podman")
        egress.start_gateway(spec)
        assert stub_podman.last("network_create")["internal"] is True

    def test_start_interception_mounts_ca(
        self, tmp_path, state_dir, stub_podman, no_ca
    ):
        base = project_dir(tmp_path)
        spec = egress.reconcile(
            base, make_policy(allowed={"docs.example.com": "readonly"}), "podman"
        )
        egress.start_gateway(spec)
        mounts = {
            m["target"]: m["source"] for m in stub_podman.last("run_gateway")["mounts"]
        }
        assert mounts[egress.GATEWAY_CA_MOUNT] == str(egress.ca_dir())

    def test_start_smolvm_steer_publishes_loopback_port(
        self, tmp_path, state_dir, stub_podman, no_ca
    ):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "smolvm")
        egress.start_gateway(spec)
        run = stub_podman.last("run_gateway")
        assert run["publish"] == f"127.0.0.1:{spec['published_port']}:3128"

    def test_start_failure_raises(
        self, tmp_path, state_dir, stub_podman, no_ca, monkeypatch
    ):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        monkeypatch.setattr(
            stub_podman,
            "run_gateway",
            lambda **kwargs: subprocess.CompletedProcess([], 1, "", "nope"),
        )
        with pytest.raises(RuntimeError, match="gateway start failed"):
            egress.start_gateway(spec)

    def test_stop_and_remove(self, tmp_path, state_dir, stub_podman, no_ca):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)
        logs = spec["state_dir"] / "logs"
        (logs / "access.log").write_text("line\n")

        egress.stop_gateway(spec)
        assert "stop_container" in stub_podman.names()
        assert stub_podman.running is False

        egress.remove_gateway(spec)
        assert "network_remove" in stub_podman.names()
        assert logs.is_dir()

        egress.remove_gateway(spec, purge_logs=True)
        assert not logs.exists()


class TestTargetSettings:
    def spec(self, tmp_path, policy, backend_type="podman"):
        return egress.render_state(project_dir(tmp_path), policy, backend_type)

    def test_podman_steer_attaches_both_networks(self, tmp_path, state_dir):
        spec = self.spec(tmp_path, make_policy())
        settings = egress.target_settings(spec, "podman")
        assert settings["networks"] == ["podman", spec["network"]]
        assert settings["dns"] == [spec["subnet"]["container_ip"]]

    def test_podman_steer_preserves_configured_network(self, tmp_path, state_dir):
        # A configured [container] network must stay the outbound attachment
        # (primary) with the egress network added, not be replaced by default.
        spec = self.spec(tmp_path, make_policy())
        settings = egress.target_settings(spec, "podman", container_network="devnet")
        assert settings["networks"] == ["devnet", spec["network"]]

    def test_podman_steer_host_network_left_untouched(self, tmp_path, state_dir):
        # host networking cannot carry the private attachment; leave the
        # configured network to run_container (steering bypassed, warned).
        spec = self.spec(tmp_path, make_policy())
        settings = egress.target_settings(spec, "podman", container_network="host")
        assert settings["networks"] is None

    def test_podman_trust_mount_shared_relabel(self, tmp_path, state_dir):
        spec = self.spec(tmp_path, make_policy())
        mounts = egress.target_settings(spec, "podman")["mounts"]
        trust = [m for m in mounts if m["target"] == egress.TARGET_TRUST_MOUNT]
        assert trust and trust[0]["options"] == "ro,z"

    def test_podman_enforce_private_only(self, tmp_path, state_dir):
        spec = self.spec(tmp_path, make_policy(mode="enforce"))
        settings = egress.target_settings(spec, "podman")
        assert settings["networks"] == [spec["network"]]

    def test_podman_injection_env(self, tmp_path, state_dir):
        spec = self.spec(tmp_path, make_policy())
        env = egress.target_settings(spec, "podman")["env"]
        gateway = f"http://{spec['subnet']['container_ip']}:3128"
        assert env["http_proxy"] == gateway
        assert env["HTTPS_PROXY"] == gateway
        assert env["no_proxy"] == egress.NO_PROXY_VALUE
        # Only the additive Node variable is set: a host-derived store would
        # replace the image's own roots if the replacing env vars were injected.
        assert env["NODE_EXTRA_CA_CERTS"] == f"{egress.TARGET_TRUST_MOUNT}/ca.crt"
        for key in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"):
            assert key not in env

    def test_inject_env_false_skips_env(self, tmp_path, state_dir):
        spec = self.spec(tmp_path, make_policy(inject_env=False))
        settings = egress.target_settings(spec, "podman")
        assert settings["env"] == {}
        assert settings["mounts"] == []
        assert settings["networks"]  # transport still applies

    def test_smolvm_steer_uses_loopback_gateway(self, tmp_path, state_dir):
        spec = self.spec(tmp_path, make_policy(), "smolvm")
        settings = egress.target_settings(spec, "smolvm")
        assert settings["net_backend"] == "virtio-net"
        assert settings["env"]["https_proxy"] == (
            f"http://{egress.SMOLVM_GUEST_GATEWAY}:{spec['published_port']}"
        )
        assert settings["allow_hosts"] == []

    def test_smolvm_enforce_uses_allowlist(self, tmp_path, state_dir):
        policy = make_policy(mode="enforce", allowed={".gitlab.kcl.ac.uk": "readonly"})
        spec = self.spec(tmp_path, policy, "smolvm")
        settings = egress.target_settings(spec, "smolvm")
        assert settings["allow_hosts"] == [
            "gitlab.kcl.ac.uk",
            "*.gitlab.kcl.ac.uk",
        ]
        assert settings["env"] == {}


class TestEnvMerge:
    def test_warns_on_overridden_keys(self):
        user = {"http_proxy": "http://user:3128", "KEEP": "1"}
        messages = []
        merged = egress.merge_injected_env(
            user, {"http_proxy": "http://gw:3128"}, warn=messages.append
        )
        assert merged["http_proxy"] == "http://gw:3128"
        assert merged["KEEP"] == "1"
        assert messages == ["Egress injection overrides [env] 'http_proxy'"]


class TestContradictoryOptions:
    def test_enforce_refuses_podman_socket(self):
        message, _ = egress.contradictory_options(
            make_policy(mode="enforce"), None, True, "podman"
        )
        assert message and "podman_socket" in message

    def test_enforce_refuses_host_network_on_podman(self):
        message, _ = egress.contradictory_options(
            make_policy(mode="enforce"), "host", False, "podman"
        )
        assert message and "host" in message

    def test_steer_warns(self):
        message, warns = egress.contradictory_options(
            make_policy(), "host", False, "podman"
        )
        assert message is None
        assert warns

    def test_clean(self):
        message, warns = egress.contradictory_options(
            make_policy(mode="enforce"), None, False, "podman"
        )
        assert message is None
        assert warns == []

    def test_smolvm_enforce_refuses_empty_allowlist(self):
        message, _ = egress.contradictory_options(
            make_policy(mode="enforce", allowed={}), None, False, "smolvm"
        )
        assert message and "deny-all" in message

    def test_smolvm_enforce_allows_nonempty_allowlist(self):
        message, _ = egress.contradictory_options(
            make_policy(mode="enforce", allowed={"a.com": "open"}),
            None,
            False,
            "smolvm",
        )
        assert message is None

    def test_podman_enforce_allows_empty_allowlist(self):
        # podman enforce with no allowed hosts is a valid deny-all (the gateway
        # denies everything and the internal network isolates the target).
        message, _ = egress.contradictory_options(
            make_policy(mode="enforce", allowed={}), None, False, "podman"
        )
        assert message is None


class TestStatus:
    def test_status_fields(self, tmp_path, state_dir, stub_podman, no_ca):
        base = project_dir(tmp_path)
        policy = make_policy(allowed={"a.com": "open", "b.com": "readonly"})
        status = egress.gateway_status(base, policy, "podman")
        assert status["backend"] == "podman"
        assert status["mode"] == "steer"
        assert status["allowed_open"] == 1
        assert status["allowed_readonly"] == 1
        assert status["interception"] is True
        assert status["gateway_running"] is False
        assert status["stale_policy"] is False
        assert status["proxy_address"]

    def test_stale_after_policy_change(self, tmp_path, state_dir, stub_podman, no_ca):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)
        status = egress.gateway_status(
            base, make_policy(allowed={"changed.com": "open"}), "podman"
        )
        assert status["stale_policy"] is True

    def test_probe_delegates(self, tmp_path, state_dir, stub_podman, no_ca):
        spec = egress.render_state(project_dir(tmp_path), make_policy(), "podman")
        assert egress.probe_raw_egress(spec) == "blocked"
        stub_podman.leak = True
        assert egress.probe_raw_egress(spec) == "leak"


class TestTrustBundle:
    def test_bundle_appends_ca(self, state_dir, monkeypatch, tmp_path):
        fake_system = tmp_path / "system-ca.pem"
        fake_system.write_bytes(b"SYSTEM\n")
        monkeypatch.setattr(egress, "SYSTEM_CA_BUNDLES", (str(fake_system),))
        ca = state_dir / "ca"
        ca.mkdir(parents=True)
        (ca / "ca.crt").write_bytes(b"MYCA\n")
        (ca / "ca.key").write_bytes(b"KEY\n")
        directory = egress.refresh_trust()
        bundle = (directory / "ca-bundle.crt").read_bytes()
        assert bundle == b"SYSTEM\n" + b"\n" + b"MYCA\n"
        assert (directory / "ca.crt").read_bytes() == b"MYCA\n"


class TestUpstreamDns:
    def test_drops_loopback(self):
        assert egress._drop_loopback(["127.0.0.53", "1.1.1.1", "::1"]) == ["1.1.1.1"]

    def test_policy_loopback_falls_back(self, monkeypatch):
        monkeypatch.setattr(egress, "_host_resolvers", lambda: ["9.9.9.9"])
        assert egress.upstream_dns(make_policy(dns=["127.0.0.1"])) == ["9.9.9.9"]

    def test_policy_routable_kept(self):
        assert egress.upstream_dns(make_policy(dns=["1.0.0.1"])) == ["1.0.0.1"]


class TestAllocation:
    def test_seed_deterministic(self):
        assert egress.resolve_allocation("ab" * 6) == egress.resolve_allocation(
            "ab" * 6
        )

    def test_claim_avoids_collisions(self, state_dir, monkeypatch):
        monkeypatch.setattr(egress, "_third_seed", lambda k: 5)
        monkeypatch.setattr(egress, "_port_seed", lambda k: 41001)
        assert egress.claim_allocation("aaaa") == (5, 41001)
        assert egress.claim_allocation("bbbb") == (6, 41002)
        # stable and re-readable across calls
        assert egress.claim_allocation("bbbb") == (6, 41002)
        assert egress.resolve_allocation("bbbb") == (6, 41002)

    def test_unclaimed_resolve_avoids_claimed(self, state_dir, monkeypatch):
        monkeypatch.setattr(egress, "_third_seed", lambda k: 5)
        monkeypatch.setattr(egress, "_port_seed", lambda k: 41001)
        egress.claim_allocation("aaaa")
        assert egress.resolve_allocation("bbbb") == (6, 41002)


class TestRestartDecision:
    def test_no_restart_when_applied_matches(
        self, tmp_path, state_dir, stub_podman, no_ca
    ):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)
        assert egress.needs_restart(spec) is False

    def test_restart_when_not_running(self, tmp_path, state_dir, stub_podman, no_ca):
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)
        stub_podman.running = False
        assert egress.needs_restart(spec) is True

    def test_restart_on_stale_policy_after_check(
        self, tmp_path, state_dir, stub_podman, no_ca
    ):
        # `check` rewrites the files for a new policy but does not restart; the
        # next reconcile sees identical files yet must still restart because the
        # applied (marker) hash no longer matches the desired hash.
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)
        spec2 = egress.reconcile(
            base, make_policy(allowed={"changed.com": "open"}), "podman"
        )
        assert spec2["changed"] is True  # files did change here too
        assert egress.needs_restart(spec2) is True

    def test_restart_after_ca_rotation(
        self, tmp_path, state_dir, stub_podman, monkeypatch
    ):
        monkeypatch.setattr(egress, "refresh_trust", lambda: egress.trust_dir())

        def fake_ensure_ca():
            directory = egress.ca_dir()
            directory.mkdir(parents=True, exist_ok=True)
            if not (directory / "ca.crt").is_file():
                (directory / "ca.crt").write_bytes(b"CA-ONE")
                (directory / "ca.key").write_bytes(b"k")
            return directory

        monkeypatch.setattr(egress, "ensure_ca", fake_ensure_ca)
        base = project_dir(tmp_path)
        spec = egress.reconcile(base, make_policy(), "podman")
        egress.start_gateway(spec)
        assert egress.needs_restart(spec) is False
        (egress.ca_dir() / "ca.crt").write_bytes(b"CA-TWO")
        rotated = egress.reconcile(base, make_policy(), "podman")
        assert rotated["hash"] != spec["hash"]
        assert egress.needs_restart(rotated) is True


class TestHashCoverage:
    def test_hash_includes_ca_fingerprint(self, tmp_path, state_dir, no_ca):
        base = project_dir(tmp_path)
        ca = state_dir / "ca"
        ca.mkdir(parents=True)
        (ca / "ca.crt").write_bytes(b"OLD")
        first = egress.render_state(base, make_policy(), "podman")["hash"]
        (ca / "ca.crt").write_bytes(b"NEW")
        second = egress.render_state(base, make_policy(), "podman")["hash"]
        assert first != second

    def test_hash_includes_launch_settings(self, tmp_path, state_dir, no_ca):
        base = project_dir(tmp_path)
        policy = make_policy()
        podman_hash = egress.render_state(base, policy, "podman")["hash"]
        # smolvm steer publishes a loopback port and is a different backend:
        # same files, different launch settings, so a different desired hash.
        smolvm_hash = egress.render_state(base, policy, "smolvm")["hash"]
        assert podman_hash != smolvm_hash
