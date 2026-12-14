"""Drive the same callable used by the container, on an accelerated clock."""
import json
import math
import unittest
from unittest.mock import patch

from model import HOME, PERIOD
from motion import Motion
from physics import BALL_HOME, DROP_ZONE


class MotionTests(unittest.TestCase):
    def setUp(self):
        self.arm = Motion()
        self.at = 100.
        self.cmd = {}
        self.frame = self.detect()

    def detect(self, **changes):
        frame = dict(seq=self.arm.tick + 1, at=self.at, ok=True,
                     xy=self.arm.world.position[:2])
        frame.update(changes)
        return frame

    def step(self, action=None, *, frame=None, dt=PERIOD, **args):
        self.at += dt
        if action:
            self.cmd = dict(id=self.arm.last_command + 1, at=self.at, action=action, **args)
        # Model a detector publishing every tenth tick, at 20 Hz.
        if self.arm.tick % 10 == 0:
            self.frame = self.detect()
        return self.arm.step(self.at, self.cmd, self.frame if frame is None else frame)

    def test_multiple_picks_on_different_frames(self):
        for radius, yaw in ((.63, -1.), (.66, -.18), (.695, .20)):
            with patch('motion.random.uniform', side_effect=[radius, yaw]):
                start = self.step('new')
            self.assertGreater(math.dist(start['ball']['p'][:2], DROP_ZONE[:2]), .2)
            waiting = self.step('pick', frame=self.detect(at=self.at - .05))
            self.assertEqual(waiting['phase'], 'Acquiring')
            self.assertIsNone(waiting['source_seq'])
            self.frame = target = self.detect()
            state = self.step(frame=target)
            touched = lifted = False
            for _ in range(1200):
                state = self.step()
                self.assertEqual(state['source_seq'], target['seq'])
                touched |= state['ball']['held']
                lifted |= state['ball']['held'] and state['ball']['p'][2] > .2
                if not state['busy']:
                    break
            self.assertTrue(touched and lifted)
            self.assertEqual(state['phase'], 'Complete', state)
            self.assertTrue(state['ball']['placed'])
            self.assertFalse(state['ball']['held'])
            self.assertLess(math.dist(state['positions'], HOME), .004)
            self.assertLess(math.dist(state['ball']['p'][:2], DROP_ZONE[:2]), .01)
            json.dumps(state, allow_nan=False)

    def test_wrong_detector_location_really_misses(self):
        # Later frames are correct. A hidden shortcut to ground truth would succeed.
        state = self.step('pick', frame=self.detect(xy=[.66, .15]))
        for _ in range(1200):
            state = self.step()
            if not state['busy']:
                break
        self.assertEqual(state['phase'], 'Missed')
        self.assertLess(math.dist(state['ball']['p'], BALL_HOME), 1e-6)

    def test_reject_missing_stale_corrupt_and_unreachable_observations(self):
        for frame in ({}, self.detect(at=self.at - 1), self.detect(ok=False),
                      self.detect(xy=None), self.detect(xy=[float('nan'), 0]),
                      self.detect(xy=[5, 8])):
            state = self.step('pick', frame=frame)
            self.assertFalse(state['busy'])
            self.assertIsNone(state['source_seq'])
            self.assertEqual(state['positions'], HOME)

    def test_vision_loss_while_moving_requires_new_command(self):
        self.step('pick')
        for _ in range(80):
            state = self.step()
        self.assertTrue(state['busy'])
        self.assertNotEqual(state['positions'], HOME)
        frozen = self.frame
        for _ in range(120):
            state = self.step(frame=frozen)
        self.assertFalse(state['busy'])
        self.assertEqual(state['phase'], 'Vision lost')
        self.assertEqual(state['positions'], self.step()['positions'])

    def test_stop_latches_across_reset_and_hold_ends_auto(self):
        self.step('jog', joint=0, direction=1)
        self.assertTrue(self.step('stop')['stopped'])
        state = self.step('reset')
        self.assertEqual(state['positions'], HOME)
        self.assertTrue(state['stopped'])
        self.assertFalse(self.step('pick')['busy'])
        self.assertFalse(self.step('resume')['stopped'])
        self.assertTrue(self.step('pick')['busy'])
        self.assertFalse(self.step('hold')['busy'])

    def test_duplicate_jog_does_not_extend_lease(self):
        first = self.step('jog', joint=0, direction=-1)
        for _ in range(70):
            state = self.step()
        moved = first['positions'][0] - state['positions'][0]
        self.assertTrue(.27 < moved < .31)
        self.assertEqual(state['positions'], self.step()['positions'])
        self.step('jog', joint=0, direction=1)
        held = self.step('hold')
        self.assertEqual(held['positions'], self.step()['positions'])
        self.step('home')
        for _ in range(200):
            state = self.step()
        self.assertLess(math.dist(state['positions'], HOME), .004)

    def test_controller_timeout(self):
        self.step('pick')
        self.at += 5.
        failed = self.step(frame=self.detect())
        self.assertFalse(failed['busy'])
        self.assertEqual(failed['phase'], 'Timed out')


if __name__ == '__main__':
    unittest.main()
