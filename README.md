# Vision Cell · Shared memory across containers

Four Admiral services turn simulated camera pixels into a pick-and-place movement. A browser operator can jog the arm, move the target, run a pick and interrupt the detector. The CPU on the edge device runs the camera, image processing, inverse kinematics and contact simulation. The browser draws joint feedback and displays sampled frames.

The example uses Python's POSIX shared memory support and a four-slot ring in `/dev/shm`. It requires no ROS runtime, cloud model, physical camera, GPU or robot hardware. It measures a synthetic vision task. It does not establish performance for a production model or a physical robot.

[See the four-service configuration](compose.yaml) · [Inspect the shared buffer](bus.py) · [Run the verifier](scripts/verify.py)

```mermaid
flowchart LR
    C[Camera] -->|GRAY8 frames| R[("/dev/shm · 4 slots")]
    R -->|Shared view| D[Detector]
    D -->|Coordinates| M[Motion]
    M -->|Simulated pose| C
    R -->|Sample| S[Console]
    S -->|Commands| M
    S <-->|HTTP| B[Browser]
```

The four services exchange pixels and control records through one shared memory object. Only the console talks to the browser.

## Run it locally

Docker Compose runs four containers from [one public ARM64 and AMD64 image](https://github.com/AdmrlOS/workload-shm-edgewire/pkgs/container/workload-shm-edgewire). Each container starts a different Python role. The local override publishes the console only on the workstation's loopback address. No registry login or local Python installation is needed for the demo.

```sh
git clone https://github.com/AdmrlOS/workload-shm-edgewire.git
cd workload-shm-edgewire
docker compose -f compose.yaml -f compose.local.yaml up -d --pull always
```

Open [the operator console](http://127.0.0.1:18080/). When finished, stop the four containers with `docker compose -f compose.yaml -f compose.local.yaml down`.

## A one-minute demonstration

1. Choose **New target**. The scene places the ball at a random reachable location. The overhead view highlights a bright circular marker detected in the image.
2. Choose **Run pick**. The arm locks onto a detector frame, closes the gripper, lifts, moves to the blue pad and releases. The pad turns green on contact. Drag the 3D view to orbit.
3. Open **Inspect IPC**. Compare all four mount namespaces, then compare the IPC namespace and the shared memory device and inode. Look for three identical CRC32 values that change together each sample. **Save sample** exports that frame, its checksums and the latest service state.
4. Select **Pause detector for 3s**. The camera sequence and motion ticks continue. Detection stops, data goes stale and the preview freezes. When the detector resumes it reads the newest frame, so the skipped counter rises. This deliberate pause does not corrupt frames.
5. Select **Reset scene**, then **Jog arm**. Hold a joint button and release it. Jog commands expire after 300 ms. **Stop** latches until **Resume**. These are simulation controls only.

For a stronger dependency test, pause detection while the arm is approaching a target. Automatic motion holds after 500 ms without a fresh valid detection. Recovery restores observations and requires a new pick command. Reset the scene if the arm was holding the ball.

## Service boundaries

| Service | Role | IPC setting | Data it publishes |
| --- | --- | --- | --- |
| camera | Synthetic overhead imager at 30 fps | `shareable`, `shmSize: 64Mi` | 1280 × 720 GRAY8 pixels, sequence, timestamp and CRC32 |
| detector | Bright-marker segmentation with calibrated pixel-to-world coordinates | `service:camera` | Frame ID, measured position, observed CRC32 and timing |
| motion | 200 Hz target loop and simulated arm driver | `service:camera` | Joints, tool pose, contact, placement and command acknowledgment |
| console | Operator HTTP API and UI | `service:camera` | Operator requests, pause deadline and sampled PNGs for the browser |

The camera uses simulated scene feedback to render the next image. The detector receives only pixel bytes. Motion acquires a pickup location from the detector. The simulated driver separately checks contact against the actual ball. A test feeds the controller incorrect coordinates and verifies that the grasp misses.

Each service runs as UID and GID 10001 in its own container on a bridge network. Only the camera sets the shared memory size. All three joiners explicitly depend on the camera starting and retry attachment for up to 30 seconds. No service mounts host IPC, exposes a LAN port, requests privileged mode or needs a secret. The workers trust each other because members of the IPC group can write the same memory.

## Deploy on Admiral

Use an agent that supports multi-service configurations and the features `ipc.share`, `limits.shm`, `process.args` and `process.user`. [compose.yaml](compose.yaml) is the Compose import. [configuration.json](configuration.json) is the equivalent native v2 creation body. Both pull `ghcr.io/admrlos/workload-shm-edgewire:latest`. Use a published digest for reproducible deployments. The local override belongs on a developer workstation only.

The camera owns a 64 MiB shareable IPC namespace. Each other service joins the camera's namespace and waits for the camera to start. This excerpt shows the two settings that make the frame handoff possible.

```yaml
services:
  camera:
    ipc: shareable
    shm_size: 64m
  detector:
    ipc: service:camera
  motion:
    ipc: service:camera
  console:
    ipc: service:camera
```

With the CLI signed into the intended organisation, check the server preview and create a new configuration under an unused name.

```sh
admrl apply --compose --name "Vision Cell - Shared Memory" -f compose.yaml --dry-run
admrl apply --compose --name "Vision Cell - Shared Memory" -f compose.yaml
```

A matching existing name targets an update. Select a test fleet, pin the new version in a rollout and check that all four services start. Preserve the prior assignment for rollback. The console listens on its container's loopback interface. The declared EdgeWire target is `cell` on TCP 8080.

### Open the console using the Admiral CLI

Use a signed-in Admiral CLI with workload exec permission, remote access enabled on the fleet, and Python 3.13+ on the workstation. Set `DEVICE` to the device name or ID. This client also works on agents that return `service_not_configured` for named multi-service forwarding.

```sh
python3 -B scripts/operate.py "$DEVICE" --open
```

This serves the matching local frontend on [127.0.0.1:18080](http://127.0.0.1:18080). One authenticated `admrl exec --service console` session requests state, samples and controls from the deployed console's own HTTP API. The operator only accepts loopback connections. The idle session closes after about 90 seconds and reconnects on demand while the CLI login is valid. Keep the terminal open, and use Ctrl-C to finish. Use one operator at a time. Remote actions affect only the simulation.

On agents that support forwarding to a named service in a multi-container set, you can instead use `admrl edgewire forward "$DEVICE" cell 127.0.0.1:18080`. Open the same local URL. Only use one method at a time.

## Verify the result

With the local Compose demo or a device session running, use another terminal. The verifier moves and resets the simulation.

```sh
python3 -B scripts/verify.py http://127.0.0.1:18080
```

For an independent on-device run without browser forwarding, use the registered console container directly.

```sh
admrl exec "$DEVICE" --service console -i -- /usr/local/bin/python3 -B - \
  http://127.0.0.1:8080 < scripts/verify.py
```

The verifier checks four distinct mount namespaces, one IPC namespace and one shared memory device and inode. It decodes PNG scanlines independently and recomputes the raw frame CRC32, tests the stop latch and jog expiry, pauses detection, verifies recovery, picks a new target, confirms lift, placement and return, then resets the scene.

For local development on macOS, use Python 3.13+ and no third-party modules. The local runner starts four processes. This checks behaviour without proving container isolation. On Linux a shared process-only mount namespace cannot pass the container check, so use a container deployment for the full verifier.

```sh
python3 -B -m unittest discover -s tests
python3 -B scripts/local.py
# In another terminal
python3 -B scripts/verify.py --local
```

## How to read the measurements

- **Camera** shows published fps. MB/s equals measured fps times 921,600 bytes, in decimal megabytes. This is logical payload rate. It is not a memory bandwidth benchmark.
- **Detector** measures publication to completed detection on the same monotonic clock, including scheduling, CRC verification and segmentation. The median and p95 cover up to 300 frames. Camera rendering, arm movement, browser encoding, network and display time are excluded.
- **Motion** shows the measured update rate and the source frame used for the last pick. A timeout holds the current pose. A hold or stop cancels an automatic sequence.
- **Console** reports the detector's full-rate verification count. The console independently checks selected frames about five times per second. A skipped frame was superseded before processing. A CRC error means observed bytes differed.

## Where zero-copy applies

**The camera publishes a frame once. The detector reads those same pixel bytes in place.** This is an application-level zero-copy handoff of the completed raw frame between containers. The application uses Python's standard [multiprocessing.shared_memory.SharedMemory](https://docs.python.org/3/library/multiprocessing.shared_memory.html) library. Admiral gives the four containers a shared IPC namespace and shared `/dev/shm`. The application manages its own ring and locking.

[bus.py](bus.py) maps a 3,723,264-byte segment. Five 4 KiB pages hold bounded JSON records. Each of four slots has a 4 KiB header page followed by 921,600 pixel bytes. The header starts with little-endian sequence, capture and publication times in monotonic seconds, and CRC32 (`<QddI`). Readers and writers coordinate with `fcntl.lockf` byte-range locks per mailbox and frame slot. A single writer owns each mailbox. The shareable mount owns the object's lifetime. Readers use `track=False` so their exit cannot unlink it.

| Step | What happens to the data |
| --- | --- |
| Camera rendering | [vision.draw](vision.py) copies a cached 921,600-byte background into the selected slot, then draws moving objects there. |
| Camera to detector | [Bus.frame](bus.py) exposes a contiguous `memoryview` of the selected slot. The [detector](run.py) checks the sequence under a read lock. It gives the view directly to `zlib.crc32` and [vision.detect](vision.py), which scans for bright runs using match offsets. There is no intermediate full-frame message or private detector image. |
| Detector to motion | The small detection and control records are serialised to JSON and copied through mailboxes. Motion acts on the coordinates. |
| Console to browser | The [console](console.py) reads a sample in place, creates a PNG, encodes it in Base64 and sends it over HTTP. The display path allocates and copies data. |

### Verify the claim

The [read-only probe](scripts/probe.py) checks the main process's Linux mapping in each container. Look for `rw-s` and the same device and inode across all four services. An additional reader in the detector container checks all four slot offsets against the shared buffer and verifies frame CRCs. It compares peak Python allocations during header parsing, CRC32 and detection against a deliberate `bytes(pixels)` copy.

After two warm-up frames, compare the eight samples per path under `peak_python_bytes`. The forced copy should allocate roughly one additional 921,600-byte frame. CRC32 checks integrity. The probe runs separately from the live detector and measures Python allocations. It cannot trace every native allocation, sensor DMA, GPU transfer or network copy.

To run the probe, leave the workload running and close the local operator session first if the account has a concurrent session limit. Run from the example directory. The probe reports `null` if the container disallows inspection of its main process's mapping.

```sh
for role in camera detector motion console
do
  admrl exec "$DEVICE" --service "$role" -i -- /usr/local/bin/python3 -B - "$role" < scripts/probe.py
done
```

## Adapt the example

For an existing vision stack, keep each service's own OCI image, entrypoint and shared memory library. Map one IPC owner and its direct joiners, use a compatible UID or group, and set the owner size for the actual peak allocation. A starting bound is the sum of each camera's stride × height × retained slots plus headers, synchronisation objects and other middleware allocations. Add working headroom and measure it. Libraries using a separate discovery daemon or Unix socket may also need that service or a narrow shared volume.

For a staged integration, substitute captured frames in `vision.draw`, then replace `vision.detect` with the real model. Keep motion simulated while checking stale samples, out-of-order IDs and contact failures. The synthetic marker uses a known orthographic calibration. Recalibrate before interpreting coordinates from another camera. The simulation and demo HTTP controls are unsuitable for physical actuation.

## GPU handoff

The camera ring above copies nothing between services, but it lives in CPU memory. A GPU pipeline wants the producer's GPU buffer itself in the consumer, without a round trip through `/dev/shm`. [compose.gpu.yaml](compose.gpu.yaml) ([configuration.gpu.json](configuration.gpu.json)) adds two services to the camera's IPC group that do exactly that and measure it.

- **gpu-producer** allocates a pool of four buffers once and sends each buffer's file descriptor to the consumer over a Unix socket in the shared `/dev/shm` (`SCM_RIGHTS`). Every frame after that moves only a small descriptor: slot index and sequence number.
- **gpu-consumer** imports each descriptor once, verifies the bytes, and writes a marker the producer must then read back from its own mapping, which shows that both services address the same physical memory.
- Buffer kinds: CUDA virtual-memory allocations exported as POSIX file descriptors (`cuMemCreate`, `cuMemExportToShareableHandle`, `cuMemImportFromShareableHandle`), dma-heap buffers (what V4L2 cameras, encoders and EGL import), and memfd (any Linux). The same frames are also copied through `/dev/shm` as the baseline.

The probe is [gpu/gpushare.c](gpu/gpushare.c), one C file built into the image. It loads `libcuda` at run time from the driver Admiral injects, so the image carries no CUDA toolkit. Results appear in the console under **GPU handoff**, at `/api/gpu`, and through `python3 -B scripts/verify.py --gpu URL`.

### Measured on a Jetson Orin Nano

Admiral OS staging, L4T R39.2.1, CUDA driver 13.2, two set services in separate PID and mount namespaces sharing one IPC namespace, both running as UID 10001. Handoff latency per frame, p50 / p99 in microseconds, with producer CPU per frame in brackets. 1000 frames per row, 200 for import-every-frame. Raw results: [gpu/results](gpu/results).

| Path | 1080p_nv12 | 1080p_rgba | 4k_rgba | Bytes copied (4K) |
|---|---|---|---|---|
| CUDA fd, pooled (zero copy) | 51.7 / 373.9 [27.4] | 50.1 / 87.2 [28.2] | 48.0 / 61.6 [29.6] | 0 |
| dma-buf, pooled (zero copy) | 12.3 / 20.3 [6.2] | 12.2 / 14.0 [6.3] | 12.3 / 13.0 [6.2] | 0 |
| memfd, pooled (zero copy) | 12.2 / 13.0 [6.1] | 12.1 / 14.8 [6.1] | 12.1 / 12.7 [6.0] | 0 |
| CUDA fd, import every frame | 360.7 / 486.1 | 611.2 / 738.5 | 1687.3 / 1872.4 | fd per frame |
| GPU -> /dev/shm -> GPU copy | 329.3 / 406.4 [27.8] | 734.3 / 929.6 [27.8] | 2414.1 / 2794.1 [33.3] | 66,355,200 |
| CPU memcpy via /dev/shm | 728.5 / 870.2 [425.7] | 2297.7 / 2368.6 [1155.8] | 9581.1 / 10102.4 [4478.0] | 66,355,200 |

- Pooled zero-copy handoff costs the same at every frame size: about 12 µs for memfd and dma-buf, and about 48 µs for CUDA, where each frame also includes a GPU memset in the producer and a 4-byte device read in the consumer. At 4K RGBA that is about 50 times faster than copying GPU memory through `/dev/shm` and 200 times faster than a CPU copy, and it moves no frame bytes.
- Import the descriptor once and reuse the buffer. Importing and mapping a CUDA allocation costs 0.36 to 1.7 ms, so importing per frame forfeits most of the gain.
- The legacy CUDA IPC handle (`cuIpcGetMemHandle`) returns `CUDA_ERROR_NOT_SUPPORTED` on Orin. Use the file-descriptor path above.
- The times measure the handoff only, not the work a model does on the frame.

### Requirements on Admiral

- The GPU services add the host `video` group by number, `group_add: ["28"]`, because it owns `/dev/nvgpu` and `/dev/nvmap`. A group name would resolve against the image's `/etc/group`. Check `ls -ln /dev/nvmap` on other boards.
- Admiral OS for Jetson makes `/dev/dma_heap/*` readable only by root, so dma-heap allocation needs a root service today. The non-root run reports `Permission denied` and skips those rows. The dma-buf row above comes from a root run of the same configuration.
- `isolateDevices` currently also withholds the NVIDIA driver that Admiral injects, so the GPU variant keeps the host `/dev`. The four-service cell keeps `isolateDevices: true`.

## Build and publish

The [GitHub Actions workflow](.github/workflows/image.yml) runs unit tests and exercises all four containers on native ARM64 and AMD64 Linux runners. A successful push to `main` or manual run on `main` publishes the multi-platform image to GHCR under `latest` and `sha-<full-commit>`. Pull requests only run tests.

To build a local image from source and run it without pulling the published version, use the same tag as the Compose file.

```sh
docker build -t ghcr.io/admrlos/workload-shm-edgewire:latest .
docker compose -f compose.yaml -f compose.local.yaml up -d --pull never
```

To pin an image digest or edit the service topology, update [scripts/configuration.py](scripts/configuration.py), regenerate the two files and review the diff.

```sh
python3 scripts/configuration.py > configuration.json
python3 scripts/configuration.py --compose > compose.yaml
python3 scripts/configuration.py --gpu > configuration.gpu.json
python3 scripts/configuration.py --gpu --compose > compose.gpu.yaml
```

The source is licensed under Apache-2.0. See [NOTICE](NOTICE), [LICENSE](LICENSE) and the font licences in [licenses](licenses/).
