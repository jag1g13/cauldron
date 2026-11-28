# FEAT04 task list

Implementation checklist for [FEAT04-portable-flex-mounts.md](FEAT04-portable-flex-mounts.md).
Spikes record their results under `spike/`, following the smolvm-backend spike
conventions. Part 2 is deferred: do not start its tasks until a backend with no
native hot-mount needs it and its spikes pass.

## T0 — Groundwork (blocking, before anything else)

- [ ] Reconcile FEAT numbering: this file and `FEAT04-nix.md` (branch
  `feat/nix-install`) both claim FEAT04; renumber one before either merges
  into `main`.
- [ ] Rebase the flex-mounts pilot from `feat/dynamic-mounts` onto current
  `main` (`flexmounts.py`, CLI commands, config parsing, tests). The branch is
  forked from pre-smolvm `main` (Sept 15) — expect drift against
  `backend.py`/`smolvm.py`/`podman_remote.py`. The pilot's
  `FEAT02-flex-mounts.md` is superseded by the revised FEAT04 spec.
- [ ] After the rebase lands, retire `feat/dynamic-mounts`; once this revision
  is merged, confirm `backup/pre-flexdrop` (the superseded FEAT04 draft) can
  be dropped.

## Part 1 — Backend interface + native transports

### Spikes (implementation gates)

- [ ] **S1 — record `smolvm machine mount`** (into the existing
  `spike/smolvm-backend/`):
  - [ ] capture the `machine mount` subcommand help (missing from
    `spike/smolvm-backend/smolvm-help.txt`);
  - [ ] probe add/remove/ls against a live machine: exact CLI syntax;
  - [ ] read-only support for runtime (`machine mount`) adds — the `:ro`
    form must exist or the plan for `read_only` entries on smolvm changes;
  - [ ] behaviour with the machine stopped (refuse? exit code?);
  - [ ] persistence across machine stop/start (claimed: dropped at stop);
  - [ ] auto-creation of guest parents under `/home/cauldron/mounts/<mode>/`;
  - [ ] name-conflict / existing-target handling;
  - [ ] `ls` output shape (feeds `flex_mount_list`).
  Deliverable: `RESULTS-machine-mount.md` + captured help text.
- [ ] **S2 — live podman pilot revalidation** (`spike/podman-flex-mounts/`):
  closes the pilot's open questions on a real rootless host.
  - [ ] slave propagation works without `podman unshare` / `--make-shared`;
  - [ ] confirm `sudo` is required (or not) for the host bind;
  - [ ] stop/start and reboot pickup of recorded mounts;
  - [ ] SELinux interference on late binds; decide the `label=disable`
    fallback.
  Deliverable: `RESULTS-podman-flex-live.md`.

### Implementation

- [ ] Add the `flex_mount_*` module surface (`FLEX_SUPPORTED`,
  `FLEX_REAPPLY_AT`, add/remove/list/reapply/cleanup) to `podman.py` and
  `smolvm.py`; wire the shared `flexmounts.py` layer through
  `backend.active()`.
- [ ] Shared layer: apply-then-record ordering with best-effort rollback on
  manifest-write failure; deferred-add reporting ("applied" / "deferred").
- [ ] `up`: dispatch reapply at each backend's declared point (podman
  pre-start, smolvm post-start); warn-without-abort on failure. `rm`:
  cleanup plus flex-directory removal. `stop`: no-op for flex state.
- [ ] CLI `mount` / `umount` / `mounts` (from the pilot), reporting applied vs
  deferred, and live/deferred state with reasons in `mounts`.
- [ ] Unsupported platform/backend: warn-and-continue on `up`; refusal with a
  clear message on `mount`/`umount`.
- [ ] Enforce the mode root layout everywhere: guest exports always at
  `/home/cauldron/mounts/<rw|ro>/<name>` (smolvm targets included).

### Tests

- [ ] Shared layer: name validation, duplicate-per-mode rejection,
  malformed-manifest errors, manifest rollback path.
- [ ] Podman native: recording fake asserts the `sudo mount --bind` /
  `umount` invocations and `rw,slave` / `ro,slave` root-mount arguments.
- [ ] smolvm native: `CAULDRON_SMOLVM_PATH` recording fake asserts the
  `machine mount` add/remove/ls invocations (syntax from S1, not from this
  doc).
- [ ] Reapply-point dispatch; deferred add/remove against a stopped machine;
  `up` warn-without-abort; `rm` teardown.
- [ ] Unsupported-platform behaviour.

### Documentation

- [ ] `docs/spec/cli.md`: `mount` / `umount` / `mounts`.
- [ ] `docs/spec/config.md`: `flex_mounts` (toggle, recreation-time effect).
- [ ] Security documentation: flex mounts are access-granting, not isolation.
- [ ] `README.md`: flex mounts section (toggle, commands, sudo note);
  testing notes if slow tests grow.

## Part 2 — FUSE-over-socket transport (DEFERRED)

Gate: a backend with no native hot-mount needs it, and S3–S6 pass. Do not
start implementation tasks before the gates.

### Spikes

- [ ] **S3 — protocol component identification** (the part 2 gate,
  `spike/flex-fuse/`):
  - [ ] name a maintained host-side 9P server usable from this codebase
    (Python library or vendored binary) — or find none, and record the
    decision to write a custom minimal protocol (sshfs-style) instead;
  - [ ] name the FUSE client (`fuse9p` / `9pfuse` / other) and its
    maintenance status;
  - [ ] record the client's transport options: direct unix-socket connect vs
    loopback-TCP bridging;
  - [ ] 9P flavour (`9P2000` vs `9P2000.u`) and message-size implications.
  Deliverable: decision record naming server + client, or the custom
  protocol decision.
- [ ] **S4 — control-channel semantics** (`spike/flex-fuse/`):
  - [ ] podman: bind the socket's *parent directory* vs the socket file, and
    verify inode rotation (agent restart) is invisible to the target;
  - [ ] smolvm: whether `--mount-socket` re-resolves a recreated host
    socket, or pins a stale endpoint;
  - [ ] guest-side symptoms when the agent dies mid-session (EIO vs hang),
    and whether an in-flight operation blocks indefinitely.
  Deliverable: `RESULTS-control-channel.md`.
- [ ] **S5 — FUSE in a rootless podman container** (`spike/flex-fuse/`):
  - [ ] `--device /dev/fuse` plus `fusermount3`/client in a Debian base
    image performs a non-root FUSE mount successfully;
  - [ ] SELinux interaction (and whether `label=disable` is needed for the
    control-channel mount only).
  Deliverable: `RESULTS-podman-fuse.md`.
- [ ] **S6 — end-to-end proof** (`spike/flex-fuse/`): on a real smolvm machine
  and a real rootless container:
  - [ ] live add/remove: entries appear/disappear in the guest without
    remount;
  - [ ] rw round-trips reach the host; ro is enforced for read-only exports;
  - [ ] export-root containment: non-exported host paths unreachable (walk
    escapes rejected); duplicate-name and mode-root rules preserved;
  - [ ] audit log records access; log location + privacy note documented;
  - [ ] indicative performance versus the native paths (file traversal and
    bulk copy), to confirm adequacy for the flex use case.
  Deliverable: `RESULTS-fuse-transport.md`.

### Implementation (only after the gates pass)

- [ ] Host-side agent with per-export ro/rw, containment, access log;
  served from an owned `0700` directory; pluggable protocol per S3.
- [ ] Agent supervision: `up` starts, `stop`/`rm` stop, crash-restart with
  in-guest remount; documented I/O-error remedy.
- [ ] Creation-time wiring: podman `-v <agent-dir>` + `--device /dev/fuse`;
  smolvm `--mount-socket`; `machine create --init` for first-boot `/dev/fuse`
  setup only.
- [ ] Post-start in-guest FUSE mount driven by Cauldron (podman exec /
  machine exec), not user scripts.
- [ ] `cauldron check` verification of image requirements (`fusermount3`,
  client) with actionable remedies.
- [ ] Shared-layer dispatch to the FUSE transport for backends that have no
  native hot-mount but are socket-capable.
- [ ] Tests per the part 2 testing-requirements section of the spec;
  integration tests skip cleanly when facilities are absent.

### Documentation

- [ ] Security documentation: agent threat model, containment, audit log
  location and privacy note.
- [ ] `docs/spec/config.md` + `README.md` image-requirements and
  transport-selection notes.
