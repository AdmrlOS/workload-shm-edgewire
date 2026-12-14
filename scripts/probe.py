"""Read-only mapping and detector allocation check for the deployed cell.

admrl exec "$DEVICE" --service "$ROLE" -i -- /usr/local/bin/python3 -B - "$ROLE" < scripts/probe.py

The extra detector reader never publishes or unlinks. Allocation counts cover
its Python header, CRC and detection operations, not PID 1 or native memory.
"""
import contextlib
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc
import zlib

ROOT = Path('/opt/cell')
ROLES = ('camera', 'detector', 'motion', 'console')
sys.path.insert(0, str(ROOT))


def pid1_role(role):
    try:
        args = Path('/proc/1/cmdline').read_bytes().rstrip(b'\0').split(b'\0')
    except OSError:
        return None
    return args[-2:] == [b'/opt/cell/run.py', role.encode()]


def mapping(pid, path, size):
    """Compare the actual mapping to the named object without exporting addresses."""
    try:
        lines = Path(f'/proc/{pid}/maps').read_text().splitlines()
        stat = path.stat()
    except OSError:
        return None
    page = os.sysconf('SC_PAGE_SIZE')
    for line in lines:
        fields = line.split(None, 5)
        if len(fields) != 6 or fields[-1] != str(path):
            continue
        span, mode, offset, dev, inode, name = fields
        lo, hi = (int(part, 16) for part in span.split('-'))
        device = os.makedev(*(int(part, 16) for part in dev.split(':')))
        ok = (mode == 'rw-s' and int(offset, 16) == 0 and
              hi - lo == (size + page - 1) // page * page and
              (device, int(inode), size) == (stat.st_dev, stat.st_ino, stat.st_size))
        return dict(ok=ok, path=name, mode=mode, offset=int(offset, 16),
                    mapped_bytes=hi - lo, file_bytes=stat.st_size, object=f'{device}:{inode}')
    return {'ok': False}


def address(view):
    return ctypes.addressof(ctypes.c_char.from_buffer(view))


def measure(header, pixels, copy, bus, vision):
    """A deliberate bytes() copy is the positive control for a frame allocation."""
    tracemalloc.reset_peak()
    baseline = tracemalloc.get_traced_memory()[0]
    current, _, _, expected = bus.HEADER.unpack_from(header)
    data = bytes(pixels) if copy else pixels
    crc = zlib.crc32(data)
    vision.detect(data)
    return current, crc == expected, tracemalloc.get_traced_memory()[1] - baseline


def reader(bus, vision):
    with contextlib.redirect_stdout(io.StringIO()):
        connection = bus.Bus('detector')
    try:
        base = address(connection.shm.buf)
        offsets = [None] * bus.SLOTS
        peaks = {'view': [], 'forced_copy': []}
        last = 0
        deadline = time.monotonic() + 5
        # Warm both paths, then measure eight distinct frames per path.
        for i in range(-2, 16):
            copy = i % 2 == 1
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError('No fresh frame')
                seq = connection.get('camera').get('seq', 0)
                if seq > last:
                    break
                time.sleep(.005)
            slot = seq % bus.SLOTS
            tracemalloc.start()
            try:
                with connection.frame(seq) as (header, pixels):
                    offset = address(pixels) - base
                    if (pixels.obj is not connection.shm.buf.obj or not pixels.c_contiguous
                            or pixels.nbytes != bus.FRAME
                            or offset != bus.BASE + slot * bus.STRIDE + bus.PAGE):
                        raise ValueError('Unexpected frame view')
                    current, valid, peak = measure(header, pixels, copy, bus, vision)
            finally:
                tracemalloc.stop()
            if current != seq or not valid:
                raise ValueError('Sequence or CRC mismatch')
            offsets[slot] = offset
            if i >= 0:
                peaks['forced_copy' if copy else 'view'].append(peak)
            last = seq
        return dict(mapping=mapping('self', bus.PATH, bus.SIZE), frame_bytes=bus.FRAME,
                    same_backing=True, slot_offsets=offsets, all_slots=None not in offsets,
                    crc_verified=18, warmup=2, peak_python_bytes=peaks)
    finally:
        connection.close()


def main():
    import bus
    import vision

    role = sys.argv[1]
    if role not in ROLES:
        raise ValueError('Invalid role')
    result = dict(role=role, pid1_role_ok=pid1_role(role),
                  pid1_mapping=mapping(1, bus.PATH, bus.SIZE),
                  sha256={name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                          for name in ('bus.py', 'run.py', 'vision.py')})
    if role == 'detector' and result['pid1_role_ok'] is not False:
        try:
            result['reader'] = reader(bus, vision)
        except (ValueError, OSError, RuntimeError) as error:
            result['reader'] = {'error': type(error).__name__}
    return result


if __name__ == '__main__':
    try:
        report = main()
    except Exception as error:
        report = {'error': type(error).__name__}
    print(json.dumps(report, separators=(',', ':')))
