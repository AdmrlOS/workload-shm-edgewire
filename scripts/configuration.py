#!/usr/bin/env python3
"""Emit the native Admiral v2 configuration or its Compose equivalent."""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = 'Vision Cell - Shared Memory'
IMAGE = 'ghcr.io/admrlos/workload-shm-edgewire:latest'
EDGE = {'services': [{'name': 'cell', 'service': 'console', 'protocol': 'tcp', 'port': 8080}]}
ROLES = ('camera', 'detector', 'motion', 'console')


def configuration(compose=False):
    services = {}
    for role in ROLES:
        argv = ['/usr/local/bin/python3', '-Bu', '/opt/cell/run.py', role]
        service = dict(image=IMAGE, user='10001:10001', restart='always')
        if compose:
            service['command'] = argv
        else:
            service.update(args=argv, processDefaults='image')
        if role == 'camera':
            service['ipc'] = 'shareable'
            service['shm_size' if compose else 'shmSize'] = '64m' if compose else '64Mi'
        else:
            service['ipc'] = 'service:camera'
            service['depends_on' if compose else 'dependsOn'] = {'camera': {'condition': 'service_started'}}
        services[role] = service
    opts = {'isolateDevices': True}
    if compose:
        return {'name': 'vision-cell-shared-memory',
                'x-admrl': dict(version=1, edgewire=EDGE, options=opts),
                'services': services}
    return dict(name=NAME, tags=['vision', 'simulation', 'edgewire', 'shared-memory'],
                description='Four services share camera frames and drive a simulated arm. The console declares the cell EdgeWire target.',
                spec=dict(version=2, desiredState='RUNNING', network={'mode': 'bridge'},
                          options=opts, services=services, edgewire=EDGE))


def compose_text():
    """Print just the nested mappings used here. JSON scalars and arrays are valid YAML."""
    def lines(mapping, indent=''):
        for key, value in mapping.items():
            if isinstance(value, dict):
                yield f'{indent}{key}:'
                yield from lines(value, indent+'  ')
            else:
                yield f'{indent}{key}: {json.dumps(value)}'
    return '\n'.join(lines(configuration(True))) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compose', action='store_true')
    args = parser.parse_args()
    print(compose_text() if args.compose else json.dumps(configuration(), indent=2)+'\n', end='')
