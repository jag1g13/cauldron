# FEAT04 task list

Implementation checklist for [FEAT04-portable-flex-mounts.md](FEAT04-portable-flex-mounts.md).
Spikes record their results under `spike/`, following the smolvm-backend spike
conventions. Part 2 is deferred: do not start its tasks until a backend with no
native hot-mount needs it and its spikes pass.

## T0 — Groundwork (blocking, before anything else)

- [ ] Reconcile FEAT numbering: this file and `FEAT04-nix.md` (branch
  `feat/nix-install`) both claim FEAT04; renumber one before either merges
  into `main`.
- [x] Rebase the flex-mounts pilot from `feat/dynamic-mounts` onto current
  `main` (`flexmounts.py`, CLI commands, config parsing, tests). The branch is
  forked from pre-smolvm `main` (Sept 15) — expect drift against
  `backend.py`/`smolvm.py`/`podman_remote.py`. The pilot's
  `FEAT02-flex-mounts.md` is superseded by the revised FEAT04 spec.
- [ ] After the rebase lands, retire `feat/dynamic-mounts`; once this revision
  is merged, confirm `backup/pre-flexdrop` (the superseded FEAT04 draft) can
  be dropped.

## Part 1 — Backend interface + native transports

### Spikes (implementation gates)

- [x] **S1 — record `smolvm machine mount`** (into the existing
  `spike/smolvm-backend/`):
  - [x] capture the `machine mount` subcommand help (missing from
    `spike/smolvm-backend/smolvm-help.txt`);
  - [x] probe add/remove/ls against a live machine: exact CLI syntax;
  - [x] read-only support for runtime (`machine mount`) adds — the `:ro`
    form must exist or the plan for `read_only` entries on smolvm changes;
  - [x] behaviour with the machine stopped (refuse? exit code?);
  - [x] persistence across machine stop/start (claimed: dropped at stop);
  - [x] auto-creation of guest parents under `/home/cauldron/mounts/<mode>/`;
  - [x] name-conflict / existing-target handling;
  - [x] `ls` output shape (feeds `flex_mount_list`).
  Deliverable: `RESULTS-machine-mount.md` + captured help text.
- [ ] **S2 — live podman pilot revalidation** (`spike/podman-flex-mounts/`):
  closes the pilot's open questions on a real rootless host. **Outstanding
  gate**: not yet run — the development container hosting this work has no
  `sudo` and no `CAP_SYS_ADMIN`, so a real rootless host is required.
  - [ ] slave propagation works without `podman unshare` / `--make-shared`;
  - [ ] confirm `sudo` is required (or not) for the host bind;
  - [ ] stop/start and reboot pickup of recorded mounts;
  - [ ] SELinux interference on late binds; decide the `label=disable`
    fallback.
  Deliverable: `RESULTS-podman-flex-live.md`.

### Implementation

- [x] Add the `flex_mount_*` module surface (`FLEX_SUPPORTED`,
  `FLEX_REAPPLY_AT`, add/remove/list/reapply/cleanup) to `podman.py` and
  `smolvm.py`; wire the shared `flexmounts.py` layer through
  `backend.active()`.
- [x] Shared layer: apply-then-record ordering with best-effort rollback on
  manifest-write failure; deferred-add reporting ("applied" / "deferred").
- [x] `up`: dispatch reapply at each backend's declared point (podman
  pre-start, smolvm post-start); warn-without-abort on failure. `rm`:
  cleanup plus flex-directory removal. `stop`: no-op for flex state.
- [x] CLI `mount` / `umount` / `mounts` (from the pilot), reporting applied vs
  deferred, and live/deferred state with reasons in `mounts`.
- [x] Unsupported platform/backend: warn-and-continue on `up`; refusal with a
  clear message on `mount`/`umount`.
- [x] Enforce the mode root layout everywhere: guest exports always at
  `/home/cauldron/mounts/<rw|ro>/<name>` (smolvm targets included).

### Tests

- [x] Shared layer: name validation, duplicate-per-mode rejection,
  malformed-manifest errors, manifest rollback path.
- [x] Podman native: recording fake asserts the `sudo mount --bind` /
  `umount` invocations and `rw,slave` / `ro,slave` root-mount arguments.
- [x] smolvm native: `CAULDRON_SMOLVM_PATH` recording fake asserts the
  `machine mount` add/remove/ls invocations (syntax from S1, not from this
  doc).
- [x] Reapply-point dispatch; deferred add/remove against a stopped machine;
  `up` warn-without-abort; `rm` teardown.
- [x] Unsupported-platform behaviour.

### Documentation

- [x] `docs/spec/cli.md`: `mount` / `umount` / `mounts`.
- [x] `docs/spec/config.md`: `flex_mounts` (toggle, recreation-time effect).
- [x] Security documentation: flex mounts are access-granting, not isolation.
- [x] `README.md`: flex mounts section (toggle, commands, sudo note);
  testing notes if slow tests grow.

## Part 2 — FUSE-over-socket transport (DEFERRED)

Gate: a backend with no native hot-mount needs it, and S3–S6 pass. Do not
start implementation tasks before the gates. **Spike gate cleared 2026-11-30**
(S3–S6 done; S5's SELinux sub-item deferred to a Fedora/RHEL host). The
implementation trigger — a backend needing it — still stands.

### Spikes

- [x] **S3 — protocol component identification** (the part 2 gate,
  `spike/flex-fuse/`) — decided in `RESULTS-s3-protocol-components.md`:
  server `hugelgupf/p9` (`p9ufs`, vendored binary), client
  `lun-4/homura guest/9pfuse` (vendored, patched `DirectMount`), 9P2000.L
  both ends; kernel v9fs ruled out in smolvm guests.
  - [x] name a maintained host-side 9P server usable from this codebase
    (Python library or vendored binary) — or find none, and record the
    decision to write a custom minimal protocol (sshfs-style) instead;
  - [x] name the FUSE client (`fuse9p` / `9pfuse` / other) and its
    maintenance status;
  - [x] record the client's transport options: direct unix-socket connect vs
     loopback-TCP bridging;
  - [x] 9P flavour (`9P2000` vs `9P2000.u`) and message-size implications.
  Deliverable: decision record naming server + client, or the custom
  protocol decision.
- [x] **S4 — control-channel semantics** (`spike/flex-fuse/`) — results in
  `RESULTS-control-channel.md`: smolvm `--mount-socket` re-resolves the host
  path per connection; in-flight ops get EIO (no hang); podman must bind the
  parent directory (socket-file bind silently pins a stale inode).
  - [x] podman: bind the socket's *parent directory* vs the socket file, and
    verify inode rotation (agent restart) is invisible to the target;
  - [x] smolvm: whether `--mount-socket` re-resolves a recreated host
    socket, or pins a stale endpoint;
  - [x] guest-side symptoms when the agent dies mid-session (EIO vs hang),
    and whether an in-flight operation blocks indefinitely.
  Deliverable: `RESULTS-control-channel.md`.
- [ ] **S5 — FUSE in a rootless podman container** (`spike/flex-fuse/`) —
  results in `RESULTS-podman-fuse.md`: non-root mount PASSes with
  `--device /dev/fuse --cap-add sys_admin` + `fusermount3` and the client in
  the image; each piece alone fails (default caps lack `CAP_SYS_ADMIN`).
  - [x] `--device /dev/fuse` plus `fusermount3`/client in a Debian base
    image performs a non-root FUSE mount successfully;
  - [ ] SELinux interaction (and whether `label=disable` is needed for the
    control-channel mount only). — blocked: no SELinux kernel in this
    environment; needs a Fedora/RHEL host (same bucket as S2).
  Deliverable: `RESULTS-podman-fuse.md`.
- [x] **S6 — end-to-end proof** (`spike/flex-fuse/`) — all items pass on a
  real smolvm machine and a real rootless container; see
  `RESULTS-fuse-transport.md` and the prototypes in `agent-src/`
  (flexagent + agenttest, p9 v0.3.0).
  - [x] live add/remove: entries appear/disappear in the guest without
    remount;
  - [x] rw round-trips reach the host; ro is enforced for read-only exports;
  - [x] export-root containment: non-exported host paths unreachable (walk
    escapes rejected); duplicate-name and mode-root rules preserved;
  - [x] audit log records access; log location + privacy note documented;
  - [x] indicative performance versus the native paths (file traversal and
    bulk copy), to confirm adequacy for the flex use case.
  Deliverable: `RESULTS-fuse-transport.md`.

### Implementation (gates cleared 2026-11-30; trigger met — testable transport + single-file mounts)

- [ ] Transport selection: `[container] flex_transport = "native"|"fuse"`
  (default native) + `cauldron mount --via native|fuse`; `via` and `kind`
  (dir|file) recorded in the manifest entry; mixed-transport dispatch in
  the shared layer; file sources with `via=native` refused with the
  `--via fuse` remedy; `mounts` shows transport and kind.
- [ ] Vendored components under `tools/flex/` (agent + 9pfuse client,
  licences + provenance + local patches: `DirectMount`, `unix://` dial,
  `-log`, errno propagation, file exports) + on-demand `go build` into
  `~/.cache/cauldron/flex/` cached by source hash, actionable error when
  Go is missing.
- [ ] Host-side agent with per-export ro/rw, containment, access log;
  served from an owned `0700` directory (socket `0777`); consumes the
  Cauldron manifest directly (re-read per operation).
- [ ] Agent supervision: `up` starts, `stop`/`rm` stop, crash-restart with
  in-guest remount; documented I/O-error remedy.
  in-guest remount; documented I/O-error remedy.
- [ ] Creation-time wiring, unconditional: podman `-v <flex-dir>:/run/cauldron`
  + `--device /dev/fuse` + `--cap-add sys_admin` (S5: both needed for
  non-root mounts); smolvm `--mount-socket` + runtime share of the flex
  `bin/` dir for the injected client; `machine create --init` for
  first-boot `/dev/fuse` setup only.
- [ ] Post-start in-guest FUSE mount driven by Cauldron (podman exec /
  machine exec), injected client started detached (`setsid`), not user
  scripts.
- [ ] `cauldron check` verification of image requirements (`fusermount3`,
  `/dev/fuse`) with actionable remedies (client is injected, not an image
  requirement).
- [ ] Shared-layer dispatch to the FUSE transport for backends that have no
  native hot-mount but are socket-capable.
- [ ] Tests per the part 2 testing-requirements section of the spec;
  integration tests skip cleanly when facilities are absent.

### Documentation

- [ ] Security documentation: agent threat model, containment, audit log
  location and privacy note.
- [ ] `docs/spec/config.md` + `README.md` image-requirements and
  transport-selection notes.
