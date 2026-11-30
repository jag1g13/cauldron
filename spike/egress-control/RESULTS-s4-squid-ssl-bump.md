# S4 — Squid ssl_bump under Cauldron constraints

Gate: phase B (`readonly` interception on HTTPS).

Setup: Debian `squid-openssl` 6.13-2+deb13u4 (the `squid` package is the
GnuTLS flavour **without** cert helpers — use `squid-openssl`). A local TLS
origin (`openssl s_server`, cert signed by the spike CA, SANs
`example.com, httpbin.org`) was served from the gateway container, and dnsmasq
resolved both domains to the gateway, so every assertion was deterministic
and needed no internet. The client trusted only the spike CA.

## The configuration facts that matter

1. **Signing CA = the ssl-bump port's own key pair.** In 6.13
   (`src/security/ServerOptions.cc: createSigningContexts`) the signing CA is
   `certs.front()` — i.e.
   `http_port 3128 ssl-bump generate-host-certificates=on cert=<ca.crt> key=<ca.key>`.
   The CA **key** therefore lives inside the gateway container (accepted:
   the gateway runs as the host user in the rootless engine; its compromise
   is already the host user's compromise).
   There is no `tls_sign_certificate`/`sign_certificate` directive in this
   build; passing files any other way asserts
   (`client_side.cc:2714 "port->secure.signingCa.cert.get()"`) on first bump.
2. **`sslcrtd_program` is still required** — as the leaf *store* only. It
   must be initialised with `security_file_certgen -c -s <dir> -M <size>`
   into a directory that **does not yet exist** (an existing bind-mounted
   directory fails: initialise a fresh subdirectory, or re-init each start —
   leaves are re-issued per start either way; the dynamic cache is in-memory).
3. **Bump ACL order**: the method filter must run *after* the bumped inner
   request re-enters `http_access`, and the `CONNECT` for readonly domains
   must be allowed **before** `http_access deny !GET_HEAD allowed_readonly`
   (a GET-through-proxy's CONNECT is a CONNECT — putting the method deny
   first 403s everything readonly, GETs included).
4. `pinger_enable off` (see S1).

## Assertions (all PASS)

| Client (trusting only the Cauldron CA) | Expected | Got |
|---|---|---|
| `GET https://httpbin.org/get` via proxy (`readonly`, bumped) | 200 | 200 |
| client certificate presented for the bumped host | CA-signed leaf `CN=httpbin.org` | `subject: CN=httpbin.org` |
| `POST https://httpbin.org/post` via proxy (`readonly`) | 403 | 403 |
| `HEAD https://httpbin.org/get` via proxy | 200 | 200 |
| `GET https://example.com/` via proxy (`open`, spliced) | 200 | 200 |
| client certificate for the spliced host | origin's own cert (`CN=example.com`) — untouched | `subject: CN=example.com` |
| `CONNECT` to a non-allowlisted domain | 403, logged | 403 `TCP_DENIED … CONNECT evil.example.org:443` |
| plain-HTTP method filter alongside bump | POST 403 | 403 |

## Verdict

Phase B is implementable with distro packages only. The generated
`squid.conf` in `cauldron/egress.py` carries: `ssl_bump bump <readonly>`,
`ssl_bump splice <open>` (proving `open` stays unbumped: pinned/end-to-end
TLS unaffected — the splice test shows the origin certificate reaching the
client), and `ssl_bump splice all` as the fallback for everything Squid
denies at CONNECT anyway. The leaf store lives under the container's own
state (`/var/spool/squid/ssl_db`), re-initialised at each start; the CA is
delivered into the container from the host CA directory read-only except the
key which is delivered group-readable to nothing (root-owned 0600 inside).
