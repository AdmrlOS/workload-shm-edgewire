"""One POSIX shared-memory ring. The services never open a data-plane socket."""
from contextlib import contextmanager
from multiprocessing.shared_memory import SharedMemory
import fcntl
import json
import os
import platform
import struct
import threading
import time
from pathlib import Path

from vision import W, H

SLOTS = 4
FRAME = W * H
PAGE = 4096
CHANNELS = ('camera', 'detector', 'motion', 'command', 'test')
BASE = PAGE * len(CHANNELS)
HEADER = struct.Struct('<QddI')  # seq, capture time, publish time, pixel CRC32
STRIDE = PAGE + FRAME
SIZE = BASE + STRIDE * SLOTS
NAME = os.getenv('RING_NAME', 'admiral-vision-v1')
PATH = Path('/dev/shm') / NAME


def namespace(kind):
    try:
        return os.readlink('/proc/self/ns/' + kind)
    except OSError:
        return None


class Bus:
    """Single writer per mailbox. Byte-range locks also order publication on ARM.

    Attach across independent interpreters without a Python resource tracker
    unlinking the object when a reader restarts. A workload's IPC namespace
    owns its lifetime. Restarted writers reuse the existing object in place.
    """
    def __init__(self, role):
        owner = role == 'camera'
        until = time.monotonic() + 30
        while True:
            try:
                try:
                    self.shm = SharedMemory(NAME, create=owner, size=SIZE if owner else 0,
                                            track=False)
                except FileExistsError:
                    self.shm = SharedMemory(NAME, track=False)
                break
            except (FileNotFoundError, ValueError):
                if time.monotonic() > until:
                    raise RuntimeError(f'{role} cannot attach to {PATH}. Check ipc: service:camera')
                time.sleep(.1)
        if self.shm.size < SIZE:
            raise RuntimeError('Incompatible shared memory size')
        # One lock fd per process. POSIX record locks alone do not exclude threads.
        linux = platform.system() == 'Linux'
        lock_path = PATH if linux else Path(os.environ['LOCK_DIR']) / NAME
        self.fd = os.open(lock_path, os.O_RDWR | (0 if linux else os.O_CREAT), 0o600)
        self.local = [threading.Lock() for _ in range(len(CHANNELS) + SLOTS)]
        fs = os.statvfs(PATH.parent) if linux else None
        stat = os.fstat(self.fd)
        self.identity = dict(role=role, ipc=namespace('ipc'), mnt=namespace('mnt'),
                             net=namespace('net'), pid_ns=namespace('pid'), pid=os.getpid(),
                             path=str(PATH) if linux else f'posix:/{NAME}',
                             object=f'{stat.st_dev}:{stat.st_ino}' if linux else None,
                             capacity=fs.f_blocks * fs.f_frsize if fs else None,
                             arch=platform.machine(), size=SIZE, started=time.monotonic())
        print(json.dumps(self.identity), flush=True)

    @contextmanager
    def locked(self, key, write=False):
        with self.local[key]:
            fcntl.lockf(self.fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH, 1, key)
            try:
                yield
            finally:
                fcntl.lockf(self.fd, fcntl.LOCK_UN, 1, key)

    def put(self, channel, record):
        raw = json.dumps(record, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > PAGE - 4:
            raise ValueError('Mailbox too large')
        idx = CHANNELS.index(channel)
        pos = idx * PAGE
        with self.locked(idx, True):
            struct.pack_into('<I', self.shm.buf, pos, 0)
            self.shm.buf[pos+4:pos+4+len(raw)] = raw
            struct.pack_into('<I', self.shm.buf, pos, len(raw))

    def get(self, channel):
        idx = CHANNELS.index(channel)
        pos = idx * PAGE
        with self.locked(idx):
            n, = struct.unpack_from('<I', self.shm.buf, pos)
            if not n:
                return {}
            raw = bytes(self.shm.buf[pos+4:pos+4+n])
        return json.loads(raw)

    @contextmanager
    def frame(self, seq, write=False):
        """Expose the slot's actual memoryview, never an intermediate pixel copy."""
        slot = seq % SLOTS
        pos = BASE + slot * STRIDE
        with self.locked(len(CHANNELS) + slot, write):
            with self.shm.buf[pos:pos+HEADER.size] as header, \
                 self.shm.buf[pos+PAGE:pos+STRIDE] as pixels:
                yield header, pixels

    def close(self):
        os.close(self.fd)
        self.shm.close()
