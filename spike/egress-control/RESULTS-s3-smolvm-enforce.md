# S3 — smolvm enforcement options

Gate: smolvm backend `mode = "enforce"`.

## The surface (smolvm 1.37.7, from `machine create/start --help` and upstream docs)

- `--allow-host-pattern <exact|*.domain>` / `--allow-host <host>` — hostname
  egress allowlist, enforced by smolvm's host-side gateway stack; non-allowed
  names get refused at DNS and their IPs are unreachable even when dialled
  raw. `*.domain` does **not** match the apex; a leading-dot Cauldron entry
  must expand to apex + wildcard.
- `--allow-cidr`, `--deny-cidr` (deny checked first), `--block-private` +
  `--allow-private`, `--allow-udp CIDR[:port]`.
- UDP (except DNS) and ICMP are blocked outright once the interceptor is on
  — QUIC/UDP-443 cannot escape (an open question in the spec answers itself).
- `--egress-interceptor <loopback-addr>` + `SMOLVM_INTERCEPTOR_TOKEN`
  (start-time): redirects every admitted outbound TCP flow to a host service
  speaking smolvm's intercept protocol (token prelude, original
  destination, verdict byte, then the byte stream; "no `HTTPS_PROXY` needed",
  "starts fail closed" without the binding). `--mediated-egress` adds
  pre-dial decisions carrying the first ≤8 KiB (full HTTP headers or the TLS
  ClientHello/SNI) with allow/deny/redirect. Both are the full
  interception-grade hook the spec hoped for — but they require a live
  supervisor process bound for the machine's lifetime, which contradicts
  Cauldron's no-daemon rule; parked as future work.
- `--outbound-localhost-only`, `--block-private`, secrets/credentials
  substitution (not used here).

## Live trials (nested virtio-net machine, gateway published on host loopback)

| Check | Outcome |
|---|---|
| `--allow-host-pattern example.com` + `*.example.com`: direct fetch of `example.com` | PASS (200) |
| direct fetch of `example.org` | **Blocked** — `bad address` (DNS refused by the hostname filter) |
| raw-IP dial `nc -z 1.1.1.1 443` | **Blocked** |
| Proxy hop to `100.96.0.1:3128` while the allowlist is active | **Refused** — the loopback/protected-address floor outranks `--allow-cidr 100.96.0.1/32` *and* `100.96.0.0/30` ("the local loopback exception still needs an explicit allow" has no CLI knob for this case) |

## Decision

smolvm **enforce uses the hostname allowlist as the transport** — enforced
outside the guest by the host-side stack, which is exactly the boundary the
spec wants, at the spec's own domain granularity:

- `allowed` entries map 1:1 onto `--allow-host-pattern` (leading-dot entries
  expand to apex + `*.apex`); `--net-backend virtio-net` is implied.
- Because the gateway proxy hop is unreachable under an active allowlist,
  **no proxy injection happens in enforce mode**; the `readonly` tier's
  method filtering (and everything else HTTP-aware) degrades to `open` and
  `egress status` says so loudly. The network boundary — the thing enforce
  mode *is* — holds.
- The interceptor/mediated-egress hooks are the upgrade path if Cauldron ever
  ships a supervisor process; they would restore per-flow method filtering
  and interception inside the guest's egress path.
