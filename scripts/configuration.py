#!/usr/bin/env python3
"""Emit the native Admiral v2 configuration or its Compose equivalent.

--gpu adds the GPU handoff stage: two more services in the camera's IPC group
that pass GPU and dma-buf memory by file descriptor and benchmark it against
copying through /dev/shm.
"""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = 'Vision Cell - Shared Memory'
GPU_NAME = 'Vision Cell - GPU Handoff'
IMAGE = 'ghcr.io/admrlos/workload-shm-edgewire:latest'
EDGE = {'services': [{'name': 'cell', 'service': 'console', 'protocol': 'tcp', 'port': 8080}]}
ROLES = ('camera', 'detector', 'motion', 'console')
GPU_ROLES = ('gpu-consumer', 'gpu-producer')
PROBE = '/opt/cell/bin/gpushare'
SOCKET = '/dev/shm/gpushare.sock'   # the shared tmpfs: fd passing needs no volume
RESULTS = '/dev/shm/gpushare.jsonl'  # served by the console at /api/gpu
GPU_ITERS = '1000'
# The host's video group owns the NVIDIA nodes (/dev/nvgpu, /dev/nvmap). A
# numeric id, because a name would resolve against the image's /etc/group.
# 28 on Admiral OS for Jetson; check `ls -ln /dev/nvmap` on other boards.
VIDEO_GID = '28'


def argv_of(role):
    if role == 'gpu-consumer':
        return [PROBE, 'consumer', SOCKET]
    if role == 'gpu-producer':
        return [PROBE, 'producer', SOCKET, GPU_ITERS]
    return ['/usr/local/bin/python3', '-Bu', '/opt/cell/run.py', role]


def configuration(compose=False, gpu=False):
    services = {}
    for role in ROLES + (GPU_ROLES if gpu else ()):
        service = dict(image=IMAGE, user='10001:10001', restart='always')
        if compose:
            service['command'] = argv_of(role)
        else:
            service.update(args=argv_of(role), processDefaults='image')
        if role == 'camera':
            service['ipc'] = 'shareable'
            # The GPU stage's copy baseline maps a 33 MB 4K frame beside the ring.
            size = 128 if gpu else 64
            service['shm_size' if compose else 'shmSize'] = f'{size}m' if compose else f'{size}Mi'
        else:
            service['ipc'] = 'service:camera'
            deps = {'camera': {'condition': 'service_started'}}
            if role in GPU_ROLES:
                service['group_add' if compose else 'groupAdd'] = [VIDEO_GID]
            if role == 'gpu-producer':
                deps['gpu-consumer'] = {'condition': 'service_started'}
                service['environment'] = {'GPUSHARE_OUT': RESULTS, 'GPUSHARE_STAY': '1'}
            service['depends_on' if compose else 'dependsOn'] = deps
        services[role] = service
    # isolateDevices also withholds the BSP's NVIDIA driver today, so the GPU
    # stage keeps the host /dev. See README, "GPU handoff".
    opts = {'isolateDevices': not gpu}
    if compose:
        return {'name': 'vision-cell-gpu-handoff' if gpu else 'vision-cell-shared-memory',
                'x-admrl': dict(version=1, edgewire=EDGE, options=opts),
                'services': services}
    meta = (dict(name=GPU_NAME, tags=['vision', 'simulation', 'edgewire', 'shared-memory', 'gpu'],
                 description='The vision cell plus two services that hand GPU and dma-buf memory over by file descriptor and benchmark it against copying.')
            if gpu else
            dict(name=NAME, tags=['vision', 'simulation', 'edgewire', 'shared-memory'],
                 description='Four services share camera frames and drive a simulated arm. The console declares the cell EdgeWire target.'))
    return dict(**meta, spec=dict(version=2, desiredState='RUNNING', network={'mode': 'bridge'},
                                  options=opts, services=services, edgewire=EDGE))


def compose_text(gpu=False):
    """Print just the nested mappings used here. JSON scalars and arrays are valid YAML."""
    def lines(mapping, indent=''):
        for key, value in mapping.items():
            if isinstance(value, dict):
                yield f'{indent}{key}:'
                yield from lines(value, indent+'  ')
            else:
                yield f'{indent}{key}: {json.dumps(value)}'
    return '\n'.join(lines(configuration(True, gpu))) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compose', action='store_true')
    parser.add_argument('--gpu', action='store_true', help='Add the GPU handoff stage')
    args = parser.parse_args()
    print(compose_text(args.gpu) if args.compose else json.dumps(configuration(gpu=args.gpu), indent=2)+'\n', end='')
