# FEAT05: Egress control

## Status

Implemented (phase A + phase B). The `[network]` table, control plane
(render/reconcile/state/CA), gateway (Squid filtering + fake-IP dnsmasq +
`ssl_bump` interception for `readonly`), target injection, both steer modes,
both enforce transports, the `cauldron egress` command group, and logging are
in the tree with unit and live integration coverage. Spikes S1–S4 landed as
recorded under `spike/egress-control/` and shaped the design:

- **S1** — Podman enforce uses an `--internal` shared network with a dual-homed
  gateway (outbound network listed first). Because a *nested* runtime's
  interception can complete raw-IP connections the internal network cannot
  block, `up` runs a live leak probe and refuses `enforce` with the steer
  fallback named when it leaks. Egress networks are created `--disable-dns` so
  the injected `--dns <gateway>` wins over netavark's Aardvark.
- **S2** — smolvm steer needs `--net-backend virtio-net`; the guest dials host
  loopback listeners at `100.96.0.1:<port>` (same port), so the proxy is
  published on `127.0.0.1` at a per-project port. Guest DNS is left to
  smolvm's own resolver (no injection); the fake-IP resolver is Podman-only.
- **S3** — smolvm enforce uses the native `--allow-host-pattern` allowlist
  (leading-dot entries expand to apex + `*.apex`), which is enforced outside
  the guest; the gateway hop is unreachable under it, so there is no proxy
  injection in this mode and `readonly` degrades to `open` (`status` says so).
- **S4** — `squid-openssl` 6.13 does `ssl_bump` with a locally generated
  CA (`cert=`/`key=` on the bump port); the `sslcrtd` file-certgen store is
  re-initialized on each start; the CA key never leaves the host.

See [Testing requirements](#testing-requirements) for the coverage that
backed this; `docs/spec/cli.md` and `docs/spec/config.md` describe the shipped
CLI and `[network]` table.

## Summary

Egress control lets a project declare which domains code inside the Cauldron
may reach over HTTP(S). A Cauldron-managed **egress gateway** — a Squid proxy
plus a filtering DNS resolver, configured from a `[network]` table in
`cauldron.toml` — sits between the project target and the internet. The
project's proxy settings, resolver, and trust store are pointed at it
automatically.

The feature is a single control plane (policy, gateway, CA, logs, reconcile)
plus a thin per-backend **enforcement transport** that removes any route out
of the target except through the gateway — the same shared-contract-plus-
transport shape as FEAT04 flex mounts. Backends that cannot enforce yet
operate in **steer** mode (policy applied to cooperating tools via proxy,
DNS, and CA settings) and report that honestly; **enforce** mode is opt-in
and fails cleanly where the transport is unavailable.

## Motivation

Development containers routinely run semi-trusted code: cloned repositories,
package install scripts, AI coding agents. Users want to bound what that code
can fetch and exfiltrate over the web — an allowlist of package registries,
documentation sites, and an internal API — without switching to a full Trusted
Research Environment. The TRE-style proxy stack the team already operates
(`kcl-arc/tre_web_proxy`) proves the mechanism; this feature brings a
developer-friendly version of it to Cauldron, per project, with no external
infrastructure.

## Prior art: `kcl-arc/tre_web_proxy`

That project is a four-container Docker Compose stack on a shared TRE gateway
host: dnsmasq (allowlisted "readonly" domains resolve to a magic-loopback
nginx IP), nginx (TLS-intercepting, GET-only re-proxy with per-domain
certificates issued by HashiCorp Vault), Squid (explicit proxy with
source/destination ACLs for "unfiltered" passthrough domains), and a Python
orchestrator that reconciles `config.yaml` into all three services' configs
and restarts containers on change.

**Reused:**

- The policy model: default-deny, plus per-domain rules with a filtered
  (read-only) tier and a passthrough tier.
- The reconciler pattern: render service configs from policy, diff against
  what is deployed, atomic write-then-rename, restart only on change.
- Squid config templating: a user-editable header, generated `acl`/
  `http_access allow` blocks, and a deny-all footer.

**Not reused, with replacements:**

| TRE mechanism | Why it does not port | Replacement here |
|---------------|----------------------|------------------|
| Vault PKI for interception certs | External infrastructure; Cauldron must run standalone | One locally generated host CA ([The CA](#the-ca)) |
| nginx TLS-interception tier + dnsmasq fake-IP redirect | Needs a second proxy hop and DNS redirection to a magic IP; TRE clients share the host network namespace | Squid `ssl_bump` intercepts in place; interception is enabled exactly for `readonly` domains |
| Magic-loopback IPs (`127.53.x`, `127.80.x`), `network_mode: host` | Project targets have their own network namespaces; a host-networked gateway cannot be per-project | One gateway container per project, dual-homed on a private network shared with the target |
| Orchestrator driving the Docker socket | Wrong for rootless Podman; Cauldron owns lifecycle | Cauldron reconciles directly (`cauldron/egress.py`), no in-container control loop, no socket mounted anywhere |
| Source-IP ACLs for many users | One project per gateway; all target traffic shares a source | Dropped |

**Alternatives considered:** the `egress` project (a purpose-built Go
egress-filtering gateway) and mitmproxy (interception with a built-in CA).
Squid + dnsmasq stay closest to the proven TRE design, cover filtering and
interception in one binary, and need no new Cauldron dependency; revisit if a
spike shows Squid `ssl_bump` is unworkable.

## Architecture

```text
host
  +- Cauldron CLI
  +- egress gateway container: cauldron-egress-<project>
  |     +- dnsmasq :53  — answers every A query with the gateway's own
  |     |                 private-network address (fake-IP, client-facing)
  |     +- squid  :3128 — explicit HTTP/CONNECT proxy on the private net;
  |     |                 resolves upstream names with a real resolver
  |     +- (phase B) ssl_bump interception for readonly domains
  |     \_ dual-homed: private net (toward the target) + default net (out)
  |
  +- project target: cauldron-<project>
        +- attached only to the private net (enforce) or as today (steer)
        +- http_proxy/https_proxy -> gateway:3128
        +- resolver -> gateway:53
        +- CA bundle -> the Cauldron egress CA
```

The policy is **HTTP(S) only**: TCP 80 and 443. Raw-protocol egress (git over
ssh, SMTP, arbitrary ports) is out of scope, as it is in the TRE stack.

Two network attach modes:

- **steer** — the target keeps its normal network; only its proxy, DNS, and
  trust settings point at the gateway. Cooperating tools are filtered; code
  dialing raw public IPs directly bypasses the policy. Available on both
  backends from day one.
- **enforce** — additionally, the target has no route to anywhere else. On
  the Podman backend that means the target shares only the private network
  with the gateway (transport per spike S1); on the smolvm backend the VM's
  single host-controlled route means enforcement must be established inside
  the machine's own networking (candidate: a guest-side gateway under nested
  rootful Podman, per spikes S2–S3). `mode = "enforce"` fails with an
  explicit message on any backend whose transport has not landed.

Fake-IP DNS is a steer-mode hardening detail with a real benefit: a tool that
ignores `http_proxy` but uses DNS still lands on the gateway (as an IP-only
request), where Squid denies it — a hostname is required by policy. It does
not, however, stop a tool that dials a hardcoded public IP; that is what
enforce mode is for.

## Policy configuration

A new top-level `[network]` table in `cauldron.toml` (global and project,
merged per the existing rules). Its **absence means no policy** and today's
unrestricted behaviour; its presence activates egress control at the next
`cauldron up`.

```toml
[network]
mode = "steer"            # "steer" (default) | "enforce"
dns = ["1.1.1.1", "8.8.8.8"]   # gateway's upstream resolvers; default: the
                               # host's current resolv.conf servers
inject_env = true         # inject proxy/DNS/CA settings into the target

allowed = [
  "registry.npmjs.org",          # bare string = "open"
  { pypi.org = "open" },
  { docs.example.ac.uk = "readonly" },
  { ".gitlab.kcl.ac.uk" = "readonly" },   # leading dot: domain and subdomains
]
```

- `allowed` entries are either a bare domain string (equivalent to
  `open`) or a single-key inline table mapping the domain to its kind.
- Kinds:
  - `open` — passthrough. HTTP requests and HTTPS `CONNECT` tunnels are
    allowed to the domain with no interception or content filtering.
  - `readonly` — GET/HEAD only. Plain HTTP is method-filtered directly;
    HTTPS requires interception (phase B) and behaves as `open` until then,
    with `cauldron egress status` flagging the degradation.
- Domain matching: exact, unless the entry begins with `.` (no `*` globs, no
  path or URL rules — same fidelity level as the TRE stack).
- `dns` values are literal resolver addresses passed to the gateway; not
  policy.
- Merge: `allowed` is merged by domain, project overriding global with a
  warning on collision (the `known_hosts` pattern); scalar keys merge
  key-by-key, project wins.

### Auto-injected target settings

With a policy active and `inject_env = true`, Cauldron injects (overriding
any user `[env]` value for these keys, with a warning):

```text
http_proxy / https_proxy (and upper-case forms) = http://<gateway>:3128
no_proxy = localhost,127.0.0.1,::1
SSL_CERT_FILE / REQUESTS_CA_BUNDLE / CURL_CA_BUNDLE / NODE_EXTRA_CA_CERTS = <ca path>
```

and points the target's resolver at the gateway. `inject_env = false` leaves
all of this to the user (who must then wire each target themselves);
Cauldron still runs and reconciles the gateway. The gateway address is
backend-specific (private-network address on Podman; the slirp gateway IP
recorded by spike S2 on smolvm) and is an implementation detail surfaced
only by `cauldron egress status`.

Interception means the Cauldron CA, not the public CA set, authenticates
sites to the target for `readonly` domains. The environment variables above
*add* the Cauldron CA to trust; they do not remove the system trust store,
so `open` domains keep end-to-end TLS unimpacted.

## Control plane: `cauldron/egress.py`

A shared module (no `Protocol` classes; module-level functions per
`backend.py` convention) owning everything transport-independent:

```python
EGRESS_SUPPORTED = ...                      # capability constant/probe
def egress_enforce_supported(): ...          # enforce transport availability
def egress_prepare(project, cfg): ...        # CA, gateway image, config
                                             # generation, gateway start
def egress_reconcile(project, cfg): ...      # regenerate, diff, restart
def egress_teardown(project): ...            # gateway + private net removal
def egress_status(project, cfg): ...         # state for the CLI
```

Reconciliation follows the TRE orchestrator's pattern, run synchronously by
the CLI (no background daemon): render `squid.conf` and `dnsmasq.conf` from
the effective policy and the user's header/footer overrides, compare against
the deployed files, write atomically (`.new` + rename), and restart the
gateway container only when something changed. The desired-policy hash is
recorded in the state directory; if the running gateway or the running
target was started under an older hash, commands warn and offer
`cauldron egress reload` (reconcile + gateway restart) or `cauldron up
--build` when target-side settings changed.

### State layout

```text
$XDG_DATA_HOME/cauldron/egress/
├── ca/                     # host-wide CA (ca.crt, ca.key) — see below
└── <project>/
    ├── squid/              # generated config + user header/footer
    ├── dnsmasq.conf
    ├── logs/               # squid access log, synced/mounted to host
    ├── policy.hash
    └── Dockerfile          # gateway image definition (built once,
                            # cached as cauldron-egress:<hash>)
```

## The gateway

Built from a Cauldron-generated Dockerfile on top of the base image used for
the runtime (default Debian), installing only `squid` and `dnsmasq` — no new
Cauldron dependency; the same distro packages the TRE containers use.
Cauldron generates the build context under the state directory, so the
gateway image is reproducible offline once built.

- `dnsmasq` runs with no upstream for client-facing traffic: every name
  resolves to the gateway's private-network address. (TRE redirects only
  readonly domains because it must keep nginx reachable for them; here
  everything terminates at Squid, so blanket fake-IP is simpler and stricter.)
- `squid` listens on the private network only — no published ports in the
  Podman enforce design; steer-on-smolvm may need a loopback-published port
  depending on spike S2 — with generated ACLs: one `dstdomain` ACL per
  allowed domain, allows for each, and a generated `http_access deny all`
  footer. Method filtering (`http_access deny !GET_HEAD`, applied to
  readonly domains) and the safe-ports list carry over from the TRE
  templates.
- `squid` resolves upstream names itself (its `dns_nameservers` = the
  `[network] dns` values), bypassing its own fake-IP resolver.
- Upstream errors surface as normal proxy errors to the client, with Squid
  error pages identifying the deny reason; the access log records
  allowed and denied attempts (TRE's `readabletime` log format is reused).
- Interception (phase B): `ssl_bump peek + splice/stare` for `readonly`
  domains only; `open` domains are never bumped, so pinned/passthrough TLS
  is untouched. Dynamic leaf certificates are signed by the host CA and
  cached in the gateway's squashbump directory on the state volume.

### The CA

One host-wide CA, generated on first activation (`openssl` via subprocess;
no new Python dependency), RSA-4096/SHA-256 for maximum guest compatibility,
valid 10 years, stored at `<state>/ca/` with the key at `0600`. Per-project
CAs would rotate trust per project and rebuild every image per CA change; one
CA bounds the blast radius to this machine, which is the same trust domain.

CA delivery is **build-time**: when a policy is active, the image build
copies `ca.crt` into the image under `/etc/cauldron/egress-ca.crt` and runs
`update-ca-certificates` when the image provides it. Consequences, stated
where users will see them:

- Enabling egress control on an existing project requires one
  `cauldron up --build` for image-level trust; env vars (`NODE_EXTRA_CA_CERTS`
  etc.) cover ecosystem trust stores even without the image step, so
  interception works for curl/Python/Go immediately and best-effort for the
  rest.
- The CA **certificate** (never the key) is baked into project images; the
  images are therefore only trustworthy inside Cauldron projects sharing this
  CA. `cauldron egress rotate-ca` (explicit, rare) regenerates the CA,
  invalidates the image cache, and says so.

## Lifecycle

| Event | Behaviour |
|-------|-----------|
| `up` (policy active) | Build gateway image if stale; reconcile configs; start gateway; then create/start the target with the mode's network attach and injected settings. |
| `up` (policy changed since target was created) | Gateway reconciled and restarted; warn that the running target still carries the old injected settings; remediation `cauldron up --build`. |
| `egress reload` | Reconcile + restart the gateway only (policy changes that need no target change apply immediately). |
| `stop` | Stop the gateway with the target (steer) / leave the gateway running until `rm` (enforce, mirroring network ownership; exact point finalized with S1). |
| `rm` | Remove the gateway container and the private network; keep logs; keep the host CA. |
| `ps` | Lists the project row only, but counts gateways in the "N Cauldron container(s)" footer as `cauldron-egress-*`. |
| `check` | Adds an egress readiness probe when a policy is active: gateway image builds and runs, CA present, enforcement capability of the backend reported. |
| `egress status` | Backend, mode, whether the mode is enforced or merely steered, rule count per kind, interception availability, gateway container state, and any stale-policy warning. |
| `egress logs` | Tail/print the gateway access log (host-side file; no `exec` round trip). |

`cauldron egress` is the only new command group. No new global flags.

## Backend enforcement transports

Per-backend specifics behind the shared control plane, mirroring FEAT04's
contract/transport split. The gateway container always runs on the host Podman;
the smolvm backend therefore requires Podman on the host even for machine
projects (it already does — it builds the machine's rootfs image).

### smolvm (primary)

- **steer**: the machine runs on smolvm's `--net-backend virtio-net`, so the
  guest can reach a host listener: the gateway publishes the proxy on
  `127.0.0.1:<published_port>` and the guest reaches it as
  `100.96.0.1:<published_port>`. Injected proxy env points there; no guest DNS
  injection is needed (the guest resolves names itself and CONNECTs to the
  proxy). The egress CA is baked into the project image at build time (host
  Podman builds the rootfs tar) and `NODE_EXTRA_CA_CERTS` is injected
  additively, so the image's own trust roots are preserved. Spike S2.
- **enforce**: smolvm's native `--allow-host-pattern` hostname allowlist, with
  no gateway hop and no injection. `readonly` degrades to `open` (the native
  filter cannot methods-filter inside TLS). An empty allowlist is refused:
  the native allowlist cannot express deny-all, so an empty list would leave
  the target unrestricted. Spike S3.

### podman

- **steer**: the container keeps its configured network attachment and is
  additionally attached to the private egress network (primary route stays on
  the configured network). Injected proxy env and `--dns <gateway>` on creation
  steer app traffic through the gateway; the egress CA is baked at build time.
  `network = "host"` (or `podman_socket`) bypasses steering and is warned about.
  The gateway is reachable on the shared private network it shares with the
  container, so it must not rely on a loopback listener (verified in S1).
- **enforce**: an `--internal`, `--disable-dns` private network shared with the
  dual-homed gateway; the target is attached to the private network only, with
  DNS and proxy injected. Because a nested runtime interception can defeat rootless
  netavark isolation, `up` runs a raw-IP leak probe first and aborts if the
  network still reaches the internet by raw IP — or if the probe is inconclusive
  — rather than degrading to steer silently. Verified in S1.

## Security

- **What enforce mode is**: a network boundary — target code cannot reach
  any HTTP(S) endpoint except through the gateway's ACLs. It is not content
  filtering, not a malware sandbox, and not a boundary against the kernel,
  the runtime, or the host user.
- **What steer mode is not**: it steers cooperating tools only. The status
  command and docs must never describe steer as a security boundary; a
  process ignoring proxy settings and dialing literal IPs escapes it. This
  asymmetry is the reason `mode` exists and defaults explicitly.
- **The CA is a machine-wide weakening**: its key sits on the host, owned
  by the user (`0600`). Anyone who reads it can mint certificates for any
  site to every Cauldron project on this machine. It is generated on first
  use, never shipped, and never copied into targets; only the certificate
  leaves the state directory.
- **Interception trade-off**: for `readonly` domains the gateway terminates
  TLS, so end-to-end encryption between target and site is replaced by two
  legs. Tools that pin certificates or use mTLS will fail against readonly
  domains and must be moved to `open` (or the domain dropped); `open`
  domains are never intercepted.
- **Contradictory options are refused, not balanced**: `mode = "enforce"`
  together with `[container] network = "host"` or
  `podman_socket = true` is rejected at `up` — host networking bypasses the
  gateway outright, and the Podman socket lets target code create sibling
  containers with unrestricted networking (a rootful-socket escalation on
  top). Steer mode with those options warns. smolvm ignores `network` and
  `podman_socket` entirely (its enforce is the native allowlist); on smolvm
  `enforce` with an empty allowlist is also refused, since the native
  allowlist cannot express deny-all.
- **Logs are policy-visible data**: the access log records every attempted
  URL/domain, including denied ones, and lives under the user's
  `XDG_DATA_HOME`; `rotate-ca`-style housekeeping does not delete it —
  `rm` keeps it, `rm --purge-logs` (or manual removal) does.
- **Builds are out of policy, by decision**: image builds run outside the
  target on the user's builder and keep unrestricted network (Dockerfile
  `RUN` steps, pulls, and `build_network` are not covered, in either mode).
  The owner has accepted this; the docs state it once, plainly, and nothing
  may imply build-time coverage.
- The gateway container itself runs as rootless Podman on the host; its
  compromise is equivalent to a compromised Squid on the host user's
  network, and it is the only host-exposed surface of this feature.

## Validation and failure behaviour

- `allowed` entries must be strings or single-key inline tables whose value
  is `readonly` or `open`; anything else fails at config load with the
  offending entry named.
- `mode` must be `steer` or `enforce`; `inject_env` must be a boolean;
  `dns` entries must be address-shaped strings.
- `up` with `mode = "enforce"` fails, before creating anything, when the
  backend's enforcement transport is unavailable or probeable-broken, with
  the capability report and the steer fallback named as the remedy.
- Gateway image build, gateway start, and reconciliation failures abort
  `up` (never start a target that believes it is covered by a policy whose
  gateway is not running) and leave the state directory debuggable.
- The gateway dying while the target runs is detectable (DNS/proxy
  connection refused), reported by `egress status`; `egress reload` or
  `up` heals.
- Missing `--build` after first activation: interception-dependent
  behaviour (readonly HTTPS, trust for non-env-var stores) degrades with a
  warning at `up` and in `egress status`, rather than failing closed.

## Spikes

Results recorded under `spike/egress-control/` per the existing spike
conventions.

- **S1 — rootless Podman enforcement transport** (podman enforce gate):
  evaluate `--internal` shared network + dual-homed gateway, pasta/
  slirp4netns no-outbound options, and `podman unshare` nftables redirect;
  criteria: raw-IP egress from the target verifiably blocked (IPv4 and
  IPv6), gateway egress intact, survives stop/start, no `sudo`, clear
  failure mode on hosts without the capability. Also verify the gateway is
  reachable from the target without loopback listeners, and record how
  `--dns <gateway>` interacts with netavark's embedded Aardvark DNS on the
  default rootless network (steer mode needs the injected resolver to win).
- **S2 — smolvm guest→host proxy path** (smolvm steer gate; smolvm
  availability required): with `--net`, reach a host listener (proxy and
  DNS/53) from the guest; record the stable guest-side address, whether
  UDP/53 works as well as TCP, and behaviour across machine stop/start.
  Also settle the per-boot guest resolver mechanism: `cauldron up` writing
  the guest's resolver config via a post-start `machine exec` as root on
  every boot (FEAT04 established `machine create --init` runs on the first
  boot only, so it cannot carry this).
- **S3 — smolvm enforcement options** (smolvm enforce gate): enumerate
  smolvm's actual networking surface (`--net` internals, any port/egress
  options, second-interface support); trial the nested-rootful-Podman
  in-guest gateway with an internal network, including how the gateway
  image and CA reach the guest (`podman save` piping via `machine exec`, or
  a shared-directory `podman load`).
- **S4 — Squid ssl_bump under Cauldron constraints** (phase B gate):
  dynamic CA-signed leaf issuance for SNI'd domains, method filtering of
  bumped TLS (`readonly`) end to end with curl/python/node clients trusting
  only the Cauldron CA, `open` domains provably unbumped (passthrough
  byte-identical, pinned certs unaffected), and the on-disk cache's restart
  behaviour.

## Testing requirements

House patterns: recording fakes for external CLIs, no in-process mocking,
integration tests skipped when facilities are absent.

- Config: `[network]` merge semantics (by-domain override with warning,
  scalar override), entry validation errors, absence-of-table behaviour.
- Control plane: config generation is a pure function of effective policy
  (golden-file tests for squid/dnsmasq output incl. deny-all footer and
  leading-dot entries); reconcile restarts on an applied-hash mismatch
  (policy, launch settings, or CA fingerprint); atomic-write and rollback
  paths; policy-hash staleness warnings.
- CA: generation idempotence, key permissions, build-context injection,
  `rotate-ca` invalidation signalling.
- Podman steer: expected `--dns`/proxy-env injection, gateway creation
  arguments (dual-homed network), attach of the target to the configured
  network plus the private network; recording fakes.
- smolvm steer: expected guest proxy-env injection over the virtio-net
  backend and the published loopback gateway port (S2); smolvm enforce: the
  native `--allow-host-pattern` allowlist, readonly→open degradation, and
  refusal of an empty (deny-all) allowlist (S3).
- Enforce (post-S1/S3): integration tests that a raw-IP `curl` from the
  target fails while a proxied allowlisted fetch succeeds, and
  non-allowlisted fetches are denied and logged; an inconclusive probe is
  treated as an enforcement failure; skip cleanly when the capability is
  absent.
- CLI: `egress status` honesty (mode, enforced flag, degradation notes),
  `egress logs` output, `egress reload` applied-hash-driven restart, `rm`
  teardown keeping logs/CA (and reclaiming a gateway when the target is
  already gone), refused combinations (`enforce` + host network /
  `podman_socket`).

## Open questions

- Smolvm's real egress surface (S3) may offer something structurally
  better than the nested-Podman candidate (e.g. a documented egress
  option); prefer it if it exists.
- Whether `egress logs` should grow a follow mode (`-f`) once the log path
  is settled — yes if trivial.
- QUIC/HTTP3: UDP 443 escapes an HTTP-proxy model entirely. Squid does not
  relay it. Whether to document, or (enforce mode only) have the transport
  drop UDP 443 so clients fall back to TCP — spike S1/S3 to record.
- Per-rule expiry or profiles (allowlist presets like "python-dev") —
  deferred until real usage.

## Scope

In scope: the `[network]` policy table and merge rules; the shared control
plane (generation, reconcile, state, CA); the gateway (Squid filtering,
fake-IP dnsmasq, phase B `ssl_bump` readonly interception); target-side
injection (env, resolver, build-time CA); steer mode on both backends; the
enforce transports gated on their spikes; the `cauldron egress` command
group; logging and status.

Out of scope: non-HTTP(S) protocol filtering; per-user/per-process policy
inside a target; content inspection beyond method filtering; build-time
network for image builds (accepted unrestricted); IPv6 policy
semantics beyond "not silently broken"; TLS pinning workarounds; shared or
multi-project gateways; Windows hosts.
