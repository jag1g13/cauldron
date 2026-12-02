# Vendored flex-mount components (FEAT04 part 2)

Two small Go programs implement the FUSE-over-socket transport. They are
built **on demand** by `cauldron` (first use of a `--via fuse` mount) into
`~/.cache/cauldron/flex/`; no Go toolchain is needed at install time, and a
missing toolchain fails with the install remedy. See
`docs/spec/features/FEAT04-portable-flex-mounts.md` (part 2) and the spike
records in `spike/flex-fuse/`.

| Directory | Role | Upstream | Licence |
|---|---|---|---|
| `agent/` | host-side 9P2000.L server (new code) | — | BSD-3 (project) |
| `client/` | in-target FUSE client | [lun-4/homura] `guest/9pfuse` @ `0ec6bf1b` | Unlicense |
| (Go deps) | 9P library | [hugelgupf/p9] `v0.3.0` (`d541c71d`) | Apache-2.0 (`LICENSE.p9.txt`) |
| (Go deps) | FUSE library | [hanwen/go-fuse] `v2.6.0` | BSD-3 (`LICENSE.go-fuse.txt`) |
| (Go deps) | misc | u-root/uio, BurntSushi/toml, golang.org/x/sys | BSD/MIT (`LICENSE.uio.txt`, `LICENSE.toml.txt`, `LICENSE.x-sys.txt`) |

The `agent` is original code (9P handlers over `openat2(RESOLVE_BENEATH)`,
manifest-driven exports); the `client` is vendored homura code with the
local patches below. Both pin exact dependency versions via `go.mod` +
`go.sum` for reproducible on-demand builds.

## Local patches to the vendored client

1. `client.go` — dial `unix://PATH` in addition to TCP (our transport is a
   unix socket passed via podman bind / smolvm `--mount-socket`).
2. `fuse.go` — `MountOptions.DirectMount: true`, so root (smolvm guest,
   podman `--cap-add sys_admin`) bypasses `fusermount3`; non-root still
   falls back to it.
3. `main.go` — `-log PATH` flag replaces the hardcoded `/tmp/9pfuse.log`
   (0600).
 4. `fuse.go` — `p9errno()` propagates real 9P errnos (EROFS, ENOENT, EACCES,
    …) to FUSE instead of flattening every server error to `EIO`; the p9
    library returns its own `linux.Errno` integer type (unexported, often
    `%w`-wrapped), which a plain `errors.As` on `syscall.Errno` misses, so
    the unwrap chain is walked for any integer-typed error — signed kinds read
    with `Int()`, unsigned/`uintptr` kinds with `Uint()` (using `Int()` on an
    unsigned kind panics).
5. `fuse.go` — `Options: ["allow_other"]`: the client mounts as root inside
   the target and the workload user must reach the mount.

## Re-vendoring / updating

```sh
# client: re-copy upstream, then re-apply the four patches above
gh api repos/lun-4/homura/contents/guest/9pfuse/<file> --jq .content | base64 -d > client/<file>
# files needed: main.go client.go fuse.go trace.go attrcache.go protocol.go mmap.go
cd client && go mod tidy && go build .
cd ../agent && go mod tidy && go build .   # agent is ours; no upstream
```

Upstream references: [lun-4/homura]: https://github.com/lun-4/homura,
[hugelgupf/p9]: https://github.com/hugelgupf/p9,
[hanwen/go-fuse]: https://github.com/hanwen/go-fuse
