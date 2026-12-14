#!/usr/bin/env python3
"""Run the UI locally using Admiral's authenticated console workload exec API.

Use on agents where named port forwarding cannot select a service.
One channel runs a fixed client in the console container. Only the three
known cell operations are supported. No host port, interactive shell or LAN.
"""
import argparse
import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from console import Handler, assets

CLIENT = r"""
import http.client,json,sys
for line in sys.stdin.buffer:
    op, payload = json.loads(line)
    if op not in ('state','sample','control'):
        break
    conn=http.client.HTTPConnection('127.0.0.1',8080,timeout=4)
    try:
        if op=='control':
            conn.request('POST','/api/control',json.dumps(payload),{'Content-Type':'application/json','X-Cell':'1'})
        else:
            conn.request('GET','/api/'+op)
        res=conn.getresponse()
        data=res.read(300000)
        if res.status not in (200,400,503) or b'\n' in data:
            break
        sys.stdout.buffer.write(data+b'\n')
        sys.stdout.buffer.flush()
    finally:
        conn.close()
"""


class Channel:
    def __init__(self, device):
        self.device = device
        self.lock = threading.Lock()
        self.process = None
        self.next_try = 0
        self.last_used = 0

    def close(self):
        proc, self.process = self.process, None
        if proc:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=3)
            proc.stdout.close()

    def request(self, op, payload=None):
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                if time.monotonic() < self.next_try:
                    raise OSError('Waiting to reconnect')
                self.close()
                self.next_try = time.monotonic() + 4
                self.process = subprocess.Popen(
                    ['admrl','exec',self.device,'--no-login','--service','console','-i',
                     '--','/usr/local/bin/python3','-Bu','-c',CLIENT],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
            self.last_used = time.monotonic()
            proc = self.process
            try:
                proc.stdin.write(json.dumps([op,payload]).encode()+b'\n')
                proc.stdin.flush()
                line = bytearray()
                end = time.monotonic()+8
                while not line.endswith(b'\n'):
                    if len(line)>300000 or not select.select([proc.stdout],[],[],max(0,end-time.monotonic()))[0]:
                        raise OSError('Device response timeout')
                    part = os.read(proc.stdout.fileno(),65536)
                    if not part:
                        raise OSError('Device session ended')
                    line.extend(part)
                result = json.loads(line)
            except (OSError, ValueError):
                self.close()
                raise OSError('No response from the console. Check your admrl session.') from None
            if 'error' in result:
                raise ValueError(result['error'])
            return result


class Remote:
    def __init__(self, device):
        # Keep a workload session available for a diagnostic reader. Requests
        # are serialized by Channel.lock, including command acknowledgements.
        self.main = Channel(device)

    def status(self):
        return self.main.request('state')

    @property
    def latest(self):
        return self.main.request('sample')

    def command(self, data):
        return self.main.request('control',data)


class OperatorServer(ThreadingHTTPServer):
    def service_actions(self):
        channel = self.app.main
        if channel.process and time.monotonic() - channel.last_used > 90:
            with channel.lock:
                if time.monotonic() - channel.last_used > 90:
                    channel.close()


class LocalHandler(Handler):
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (OSError, ValueError):
            self.close_connection = True
            try:
                self.respond({'error':'Device unavailable'},503)
            except OSError:
                pass

    def parse_request(self):
        if not super().parse_request():
            return False
        host = self.headers.get('Host')
        if (host not in ('127.0.0.1:'+str(self.server.server_port),'localhost:'+str(self.server.server_port))
                or self.headers.get('Origin', 'http://'+host) != 'http://'+host):
            self.close_connection = True
            self.respond({'error':'Use the loopback address'},403)
            return False
        return True

    def do_GET(self):
        if self.path == '/api/sample':
            sample = self.server.app.latest
            return self.respond(sample, 200 if sample else 503)
        super().do_GET()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device')
    parser.add_argument('--port',type=int,default=18080)
    parser.add_argument('--open', action='store_true', help='Open the console in the default browser')
    args = parser.parse_args()
    server = OperatorServer(('127.0.0.1',args.port),LocalHandler)
    server.static = assets()
    # Label the actual access method on the local copy of the UI.
    server.static['index.html'] = (server.static['index.html']
        .replace(b'>EdgeWire</span>', b'>Workload session</span>')
        .replace(b'EdgeWire &nbsp; / &nbsp; cell &nbsp; / &nbsp; TCP 8080',
                 b'admrl exec &nbsp; / &nbsp; console &nbsp; / &nbsp; TCP 8080'))
    app = server.app = Remote(args.device)
    try:
        status = app.status()
        if not status.get('shared') or not status.get('distinct'):
            raise SystemExit('Expected four services in one IPC namespace')
        print('Vision cell on http://127.0.0.1:%d/ (Ctrl-C to end)' % server.server_port, flush=True)
        if args.open:
            import webbrowser
            webbrowser.open(f'http://127.0.0.1:{server.server_port}/')
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        with app.main.lock:
            app.main.close()
