#!/usr/bin/env python3
"""
Level map manager: one SLAM map per arena level (ROS 2 + slam_toolbox + 2D LiDAR).

  * Level is identified from /altimeter (vertical_position) +- altitude_tolerance.
  * Leaving a level  -> its map is saved to map_dir (level_N.posegraph/.data/.pgm/.yaml).
  * Entering a level -> if it was visited before its saved map is LOADED and kept
                        updating (no new map); otherwise a NEW blank map is started.
  * Climb flag: /climb_flag (Bool, published by this node) is True whenever the robot
    is between levels (altitude outside every level band) or your expandable
    controller says it is moving (/climbing, Bool, optional input).
    While the flag is True the LiDAR scans are NOT forwarded to SLAM.
  * Stopping the node (Ctrl+C) saves the current level map. Other levels were
    already saved when the robot left them.
  * All maps share one "world" frame through offsets.yaml, so the 3 maps stay aligned.

slam_toolbox must read the gated scan:   scan_topic: /scan_gated
"""
import math
import os
import shutil
import signal
import threading
import time
from datetime import datetime

import yaml
import rclpy
from rclpy.node import Node
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.qos import qos_profile_sensor_data, QoSProfile, DurabilityPolicy
from rclpy.signals import SignalHandlerOptions
from rosidl_runtime_py.utilities import get_message
from sensor_msgs.msg import LaserScan
from std_msgs.msg import Bool, Int32, String
from tf2_ros import Buffer, TransformListener
from slam_toolbox.srv import SerializePoseGraph, DeserializePoseGraph, SaveMap, Reset


# ---------------------------------------------------------------- SE(2) helpers
def wrap(a):
    return math.atan2(math.sin(a), math.cos(a))


def compose(a, b):
    c, s = math.cos(a[2]), math.sin(a[2])
    return [a[0] + c * b[0] - s * b[1], a[1] + s * b[0] + c * b[1], wrap(a[2] + b[2])]


def inverse(a):
    c, s = math.cos(a[2]), math.sin(a[2])
    return [-(c * a[0] + s * a[1]), -(-s * a[0] + c * a[1]), wrap(-a[2])]


def altitude_of(msg):
    """Read altitude from whatever message type /altimeter uses."""
    paths = (('vertical_position',), ('range',), ('data',), ('pose', 'position', 'z'),
             ('pose', 'pose', 'position', 'z'), ('point', 'z'), ('z',))
    for path in paths:
        o = msg
        try:
            for attr in path:
                o = getattr(o, attr)
            return float(o)
        except (AttributeError, TypeError, ValueError):
            continue
    return None


class LevelMapManager(Node):
    def __init__(self):
        super().__init__('level_map_manager')
        d = self.declare_parameter
        d('map_dir', '/home/atharv/ws/src/r2_navigation/map')
        d('level_altitudes', [-0.038616, 0.161382, 0.361385])   # vertical_position per level
        d('altitude_tolerance', 0.05)      # +- m around each level (keep < half the step)
        d('dwell_time', 0.5)               # s the new level must be stable before switching
        d('settle_time', 1.0)              # s scans stay blocked after a climb ends
        d('climb_timeout', 30.0)           # s max wait for a climb to finish
        d('autosave_period', 60.0)         # s, 0 = off
        d('backup_old_maps', True)         # move old level_* files to backup_<time>/ at start
        d('altimeter_topic', '/altimeter')
        d('scan_in', '/scan')
        d('scan_out', '/scan_gated')
        d('map_frame', 'map')
        d('base_frame', 'base_link')

        p = lambda n: self.get_parameter(n).value
        self.dir = p('map_dir')
        os.makedirs(self.dir, exist_ok=True)
        self.alts = list(p('level_altitudes'))
        self.tol = float(p('altitude_tolerance'))
        self.dwell = float(p('dwell_time'))
        self.settle = float(p('settle_time'))
        self.climb_timeout = float(p('climb_timeout'))
        self.alt_topic = p('altimeter_topic')
        self.map_frame = p('map_frame')
        self.base_frame = p('base_frame')
        if self.tol * 2 >= min(abs(a - b) for a, b in zip(self.alts, self.alts[1:])):
            self.get_logger().warn('altitude_tolerance is too large for the level spacing')

        if p('backup_old_maps'):
            self.backup_old_maps()

        # ---- state
        self.level = None                  # set from the first altimeter reading
        self.alt_transit = False           # altitude between levels
        self.climb_cmd = False             # external /climbing input
        self.climb_flag = False            # published flag
        self.switching = False
        self.shutting_down = False
        self.gate_open_at = 0.0
        self.candidate, self.cand_since = None, 0.0
        self.known = set()                 # levels whose map has been saved
        self.offsets = {}                  # level -> map origin in world frame
        self.io_lock = threading.Lock()
        self.alt_sub = None
        self.offsets_file = os.path.join(self.dir, 'offsets.yaml')

        self.tf_buf = Buffer()
        self.tf_listener = TransformListener(self.tf_buf, self)

        self.cb = ReentrantCallbackGroup()
        self.ser = self.create_client(SerializePoseGraph, '/slam_toolbox/serialize_map', callback_group=self.cb)
        self.deser = self.create_client(DeserializePoseGraph, '/slam_toolbox/deserialize_map', callback_group=self.cb)
        self.save = self.create_client(SaveMap, '/slam_toolbox/save_map', callback_group=self.cb)
        self.reset = self.create_client(Reset, '/slam_toolbox/reset', callback_group=self.cb)

        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.scan_pub = self.create_publisher(LaserScan, p('scan_out'), qos_profile_sensor_data)
        self.flag_pub = self.create_publisher(Bool, '/climb_flag', latched)
        self.level_pub = self.create_publisher(Int32, '/current_level', latched)
        self.flag_pub.publish(Bool(data=False))

        self.create_subscription(LaserScan, p('scan_in'), self.scan_cb, qos_profile_sensor_data, callback_group=self.cb)
        self.create_subscription(Bool, '/climbing', self.climb_cmd_cb, 10, callback_group=self.cb)
        self.alt_timer = self.create_timer(1.0, self.find_altimeter, callback_group=self.cb)
        if p('autosave_period') > 0:
            self.create_timer(float(p('autosave_period')), self.autosave, callback_group=self.cb)
        self.get_logger().info(f'Level manager started. Maps -> {self.dir}')

    # ---------------------------------------------------------------- utils
    def now(self):
        return self.get_clock().now().nanoseconds * 1e-9

    def base(self, level):
        return os.path.join(self.dir, f'level_{level}')

    def backup_old_maps(self):
        old = [f for f in os.listdir(self.dir)
               if (f.startswith('level_') or f == 'offsets.yaml') and os.path.isfile(os.path.join(self.dir, f))]
        if not old:
            return
        bdir = os.path.join(self.dir, 'backup_' + datetime.now().strftime('%Y%m%d_%H%M%S'))
        os.makedirs(bdir)
        for f in old:
            shutil.move(os.path.join(self.dir, f), bdir)
        self.get_logger().info(f'Moved {len(old)} old map files to {bdir}')

    def get_pose(self):
        for _ in range(20):
            try:
                t = self.tf_buf.lookup_transform(self.map_frame, self.base_frame, rclpy.time.Time())
                q = t.transform.rotation
                yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
                return [t.transform.translation.x, t.transform.translation.y, yaw]
            except Exception:
                time.sleep(0.1)
        return None

    def call(self, client, req, timeout=30.0):
        if not client.wait_for_service(timeout_sec=5.0):
            raise RuntimeError(f'service {client.srv_name} not available')
        ev = threading.Event()
        fut = client.call_async(req)
        fut.add_done_callback(lambda _: ev.set())
        if not ev.wait(timeout):
            raise RuntimeError(f'timeout on {client.srv_name}')
        return fut.result()

    def save_level(self, level):
        base = self.base(level)
        self.call(self.ser, SerializePoseGraph.Request(filename=base))
        self.call(self.save, SaveMap.Request(name=String(data=base)))
        self.write_offsets()

    def write_offsets(self):
        with open(self.offsets_file, 'w') as f:
            yaml.safe_dump({int(k): [float(x) for x in v] for k, v in self.offsets.items()}, f)

    def refresh_flag(self):
        flag = self.alt_transit or self.climb_cmd
        if flag != self.climb_flag:
            self.climb_flag = flag
            self.flag_pub.publish(Bool(data=flag))
            self.get_logger().info(f'climb_flag = {flag} (scans {"blocked" if flag else "resume after settle"})')

    # ---------------------------------------------------------------- inputs
    def find_altimeter(self):
        for name, types in self.get_topic_names_and_types():
            if name == self.alt_topic and types:
                try:
                    cls = get_message(types[0])
                except Exception as e:
                    self.get_logger().error(f'Cannot load message type {types[0]}: {e}')
                    return
                self.alt_sub = self.create_subscription(cls, self.alt_topic, self.alt_cb,
                                                        qos_profile_sensor_data, callback_group=self.cb)
                self.alt_timer.cancel()
                self.get_logger().info(f'Subscribed to {self.alt_topic} ({types[0]})')
                return
        self.get_logger().warn(f'Waiting for {self.alt_topic} ...', throttle_duration_sec=5.0)

    def scan_cb(self, msg):
        """The gate: forward the scan to SLAM only when it is safe."""
        if (self.level is None or self.switching or self.climb_flag
                or self.now() < self.gate_open_at):
            return
        self.scan_pub.publish(msg)

    def climb_cmd_cb(self, msg):
        if self.climb_cmd and not msg.data:
            self.gate_open_at = self.now() + self.settle
        self.climb_cmd = msg.data
        if msg.data:
            self.candidate = None
        self.refresh_flag()

    def alt_cb(self, msg):
        if self.shutting_down:
            return
        z = altitude_of(msg)
        if z is None:
            self.get_logger().error('Cannot read altitude from /altimeter message', throttle_duration_sec=5.0)
            return

        nearest = min(range(len(self.alts)), key=lambda i: abs(z - self.alts[i]))
        transit = abs(z - self.alts[nearest]) > self.tol

        # first reading on a level = starting level
        if self.level is None:
            if not transit:
                self.level = nearest
                self.offsets[nearest] = [0.0, 0.0, 0.0]
                self.level_pub.publish(Int32(data=nearest))
                self.get_logger().info(f'Starting on level {nearest} (altitude {z:.3f})')
            return

        if transit != self.alt_transit:
            if not transit:
                self.gate_open_at = self.now() + self.settle
            self.alt_transit = transit
            self.refresh_flag()

        if self.switching or transit or self.climb_cmd or nearest == self.level:
            self.candidate = None
            return
        t = self.now()
        if self.candidate != nearest:
            self.candidate, self.cand_since = nearest, t
        elif t - self.cand_since > self.dwell:
            self.start_switch(nearest)

    # ---------------------------------------------------------------- autosave
    def autosave(self):
        if self.switching or self.climb_flag or self.level is None:
            return
        threading.Thread(target=self._autosave, daemon=True).start()

    def _autosave(self):
        if not self.io_lock.acquire(blocking=False):
            return
        try:
            self.save_level(self.level)
        except Exception as e:
            self.get_logger().warn(f'Autosave failed: {e}')
        finally:
            self.io_lock.release()

    # ---------------------------------------------------------------- switching
    def start_switch(self, new):
        if self.switching:
            return
        self.switching = True                  # closes the scan gate immediately
        threading.Thread(target=self.do_switch, args=(new,), daemon=True).start()

    def do_switch(self, new):
        old = self.level
        with self.io_lock:
            try:
                self.get_logger().info(f'Level change {old} -> {new}')

                t0 = time.time()
                while self.climb_flag and time.time() - t0 < self.climb_timeout:
                    time.sleep(0.1)
                if self.climb_flag:
                    raise RuntimeError('climb did not finish in time')
                time.sleep(self.settle)

                pose_old = self.get_pose()
                if pose_old is None:
                    raise RuntimeError('no map->base pose available')
                world = compose(self.offsets[old], pose_old)

                # 1) save the level we are leaving
                self.save_level(old)
                self.known.add(old)
                self.get_logger().info(f'Saved map of level {old}')

                # 2) load previous map of the new level, or start a new one
                if new in self.known:
                    pose_new = compose(inverse(self.offsets[new]), world)
                    req = DeserializePoseGraph.Request()
                    req.filename = self.base(new)
                    req.match_type = DeserializePoseGraph.Request.START_AT_GIVEN_POSE
                    req.initial_pose.x, req.initial_pose.y, req.initial_pose.theta = pose_new
                    self.call(self.deser, req)
                    self.get_logger().info(f'Loaded previous map of level {new}')
                else:
                    self.offsets[new] = world
                    self.call(self.reset, Reset.Request(pause_new_measurements=False))
                    self.get_logger().info(f'Started NEW map for level {new}')

                self.write_offsets()
                self.level = new
                self.level_pub.publish(Int32(data=new))
                self.gate_open_at = self.now() + 0.5
            except Exception as e:
                self.get_logger().error(f'Level switch failed: {e}')
            finally:
                self.candidate = None
                self.switching = False

    # ---------------------------------------------------------------- shutdown
    def final_save(self):
        self.shutting_down = True
        self.get_logger().info('Stopping: saving current level map ...')
        if not self.io_lock.acquire(timeout=30.0):
            self.get_logger().error('Could not get save lock, map not saved')
            return
        try:
            if self.level is not None:
                self.save_level(self.level)
                self.get_logger().info(f'Saved level {self.level} -> {self.dir}')
        except Exception as e:
            self.get_logger().error(f'Final save failed: {e}')
        finally:
            self.io_lock.release()


def main():
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)   # we handle Ctrl+C ourselves
    node = LevelMapManager()
    ex = MultiThreadedExecutor(num_threads=4)
    ex.add_node(node)
    threading.Thread(target=ex.spin, daemon=True).start()

    def on_term(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)

    try:
        while rclpy.ok():
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    node.final_save()                      # executor is still spinning, so service calls work
    ex.shutdown()
    node.destroy_node()
    rclpy.shutdown()


if __name__ == '__main__':
    main()