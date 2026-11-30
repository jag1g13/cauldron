# FEAT05 egress control — validation spikes

Research-only spikes S1–S4 that gate the egress-control implementation
(`docs/spec/features/FEAT05-egress-control.md`). Each spike was run on the
development machine (a smolvm microVM with rootless nested Podman 5.4.2 and
smolvm 1.37.7). No Cauldron source is changed here.

Results:

- `RESULTS-s1-podman-transport.md` — the Podman backend's enforce/steer transports.
- `RESULTS-s2-smolvm-path.md` — the smolvm guest→host gateway path (steer gate).
- `RESULTS-s3-smolvm-enforce.md` — smolvm's own egress surface (enforce gate).
- `RESULTS-s4-squid-ssl-bump.md` — Squid `ssl_bump` interception (phase B gate).

Key cross-cutting findings:

- **The validation host is itself a smolvm machine** using TSI (syscall-level
  socket interception). Socket-level egress from nested network namespaces
  bypasses the nested kernel's routing decisions, so raw-IP egress leaks from
  nested `--internal` Podman networks *on this machine only*. Enforce mode is
  therefore probe-gated (see S1) and this machine deliberately exercises the
  probe's refusal path.
- Debian's `squid` package is the GnuTLS flavour without cert helpers;
  `squid-openssl` (same version) is the right base for the gateway, and its
  6.13 signs dynamic leaves natively from the ssl-bump port's `cert=`/`key=`
  (the `sslcrtd` helper is only a leaf *store*; it must still be initialised).
- smolvm ships a documented, create-time, host-side egress policy
  (`--allow-host-pattern`, `--allow-cidr`, `--deny-cidr`, `--block-private`)
  enforced outside the guest — structurally better than the nested-Podman
  candidate the spec suggested for smolvm enforce.

Artifacts used live under `/tmp/opencode/s2/` during the runs (busybox rootfs
tar, spike gateway image `cauldron-egress-spike:latest`, generated configs);
the configs that passed are quoted in the result notes and became the basis
of `cauldron/egress.py`'s generators.
