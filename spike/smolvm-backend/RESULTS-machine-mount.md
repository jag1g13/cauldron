# S1 — `smolvm machine mount` recording

FEAT04 part 1 gate. Probed against a live machine (smolvm 1.37.7, x86_64,
unprivileged host user, machine created from a `docker save` tar with
`-u 1000:1000 --net`). Subcommand help appended to
[smolvm-help.txt](smolvm-help.txt).

## CLI forms (from help + probes)

```text
smolvm machine mount add    --name <M> --volume <HOST:GUEST[:ro]>
smolvm machine mount remove --name <M> --target <GUEST>          # alias: rm
smolvm machine mount ls     --name <M> [--json]
```

- `add` takes exactly one `-v/--volume` per call, in the same
  `HOST:GUEST[:ro]` form as `machine create -v`.
- `remove` targets the **guest path only** (the host source is not needed).
- Global `--error-format json` yields
  `{"error":{"code":"NOT_FOUND","message":"vm not found: <name>"}}`, rc 1.

## Findings

| Probe | Result |
|-------|--------|
| `add` a host dir to a deep, non-existent guest path (`/home/cauldron/mounts/rw/src`) | **Works as the unprivileged host user**; guest parents are auto-created `root:root 0755`. Output: `Mounted <host> at <guest> in '<machine>' until it stops`. |
| Live update | New host file appeared in the guest without remount; guest→host writes land on the host (virtiofs maps host uid: workload uid 1000 wrote through the rw mount). |
| `:ro` runtime support | **Supported and enforced**: `add ... :ro` succeeds; guest write fails `Read-only file system` (rc 2). |
| `ls` (text) | One line per mount: `<host> -> <guest>`. |
| `ls` (json) | `[{"share": "m<hex>", "source": "<host>", "target": "<guest>", "readOnly": <bool>}]` — feeds `flex_mount_list`; match on `target` (and `readOnly`). |
| Duplicate target | `add` refuses rc 1: `attach mount: <guest> already has an attached mount` — even when the source differs (source-agnostic target lock). |
| Overlapping sources (found in the live CLI end-to-end) | `add` refuses rc 1 when the source is inside (or around) an already-attached source: `attach mount: <src2> overlaps <src1>, already attached at <target>; a directory can be attached once, and not inside or around another attached directory`. Cauldron's reapply surfaces this as a warning and the entry stays `not mounted`. |
| Missing host source | `add` refuses rc 1 host-side: `mount source not found: <host>`. |
| `remove` | `Unmounted <guest> from '<machine>'`, rc 0. The (now-empty) guest mount-point directory remains. Removing an unattached target fails rc 1: `detach mount: nothing is attached at <guest>`. |
| Unknown machine | rc 1, `vm not found` (json form above). |
| `add` on a **stopped** machine | Refused rc 1: `machine '<m>' is not running; use 'machine update -v' for a stopped machine`. |
| `remove` on a stopped machine | Refused rc 1: `machine '<m>' is not running, so nothing is attached`. |
| `ls` on a stopped machine | Succeeds rc 0, prints `[]`. |
| Persistence | Mounts **drop at machine stop** (confirmed): after stop/start, `ls --json` is `[]` and the old mount points are empty leftover directories. Help text confirms: "lasts until the machine stops; use `machine update -v` to keep one across restarts". |

## Consequences for the smolvm flex transport

- `flex_mount_add` → `machine mount add --name <c> --volume <source>:<guest>[:ro]`.
  Read-only is fully supported at runtime; the two-root contract maps directly.
- `flex_mount_remove` → `machine mount remove --name <c> --target <guest>`
  (guest path is derived by the shared layer, never re-derived by the backend).
- `flex_mount_list` → `machine mount ls --name <c> --json`, entry active iff a
  recorded entry's guest target appears in the list (and its `readOnly`
  matches the entry's mode).
- Stopped-machine behaviour is explicit: add/remove refuse (rc 1), `ls`
  returns `[]`. So `mount`/`umount` against a stopped machine must record the
  manifest entry and report **deferred**, and `flex_mount_list` reports
  inactive "target stopped" — never calling add/remove while stopped.
- Mounts drop at stop ⇒ `up` re-applies every recorded entry post-start
  (`FLEX_REAPPLY_AT = "post-start"`); leftover empty guest dirs are harmless.
- smolvm enforces the target lock and host-source existence itself; the
  shared layer still validates first (names, duplicates per mode root) so the
  user gets Cauldron errors, not raw smolvm stderr.
