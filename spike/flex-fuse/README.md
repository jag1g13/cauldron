# flex-fuse — part 2 spikes (FUSE-over-socket portable transport)

Research-only spikes for FEAT04 part 2: a portable flex-mount transport for
backends without a native hot-mount path (host-side agent serving exported
directories over 9P to an in-guest FUSE client). Follows the gate list S3–S6
in `docs/spec/features/FEAT04-tasks.md`. No code in `src/` is changed here.

## Results

- `RESULTS-s3-protocol-components.md` — S3 decision: 9P is viable; server
  `hugelgupf/p9` (vendored binary, 9P2000.L) + client
  `lun-4/homura guest/9pfuse` (vendored, patched for direct mount);
  kernel v9fs ruled out in smolvm guests; live guest↔host interop proven
  over TCP.
- `RESULTS-control-channel.md` — S4: smolvm `--mount-socket` re-resolves the
  host socket per connection (rotation invisible); agent death → EIO, never
  a hang, and restart + remount heals; podman must bind the socket's parent
  directory (socket-file bind silently pins a stale inode); ~53 MB/s
  indicative throughput through the socket proxy.
- `RESULTS-podman-fuse.md` — S5: non-root FUSE in a rootless podman
  container PASSes with `--device /dev/fuse --cap-add sys_admin` plus
  `fusermount3` + client in the image (any piece missing = fail); SELinux
  sub-item deferred (no SELinux kernel here).
- `RESULTS-fuse-transport.md` — S6: end-to-end PASS on smolvm and rootless
  podman: live add/remove without remount, rw round-trips, ro enforced
  (EROFS server-side), containment via `openat2(RESOLVE_BENEATH)` (no
  escape; secret never leaks), audit log, ~94 MB/s vs 342 MB/s native
  virtiofs. Prototypes in `agent-src/` (`flexagent.go`, `agenttest.go`;
  build like the README's S3 recipe with `go build`).

## Reproducing S3

Needs: smolvm + `/dev/kvm`, outbound network, ~150 MB scratch in
`/tmp/opencode`. Steps (all binaries built into `/tmp/opencode/bin`):

```bash
cd /tmp/opencode
curl -sLO https://go.dev/dl/go1.24.10.linux-amd64.tar.gz && tar xzf go1.24.10.linux-amd64.tar.gz
export PATH=/tmp/opencode/go/bin:$PATH GOPATH=/tmp/opencode/gopath
git clone --depth 1 https://github.com/hugelgupf/p9 && (cd p9 && go build -o ../bin/p9ufs ./cmd/p9ufs)
git clone --depth 1 https://github.com/lun-4/homura && (cd homura/guest/9pfuse && go build -o ../../bin/9pfuse .)  # + DirectMount patch, see RESULTS
smolvm machine create --name cauldron-spike-9p -I <cauldron-image-tar> --net -u 1000:1000 -- sleep infinity
smolvm machine start --name cauldron-spike-9p
smolvm machine mount add --name cauldron-spike-9p --volume /tmp/opencode/bin:/opt/bin
mkdir -p /tmp/opencode/9p-export && echo hi > /tmp/opencode/9p-export/hello.txt
/tmp/opencode/bin/p9ufs --root /tmp/opencode/9p-export 0.0.0.0:5640 &
smolvm machine exec --name cauldron-spike-9p -u 0 -- sh -c \
  'mkdir -p /mnt/test; nohup /opt/bin/9pfuse -server 203.0.113.1:5640 -mount /mnt/test >/tmp/9pfuse.log 2>&1 & sleep 2; cat /mnt/test/hello.txt'
```

Only `/tmp` (plus this directory for result files) is touched.
