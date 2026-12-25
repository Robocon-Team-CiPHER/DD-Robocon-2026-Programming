#!/usr/bin/env python3
"""
step_teleop.py - keyboard teleop for the R2 robot.

  * drives the base          -> geometry_msgs/Twist         on /cmd_vel
  * STEP UP / STEP DOWN legs -> std_msgs/Float64MultiArray  on /stepper_controller/commands
                                data = [front_leg, back_leg]   (metres, same order as
                                config/r2_controllers.yaml)

Run it in its own terminal (it needs a real keyboard / TTY):
    ros2 run r2_description step_teleop.py

Parameters (change with  --ros-args -p name:=value):
    linear_speed   0.3   m/s     drive speed
    angular_speed  1.0   rad/s   turn speed
    lift_speed     0.05  m/s     how fast the legs move (full 0.2 m stroke = 4 s)
    lift_step      0.01  m       how far one jog key press (i/k/o/l) asks for
    lift_min       0.0   m       must match the URDF joint limits
    lift_max       0.2   m
"""

import os
import select
import sys
import termios
import time
import tty

import rclpy
from geometry_msgs.msg import Twist
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from rclpy.signals import SignalHandlerOptions
from sensor_msgs.msg import JointState
from std_msgs.msg import Float64MultiArray

HELP = """\
R2 teleop  -  type in THIS terminal
-------------------------------------------------------------------
 DRIVE                          LIFT LEGS
   w      forward                 u       STEP UP    (both legs to top)
   s      backward                j       STEP DOWN  (both legs to bottom)
   a      turn left               i / k   front leg  up / down  (hold = keep moving)
   d      turn right              o / l   back leg   up / down  (hold = keep moving)
   x      stop (or SPACE)         b       hold legs where they are now
   q / z  speed +10% / -10%
-------------------------------------------------------------------
 "up" = legs extend = body rises.   CTRL-C = quit (base is stopped).
"""

# key -> (linear multiplier, angular multiplier)
DRIVE_KEYS = {
    'w': (1.0, 0.0),
    's': (-1.0, 0.0),
    'a': (0.0, 1.0),
    'd': (0.0, -1.0),
    'x': (0.0, 0.0),
    ' ': (0.0, 0.0),
}


class LiftProfile:
    """Front/back leg positions that glide toward a target at a limited speed.

    No ROS in here, so the logic is easy to test on its own.
    index 0 = front leg, index 1 = back leg.
    """

    FRONT, BACK = 0, 1

    def __init__(self, lower, upper, speed, jog_step):
        self.lower = lower
        self.upper = upper
        self.speed = speed          # m/s
        self.jog_step = jog_step    # m
        self.cmd = [lower, lower]   # what we are sending to the controller now
        self.target = [lower, lower]
        self.ready = False          # becomes True once we know the real leg positions

    def clamp(self, value):
        return max(self.lower, min(self.upper, value))

    def sync(self, front, back):
        """Start from where the legs really are, so there is no sudden jump."""
        self.cmd = [self.clamp(front), self.clamp(back)]
        self.target = list(self.cmd)
        self.ready = True

    def go_to(self, value):
        """STEP UP (value = upper) / STEP DOWN (value = lower): both legs."""
        self.target = [self.clamp(value), self.clamp(value)]

    def jog(self, leg, direction):
        """Ask for a small move (+1 up / -1 down) from where the leg is NOW.

        Because it is relative to the current command, holding the key
        (keyboard auto-repeat) gives smooth motion at lift_speed, and the leg
        stops within one jog_step after you let go.
        """
        self.target[leg] = self.clamp(self.cmd[leg] + direction * self.jog_step)

    def hold(self):
        self.target = list(self.cmd)

    def update(self, dt):
        """Advance cmd toward target. Returns True if anything moved."""
        max_move = self.speed * dt
        moved = False
        for leg in (self.FRONT, self.BACK):
            err = self.target[leg] - self.cmd[leg]
            if err == 0.0:
                continue
            if abs(err) <= max_move:
                self.cmd[leg] = self.target[leg]
            else:
                self.cmd[leg] += max_move if err > 0 else -max_move
            moved = True
        return moved


class StepTeleop(Node):
    def __init__(self):
        super().__init__('step_teleop')

        self.declare_parameter('linear_speed', 0.3)
        self.declare_parameter('angular_speed', 1.0)
        self.declare_parameter('lift_speed', 0.05)
        self.declare_parameter('lift_step', 0.01)
        self.declare_parameter('lift_min', 0.0)
        self.declare_parameter('lift_max', 0.2)
        self.declare_parameter('front_joint', 'base_link_front_link')
        self.declare_parameter('back_joint', 'base_link_back_link')
        self.declare_parameter('cmd_vel_topic', '/cmd_vel')
        self.declare_parameter('lift_topic', '/stepper_controller/commands')
        self.declare_parameter('joint_states_topic', '/joint_states')

        def p(name):
            return self.get_parameter(name).value

        self.lin = float(p('linear_speed'))
        self.ang = float(p('angular_speed'))
        self.front_joint = p('front_joint')
        self.back_joint = p('back_joint')

        self.lift = LiftProfile(float(p('lift_min')), float(p('lift_max')),
                                float(p('lift_speed')), float(p('lift_step')))
        self.actual = {}            # joint name -> measured position
        self.vx = 0.0
        self.wz = 0.0
        self.quit = False

        self.twist_pub = self.create_publisher(Twist, p('cmd_vel_topic'), 10)
        self.lift_pub = self.create_publisher(Float64MultiArray, p('lift_topic'), 10)
        # sensor-data QoS (best effort) can talk to both reliable and best-effort publishers
        self.create_subscription(JointState, p('joint_states_topic'),
                                 self.on_joint_states, qos_profile_sensor_data)

    # ---------------------------------------------------------------- ROS side
    def on_joint_states(self, msg):
        for name, pos in zip(msg.name, msg.position):
            if name in (self.front_joint, self.back_joint):
                self.actual[name] = pos
        if not self.lift.ready and len(self.actual) == 2:
            self.lift.sync(self.actual[self.front_joint], self.actual[self.back_joint])
            self.say('legs ready (joint_states received)')

    def publish_twist(self):
        msg = Twist()
        msg.linear.x = float(self.vx)
        msg.angular.z = float(self.wz)
        self.twist_pub.publish(msg)

    def publish_lift(self):
        msg = Float64MultiArray()
        msg.data = [float(self.lift.cmd[0]), float(self.lift.cmd[1])]
        self.lift_pub.publish(msg)

    def stop_robot(self):
        try:
            self.vx = 0.0
            self.wz = 0.0
            self.publish_twist()
        except Exception:  # context may already be gone
            pass

    # ------------------------------------------------------------- terminal side
    @staticmethod
    def say(text):
        sys.stdout.write('\r\x1b[K' + text + '\n')
        sys.stdout.flush()

    def status(self):
        if self.lift.ready:
            fa = self.actual.get(self.front_joint, float('nan'))
            ba = self.actual.get(self.back_joint, float('nan'))
            legs = (f'front cmd {self.lift.cmd[0]:.3f} act {fa:.3f} | '
                    f'back cmd {self.lift.cmd[1]:.3f} act {ba:.3f}')
        else:
            legs = 'legs: waiting for /joint_states (is stepper_controller running?)'
        sys.stdout.write(f'\r\x1b[K{legs} | v={self.vx:+.2f} w={self.wz:+.2f}')
        sys.stdout.flush()

    def handle_key(self, key):
        key = key.lower()

        if key in DRIVE_KEYS:
            lin_mul, ang_mul = DRIVE_KEYS[key]
            self.vx = lin_mul * self.lin
            self.wz = ang_mul * self.ang
            self.publish_twist()
            return
        
        if key in ('q', 'z'):
            factor = 1.1 if key == 'q' else 0.9
            self.lin *= factor
            self.ang *= factor
            self.vx *= factor
            self.wz *= factor
            self.say(f'speed: linear {self.lin:.2f} m/s, angular {self.ang:.2f} rad/s')
            if self.vx or self.wz:
                self.publish_twist()
            return

        if key in ('u', 'j', 'i', 'k', 'o', 'l', 'b'):
            if not self.lift.ready:
                self.say('legs not ready yet - no /joint_states received. '
                         'Check: ros2 control list_controllers')
                return
            if key == 'u':
                self.lift.go_to(self.lift.upper)
            elif key == 'j':
                self.lift.go_to(self.lift.lower)
            elif key == 'i':
                self.lift.jog(LiftProfile.FRONT, +1)
            elif key == 'k':
                self.lift.jog(LiftProfile.FRONT, -1)
            elif key == 'o':
                self.lift.jog(LiftProfile.BACK, +1)
            elif key == 'l':
                self.lift.jog(LiftProfile.BACK, -1)
            elif key == 'b':
                self.lift.hold()

    @staticmethod
    def read_keys(timeout):
        fd = sys.stdin.fileno()
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            return ''
        data = os.read(fd, 64)
        if not data:
            return None                       # stdin closed
        text = data.decode(errors='ignore')
        if text.startswith('\x1b'):           # arrow keys etc. -> ignore
            return ''
        return text

    def run(self):
        print(HELP)
        last = time.monotonic()
        next_status = 0.0
        while rclpy.ok() and not self.quit:
            keys = self.read_keys(0.02)
            if keys is None:
                break
            now = time.monotonic()
            dt = min(now - last, 0.2)
            last = now

            for k in keys:
                self.handle_key(k)

            rclpy.spin_once(self, timeout_sec=0.0)

            if self.lift.ready and self.lift.update(dt):
                self.publish_lift()

            if now >= next_status:
                self.status()
                next_status = now + 0.1


def main(args=None):
    if not sys.stdin.isatty():
        sys.exit('step_teleop needs an interactive terminal. '
                 'Run it with `ros2 run r2_description step_teleop.py` (not from a launch file).')

    # Let Python handle CTRL-C so we can send a final "stop" before shutting down.
    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    node = StepTeleop()

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        node.run()
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        print()
        node.stop_robot()
        time.sleep(0.1)                       # let the stop message leave
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
