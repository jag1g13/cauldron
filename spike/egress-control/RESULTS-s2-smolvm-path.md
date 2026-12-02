# S2 — smolvm guest→host proxy path

Gate: smolvm backend `mode = "steer"`.

Setup: gateway container published on the host's loopback
(`-p 127.0.0.1:3128:3128`); nested smolvm machine created from a busybox
`docker save` tar with `--net`.

## Results

| Check | Outcome |
|---|---|
| Default net backend | `tsi` (libkrun). The guest gets a `203.0.113.1/24` dummy interface, no routes, resolver `192.168.15.1`; there is **no address from which the guest can dial a host listener** — TSI intercepts sockets, addresses are meaningless. |
| `--net-backend virtio-net` | guest `100.96.0.2/30`, default route via `100.96.0.1`, resolver `100.96.0.1`. |
| Guest→host listener via the gateway address | **PASS — the decisive fact**: a TCP connection from the guest to `100.96.0.1:<port>` is delivered to `<port>` on the **host's loopback** (verified byte-for-byte against a host `http.server` and against the published Squid; any port, same-port mapping). `192.168.15.1:<port>` behaves the same. |
| Guest→`100.96.0.1:53` | Owned by smolvm's **own host-side resolver**, not forwarded to the host's port 53 (queries are answered although nothing listens on host :53). Fake-IP DNS cannot be delivered to a smolvm guest on port 53. |
| Host can bind port 53 rootless | No — `net.ipv4.ip_unprivileged_port_start=1024` on this host; publishing :53 from rootless Podman is not available (and is moot given the line above). |
| Proxy env + proxied fetch | **PASS end-to-end**: machine started with only `-e http_proxy=http://100.96.0.1:3128 -e https_proxy=…` fetched an allowed domain through the host-side Squid gateway. |
| Denied domain | PASS — `403 Forbidden` from the gateway, visible to the guest's `wget`. |
| Address stability | `100.96.0.1` is fixed by the default `100.96.0.0/30` guest link and survives stop/start; it only changes if `--guest-subnet` says otherwise. |
| Per-boot resolver mechanism | **Not needed**: Cauldron does not inject a resolver on smolvm (see next). |

## Decisions this forces

- smolvm steer requires `--net-backend virtio-net` on `machine create`; the
  gateway is published to the host loopback on a per-project port (one
  gateway per project, so the published port is derived from the project
  hash; the guest-facing gateway address is `100.96.0.1:<that port>`).
- No DNS injection on smolvm: smolvm's own resolver answers at the only
  reachable address. Steer mode's proxy/CA injection still applies; the
  fake-IP hardening is a Podman-steer-only property, and `egress status`
  says so.
- `--use-host-proxy` exists and rewrites a host-loopback proxy into a
  guest-reachable address; Cauldron sets the proxy variables itself instead,
  because the policy's gateway port/URL is Cauldron's, not the host's.
