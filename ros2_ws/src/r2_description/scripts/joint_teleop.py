#!/usr/bin/env python3
"""
joint_teleop.py - ONE keyboard teleop for the complete R2 robot.

  * every ros2_control position controller in r2_controllers.yaml
        (Float64MultiArray on /<controller>/commands, values in YAML joint order)
  * the Gazebo DiffDrive plugin through geometry_msgs/Twist on /cmd_vel
        (keyboard -> this node -> /cmd_vel -> ros_gz_bridge -> Gazebo DiffDrive -> wheels)

    ros2 run r2_description joint_teleop.py

CASE RULE FOR EVERY PAIRED MECHANISM
    lowercase  = BOTH joints of the pair move together (synchronised, uses /joint_states)
    UPPERCASE  = only the joint that the key belongs to
    Single-joint mechanisms (KFS gripper, rotation) work the same in both cases.
    Drive keys ignore case on purpose, so Caps Lock / Shift can never change driving.

DRIVE = HOLD-TO-DRIVE
    A terminal cannot see key RELEASE, so the robot is driven only while the key keeps
    arriving (keyboard auto-repeat) and stops by itself shortly after you let go:
        drive_start_timeout  after a fresh press, until auto-repeat starts (must be longer
                             than your keyboard's repeat delay, usually 0.5 - 0.66 s)
        drive_hold_timeout   after auto-repeat has started, time without a key => stop
    The DiffDrive plugin has no command timeout of its own, so this script is the dead-man.
    A zero Twist is also sent on the stop key, on SPACE and when the script exits.

Parameters (--ros-args -p name:=value):
    speed 0.05 m/s        step 0.01 m          linear joints: ramp speed / size of one key press
    rot_speed 1.0 rad/s   rot_step 0.1 rad     rotation joint: ramp speed / size of one key press
    linear_speed 0.3 m/s  angular_speed 1.0 rad/s   drive speeds
    drive_start_timeout 0.7   drive_hold_timeout 0.2   (seconds)
    cmd_vel_topic /cmd_vel    controller_manager /controller_manager
    feedback_timeout 0.5 s    /joint_states older than this => command rejected
    max_sync_error 0.01 m     pair is paused if one side lags the other by more than this
    sync_stall_timeout 2.0 s  pair stopped if it cannot catch up within this time
"""

import math
import os
import select
import signal
import sys
import termios
import time
import tty

import rclpy
from controller_manager_msgs.srv import ListControllers
from geometry_msgs.msg import Twist
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from rclpy.signals import SignalHandlerOptions
from sensor_msgs.msg import JointState
from std_msgs.msg import Float64MultiArray

# ---------------------------------------------------------------------------------------
# JOINT TABLE.  Names, order and limits come from r2.urdf + r2_controllers.yaml.
# ORDER MATTERS: it must match the "joints:" list of that controller in the yaml.
# row = (joint, lower, upper, plus_key, minus_key, label)     lower/upper None = continuous
# paired      True  -> lowercase = both joints, UPPERCASE = one joint
# max_offset  biggest allowed difference between the two COMMANDS when one joint is moved
#             alone with an UPPERCASE key (None = unlimited, e.g. front/back legs)
# sync_tol    biggest allowed lag difference while synchronised (None = max_sync_error)
# ---------------------------------------------------------------------------------------
GROUPS = {
    'stepper_controller': {
        'paired': True, 'max_offset': None, 'sync_tol': None,
        'joints': [
            ('base_link_front_link', 0.0, 0.2, 'q', 'a', 'front leg'),
            ('base_link_back_link', 0.0, 0.2, 'w', 's', 'back leg'),
        ],
    },
    'vertical_expandable_controller': {
        'paired': True, 'max_offset': 0.05, 'sync_tol': None,
        'joints': [
            ('base_link_v_expandable_r', 0.0, 0.2, 'e', 'd', 'v_expand R'),
            ('base_link_v_expandable_l', 0.0, 0.2, 'r', 'f', 'v_expand L'),
        ],
    },
    'vertical_gantry_controller': {
        'paired': True, 'max_offset': 0.05, 'sync_tol': None,
        'joints': [
            ('v_expandable_r_v_gantry_r', -0.2, 0.2, 't', 'g', 'v_gantry R'),
            ('v_expandable_l_v_gantry_l', -0.2, 0.2, 'y', 'h', 'v_gantry L'),
        ],
    },
    'horizontal_gantry_controller': {       # horizontal expandable slides (prismatic)
        'paired': True, 'max_offset': 0.05, 'sync_tol': None,
        'joints': [
            ('h_expandable_r_h_gantry_r', 0.0, 0.2, 'z', 'x', 'h_expand R'),
            ('h_expandable_l_h_gantry_l', 0.0, 0.2, 'c', 'v', 'h_expand L'),
        ],
    },
    'kfs_gripper_controller': {
        'paired': False, 'max_offset': None, 'sync_tol': None,
        'joints': [
            ('kfs_gripper_link_kfs_finger_grip', 0.0, 0.4, 'u', 'j', 'kfs finger'),
        ],
    },
    'spearhead_gripper_controller': {
        'paired': True, 'max_offset': 0.03, 'sync_tol': 0.004,
        'joints': [
            ('spearhead_body_spearhead_finger_r_grip', 0.0, 0.06, 'i', 'k', 'spear R'),
            ('spearhead_body_spearhead_finger_l_grip', 0.0, 0.06, 'o', 'l', 'spear L'),
        ],
    },
    'spearhead_rotation_controller': {      # continuous joint: NO limits, 360 degree +
        'paired': False, 'max_offset': None, 'sync_tol': None,
        'joints': [
            ('horizontal_tubing_Revolute-23', None, None, 'p', ';', 'spear rotate'),
        ],
    },
}

# Drive keys (case-insensitive): key -> (linear.x multiplier, angular.z multiplier)
DRIVE_KEYS = {
    'n': (3.0, 0.0),        # forward
    ',': (-3.0, 0.0),       # backward
    'b': (0.0, 1.0),        # turn left  (+angular.z = counter-clockwise)
    'm': (0.0, -1.0),       # turn right
}
DRIVE_NAMES = {'n': 'forward', ',': 'backward', 'b': 'turn left', 'm': 'turn right'}
STOP_KEY = '.'              # instant drive stop


def wrap_pi(angle):
    """Angle -> (-pi, pi].  Used only for DISPLAY of the continuous joint."""
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def check_key_conflicts():
    """Refuse to start if two actions share one key (case-insensitive)."""
    seen = {' ': 'SPACE', '1': 'steppers up', '2': 'steppers down', STOP_KEY: 'drive stop'}

    def claim(key, what):
        key = key.lower()
        if key in seen:
            sys.exit(f"Key conflict: '{key}' is used by both '{seen[key]}' and '{what}'.")
        seen[key] = what

    for key, name in DRIVE_NAMES.items():
        claim(key, f'drive {name}')
    for controller, spec in GROUPS.items():
        for row in spec['joints']:
            claim(row[3], f'{row[5]} +')
            claim(row[4], f'{row[5]} -')


class Joint:
    def __init__(self, name, lower, upper, plus, minus, label):
        self.name, self.lower, self.upper = name, lower, upper
        self.plus, self.minus, self.label = plus, minus, label
        self.cmd = 0.0              # what we are asking the controller for right now
        self.target = 0.0           # where the command is gliding to
        self.actual = None          # from /joint_states (None until the first message)
        self.stamp = 0.0            # monotonic time of the last /joint_states for this joint

    @property
    def continuous(self):
        return self.lower is None

    def clamp(self, value):
        if self.lower is None:      # continuous joint: no limits, the angle just keeps counting
            return value
        return max(self.lower, min(self.upper, value))

    def moving(self):
        return self.target != self.cmd

    def advance(self, max_move):
        """Glide cmd towards target.  Returns True if cmd changed."""
        err = self.target - self.cmd
        if err == 0.0:
            return False
        if abs(err) <= max_move:
            self.cmd = self.target
        else:
            self.cmd += math.copysign(max_move, err)
        return True


class Group:
    """All joints of one controller, in YAML order."""

    def __init__(self, name, spec, speed, step):
        self.name = name
        self.joints = [Joint(*row) for row in spec['joints']]
        self.paired = bool(spec['paired']) and len(self.joints) > 1
        self.max_offset = spec['max_offset']
        self.sync_tol = spec['sync_tol']
        self.angular = self.joints[0].continuous
        self.speed, self.step = speed, step
        self.synced = False         # cmd/target initialised from real feedback?
        self.sync_move = False      # a synchronised (lowercase / 1 / 2) move is in progress
        self.paused = False         # shared ramp paused because one side lags
        self.paused_since = 0.0


class JointTeleop(Node):
    def __init__(self):
        super().__init__('joint_teleop')
        p = self.declare_parameter
        self.speed = float(p('speed', 0.05).value)
        self.step = float(p('step', 0.01).value)
        self.rot_speed = float(p('rot_speed', 1.0).value)
        self.rot_step = float(p('rot_step', 0.1).value)
        self.linear_speed = float(p('linear_speed', 0.3).value)
        self.angular_speed = float(p('angular_speed', 1.0).value)
        self.drive_start_timeout = float(p('drive_start_timeout', 0.7).value)
        self.drive_hold_timeout = float(p('drive_hold_timeout', 0.2).value)
        self.feedback_timeout = float(p('feedback_timeout', 0.5).value)
        self.max_sync_error = float(p('max_sync_error', 0.01).value)
        self.sync_stall_timeout = float(p('sync_stall_timeout', 2.0).value)
        cmd_vel_topic = p('cmd_vel_topic', '/cmd_vel').value
        cm_name = p('controller_manager', '/controller_manager').value

        self.groups = {}
        for name, spec in GROUPS.items():
            angular = spec['joints'][0][1] is None
            self.groups[name] = Group(
                name, spec,
                self.rot_speed if angular else self.speed,
                self.rot_step if angular else self.step)

        self.pubs = {c: self.create_publisher(Float64MultiArray, f'/{c}/commands', 10)
                     for c in self.groups}
        self.create_subscription(JointState, '/joint_states',
                                 self.on_joint_states, qos_profile_sensor_data)

        # which controllers are really 'active' (asked once per second, never blocks)
        self.cm_states = {}
        self.cm_stamp = None
        self.cm_future = None
        self.cm_sent = 0.0
        self.cm_client = self.create_client(ListControllers, f'{cm_name}/list_controllers')
        self.create_timer(1.0, self.poll_controllers)

        # drive
        self.cmd_vel_pub = self.create_publisher(Twist, cmd_vel_topic, 10)
        self.drive_key = None
        self.drive_expires = 0.0
        self.drive_last_pub = 0.0
        self.drive_period = 0.05            # re-publish the Twist at 20 Hz while driving
        self.zero_burst = 0                 # extra zero Twists after a stop (bridge safety)

        self.last_say = {}

    # ------------------------------------------------------------------ helpers
    def all_joints(self):
        return [j for g in self.groups.values() for j in g.joints]

    def say(self, text):
        """Print a message on its own line; identical messages at most once per second."""
        now = time.monotonic()
        if now - self.last_say.get(text, -10.0) < 1.0:
            return
        self.last_say[text] = now
        sys.stdout.write('\r\x1b[K' + text + '\n')
        sys.stdout.flush()

    # ------------------------------------------------------------------ feedback
    def on_joint_states(self, msg):
        now = time.monotonic()
        positions = dict(zip(msg.name, msg.position))
        for j in self.all_joints():
            if j.name in positions:
                j.actual = positions[j.name]
                j.stamp = now

    def poll_controllers(self):
        now = time.monotonic()
        if self.cm_future is not None and not self.cm_future.done():
            if now - self.cm_sent < 3.0:
                return
            self.cm_future.cancel()
        if not self.cm_client.service_is_ready():
            return
        self.cm_sent = now
        self.cm_future = self.cm_client.call_async(ListControllers.Request())
        self.cm_future.add_done_callback(self.on_controller_list)

    def on_controller_list(self, future):
        try:
            response = future.result()
        except Exception:                                  # service vanished: keep old answer
            return
        if response is None:
            return
        self.cm_states = {c.name: c.state for c in response.controller}
        self.cm_stamp = time.monotonic()

    def group_problem(self, g, now):
        """None if the controller can be commanded safely, else a human-readable reason."""
        for j in g.joints:
            if j.actual is None:
                return f'no /joint_states for {j.name} yet'
            if now - j.stamp > self.feedback_timeout:
                return f'/joint_states for {j.name} is older than {self.feedback_timeout:.1f} s'
        if self.cm_stamp is not None and now - self.cm_stamp < 5.0:
            state = self.cm_states.get(g.name)
            if state is None:
                return f'controller {g.name} is not loaded (check: ros2 control list_controllers)'
            if state != 'active':
                return f'controller {g.name} is "{state}", not active'
        elif self.pubs[g.name].get_subscription_count() == 0:
            return f'controller {g.name} is not running (check: ros2 control list_controllers)'
        return None

    def housekeeping(self, now):
        """Start every group from the real joint positions; freeze it if feedback is lost."""
        for g in self.groups.values():
            problem = self.group_problem(g, now)
            if problem is None:
                if not g.synced:                     # first feedback / feedback came back:
                    for j in g.joints:               # start from where the joint REALLY is
                        j.cmd = j.target = j.clamp(j.actual)
                    g.sync_move = g.paused = False
                    g.synced = True
            elif g.synced:
                for j in g.joints:                   # lost feedback or controller: stop moving
                    j.target = j.cmd
                g.sync_move = g.paused = False
                g.synced = False
                self.say(f'{g.name}: {problem} - motion stopped')

    def ready_or_say(self, g):
        problem = self.group_problem(g, time.monotonic())
        if problem is None and g.synced:
            return True
        self.say(f'{g.name}: {problem or "waiting for feedback"} - command ignored')
        return False

    # ------------------------------------------------------------------ joint moves
    def move_individual(self, g, j, sign):
        """UPPERCASE key (or single joint): move ONE joint."""
        if not self.ready_or_say(g):
            return
        g.sync_move = g.paused = False
        new = j.clamp(j.cmd + sign * g.step)
        if g.paired and g.max_offset is not None:
            for other in g.joints:
                if other is not j:
                    limited = max(other.cmd - g.max_offset, min(other.cmd + g.max_offset, new))
                    if limited != new:
                        self.say(f'{g.name}: sides would be more than {g.max_offset * 1000:.0f} mm '
                                 f'apart - use the lowercase key to move both')
                    new = limited
        j.target = new

    def move_sync(self, g, sign):
        """lowercase key: move BOTH joints by the same amount (keeps their current offset)."""
        if not self.ready_or_say(g):
            return
        delta = sign * g.step
        for j in g.joints:                           # never let one joint hit its limit alone
            if j.lower is not None:
                if delta > 0:
                    delta = min(delta, j.upper - j.cmd)
                else:
                    delta = max(delta, j.lower - j.cmd)
        if abs(delta) < 1e-9:
            self.say(f'{g.name}: one side is at its limit - use the UPPERCASE key for single sides')
            return
        g.sync_move = True
        for j in g.joints:
            j.target = j.cmd + delta

    def step_legs(self, up):
        """keys 1 / 2: both legs to full stroke (synchronised)."""
        g = self.groups['stepper_controller']
        if not self.ready_or_say(g):
            return
        g.sync_move = True
        for j in g.joints:
            j.target = j.upper if up else j.lower
        self.show(g)

    def hold_everything(self):
        """SPACE: freeze every joint where it is AND stop the drive."""
        for g in self.groups.values():
            for j in g.joints:
                j.target = j.cmd
            g.sync_move = g.paused = False
        self.stop_drive()
        self.say('SPACE: all joints held, drive stopped')

    def sync_gate(self, g, now):
        """True if the shared ramp of a synchronised move may advance this cycle.

        lag = how far a joint is BEHIND its own command (in the direction it moves).  If the
        two lags differ by more than the tolerance, one side is ahead of the other, so the
        whole ramp (both commands) pauses until the slower side has caught up.  Both commands
        stay equal, nothing diverges, and no PID is needed."""
        moving = [j for j in g.joints if j.moving()]
        if len(moving) < 2:
            g.paused = False
            return True
        lags = [(j.cmd - j.actual) * (1.0 if j.target > j.cmd else -1.0) for j in moving]
        diff = max(lags) - min(lags)
        tol = g.sync_tol if g.sync_tol is not None else self.max_sync_error
        if g.paused:
            if diff < 0.5 * tol:
                g.paused = False
        elif diff > tol:
            g.paused = True
            g.paused_since = now
        if g.paused and now - g.paused_since > self.sync_stall_timeout:
            for j in g.joints:
                j.target = j.cmd
            g.sync_move = g.paused = False
            self.say(f'{g.name}: one side is not keeping up ({diff * 1000:.1f} mm apart) - '
                     f'motion stopped')
            return False
        return not g.paused

    def publish_moves(self, dt, now):
        for g in self.groups.values():
            if not g.synced:
                continue
            if g.sync_move and not self.sync_gate(g, now):
                continue
            moved = [j.advance(g.speed * dt) for j in g.joints]
            if any(moved):
                msg = Float64MultiArray()
                msg.data = [float(j.cmd) for j in g.joints]
                self.pubs[g.name].publish(msg)
            if not any(j.moving() for j in g.joints):
                g.sync_move = g.paused = False

    # ------------------------------------------------------------------ drive
    def publish_twist(self, lin, ang):
        msg = Twist()
        msg.linear.x = float(lin)
        msg.angular.z = float(ang)
        self.cmd_vel_pub.publish(msg)

    def start_drive(self, key):
        now = time.monotonic()
        # same key again while still active = keyboard auto-repeat has started
        repeating = self.drive_key == key and now < self.drive_expires
        if not repeating:
            if self.cmd_vel_pub.get_subscription_count() == 0:
                self.say('nobody listens on /cmd_vel - is the ros_gz_bridge running?')
            self.say(f'drive: {DRIVE_NAMES[key]}')
        self.drive_key = key
        self.drive_expires = now + (self.drive_hold_timeout if repeating
                                    else self.drive_start_timeout)
        self.zero_burst = 0
        lin, ang = DRIVE_KEYS[key]
        self.publish_twist(lin * self.linear_speed, ang * self.angular_speed)
        self.drive_last_pub = now

    def stop_drive(self):
        self.drive_key = None
        self.publish_twist(0.0, 0.0)
        self.zero_burst = 3

    def update_drive(self, now):
        if self.drive_key is not None:
            if now >= self.drive_expires:            # key released (no more auto-repeat)
                self.stop_drive()
            elif now - self.drive_last_pub >= self.drive_period:
                lin, ang = DRIVE_KEYS[self.drive_key]
                self.publish_twist(lin * self.linear_speed, ang * self.angular_speed)
                self.drive_last_pub = now
        elif self.zero_burst > 0:
            self.publish_twist(0.0, 0.0)
            self.zero_burst -= 1

    def stop_drive_for_exit(self):
        self.drive_key = None
        for _ in range(5):
            try:
                self.publish_twist(0.0, 0.0)
            except Exception:
                break
            time.sleep(0.02)

    # ------------------------------------------------------------------ keys
    def handle_key(self, key):
        if key == ' ':
            self.hold_everything()
            return
        if key in ('1', '2'):
            self.step_legs(up=(key == '1'))
            return
        if key == STOP_KEY:
            self.stop_drive()
            self.say('drive stopped')
            return
        if key.lower() in DRIVE_KEYS:                # drive keys ignore case on purpose
            self.start_drive(key.lower())
            return

        shifted = key.isalpha() and key.isupper()    # case information is kept here ...
        base = key.lower()                           # ... base is only used to find the key
        for g in self.groups.values():
            for j in g.joints:
                if base in (j.plus, j.minus):
                    sign = 1 if base == j.plus else -1
                    if g.paired and not shifted:
                        self.move_sync(g, sign)      # lowercase  -> both joints
                    else:
                        self.move_individual(g, j, sign)   # UPPERCASE / single joint
                    self.show(g)
                    return

    # ------------------------------------------------------------------ display
    @staticmethod
    def fmt(j):
        if j.continuous:
            text = f'{j.label} {math.degrees(wrap_pi(j.cmd)):+7.1f} deg ' \
                   f'(total {math.degrees(j.cmd):+.0f})'
            if j.actual is not None:
                text += f' (act {math.degrees(wrap_pi(j.actual)):+.1f})'
            return text
        text = f'{j.label} {j.cmd:+.3f}'
        if j.actual is not None:
            text += f' (act {j.actual:+.3f})'
        return text

    def show(self, g):
        sys.stdout.write('\r\x1b[K' + ' | '.join(self.fmt(j) for j in g.joints))
        sys.stdout.flush()

    def print_help(self):
        print('\nR2 teleop - type in THIS terminal.  Hold a key to keep moving.')
        print('=' * 72)
        print('  lowercase = BOTH joints together      UPPERCASE = one joint only')
        print('-' * 72)
        for g in self.groups.values():
            for j in g.joints:
                if j.continuous:
                    rng = 'continuous (360 deg and more)'
                else:
                    rng = f'{j.lower:+.2f} .. {j.upper:+.2f} m'
                print(f'  {j.plus} / {j.minus}   {j.label:<13} {rng}')
        print('  1 / 2   both legs to full stroke (up / down)')
        print('-' * 72)
        print('  DRIVE (hold the key, any case):')
        print('     n forward    , backward    b turn left    m turn right')
        print(f'     {STOP_KEY} stop now   (releasing the key also stops the robot)')
        print('-' * 72)
        print('  SPACE   hold all joints AND stop the drive        CTRL-C  quit')
        print('=' * 72)

    # ------------------------------------------------------------------ main loop
    def run(self):
        self.print_help()
        fd = sys.stdin.fileno()
        last = time.monotonic()
        while rclpy.ok():
            ready, _, _ = select.select([fd], [], [], 0.02)
            keys = ''
            if ready:
                data = os.read(fd, 64)
                if not data:
                    break
                keys = data.decode(errors='ignore')
                if keys.startswith('\x1b'):          # arrow keys etc. are ignored
                    keys = ''

            for _ in range(4):                       # spin_once handles ONE callback per call
                rclpy.spin_once(self, timeout_sec=0.0)
            now = time.monotonic()
            self.housekeeping(now)
            for k in keys:
                self.handle_key(k)
            self.update_drive(now)
            self.publish_moves(min(now - last, 0.2), now)
            last = now


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def main(args=None):
    if not sys.stdin.isatty():
        sys.exit('joint_teleop needs an interactive terminal (use ros2 run, not a launch file).')
    check_key_conflicts()

    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    signal.signal(signal.SIGTERM, _raise_interrupt)
    signal.signal(signal.SIGHUP, _raise_interrupt)
    node = JointTeleop()
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        node.run()
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        node.stop_drive_for_exit()                   # robot must never keep driving
        print()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
