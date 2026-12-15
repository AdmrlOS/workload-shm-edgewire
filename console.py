"""Loopback operator console. Only this container accepts EdgeWire connections."""
import base64
import json
import os
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from bus import FRAME, HEADER, SLOTS
from vision import preview

clock = time.monotonic
FILES = {'.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html',
         '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.webp': 'image/webp'}
ACTIONS = ('new', 'pick', 'home', 'jog', 'hold', 'reset', 'stop', 'resume', 'pause')
# Written by the gpu-producer service in the shared /dev/shm (compose.gpu.yaml).
GPU_RESULTS = Path(os.getenv('GPUSHARE_OUT', '/dev/shm/gpushare.jsonl'))
GPU_LIMIT = 256 << 10


class Console:
    def __init__(self, bus):
        self.bus = bus
        self.commands = threading.Lock()
        self.latest = {}
        self.started = clock()

    def sample(self):
        """Only present a preview and checksum from the *same* detector frame."""
        d = self.bus.get('detector')
        seq = d.get('seq')
        if not seq or seq == self.latest.get('seq'):
            return
        with self.bus.frame(seq) as (header, pixels):
            current, at, _, expected = HEADER.unpack_from(header)
            if current != seq or at != d['at']:
                return
            crc = zlib.crc32(pixels)
            png = preview(pixels)
        self.latest = dict(seq=seq, at=at, slot=seq % SLOTS, expected=expected,
                           observed=d['crc'], console_crc=crc,
                           match=expected == d['crc'] == crc == d['expected'],
                           pixel=d['pixel'], xy=d['xy'], bytes=FRAME,
                           preview=base64.b64encode(png).decode())

    def sampler(self):
        while True:
            self.sample()
            time.sleep(.19)

    def status(self):
        cam, det, motion = (self.bus.get(ch) for ch in ('camera', 'detector', 'motion'))
        now = clock()
        roles = [ch.get('identity', {}) for ch in (cam, det, motion)] + [self.bus.identity]
        def identities(key, count):
            values = {r.get(key) for r in roles}
            return None not in values and len(values) == count
        shared = identities('ipc', 1) and identities('object', 1)
        distinct = identities('mnt', 4)
        paused = self.bus.get('test').get('until', 0) > now
        fresh = all(0 <= now - s.get('at', -1) < .5 for s in (cam, det, motion))
        valid = det.get('ok') and self.latest.get('match') and now-self.latest.get('at', -1) < .9
        linux = self.bus.identity['object'] is not None
        healthy = bool(fresh and valid and (not linux or (shared and distinct)) and not paused)
        return dict(camera=cam, detector=det, motion=motion, console=dict(identity=self.bus.identity),
                    now=now, healthy=healthy, shared=shared, distinct=distinct, paused=paused,
                    slots=SLOTS, frame_bytes=FRAME)

    def command(self, data):
        if not isinstance(data, dict) or data.get('action') not in ACTIONS:
            raise ValueError('Unknown action')
        action = data['action']
        with self.commands:
            now = clock()
            if action == 'pause':
                self.bus.put('test', dict(until=now + 3))
                return dict(until=now + 3)
            command = dict(action=action, at=now)
            if action == 'jog':
                j, direction = data.get('joint'), data.get('direction')
                if type(j) != int or not 0 <= j <= 5 or type(direction) != int or direction not in (-1, 1):
                    raise ValueError('Invalid jog')
                command.update(joint=j, direction=direction)
            prev = self.bus.get('command')
            state = self.bus.get('motion')
            if action != 'stop' and prev.get('id', 0) > state.get('last_command', 0):
                raise ValueError('Controller has a command pending')
            if action == 'pick' and not self.status()['healthy']:
                raise ValueError('Waiting for live, verified frames')
            command['id'] = max(prev.get('id', 0), state.get('last_command', 0)) + 1
            self.bus.put('command', command)
            return dict(id=command['id'])


def gpu_results(path=GPU_RESULTS):
    """The GPU handoff probe's JSON lines, or None when that stage is not deployed."""
    try:
        with open(path, 'rb') as f:
            raw = f.read(GPU_LIMIT)
    except OSError:
        return None
    tests, benches, env, done = [], [], None, False
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if not isinstance(row, dict):
            continue
        if row.get('event') == 'done':
            done = True
        elif row.get('test') == 'env':
            env = row
        elif 'test' in row:
            tests.append(row)
        elif 'bench' in row:
            benches.append(row)
    return dict(env=env, tests=tests, benches=benches, done=done)


def assets():
    root = Path(__file__).parent
    if (root / 'www.json').exists():
        bundle = json.loads((root / 'www.json').read_text())
        return {k: base64.b64decode(v) for k, v in bundle.items()}
    return {p.name: p.read_bytes() for p in (root / 'www').iterdir()
            if p.suffix in FILES and p.is_file()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 10

    def log_message(self, *args):
        pass

    def respond(self, value, code=200, media='application/json'):
        if not isinstance(value, bytes):
            value = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', media)
        self.send_header('Content-Length', str(len(value)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'")
        self.end_headers()
        try:
            self.wfile.write(value)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def do_GET(self):
        path = urlsplit(self.path).path
        app = self.server.app
        if path == '/api/state':
            return self.respond(app.status())
        if path == '/api/sample':
            return self.respond(app.latest, 200 if app.latest else 503)
        if path == '/api/gpu':
            gpu = gpu_results()
            return self.respond(gpu if gpu else {'error': 'GPU stage not deployed'}, 200 if gpu else 404)
        if path == '/healthz':
            ok = app.status()['healthy']
            return self.respond({'healthy': ok}, 200 if ok else 503)
        name = 'index.html' if path == '/' else path[1:]
        if name in self.server.static:
            return self.respond(self.server.static[name], media=FILES[Path(name).suffix])
        self.respond({'error': 'Not found'}, 404)

    def do_POST(self):
        self.close_connection = True
        if (self.path != '/api/control' or self.headers.get('X-Cell') != '1'
                or self.headers.get_content_type() != 'application/json'
                or 'Transfer-Encoding' in self.headers
                or self.headers.get('Sec-Fetch-Site') == 'cross-site'):
            return self.respond({'error': 'Invalid request'}, 403)
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if not 0 < n <= 512:
                raise ValueError('Invalid command size')
            result = self.server.app.command(json.loads(self.rfile.read(n)))
        except ValueError as ex:
            return self.respond({'error': str(ex)}, 400)
        self.respond(result)


def serve(bus):
    server = ThreadingHTTPServer((os.getenv('BIND', '127.0.0.1'), int(os.getenv('PORT', '8080'))), Handler)
    server.static = assets()
    if os.getenv('CELL_LOCAL') == '1':
        server.static['index.html'] = (server.static['index.html']
            .replace(b'>EdgeWire</span>', b'>Local session</span>')
            .replace(b'EdgeWire &nbsp; / &nbsp; cell &nbsp; / &nbsp; TCP 8080',
                     b'Local session &nbsp; / &nbsp; localhost'))
    server.app = Console(bus)
    threading.Thread(target=server.app.sampler, daemon=True).start()
    print('Console ready on', server.server_address, flush=True)
    server.serve_forever()
