# Copyright 2026 Admiral Operations Pty Ltd
# SPDX-License-Identifier: Apache-2.0
# Modified from workload-dora-edgewire/dora_arm/model.py for the standalone simulator.
"""Joint limits, kinematics and bounded-rate servo model. No browser simulation."""
import math

JOINTS = [
    dict(name='base_yaw', label='Base', unit='rad', lower=-2.8, upper=2.8, speed=2.8, home=-0.17985349979247825),
    dict(name='shoulder', label='Shoulder', unit='rad', lower=-0.5, upper=1.5, speed=2.2, home=0.6759054058747921),
    dict(name='elbow', label='Elbow', unit='rad', lower=-1.6, upper=1.6, speed=2.8, home=1.1086378600338302),
    dict(name='wrist_pitch', label='Wrist pitch', unit='rad', lower=-1.5, upper=1.5, speed=3.5, home=1.2154567340913776),
    dict(name='wrist_roll', label='Wrist roll', unit='rad', lower=-2.8, upper=2.8, speed=4.0, home=0.0),
    dict(name='gripper', label='Gripper', unit='m', lower=0.0, upper=0.06, speed=0.12, home=0.06),
]
HOME = [j['home'] for j in JOINTS]
GEOMETRY = dict(base_height=0.22, links=[0.44, 0.36, 0.16])
PERIOD = 0.005


def clamp(value, low, high):
    return max(low, min(high, value))


def kinematics(q):
    x, z, angle = 0.0, GEOMETRY['base_height'], 0.0
    points = [[0.0, 0.0, z]]
    for length, pitch in zip(GEOMETRY['links'], q[1:4]):
        angle += pitch
        x += length * math.sin(angle)
        z += length * math.cos(angle)
        points.append([x*math.cos(q[0]), x*math.sin(q[0]), z])
    return points


def tool_tip(q):
    point = kinematics(q)[-1]
    pitch = sum(q[1:4])
    return [point[0]+0.15*math.sin(pitch)*math.cos(q[0]),
            point[1]+0.15*math.sin(pitch)*math.sin(q[0]),
            point[2]+0.15*math.cos(pitch)]


def inverse_kinematics(target, seed, pitch=3.0):
    """Analytic tool-position IK at a requested pitch, with bounded joint solutions."""
    if (not isinstance(target,(list,tuple)) or len(target)!=3 or
        any(type(v) not in (int,float) or not math.isfinite(v) for v in target) or
        type(pitch) not in (int,float) or not math.isfinite(pitch) or not -3.6 <= pitch <= 4.6):
        raise ValueError('Tool target and pitch must be finite coordinates')
    x,y,z = target
    if z < 0.024 or z > 1.4 or math.hypot(x,y) > 1.2:
        raise ValueError('Tool target is outside the demo workspace')
    yaw = math.atan2(y,x) if math.hypot(x,y)>0.001 else seed[0]
    r = math.hypot(x,y)-(GEOMETRY['links'][2]+0.15)*math.sin(pitch)
    h = z-GEOMETRY['base_height']-(GEOMETRY['links'][2]+0.15)*math.cos(pitch)
    a,b = GEOMETRY['links'][:2]
    cosine = (r*r+h*h-a*a-b*b)/(2*a*b)
    if abs(cosine)>1.0000001: raise ValueError('Tool target is out of reach')
    candidates=[]
    for elbow in (math.acos(clamp(cosine,-1,1)),-math.acos(clamp(cosine,-1,1))):
        shoulder = math.atan2(r,h)-math.atan2(b*math.sin(elbow),a+b*math.cos(elbow))
        q=[yaw,shoulder,elbow,pitch-shoulder-elbow,seed[4],seed[5]]
        if all(j['lower'] <= v <= j['upper'] for v,j in zip(q,JOINTS)) and all(p[2]>=0.08 for p in kinematics(q)[1:]):
            candidates.append(q)
    if not candidates: raise ValueError('Tool target exceeds joint or floor limits')
    return min(candidates,key=lambda q:sum((a-b)**2 for a,b in zip(q,seed)))


def servo(positions, target):
    """Proportional feedback with a small dead band at the commanded pose."""
    velocity = []
    for i, (value, goal) in enumerate(zip(positions, target)):
        tolerance = .0003 if i == 5 else .001
        error = goal - value
        velocity.append(12 * error if abs(error) > tolerance else 0.0)
    return velocity


def advance(positions, velocity, dt):
    """Integrate the simulated joints, applying speed, travel and floor limits."""
    candidate = []
    for value, speed, joint in zip(positions, velocity, JOINTS):
        bounded = clamp(speed, -joint['speed'], joint['speed'])
        candidate.append(clamp(value + bounded * min(dt, .04), joint['lower'], joint['upper']))
    if any(p[2] < .08 for p in kinematics(candidate)[1:]) or tool_tip(candidate)[2] < .024:
        return positions
    return candidate
