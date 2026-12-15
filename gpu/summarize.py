#!/usr/bin/env python3
"""Turn gpushare producer logs into one markdown table. Usage: summarize.py LOG..."""
import json
import sys

NAMES = {
    'cuda_zero_copy_pool': 'CUDA fd, pooled (zero copy)',
    'dmabuf_zero_copy_pool': 'dma-buf, pooled (zero copy)',
    'memfd_zero_copy_pool': 'memfd, pooled (zero copy)',
    'cuda_import_every_frame': 'CUDA fd, import every frame',
    'gpu_copy_via_shm': 'GPU -> /dev/shm -> GPU copy',
    'cpu_copy_via_shm': 'CPU memcpy via /dev/shm',
}
FRAMES = ['1080p_nv12', '1080p_rgba', '4k_rgba']


def rows(path):
    out = []
    for line in open(path):
        line = line.strip()
        if line.startswith('{'):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get('role') == 'producer':
                out.append(r)
    return out


def main(paths):
    seen = {}
    env = tests = None
    for p in paths:
        rs = rows(p)
        for r in rs:
            if r.get('test') == 'env' and env is None:
                env = r
            if 'bench' in r and r.get('ok', True):
                seen.setdefault((r['bench'], r['frame']), (r, p))
        tests = tests or {}
        for r in rs:
            if 'test' in r and r['test'] != 'env':
                key = r['test']
                if key not in tests or (r['ok'] and not tests[key][0]['ok']):
                    tests[key] = (r, p)
    print(f"GPU {env['gpu']}, CUDA driver {env['driver']}, integrated={env['integrated']}, "
          f"VMM={env['vmm_supported']}, POSIX fd handles={env['posix_fd_handle_supported']}, dma-heaps: {env['dma_heaps']}\n")
    print('| Test | Result | Source | Detail |\n|---|---|---|---|')
    for k, (r, p) in tests.items():
        detail = r.get('why') or (f"consumer import+map {r['consumer_import_map_us']} us" if 'consumer_import_map_us' in r else '')
        print(f"| {k} | {'pass' if r['ok'] else 'fail'} | {p} | {detail} |")
    print('\nHandoff latency per frame, p50 / p99 in microseconds (1000 frames; 200 for import-every-frame). '
          'Producer CPU per frame in brackets where measured.\n')
    print('| Path | ' + ' | '.join(FRAMES) + ' | Bytes copied (4K) |\n|---|' + '---|' * (len(FRAMES) + 1))
    for b, name in NAMES.items():
        cells = []
        copied = ''
        for f in FRAMES:
            r = seen.get((b, f), (None,))[0]
            if not r:
                cells.append('n/a')
                continue
            cpu = f" [{r['producer_cpu_us_per_frame']}]" if 'producer_cpu_us_per_frame' in r else ''
            cells.append(f"{r['handoff_p50_us']} / {r['handoff_p99_us']}{cpu}")
            if f == '4k_rgba':
                copied = f"{r.get('bytes_copied_per_frame', 0):,}" if 'bytes_copied_per_frame' in r else 'fd per frame'
        print(f'| {name} | ' + ' | '.join(cells) + f' | {copied} |')


if __name__ == '__main__':
    main(sys.argv[1:])
