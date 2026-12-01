"""Live integration tests for the egress gateway (FEAT05).

These run against the host Podman: the gateway image is really built, the
private network really created, and a throwaway target container on the
private network really proxies through Squid. They are slow (the image
build pulls Debian plus Squid) and skip cleanly without a Podman service.
"""

import subprocess
import time

import pytest

from cauldron import egress, podman

POLICY = {
    "mode": "steer",
    "dns": ["1.1.1.1", "8.8.8.8"],
    "inject_env": True,
    "allowed": {"example.com": "open", "httpbin.org": "readonly"},
}


@pytest.fixture
def gateway(tmp_path, monkeypatch, podman_service):
    monkeypatch.setenv("CAULDRON_EGRESS_DIR", str(tmp_path / "egress-state"))
    base = tmp_path / "project"
    base.mkdir()
    spec = egress.reconcile(base, POLICY, "podman", warn=lambda message: None)
    egress.start_gateway(spec)
    _wait_for_gateway(spec)
    yield base, spec
    egress.teardown(base, purge_logs=True)


def _wait_for_gateway(spec, attempts=20):
    """Poll the proxy until Squid answers (it starts in the background)."""
    import time

    gateway_url = f"http://{spec['subnet']['container_ip']}:3128"
    for _ in range(attempts):
        result = podman._run(
            [
                "run",
                "--rm",
                "--network",
                spec["network"],
                "--entrypoint",
                "curl",
                spec["image"],
                "-s",
                "-o",
                "/dev/null",
                "--max-time",
                "5",
                "-x",
                gateway_url,
                "http://example.com/",
            ],
            quiet=True,
        )
        if result.returncode == 0:
            return
        time.sleep(2)
    raise AssertionError("gateway did not become ready")


def _run_in_target(spec, curl_args):
    """Curl from a throwaway container attached only to the private net."""
    args = [
        "run",
        "--rm",
        "--network",
        spec["network"],
        "--dns",
        spec["subnet"]["container_ip"],
        "--entrypoint",
        "curl",
        spec["image"],
        "-s",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "--max-time",
        "20",
        "-x",
        f"http://{spec['subnet']['container_ip']}:3128",
        *curl_args,
    ]
    result = podman._run(args, quiet=True)
    return result.stdout.strip(), result.returncode


def test_ca_is_valid(tmp_path, monkeypatch, podman_service):
    monkeypatch.setenv("CAULDRON_EGRESS_DIR", str(tmp_path / "egress-state"))
    directory = egress.ensure_ca()
    check = subprocess.run(
        ["openssl", "x509", "-in", str(directory / "ca.crt"), "-noout"],
        capture_output=True,
    )
    assert check.returncode == 0
    assert (directory / "ca.key").stat().st_mode & 0o077 == 0


def test_gateway_filters_proxy_traffic(gateway):
    _, spec = gateway
    code, rc = _run_in_target(spec, ["http://example.com/"])
    assert (code, rc) == ("200", 0)

    code, _ = _run_in_target(spec, ["http://example.org/"])
    assert code == "403"

    code, _ = _run_in_target(spec, ["http://httpbin.org/get"])
    assert code == "200"

    code, _ = _run_in_target(spec, ["-X", "POST", "http://httpbin.org/post"])
    assert code == "403"

    log_path = spec["state_dir"] / "logs" / "access.log"
    log = ""
    for _ in range(10):
        if log_path.is_file():
            log = log_path.read_text()
            if "TCP_DENIED" in log:
                break
        time.sleep(1)
    assert "TCP_DENIED" in log
    assert "example.org" in log


def test_gateway_dns_answers_fake_ip(gateway):
    _, spec = gateway
    # The fake-IP resolver is the target's only nameserver; every query
    # must resolve to the gateway address.
    result = podman._run(
        [
            "run",
            "--rm",
            "--network",
            spec["network"],
            "--dns",
            spec["subnet"]["container_ip"],
            "--entrypoint",
            "getent",
            spec["image"],
            "hosts",
            "denied.invalid",
        ],
        quiet=True,
    )
    assert spec["subnet"]["container_ip"] in result.stdout


def test_readonly_tls_is_intercepted(gateway):
    _, spec = gateway
    gateway_url = f"http://{spec['subnet']['container_ip']}:3128"
    ca = egress.ca_crt_path()

    # Interception: the TLS leaf for a readonly domain is issued by the
    # Cauldron CA, so curl trusts it when given only that CA.
    bumped = podman._run(
        [
            "run",
            "--rm",
            "--network",
            spec["network"],
            "--dns",
            spec["subnet"]["container_ip"],
            "--entrypoint",
            "curl",
            "-v",
            f"{ca}:/ca.crt:ro",
            spec["image"],
            "-s",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--max-time",
            "20",
            "--cacert",
            "/ca.crt",
            "-x",
            gateway_url,
            "https://httpbin.org/get",
        ],
        quiet=True,
    )
    assert bumped.stdout.strip() == "200"

    # An open domain is never bumped: the passthrough TLS validates against
    # the image's system trust store (not the Cauldron CA).
    spliced = podman._run(
        [
            "run",
            "--rm",
            "--network",
            spec["network"],
            "--dns",
            spec["subnet"]["container_ip"],
            "--entrypoint",
            "curl",
            spec["image"],
            "-s",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--max-time",
            "20",
            "-x",
            gateway_url,
            "https://example.com/",
        ],
        quiet=True,
    )
    assert spliced.stdout.strip() in {"200", "301", "302"}


def test_rm_style_teardown_removes_everything(tmp_path, monkeypatch, podman_service):
    monkeypatch.setenv("CAULDRON_EGRESS_DIR", str(tmp_path / "egress-state"))
    base = tmp_path / "project"
    base.mkdir()
    spec = egress.reconcile(base, POLICY, "podman", warn=lambda message: None)
    egress.start_gateway(spec)
    assert podman.container_running(spec["container"])

    egress.teardown(base, purge_logs=True)
    assert not podman.container_exists(spec["container"])
    assert not podman.network_exists(spec["network"])
    assert not (spec["state_dir"] / "logs").exists()
