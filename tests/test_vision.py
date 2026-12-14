"""Camera calibration, detector, visual evidence and simulated end-to-end motion."""
import math
import struct
import unittest
import zlib

from motion import Motion
from vision import W, H, detect, draw, preview


class VisionTests(unittest.TestCase):
    def setUp(self):
        self.buf = memoryview(bytearray(W * H))

    def test_tray_and_drop_pad(self):
        for r in (.625, .662, .700):
            for yaw in (-1.1, -.7, -.18, 0, 1.1):
                xy = [r * math.cos(yaw), r * math.sin(yaw)]
                state = dict(ball=dict(p=xy + [.024]), tool=xy + [.06],
                             positions=[yaw, 0, 0, 0, 0, .035])
                draw(self.buf, state, 1)
                found = detect(self.buf.toreadonly())
                self.assertLess(math.dist(found['xy'], xy), .001)
                self.assertEqual(found['radius'], 21)
        draw(self.buf, {'ball': {'p': [.55, .38, .024]}}, 2)
        self.assertLess(math.dist(detect(self.buf)['xy'], [.55, .38]), .001)

    def test_no_target_and_bad_pixels(self):
        for state in ({}, {'ball': {'p': [0, 0, .2]}}, {'tool': [.62, .08, .1]}):
            draw(self.buf, state, 1)
            self.assertIsNone(detect(self.buf)['xy'])
        self.buf[W * 15 + 50] = 255
        self.assertIsNone(detect(self.buf)['xy'])
        self.buf[:] = b'\xff' * (W * H)
        self.assertIsNone(detect(self.buf)['xy'])

    def test_png_round_trip_matches_raw_pixels(self):
        draw(self.buf, {'ball': {'p': [.66, -.12, .024]}}, 219)
        first = zlib.crc32(self.buf)
        png = preview(self.buf.toreadonly())
        self.assertEqual(png[:8], b'\x89PNG\r\n\x1a\n')
        self.assertEqual(struct.unpack('>IIBB', png[16:26]), (W, H, 8, 0))
        self.assertEqual(png[37:41], b'IDAT')
        size = int.from_bytes(png[33:37], 'big')
        scanlines = zlib.decompress(png[41:41 + size])
        self.assertEqual(scanlines[::W + 1], bytes(H))
        pixels = b''.join(scanlines[i + 1:i + W + 1] for i in range(0, len(scanlines), W + 1))
        self.assertEqual(pixels, self.buf)
        draw(self.buf, {'ball': {'p': [.66, -.12, .024]}}, 220)
        self.assertNotEqual(first, zlib.crc32(self.buf))

    def test_pick_from_measured_pixels(self):
        arm = Motion()
        state = arm.step(0, {}, {})
        command = dict(id=1, action='pick', at=.005)
        for tick in range(1200):
            now = (tick + 1) * .005
            if tick % 10 == 0:
                draw(self.buf, state, tick)
                detection = dict(detect(self.buf), at=now, seq=tick + 1, ok=True)
            state = arm.step(now, command, detection)
            if not state['busy']:
                break
        self.assertEqual(state['source_seq'], 1)
        self.assertEqual(state['phase'], 'Complete')
        self.assertTrue(state['ball']['placed'])


if __name__ == '__main__':
    unittest.main()
