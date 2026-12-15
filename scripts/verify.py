#!/usr/bin/env python3
"""Exercise the simulated cell through its console. Use an idle demo only.

Run with python3 scripts/verify.py http://127.0.0.1:18080 over an EdgeWire
forward. --local skips the Linux namespace requirements for a process-only run.
--gpu also checks the GPU handoff stage of compose.gpu.yaml: fd passing must
work, and the CUDA fd path must pass wherever CUDA is present.
The detector pauses for three seconds. The run ends with a scene reset.
"""

import argparse
import base64
import http.client
import json
import math
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


class Cell:
    def __init__(self, url):
        self.url = url.rstrip('/')

    def request(self, endpoint, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {'Cache-Control': 'no-cache'}
        if data:
            headers.update({'Content-Type': 'application/json', 'X-Cell': '1',
                            'Origin': self.url})
        req = urllib.request.Request(self.url + '/api/' + endpoint, data, headers)
        with urllib.request.urlopen(req, timeout=6) as response:
            return json.load(response)

    def wait(self, label, predicate, timeout=12, endpoint='state'):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                snapshot = self.request(endpoint)
                if predicate(snapshot):
                    return snapshot
            except urllib.error.HTTPError as error:
                if error.code not in (409, 502, 503, 504):
                    raise
            except (OSError, http.client.HTTPException):
                pass  # Retry reads only. Never duplicate a control command.
            time.sleep(.10)
        raise RuntimeError('Timed out waiting for ' + label)

    def command(self, action, **options):
        key = self.request('control', dict(action=action, **options))['id']
        state = self.wait(action + ' acknowledgement',
                          lambda s: s['motion'].get('last_command', 0) >= key)
        check(state['motion']['last_command'] == key, 'Another operator sent a command')
        return state


def raw_crc(preview):
    """Reconstruct the camera bytes from the console's filter-0 GRAY8 PNG."""
    png = base64.b64decode(preview.split(',')[-1], validate=True)
    check(png[:8] == b'\x89PNG\r\n\x1a\n', 'Invalid PNG signature')
    pos, compressed = 8, bytearray()
    while pos < len(png):
        length, kind = struct.unpack_from('>I4s', png, pos)
        end = pos + 8 + length
        chunk = png[pos + 8:end]
        check(struct.unpack_from('>I', png, end)[0] == zlib.crc32(kind + chunk),
              'PNG chunk checksum mismatch')
        pos = end + 4
        if kind == b'IHDR':
            check(struct.unpack('>IIBBBBB', chunk) == (1280, 720, 8, 0, 0, 0, 0),
                  'Expected a 1280 x 720 grayscale frame')
        elif kind == b'IDAT':
            compressed.extend(chunk)
        elif kind == b'IEND':
            break
    check(png[12:16] == b'IHDR' and kind == b'IEND' and pos == len(png), 'Incomplete PNG')
    decoder = zlib.decompressobj()
    rows = decoder.decompress(compressed, 1281 * 720 + 1)
    check(decoder.eof and len(rows) == 1281 * 720 and not any(rows[::1281]),
          'Invalid PNG raster or unsupported scanline filter')
    crc = 0
    for start in range(0, len(rows), 1281):
        crc = zlib.crc32(rows[start + 1:start + 1281], crc)
    return crc


def sample(cell, after=0):
    frame = cell.wait('a fresh frame', lambda f: f['seq'] > after, endpoint='sample')
    computed = raw_crc(frame['preview'])
    check(frame['match'] and computed == frame['expected'] == frame['observed']
          == frame['console_crc'], 'Camera, detector, console and decoded PNG disagree')
    check(frame['pixel'] and frame['xy'], 'Detector did not locate the marker')
    return dict(seq=frame['seq'], crc32=f'{computed:08x}', xy=[round(v, 5) for v in frame['xy']])


def topology(state, local):
    ids = [state[role]['identity'] for role in ('camera', 'detector', 'motion', 'console')]
    counts = {k: len({r[k] for r in ids if r.get(k)}) for k in ('ipc', 'mnt', 'object')}
    if not local:
        check(state['shared'] and state['distinct'], 'Expected four isolated services sharing IPC')
        check(all(r.get('ipc') and r.get('object') for r in ids)
              and counts['ipc'] == counts['object'] == 1, 'IPC or shared-memory object differs')
    return dict(arch=ids[0]['arch'], bytes=ids[0]['size'], services=len(ids),
                ipc_namespaces=counts['ipc'], mounts=counts['mnt'], objects=counts['object'],
                shared=state['shared'], distinct=state['distinct'])


def jog(cell, home):
    stopped = cell.command('stop')
    check(stopped['motion']['stopped'], 'Stop did not latch')
    check(not cell.command('resume')['motion']['stopped'], 'Resume failed')
    cell.command('jog', joint=0, direction=1)
    held = cell.wait('jog lease to expire', lambda s: s['motion']['phase'] == 'Holding')
    stable = cell.wait('stationary feedback', lambda s: s['now'] > held['now'] + .35)
    delta = stable['motion']['positions'][0] - home[0]
    check(.02 < delta < .38 and held['motion']['positions'] == stable['motion']['positions']
          and stable['motion']['tick'] > held['motion']['tick'], 'Jog did not move and hold')
    return dict(base_delta_rad=round(delta, 4), held_s=round(stable['now'] - held['now'], 2))


def pause(cell):
    until = cell.request('control', {'action': 'pause'})['until']
    frozen = cell.wait('detector pause', lambda s: s['paused'] and s['now'] >= until - 2.85, 4)
    stale = cell.wait('loss of health while the camera advances',
                      lambda s: s['paused'] and not s['healthy']
                      and s['now'] - s['detector']['at'] > .5
                      and s['camera']['seq'] > frozen['camera']['seq'], 4)
    seq = frozen['detector']['seq']
    check(seq == stale['detector']['seq'], 'Detector advanced during pause')
    recovered = cell.wait('automatic recovery', lambda s: not s['paused'] and s['healthy']
                          and s['detector']['seq'] > seq and s['motion']['seen_seq'] > seq)
    return dict(detector_frozen_at=seq, camera_frames=stale['camera']['seq'] - frozen['camera']['seq'],
                stale_ms=round(1000 * (stale['now'] - stale['detector']['at'])),
                healthy_during_pause=stale['healthy'], recovered_at=recovered['detector']['seq'])


def pick(cell, home):
    new = cell.command('new')['motion']
    fresh = cell.wait('detection of the new target',
                      lambda s: s['healthy'] and s['detector']['at'] > new['at'])
    before = sample(cell, fresh['detector']['seq'])
    check(math.dist(before['xy'], new['ball']['p'][:2]) < .005, 'New marker position mismatch')
    peak = 0.

    def complete(state):
        nonlocal peak
        motion = state['motion']
        if motion['ball']['held']:
            peak = max(peak, motion['ball']['p'][2])
        return not motion['busy']

    state = cell.command('pick')
    if not complete(state):
        state = cell.wait('pick, placement and return', complete, 25)
    motion = state['motion']
    check(motion['phase'] == 'Complete' and motion['source_seq'] >= before['seq'],
          'Pick failed to complete using a fresh target')
    check(peak > .12 and motion['ball']['placed'] and not motion['ball']['held']
          and math.dist(motion['positions'], home) < .01, 'Lift, release or return unconfirmed')
    return dict(source_seq=motion['source_seq'], target_xy_m=[round(v, 4) for v in before['xy']],
                observed_height_m=round(peak, 3), placed=motion['ball']['placed'],
                phase=motion['phase'])


def gpu(cell):
    report = cell.wait('the GPU handoff probe to finish', lambda g: g['done'], 180, endpoint='gpu')
    env = report['env'] or {}
    tests = {t['test']: t for t in report['tests']}
    check(tests.get('memfd', {}).get('ok'), 'File descriptors did not cross the service boundary')
    required = ['memfd_zero_copy_pool', 'cpu_copy_via_shm']
    if env.get('cuda'):
        check(tests.get('cuda_fd', {}).get('ok'), 'CUDA fd handoff failed: ' + tests.get('cuda_fd', {}).get('why', ''))
        required += ['cuda_zero_copy_pool', 'gpu_copy_via_shm']
    for row in report['benches']:
        check(row.get('ok', True) or row['bench'] not in required, f"{row['bench']} {row['frame']} failed")
    for name in required:
        check(any(r['bench'] == name for r in report['benches']), name + ' did not run')
    return dict(gpu=env.get('gpu') or None, driver=env.get('driver'), cuda=bool(env.get('cuda')),
                cuda_why=env.get('cuda_why') or None, dma_heaps=env.get('dma_heaps') or None,
                tests={k: dict(ok=v['ok'], why=v.get('why') or None) for k, v in tests.items()},
                handoff_p50_us={f"{r['bench']}/{r['frame']}": r.get('handoff_p50_us') for r in report['benches']})


def verify(cell, local):
    first = cell.wait('healthy loop and rates', lambda s: s['healthy'] and not s['paused']
                      and s['camera']['fps'] and s['detector']['fps'] and s['motion']['hz'], 35)
    evidence = dict(topology=topology(first, local))
    a = sample(cell, first['camera']['seq'])
    b = sample(cell, a['seq'])
    check(a['crc32'] != b['crc32'], 'Two frames have the same checksum')
    evidence['decoded_frames'] = [a, b]
    home = cell.command('reset')['motion']['positions']
    try:
        evidence['jog'] = jog(cell, home)
        evidence['pause'] = pause(cell)
        evidence['pick'] = pick(cell, home)
    finally:
        reset = cell.command('reset')['motion']
    check(reset['positions'] == home and not reset['busy'] and not reset['ball']['placed'],
          'Final reset failed')
    end = cell.wait('healthy feedback after reset', lambda s: s['healthy']
                    and s['detector']['at'] > reset['at'])
    check(topology(end, local) == evidence['topology'], 'Service topology changed')
    detector = end['detector']
    errors = detector['errors'] - first['detector']['errors']
    check(errors == 0, 'CRC error counter changed during test')
    counts = {role: end[role][key] - first[role][key] for role, key in
              [('camera', 'seq'), ('detector', 'verified'), ('motion', 'tick')]}
    check(min(counts.values()) > 0, 'One or more services did not advance')
    evidence['run'] = dict(camera_frames=counts['camera'], verified_frames=counts['detector'],
                           motion_ticks=counts['motion'], crc_errors=errors, reset=True,
                           camera_fps=first['camera']['fps'], detector_fps=first['detector']['fps'],
                           motion_hz=first['motion']['hz'], publish_to_detection_p95_ms=detector['p95_ms'])
    return evidence


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url', nargs='?', default='http://127.0.0.1:18080')
    parser.add_argument('--local', action='store_true', help='Allow process-only simulation')
    parser.add_argument('--gpu', action='store_true', help='Also check the GPU handoff stage')
    args = parser.parse_args()
    try:
        report = verify(Cell(args.url), args.local)
        if args.gpu:
            report['gpu'] = gpu(Cell(args.url))
    except (RuntimeError, OSError, http.client.HTTPException, ValueError, KeyError,
            TypeError, struct.error, zlib.error) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(json.dumps(dict(status='failed', reason=message)), file=sys.stderr)
        sys.exit(1)
    print(json.dumps(dict(status='passed', **report), indent=2))
