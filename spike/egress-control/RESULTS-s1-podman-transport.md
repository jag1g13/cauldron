# S1 — rootless Podman enforcement transport

Gate: Podman backend `mode = "enforce"`.

Setup: gateway container (spike image, Squid 6.13 + dnsmasq) dual-homed on a
private `--internal` bridge network (`podman network create --internal
--disable-dns --subnet 10.111.0.0/24 --gateway 10.111.0.1`) plus the default
rootless `podman` network; targets attached to the private network only.

## Results

| Check | Outcome |
|---|---|
| Gateway reachable from target without loopback listeners | PASS — target dialled `10.111.0.2:3128` (static `--network <net>:ip=10.111.0.2`) |
| Gateway outbound intact while dual-homed | PASS, **only when the outbound network is listed first** (`--network podman --network priv`); the first network is the primary and owns the default route |
| Proxied fetch of an allowed domain | PASS (HTTP 200 through Squid) |
| Proxied fetch of a denied domain | PASS (403, logged `TCP_DENIED`) |
| readonly method filter (plain HTTP) | PASS (GET 200, POST/PUT 403) |
| Fake-IP DNS for the target | PASS — `address=/#/10.111.0.2` answers every query with the gateway address |
| Raw-IP egress from an internal-only target (IPv4) | **LEAKS on this machine** (see below); structurally blocked on a normal host (no default route; `ip route get 1.1.1.1` → `Network is unreachable`) |
| Raw-IP egress (IPv6) | Blocked (internal network has no routed IPv6, link-local only) — "not silently broken" ✓ |
| Survives stop/start | PASS (containers and network re-attach; Squid needed stale-lock cleanup — see gotchas) |
| No `sudo` | PASS |

## DNS interactions (netavark)

- A container-level `--dns <ip>` is **ignored** while any attached network has
  Aardvark enabled: netavark writes the *network gateway* as the container's
  `nameserver` (observed `10.111.0.1` with Aardvark answering NXDOMAIN).
  Creating the network with `--disable-dns` makes `--dns <gateway>` win.
  → Cauldron creates egress networks with `--disable-dns`.
- On a multi-homed container, netavark's generated `resolv.conf` may pick the
  wrong network's gateway; pass an explicit `--dns` to the gateway container
  itself (Cauldron passes the policy's upstream resolvers).
- The default rootless `podman` network here had `dns_enabled: false`
  (pasta forwards to `169.254.1.1`); steer mode's target keeps its normal
  resolver unless Cauldron attaches it to the egress network and passes
  `--dns <gateway-ip>`.

## The leak: this machine is nested inside smolvm/TSI

The validation host is a smolvm microVM with TSI networking. Processes inside
nested network namespaces establish TCP connections to arbitrary addresses
even when the nested kernel reports `Network is unreachable` and its
`/proc/net/tcp` is empty during the transfer — the connections are completed
by the enclosing TSI layer, not the nested kernel. `--internal` therefore
cannot enforce *here*. On a regular host the internal bridge is sound (no
route, ARP unresolved, kernel refuses).

## Decision

`mode = "enforce"` on Podman uses the `--internal` private network as
specified, but `cauldron up` **probes** for raw-IP leakage before creating the
target (throwaway container on the private network dialling a literal public
IP) and refuses to proceed with a clear message and the steer fallback when
the probe leaks — exactly the "clear failure mode on hosts without the
capability" criterion. This machine exercises the refusal path.

## Gotchas recorded

- Squid after an unclean stop leaves `cycle`/`lock`/`shm` files and a stale
  PID file; the gateway start script cleans them or startup fails.
- `pinger_enable off` is required: the ICMP pinger exits FATAL inside a
  rootless container and takes Squid down with it.
- Large transfers through nested pasta stall on this machine (MTU-ish);
  spike assertions were sized small. A healthy host is unaffected.
- `podman restart` can SIGKILL the gateway; treat gateway start as
  "clean-then-run" rather than relying on graceful stop.
