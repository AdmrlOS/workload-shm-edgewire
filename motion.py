# Copyright 2026 Admiral Operations Pty Ltd
# SPDX-License-Identifier: Apache-2.0
"""On-device pick-and-place controller and a simulated driver.

Only the detector supplies pickup coordinates. The simulated driver reports joint
feedback, grasp contact and final placement. All timestamps use monotonic seconds.
"""
import math
import random

from model import HOME, JOINTS, PERIOD, advance, inverse_kinematics, servo, tool_tip
from physics import APPROACH_HEIGHT, BALL_RADIUS, DROP_ZONE, LIFT_HEIGHT, BallWorld

VISION_TIMEOUT = .5
JOG_LEASE = .3
STEP_TIMEOUT = 4.
OPEN, CLOSED = .060, .035


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _visible(now, detection):
    at = detection.get('at')
    xy = detection.get('xy')
    return (detection.get('ok') is True and type(detection.get('seq')) is int
            and detection['seq'] >= 0 and _finite(at) and 0 <= now - at < VISION_TIMEOUT
            and isinstance(xy, (tuple, list)) and len(xy) == 2 and all(map(_finite, xy)))


def _plan(xy, positions):
    def pose(point, z, gap):
        q = inverse_kinematics([*point, z], HOME)
        q[5] = gap
        return q

    return [
        ('Opening', [*positions[:5], OPEN]),
        ('Approaching', pose(xy, APPROACH_HEIGHT, OPEN)),
        ('Lowering', pose(xy, .026, OPEN)),
        ('Gripping', pose(xy, .026, CLOSED)),
        ('Lifting', pose(xy, LIFT_HEIGHT, CLOSED)),
        ('Transferring', pose(DROP_ZONE[:2], LIFT_HEIGHT, CLOSED)),
        ('Releasing', pose(DROP_ZONE[:2], LIFT_HEIGHT, OPEN)),
        ('Returning', HOME),
    ]


class Motion:
    def __init__(self):
        self.positions = HOME[:]
        self.world = BallWorld()
        self.tick = self.last_command = 0
        self.last_step = self.source_seq = None
        self.scene_changed = -math.inf
        self.stopped = False
        self._hold('Ready', 'Select a target or run a pick.')

    def _hold(self, phase, message):
        self.phase, self.message = phase, message
        self.moves = []
        self.auto = False
        self.jog = None

    def _accept(self, now, command):
        key = command.get('id')
        if type(key) is not int or key <= self.last_command:
            return
        self.last_command = key
        action, at = command.get('action'), command.get('at')
        if action == 'stop':
            self.stopped = True
        elif action != 'hold' and (not _finite(at) or not 0 <= now - at < 1):
            self._hold('Stopped' if self.stopped else 'Holding', 'Expired command ignored.')
            return
        if action == 'reset':
            self.positions = HOME[:]
            self.world.reset()
            self.scene_changed, self.source_seq = now, None
        elif action == 'resume':
            self.stopped = False
        if self.stopped:
            self._hold('Stopped', 'Select Resume to enable motion.')
            return

        self._hold('Holding', 'Motion paused.')
        if action in ('resume', 'reset'):
            self._hold('Ready', 'Ready for a new command.')
        elif action == 'new':
            self.world.reset()
            # Keep the target in the reachable arc and clear of the blue drop pad.
            radius, yaw = random.uniform(.63, .695), random.uniform(-1.0, .20)
            self.world.position[:2] = [radius * math.cos(yaw), radius * math.sin(yaw)]
            self.scene_changed, self.source_seq = now, None
            self._hold('Ready', 'New target on the tray.')
        elif action == 'home':
            self.moves = [('Homing', HOME)]
            self.deadline = now + STEP_TIMEOUT
            self.phase, self.message = 'Homing', 'Returning to the starting pose.'
        elif action == 'pick':
            self.source_seq = None
            if self.world.grasped:
                self._hold('Holding', 'Release the ball or reset before starting a pick.')
                return
            self.auto = True
            self.phase, self.message = 'Acquiring', 'Waiting for the next camera frame.'
        elif action == 'jog':
            joint, sign = command.get('joint'), command.get('direction')
            if (type(joint) is int and 0 <= joint < len(JOINTS)
                    and type(sign) is int and sign in (-1, 1)):
                self.jog = joint, sign, at + JOG_LEASE
                self.phase, self.message = 'Jogging', JOINTS[joint]['label']

    def _vision(self, now, detection):
        if not self.moves and now - self.scene_changed < VISION_TIMEOUT:
            # A frame from before a scene change may still be in the pipeline.
            if not _visible(now, detection) or detection['at'] <= self.scene_changed:
                return
        if not _visible(now, detection) or detection['at'] <= self.scene_changed:
            self._hold('Vision lost', 'No fresh detection. Check the camera and detector.')
        elif not self.moves:
            try:
                self.moves = _plan(detection['xy'], self.positions)
            except ValueError:
                self._hold('Out of reach', 'Detected target is outside the workspace.')
                return
            self.source_seq = detection['seq']
            self.message = f'Following the target from frame {self.source_seq}.'
            self.deadline = now + STEP_TIMEOUT

    def _velocity(self, now):
        if self.jog:
            joint, sign, expires = self.jog
            if now < expires:
                velocity = [0.] * 6
                velocity[joint] = sign * min(1., JOINTS[joint]['speed'])
                return velocity
            self._hold('Holding', 'Jog ended.')

        if self.moves:
            self.phase, goal = self.moves[0]
            if now >= self.deadline:
                self._hold('Timed out', f'{self.phase} did not finish. Reset and try again.')
            else:
                velocity = servo(self.positions, goal)
                if any(velocity):
                    return velocity
                if self.phase == 'Gripping' and not self.world.grasped:
                    self._hold('Missed', 'No contact at the detected target. Try another pick.')
                elif self.phase == 'Releasing' and not self.world.placed:
                    # Wait for gravity and the ball's bounce to settle on the pad.
                    return [0.] * 6
                else:
                    self.moves.pop(0)
                    self.deadline = now + STEP_TIMEOUT
                    if not self.moves:
                        if self.auto:
                            self._hold('Complete', 'Ball delivered to the blue pad.')
                        else:
                            self._hold('Ready', 'Arm at home.')
        return [0.] * 6

    def step(self, now, command, detection):
        """Consume the latest command and detection and return one measured pose."""
        dt = PERIOD if self.last_step is None else max(0., now - self.last_step)
        self.last_step = now
        self.tick += 1
        self._accept(now, command)
        if self.auto:
            self._vision(now, detection)
        self.positions = advance(self.positions, self._velocity(now), dt)
        self.world.step(self.positions, dt)
        return dict(
            positions=self.positions[:], tool=tool_tip(self.positions),
            ball=dict(p=self.world.position[:], r=BALL_RADIUS,
                      held=self.world.grasped, placed=self.world.placed),
            phase=self.phase, busy=self.auto, stopped=self.stopped, tick=self.tick,
            last_command=self.last_command, message=self.message, source_seq=self.source_seq,
        )
