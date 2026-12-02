"""Egress-control gateway control plane (FEAT05).

Renders Squid/dnsmasq configuration from the effective ``[network]`` policy,
owns the host CA and the per-project gateway container lifecycle, and
computes the per-backend target settings (networks, DNS, proxy/CA env).
The gateway container always runs on the host Podman regardless of the
project's backend; the backend-specific enforcement transports live in the
backend modules and the CLI that wires them together.
"""

import hashlib
import ipaddress
import json
import os
import pathlib
import subprocess
import time
import warnings

from cauldron import podman

PROXY_PORT = 3128
GATEWAY_PREFIX = "cauldron-egress"
GATEWAY_IMAGE_FAMILY = "cauldron-egress"
GATEWAY_CA_MOUNT = "/etc/cauldron-ca"
TARGET_TRUST_MOUNT = "/etc/cauldron-egress"
NO_PROXY_VALUE = "localhost,127.0.0.1,::1"
SMOLVM_GUEST_GATEWAY = "100.96.0.1"
PROBE_URL = "http://1.1.1.1/"
DEFAULT_UPSTREAM_DNS = ("1.1.1.1", "8.8.8.8")
SYSTEM_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
)
SUBNET_THIRD_SPAN = 250
PORT_BASE = 41000
PORT_SPAN = 2000


def state_dir():
    """Return the host-wide egress state directory."""
    override = os.environ.get("CAULDRON_EGRESS_DIR")
    if override:
        return pathlib.Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(
        pathlib.Path.home() / ".local" / "share"
    )
    return pathlib.Path(base) / "cauldron" / "egress"


def ca_dir():
    return state_dir() / "ca"


def ca_crt_path():
    return ca_dir() / "ca.crt"


def ca_fingerprint():
    """Return a fingerprint of the host CA cert, or "" when it is absent.

    Folded into the desired-state hash so rotating the CA invalidates a
    running gateway's applied state and reconciliation restarts it (the
    gateway keeps signing with its in-memory CA until it is restarted).
    """
    crt = ca_crt_path()
    if crt.is_file():
        return hashlib.sha256(crt.read_bytes()).hexdigest()
    return ""


def trust_dir():
    """Return the directory mounted into targets for CA trust."""
    return state_dir() / "trust"


def project_key(project_dir):
    """Return the stable 12-hex state/naming key for a project directory."""
    resolved = str(pathlib.Path(project_dir).resolve())
    return hashlib.sha256(resolved.encode()).hexdigest()[:12]


def project_state_dir(project_dir, key=None):
    """Return the per-project gateway state directory."""
    key = key or project_key(project_dir)
    name = pathlib.Path(project_dir).resolve().name or "project"
    return state_dir() / f"{name}-{key}"


def gateway_names(key):
    """Return the (container, network) names for a project key."""
    return f"{GATEWAY_PREFIX}-{key}", f"{GATEWAY_PREFIX}-{key}-net"


def _third_seed(key):
    """Return the hash-derived subnet third octet (1..SUBNET_THIRD_SPAN)."""
    return 1 + int(key, 16) % SUBNET_THIRD_SPAN


def _port_seed(key):
    """Return the hash-derived published proxy port (PORT_BASE..+SPAN)."""
    return PORT_BASE + int(key, 16) % PORT_SPAN


def _subnet_from_third(third):
    """Return the IPv4 plan dict for a subnet third octet."""
    net = ipaddress.IPv4Network(f"10.89.{third}.0/24")
    return {
        "subnet": str(net),
        "gateway_ip": str(net[1]),
        "container_ip": str(net[2]),
        "ip_range": f"{net[32]}-{net[63]}",
    }


def subnet_for(key):
    """Return the deterministic IPv4 plan derived from a project key."""
    return _subnet_from_third(_third_seed(key))


def published_port(key):
    """Return the host loopback port the proxy is published on for smolvm."""
    return _port_seed(key)


def allocations_path():
    """Return the host-wide subnet/port allocation ledger path."""
    return state_dir() / "allocations.json"


def load_allocations():
    """Return the persisted project->allocation ledger, or {} when absent."""
    try:
        data = json.loads(allocations_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_third_port(key, ledger):
    """Return a key's (subnet third, published port), avoiding other keys.

    A key already in the ledger keeps its recorded allocation (first come,
    first served). Otherwise the hash-derived seed is the first candidate,
    linearly probing forward past the values already claimed by *other*
    projects so two distinct projects never share a subnet or a published
    loopback port.
    """
    entry = ledger.get(key)
    if isinstance(entry, dict) and "third" in entry and "port" in entry:
        return entry["third"], entry["port"]
    taken_thirds = {
        e["third"]
        for k, e in ledger.items()
        if k != key and isinstance(e, dict) and "third" in e
    }
    taken_ports = {
        e["port"]
        for k, e in ledger.items()
        if k != key and isinstance(e, dict) and "port" in e
    }
    third = _third_seed(key)
    for _ in range(SUBNET_THIRD_SPAN):
        if third not in taken_thirds:
            break
        third = 1 + (third % SUBNET_THIRD_SPAN)
    port = _port_seed(key)
    for _ in range(PORT_SPAN):
        if port not in taken_ports:
            break
        port = PORT_BASE + ((port - PORT_BASE + 1) % PORT_SPAN)
    return third, port


def resolve_allocation(key):
    """Return a key's (third, port) as currently allocated, without writing."""
    return _resolve_third_port(key, load_allocations())


def claim_allocation(key):
    """Persist a key's subnet/port allocation (allocating on first use)."""
    ledger = load_allocations()
    third, port = _resolve_third_port(key, ledger)
    if ledger.get(key) != {"third": third, "port": port}:
        ledger[key] = {"third": third, "port": port}
        path = allocations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ledger))
    return third, port


def ensure_ca():
    """Generate the host-wide CA once (openssl); return its directory."""
    directory = ca_dir()
    directory.mkdir(parents=True, exist_ok=True)
    crt = directory / "ca.crt"
    key = directory / "ca.key"
    if crt.is_file() and key.is_file():
        return directory
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:4096",
            "-sha256",
            "-days",
            "3650",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(crt),
            "-subj",
            "/CN=Cauldron Egress CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
        capture_output=True,
    )
    key.chmod(0o600)
    return directory


def rotate_ca():
    """Regenerate the host CA in place and refresh the trust bundle."""
    directory = ca_dir()
    for path in (directory / "ca.crt", directory / "ca.key"):
        path.unlink(missing_ok=True)
    ensure_ca()
    return refresh_trust()


def refresh_trust():
    """Rebuild the target-facing trust directory; return it."""
    ensure_ca()
    directory = trust_dir()
    directory.mkdir(parents=True, exist_ok=True)
    ca = ca_crt_path().read_bytes()
    (directory / "ca.crt").write_bytes(ca)
    bundle = b"".join(
        pathlib.Path(path).read_bytes()
        for path in SYSTEM_CA_BUNDLES
        if pathlib.Path(path).is_file()
    )
    (directory / "ca-bundle.crt").write_bytes(bundle + b"\n" + ca if bundle else ca)
    return directory


GATEWAY_DOCKERFILE = """FROM docker.io/library/debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \\
        squid-openssl openssl dnsmasq curl \\
    && rm -rf /var/lib/apt/lists/*
COPY start.sh /usr/local/bin/start.sh
RUN chmod +x /usr/local/bin/start.sh
ENTRYPOINT ["/usr/local/bin/start.sh"]
"""

GATEWAY_START_SH = """#!/bin/sh
umask 022
rm -f /tmp/squid.pid /run/squid.pid
find /var/spool/squid \\( -name cycle -o -name 'squid-cache*.shm' -o -name lock \\) \\
    -delete 2>/dev/null
mkdir -p /var/spool/squid /var/spool/squid_ssba /var/log/squid
chown -R proxy:proxy /var/spool/squid /var/spool/squid_ssba /var/log/squid
if grep -q '^sslcrtd_program ' /etc/squid/squid.conf; then
    line=$(sed -n 's/^sslcrtd_program //p' /etc/squid/squid.conf)
    prog=${line%% *}
    args=${line#* }
    store=$(echo "$args" | sed -n 's/.* -s \\([^ ]*\\).*/\\1/p')
    rm -rf "$store"
    "$prog" -c $args || exit 1
    chown -R proxy:proxy "$store"
fi
rm -f /tmp/squid.pid /run/squid.pid
touch /var/log/squid/access.log
chmod 666 /var/log/squid/access.log
dnsmasq --conf-file=/etc/dnsmasq.conf
exec squid -N -f /etc/squid/squid.conf 2>/var/log/squid/stderr.log
"""


def gateway_image_tag():
    """Return the content-hashed tag of the gateway image."""
    digest = hashlib.sha256((GATEWAY_DOCKERFILE + GATEWAY_START_SH).encode())
    return f"{GATEWAY_IMAGE_FAMILY}:{digest.hexdigest()[:12]}"


def gateway_build_dir():
    return state_dir() / "gateway-build" / gateway_image_tag().split(":")[1]


def ensure_gateway_image():
    """Build the gateway image when absent; return its tag."""
    tag = gateway_image_tag()
    if podman.image_exists(tag):
        return tag
    context = gateway_build_dir()
    context.mkdir(parents=True, exist_ok=True)
    dockerfile = context / "Dockerfile"
    dockerfile.write_text(GATEWAY_DOCKERFILE)
    start_sh = context / "start.sh"
    start_sh.write_text(GATEWAY_START_SH)
    start_sh.chmod(0o755)
    result = podman.build_image(tag, dockerfile, context, build_network="host")
    if result.returncode != 0:
        # Degraded or locked-down builders may refuse the host network; the
        # default builder network is the fallback. Builds are out of policy
        # scope either way (the gateway image is Cauldron's own recipe).
        result = podman.build_image(tag, dockerfile, context)
    if result.returncode != 0:
        raise RuntimeError(f"gateway image build failed:\n{result.stderr}")
    return tag


def _is_loopback(address):
    """Return True when an address is loopback (unusable from the gateway)."""
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _drop_loopback(servers):
    """Drop loopback nameservers a container cannot reach as upstreams."""
    return [s for s in servers if not _is_loopback(s)]


def _host_resolvers():
    """Return the host's routable resolv.conf nameservers, or the defaults.

    A loopback stub (e.g. systemd-resolved's 127.0.0.53) is dropped: copied
    into the gateway it would point Squid at its own container instead of a
    real resolver.
    """
    servers = []
    try:
        text = pathlib.Path("/etc/resolv.conf").read_text()
    except OSError:
        return list(DEFAULT_UPSTREAM_DNS)
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            servers.append(parts[1])
    return _drop_loopback(servers) or list(DEFAULT_UPSTREAM_DNS)


def upstream_dns(policy):
    """Return the gateway's upstream resolver addresses for a policy."""
    servers = _drop_loopback(list(policy["dns"])) if policy["dns"] else []
    return servers or _host_resolvers()


def interception_available(policy, backend_type):
    """Return True when TLS interception and method filtering can apply."""
    if backend_type == "smolvm" and policy["mode"] == "enforce":
        return False
    return any(kind == "readonly" for kind in policy["allowed"].values())


def effective_policy(policy, backend_type, warn=None):
    """Return the policy as the backend can honour it.

    smolvm enforce cannot route through the gateway (the hostname allowlist
    refuses the gateway hop), so ``readonly`` degrades to ``open`` there.
    """
    if backend_type == "smolvm" and policy["mode"] == "enforce":
        degraded = {domain: "open" for domain in policy["allowed"]}
        if degraded != policy["allowed"]:
            (warn or warnings.warn)(
                "smolvm enforce cannot filter methods inside TLS; readonly "
                "domains degrade to open"
            )
        return {**policy, "allowed": degraded}
    return policy


def allow_host_patterns(allowed):
    """Map allowed domains onto smolvm ``--allow-host-pattern`` values."""
    patterns = []
    for domain in sorted(allowed):
        if domain.startswith("."):
            patterns += [domain[1:], f"*{domain}"]
        else:
            patterns.append(domain)
    return patterns


def render_squid_conf(policy, upstream, interception, header="", footer=""):
    """Render squid.conf for a policy; header/footer are user overrides."""
    open_domains = sorted(d for d, kind in policy["allowed"].items() if kind == "open")
    readonly_domains = sorted(
        d for d, kind in policy["allowed"].items() if kind == "readonly"
    )

    port = "http_port 3128"
    if interception:
        port += (
            " ssl-bump generate-host-certificates=on"
            f" cert={GATEWAY_CA_MOUNT}/ca.crt key={GATEWAY_CA_MOUNT}/ca.key"
        )
    lines = [
        port,
        "",
        "acl SSL_ports port 443",
        "acl Safe_ports port 80 443 8080 8443",
        "acl GET_HEAD method GET HEAD",
        "acl CONNECT method CONNECT",
    ]
    if open_domains:
        lines.append("acl allowed_open dstdomain " + " ".join(open_domains))
    if readonly_domains:
        lines.append("acl allowed_readonly dstdomain " + " ".join(readonly_domains))
    if interception:
        lines += [""]
        if open_domains:
            lines.append("ssl_bump splice allowed_open")
        if readonly_domains:
            lines.append("ssl_bump bump allowed_readonly")
        lines.append("ssl_bump splice all")
    lines += [
        "",
        "http_access deny !Safe_ports",
        "http_access deny CONNECT !SSL_ports",
    ]
    if header.strip():
        lines += ["", "# squid-header.conf", header.strip()]
    if open_domains:
        lines.append("http_access allow allowed_open")
    if readonly_domains:
        lines += [
            "http_access allow CONNECT allowed_readonly",
            "http_access deny !GET_HEAD allowed_readonly",
            "http_access allow allowed_readonly",
        ]
    lines.append("http_access deny all")
    if footer.strip():
        lines += ["", "# squid-footer.conf", footer.strip()]
    lines += [
        "",
        "dns_nameservers " + " ".join(upstream),
        "cache_mem 32 MB",
        "logformat readabletime %tl %6tr %>a %Ss/%03>Hs %<st %rm %ru %[un %Sh/%<a %mt",
        # The file is pre-created by the start script as the container root
        # (the host user under rootless Podman) with mode 0666, so Squid's
        # daemon writer appends to a host-owned, host-readable file instead of
        # creating a proxy-owned 0640 one the host cannot read.
        "access_log daemon:/var/log/squid/access.log readabletime",
        "pid_filename /tmp/squid.pid",
        "coredump_dir /var/spool/squid",
        "pinger_enable off",
    ]
    if interception:
        lines.append(
            "sslcrtd_program /usr/lib/squid/security_file_certgen"
            " -s /var/spool/squid/ssl_db -M 8MB"
        )
    return "\n".join(lines) + "\n"


def render_dnsmasq_conf(container_ip):
    """Render dnsmasq.conf: every name resolves to the gateway (fake-IP)."""
    return (
        "\n".join(
            [
                "port=53",
                "no-resolv",
                f"address=/#/{container_ip}",
                "user=root",
                "pid-file=/tmp/dnsmasq.pid",
                "bind-interfaces",
            ]
        )
        + "\n"
    )


def read_override(directory, name):
    """Return a user override file's contents, or "" when absent."""
    path = pathlib.Path(directory) / name
    return path.read_text() if path.is_file() else ""


def policy_hash(
    policy,
    squid_conf,
    dnsmasq_conf,
    image="",
    published_port=None,
    backend_type="",
    ca="",
):
    """Return the desired-state hash for a rendered policy.

    The hash covers the rendered configs *and* the gateway launch settings
    (image, published loopback port, backend) and the CA fingerprint, so a
    change to any of them — not just a file diff — marks a running gateway as
    stale and forces a restart.
    """
    blob = (
        json.dumps(
            {
                "policy": policy,
                "image": image,
                "published_port": published_port,
                "backend_type": backend_type,
                "ca": ca,
            },
            sort_keys=True,
        )
        + squid_conf
        + dnsmasq_conf
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def render_state(project_dir, policy, backend_type, warn=None):
    """Render the desired gateway state for a project; return a spec dict."""
    policy = effective_policy(policy, backend_type, warn)
    key = project_key(project_dir)
    container, network = gateway_names(key)
    state = project_state_dir(project_dir, key)
    third, port = resolve_allocation(key)
    subnet = _subnet_from_third(third)
    interception = interception_available(policy, backend_type)
    upstream = upstream_dns(policy)
    header = read_override(state / "squid", "squid-header.conf")
    footer = read_override(state / "squid", "squid-footer.conf")
    squid_conf = render_squid_conf(policy, upstream, interception, header, footer)
    dnsmasq_conf = render_dnsmasq_conf(subnet["container_ip"])
    steer_on_smolvm = backend_type == "smolvm" and policy["mode"] == "steer"
    publish = port if steer_on_smolvm else None
    image = gateway_image_tag()
    return {
        "key": key,
        "container": container,
        "network": network,
        "subnet": subnet,
        "state_dir": state,
        "image": image,
        "policy": policy,
        "interception": interception,
        "dns": upstream,
        "published_port": publish,
        "squid_conf": squid_conf,
        "dnsmasq_conf": dnsmasq_conf,
        "hash": policy_hash(
            policy,
            squid_conf,
            dnsmasq_conf,
            image=image,
            published_port=publish,
            backend_type=backend_type,
            ca=ca_fingerprint(),
        ),
        "backend_type": backend_type,
    }


def applied_hash(spec):
    """Return the hash the running gateway was started under, or None."""
    marker = spec["state_dir"] / "policy.hash"
    return marker.read_text().strip() if marker.is_file() else None


def needs_restart(spec):
    """Return True when the gateway is absent or not up to the desired hash.

    Compares the gateway's applied hash (recorded when it was started) with
    the freshly rendered desired hash, so a policy edit made by another
    command (``check`` rewrites the files without restarting), a CA rotation,
    or a backend/launch-settings change all force a restart — a plain file
    diff would miss every one of them.
    """
    return (
        not podman.container_running(spec["container"])
        or applied_hash(spec) != spec["hash"]
    )


def applied_target_hash(spec):
    """Return the hash the target container was created under, or None."""
    marker = spec["state_dir"] / "target.hash"
    return marker.read_text().strip() if marker.is_file() else None


def record_target_hash(spec):
    """Record the hash a target container was created under."""
    (spec["state_dir"] / "target.hash").write_text(spec["hash"] + "\n")


def reconcile(project_dir, policy, backend_type, warn=None):
    """Render and deploy the gateway config; return the spec.

    Files are written atomically and only when changed; ``spec["changed"]``
    reports whether the deployed config differs from what was rendered, and
    the caller restarts the gateway when it is True or the gateway is not
    running.
    """
    ensure_ca()
    claim_allocation(project_key(project_dir))
    refresh_trust()
    spec = render_state(project_dir, policy, backend_type, warn)
    state = spec["state_dir"]
    (state / "squid").mkdir(parents=True, exist_ok=True)
    (state / "logs").mkdir(parents=True, exist_ok=True)

    changed = False
    for name, text in (
        (state / "squid" / "squid.conf", spec["squid_conf"]),
        (state / "dnsmasq.conf", spec["dnsmasq_conf"]),
    ):
        current = name.read_text() if name.is_file() else None
        if current != text:
            tmp = name.with_name(name.name + ".new")
            tmp.write_text(text)
            tmp.replace(name)
            changed = True

    spec["image"] = ensure_gateway_image()
    spec["changed"] = changed
    return spec


def ensure_network(spec):
    """Create the private egress network when absent.

    The network is always internal: the gateway is dual-homed and reaches
    upstreams through its own default network, and steer-mode targets keep
    their own default-network attachment for outbound. Attaching members to
    a shared non-internal bridge only asks netavark for NAT/state that no
    Cauldron container uses (and which some nested runtimes handle badly).
    """
    if podman.network_exists(spec["network"]):
        return
    result = podman.network_create(
        spec["network"],
        internal=True,
        subnet=spec["subnet"]["subnet"],
        gateway=spec["subnet"]["gateway_ip"],
        ip_range=spec["subnet"]["ip_range"],
    )
    if result.returncode != 0:
        raise RuntimeError(f"egress network create failed: {result.stderr}")


def _wait_gateway_ready(container, timeout=8.0, interval=0.4):
    """Wait until the gateway container is up and has stayed up.

    The container's foreground process *is* Squid (the start script execs it),
    so a container that dies — e.g. Squid rejected the rendered config — stops
    being ``running`` shortly after launch. Confirming it is still running
    across a settle window proves it booted before the target is allowed to
    start against it, instead of trusting a detached ``run`` return code.
    """
    deadline = time.monotonic() + timeout
    stable = 0
    while time.monotonic() < deadline:
        if podman.container_running(container):
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
        time.sleep(interval)
    raise RuntimeError(f"egress gateway {container} did not stay running")


def start_gateway(spec):
    """(Re)start the gateway container for a reconciled spec."""
    ensure_network(spec)
    if podman.container_exists(spec["container"]):
        podman.remove_container(spec["container"], force=True)
    state = spec["state_dir"]
    mounts = [
        {
            "source": str(state / "squid" / "squid.conf"),
            "target": "/etc/squid/squid.conf",
            "options": "ro",
        },
        {
            "source": str(state / "dnsmasq.conf"),
            "target": "/etc/dnsmasq.conf",
            "options": "ro",
        },
        {"source": str(state / "logs"), "target": "/var/log/squid", "options": "rw"},
    ]
    if spec["interception"]:
        mounts.append(
            {"source": str(ca_dir()), "target": GATEWAY_CA_MOUNT, "options": "ro"}
        )
    publish = None
    if spec["published_port"]:
        publish = f"127.0.0.1:{spec['published_port']}:{PROXY_PORT}"
    result = podman.run_gateway(
        name=spec["container"],
        image=spec["image"],
        networks=[
            podman.DEFAULT_NETWORK,
            f"{spec['network']}:ip={spec['subnet']['container_ip']}",
        ],
        mounts=mounts,
        dns=spec["dns"],
        publish=publish,
    )
    if result.returncode != 0:
        raise RuntimeError(f"egress gateway start failed: {result.stderr}")
    _wait_gateway_ready(spec["container"])
    (state / "policy.hash").write_text(spec["hash"] + "\n")
    return result


def stop_gateway(spec):
    """Stop the gateway container if it is running."""
    if podman.container_running(spec["container"]):
        podman.stop_container(spec["container"])


def _remove_gateway(container, network, logs_dir=None):
    """Remove a gateway container and network; optionally its logs."""
    if podman.container_exists(container):
        podman.remove_container(container, force=True)
    if podman.network_exists(network):
        podman.network_remove(network)
    if logs_dir:
        podman.purge_tree(logs_dir)


def remove_gateway(spec, purge_logs=False):
    """Remove the gateway container and network; keep logs unless asked."""
    logs = spec["state_dir"] / "logs" if purge_logs else None
    _remove_gateway(spec["container"], spec["network"], logs)


def teardown(project_dir, purge_logs=False):
    """Remove a project's gateway container and network without a policy.

    Used by ``cauldron rm`` so cleanup also runs after the ``[network]``
    table was removed from the config.
    """
    key = project_key(project_dir)
    container, network = gateway_names(key)
    logs = project_state_dir(project_dir, key) / "logs" if purge_logs else None
    _remove_gateway(container, network, logs)


def probe_raw_egress(spec):
    """Return the raw-IP egress probe verdict: "leak", "blocked" or "error"."""
    return podman.probe_egress(spec["network"], spec["image"], PROBE_URL)


def _proxy_env(base_url):
    """Return the proxy variables pointing at a gateway URL."""
    env = {}
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        env[key] = base_url
    env["no_proxy"] = NO_PROXY_VALUE
    env["NO_PROXY"] = NO_PROXY_VALUE
    return env


def _ca_env():
    """Return the additive CA-trust variables for the mounted trust dir.

    Only ``NODE_EXTRA_CA_CERTS`` is injected, because Node *appends* it to the
    image's own trust store. OpenSSL/curl/requests variables are deliberately
    not set: those *replace* the store wholesale, so pointing them at a
    host-derived bundle would drop a target image's own roots (e.g. an
    internal CA baked into the image) whenever egress is enabled. The egress
    CA is instead baked into the image at build time (``update-ca-certificates``
    appends it to the image's store), preserving those roots.
    """
    return {"NODE_EXTRA_CA_CERTS": f"{TARGET_TRUST_MOUNT}/ca.crt"}


def target_settings(spec, backend_type, container_network=None):
    """Return the transport and injection a target container needs.

    ``networks``/``dns`` feed the Podman runtime; ``net_backend`` and
    ``allow_hosts`` feed smolvm; ``env``/``mounts`` are the injected
    settings (empty when ``inject_env`` is false).

    ``container_network`` is the project's configured ``[container] network``.
    In steer mode it is preserved as the container's outbound attachment (the
    private egress network is added alongside it, the configured one staying
    primary) rather than being silently replaced by the default network; a
    ``host`` network cannot carry the private attachment, so it is left as-is
    and steering is bypassed (already surfaced by ``contradictory_options``).
    """
    policy = spec["policy"]
    settings = {
        "networks": None,
        "dns": None,
        "net_backend": None,
        "allow_hosts": [],
        "env": {},
        "mounts": [],
    }
    if backend_type == "podman":
        if policy["mode"] == "enforce":
            settings["networks"] = [spec["network"]]
        elif container_network == "host":
            # host networking cannot also carry the private egress network;
            # leave the configured attachment untouched (best-effort steer).
            settings["networks"] = None
        else:
            outbound = container_network or podman.DEFAULT_NETWORK
            settings["networks"] = [outbound, spec["network"]]
        if policy["inject_env"]:
            settings["dns"] = [spec["subnet"]["container_ip"]]
            gateway = f"http://{spec['subnet']['container_ip']}:{PROXY_PORT}"
            settings["env"].update(_proxy_env(gateway))
            settings["env"].update(_ca_env())
            settings["mounts"].append(
                {
                    "source": str(trust_dir()),
                    "target": TARGET_TRUST_MOUNT,
                    # shared relabel: the same trust dir is mounted into many
                    # project containers, so it needs the ``z`` (not ``Z``) label.
                    "options": "ro,z",
                }
            )
    else:
        # spike S2: guest -> host listeners only exist on the virtio-net
        # backend, where 100.96.0.1:<port> lands on the host's loopback.
        settings["net_backend"] = "virtio-net"
        if policy["mode"] == "enforce":
            # spike S3: the hostname allowlist refuses the gateway hop, so
            # enforce is the smolvm-native filter with no injection.
            settings["allow_hosts"] = allow_host_patterns(policy["allowed"])
        elif policy["inject_env"]:
            gateway = f"http://{SMOLVM_GUEST_GATEWAY}:{spec['published_port']}"
            settings["env"].update(_proxy_env(gateway))
            settings["env"].update(_ca_env())
            settings["mounts"].append(
                {
                    "source": str(trust_dir()),
                    "target": TARGET_TRUST_MOUNT,
                    "options": "ro",
                }
            )
    return settings


def merge_injected_env(user_env, injected, warn):
    """Overlay injected env over the user's, warning about overridden keys."""
    for key, value in injected.items():
        if key in user_env and user_env[key] != value:
            warn(f"Egress injection overrides [env] {key!r}")
        user_env[key] = value
    return user_env


def contradictory_options(policy, container_network, podman_socket, backend_type):
    """Return (fatal message or None, warnings) for options that bypass policy."""
    enforce = policy["mode"] == "enforce"
    if enforce and podman_socket:
        return (
            'mode = "enforce" cannot be combined with [container] podman_socket = true',
            [],
        )
    if enforce and backend_type == "podman" and container_network == "host":
        return (
            'mode = "enforce" cannot be combined with [container] network = "host"',
            [],
        )
    if enforce and backend_type == "smolvm" and not policy["allowed"]:
        return (
            'mode = "enforce" on smolvm requires at least one allowed host; '
            "the native hostname allowlist cannot express deny-all (an empty "
            "list would leave the target unrestricted)",
            [],
        )
    warns = []
    if not enforce and (
        (backend_type == "podman" and container_network == "host") or podman_socket
    ):
        warns.append(
            'steer mode is bypassed by [container] network = "host" / '
            "podman_socket = true; processes may escape the gateway"
        )
    return None, warns


def gateway_status(
    project_dir, policy, backend_type, warn=None, container_network=None
):
    """Return the state dict printed by ``cauldron egress status``."""
    spec = render_state(project_dir, policy, backend_type, warn)
    settings = target_settings(spec, backend_type, container_network)
    applied = applied_hash(spec)
    return {
        "backend": backend_type,
        "mode": spec["policy"]["mode"],
        "container": spec["container"],
        "network": spec["network"],
        "gateway_running": podman.container_running(spec["container"]),
        "network_exists": podman.network_exists(spec["network"]),
        "image": spec["image"],
        "image_exists": podman.image_exists(spec["image"]),
        "allowed_open": sum(
            1 for kind in spec["policy"]["allowed"].values() if kind == "open"
        ),
        "allowed_readonly": sum(
            1 for kind in spec["policy"]["allowed"].values() if kind == "readonly"
        ),
        "readonly_requested": any(
            kind == "readonly" for kind in policy["allowed"].values()
        ),
        "interception": spec["interception"],
        "dns_injected": settings["dns"] is not None,
        "proxy_address": (
            f"http://{spec['subnet']['container_ip']}:{PROXY_PORT}"
            if backend_type == "podman"
            else (
                f"http://{SMOLVM_GUEST_GATEWAY}:{spec['published_port']}"
                if spec["published_port"]
                else None
            )
        ),
        "stale_policy": applied is not None and applied != spec["hash"],
        "state_dir": str(spec["state_dir"]),
    }


def logs_path(project_dir):
    """Return the host-side gateway access log path."""
    return project_state_dir(project_dir) / "logs" / "access.log"
