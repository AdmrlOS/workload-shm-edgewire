GPU Orin, CUDA driver 13020, integrated=1, VMM=1, POSIX fd handles=1, dma-heaps: linux,cma,system

| Test | Result | Source | Detail |
|---|---|---|---|
| memfd | pass | orin-nano-nonroot.jsonl |  |
| dmaheap | pass | orin-nano-root.jsonl |  |
| cuda_fd | pass | orin-nano-nonroot.jsonl | consumer import+map 1151.4 us |
| cuda_ipc_legacy | fail | orin-nano-nonroot.jsonl | producer: CUDA_ERROR_NOT_SUPPORTED |

Handoff latency per frame, p50 / p99 in microseconds (1000 frames; 200 for import-every-frame). Producer CPU per frame in brackets where measured.

| Path | 1080p_nv12 | 1080p_rgba | 4k_rgba | Bytes copied (4K) |
|---|---|---|---|---|
| CUDA fd, pooled (zero copy) | 51.7 / 373.9 [27.4] | 50.1 / 87.2 [28.2] | 48.0 / 61.6 [29.6] | 0 |
| dma-buf, pooled (zero copy) | 12.3 / 20.3 [6.2] | 12.2 / 14.0 [6.3] | 12.3 / 13.0 [6.2] | 0 |
| memfd, pooled (zero copy) | 12.2 / 13.0 [6.1] | 12.1 / 14.8 [6.1] | 12.1 / 12.7 [6.0] | 0 |
| CUDA fd, import every frame | 360.7 / 486.1 | 611.2 / 738.5 | 1687.3 / 1872.4 | fd per frame |
| GPU -> /dev/shm -> GPU copy | 329.3 / 406.4 [27.8] | 734.3 / 929.6 [27.8] | 2414.1 / 2794.1 [33.3] | 66,355,200 |
| CPU memcpy via /dev/shm | 728.5 / 870.2 [425.7] | 2297.7 / 2368.6 [1155.8] | 9581.1 / 10102.4 [4478.0] | 66,355,200 |
