#!/usr/bin/env python3
"""Four independent processes with a fresh POSIX segment, without a container runtime."""
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid

root = Path(__file__).resolve().parents[1]
children = []
name = 'cell-' + uuid.uuid4().hex[:16]
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
with tempfile.TemporaryDirectory() as locks:
    try:
        for role in ('camera', 'detector', 'motion', 'console'):
            env = dict(os.environ, RING_NAME=name, LOCK_DIR=locks, BIND='127.0.0.1', CELL_LOCAL='1',
                       PORT=os.getenv('PORT', '18080'))
            children.append(subprocess.Popen([sys.executable, '-Bu', 'run.py', role],
                                              cwd=root, env=env))
        while all(p.poll() is None for p in children):
            time.sleep(.25)
        raise SystemExit('Service exited')
    except KeyboardInterrupt:
        pass
    finally:
        for p in children:
            if p.poll() is None:
                p.terminate()
        for p in children:
            p.wait()
        try:
            shm = SharedMemory(name, track=False)
            shm.unlink()
            shm.close()
        except FileNotFoundError:
            pass
