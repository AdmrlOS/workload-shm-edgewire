"""Four service entrypoints. Each runs in its own container."""
import collections
import math
import secrets
import sys
import time
import zlib
from bus import Bus, FRAME, HEADER
import vision

clock = time.monotonic


def ticks(hz):
    due = clock()
    while True:
        time.sleep(max(0, due - clock()))
        due = max(due + 1 / hz, clock())
        yield


class Rate:
    def __init__(self):
        self.start, self.n, self.hz = clock(), 0, None

    def mark(self):
        self.n += 1
        now = clock()
        if now - self.start >= 1:
            self.hz = round(self.n / (now - self.start), 2)
            self.n, self.start = 0, now
        return self.hz


def camera(bus):
    seq = bus.get('camera').get('seq', 0)
    rate = Rate()
    for _ in ticks(30):
        seq += 1
        state = bus.get('motion')
        with bus.frame(seq, write=True) as (header, pixels):
            at = clock()
            HEADER.pack_into(header, 0, 0, 0, 0, 0)
            vision.draw(pixels, state, seq)
            # Vary every checksum, even in a static scene. Keep the marker dark.
            pixels[:16] = secrets.token_hex(8).encode('ascii')
            crc = zlib.crc32(pixels)
            published = clock()
            HEADER.pack_into(header, 0, seq, at, published, crc)
        hz = rate.mark()
        bus.put('camera', dict(identity=bus.identity, seq=seq, at=at, published=published,
                               crc=crc, fps=hz, bytes_per_s=round(hz*FRAME) if hz else None))


def detector(bus):
    last = errors = skipped = verified = 0
    samples = collections.deque(maxlen=300)
    rate = Rate()
    while True:
        if bus.get('test').get('until', 0) > clock():
            time.sleep(.03)
            continue
        seq = bus.get('camera').get('seq', 0)
        if not seq or seq == last:
            time.sleep(.001)
            continue
        with bus.frame(seq) as (header, pixels):
            current, at, published, expected = HEADER.unpack_from(header)
            if current != seq:
                continue  # Overwritten while scheduled out. Follow the newest slot.
            acquired = clock()
            crc = zlib.crc32(pixels)
            hit = vision.detect(pixels)
        done = clock()
        if last:
            skipped += max(0, seq - last - 1)
        last = seq
        ok = crc == expected
        errors += int(not ok)
        verified += int(ok)
        samples.append((done - published)*1000)
        ordered = sorted(samples)
        hit.update(identity=bus.identity, seq=seq, at=at, done=done, ok=ok,
                   crc=crc, expected=expected, verified=verified, errors=errors,
                   skipped=skipped, fps=rate.mark(), samples=len(samples),
                   p50_ms=round(ordered[(len(ordered)-1)//2], 3),
                   p95_ms=round(ordered[math.ceil(len(ordered)*.95)-1], 3),
                   acquire_ms=round((acquired-published)*1000, 3))
        bus.put('detector', hit)


def motion(bus):
    from motion import Motion
    arm = Motion()
    # Discard motion commands left by a previous process. Preserve a latched stop.
    prior, command = bus.get('motion'), bus.get('command')
    arm.last_command = command.get('id', 0)
    arm.stopped = prior.get('stopped', False) or command.get('action') == 'stop'
    if arm.stopped:
        arm.step(clock(), dict(id=arm.last_command+1, action='stop'), {})
        arm.last_command = command.get('id', 0)
    rate = Rate()
    for _ in ticks(200):
        command, detection = bus.get('command'), bus.get('detector')
        now = clock()
        state = arm.step(now, command, detection)
        state.update(at=now, identity=bus.identity, hz=rate.mark(),
                     seen_seq=detection.get('seq'))
        bus.put('motion', state)


if __name__ == '__main__':
    role = sys.argv[1]
    connection = Bus(role)
    try:
        if role == 'console':
            from console import serve
            serve(connection)
        else:
            {'camera': camera, 'detector': detector, 'motion': motion}[role](connection)
    finally:
        connection.close()
