#!/usr/bin/env python3
"""
Send one navigation goal to Nav2 and wait for the result.

Usage:
    python3 go_to_goal.py X Y [YAW_DEG] [--ros-args -p use_sim_time:=true]
Example:
    python3 go_to_goal.py 1.5 0.5 90 --ros-args -p use_sim_time:=true

X, Y are metres in the 'map' frame of the currently loaded map.
"""
import math
import sys

import rclpy
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.utilities import remove_ros_args
from action_msgs.msg import GoalStatus
from geometry_msgs.msg import PoseStamped
from nav2_msgs.action import NavigateToPose


class GoalSender(Node):
    def __init__(self):
        super().__init__('go_to_goal')
        self.client = ActionClient(self, NavigateToPose, 'navigate_to_pose')

    def feedback_cb(self, msg):
        fb = msg.feedback
        self.get_logger().info(f'distance remaining: {fb.distance_remaining:.2f} m',
                               throttle_duration_sec=2.0)

    def go(self, x, y, yaw_deg):
        if not self.client.wait_for_server(timeout_sec=10.0):
            self.get_logger().error('navigate_to_pose not available - is Nav2 active?')
            return False

        goal = NavigateToPose.Goal()
        goal.pose = PoseStamped()
        goal.pose.header.frame_id = 'map'
        goal.pose.header.stamp = self.get_clock().now().to_msg()
        goal.pose.pose.position.x = x
        goal.pose.pose.position.y = y
        yaw = math.radians(yaw_deg)
        goal.pose.pose.orientation.z = math.sin(yaw / 2.0)
        goal.pose.pose.orientation.w = math.cos(yaw / 2.0)

        self.get_logger().info(f'Sending goal x={x} y={y} yaw={yaw_deg} deg')
        send_future = self.client.send_goal_async(goal, feedback_callback=self.feedback_cb)
        rclpy.spin_until_future_complete(self, send_future)
        handle = send_future.result()
        if not handle.accepted:
            self.get_logger().error('Goal rejected (is the robot localized? is the goal on free space?)')
            return False

        result_future = handle.get_result_async()
        rclpy.spin_until_future_complete(self, result_future)
        status = result_future.result().status
        if status == GoalStatus.STATUS_SUCCEEDED:
            self.get_logger().info('Goal reached')
            return True
        self.get_logger().error(f'Navigation ended with status {status}')
        return False


def main():
    args = remove_ros_args(sys.argv)[1:]
    if len(args) < 2:
        print(__doc__)
        return 1
    x, y = float(args[0]), float(args[1])
    yaw_deg = float(args[2]) if len(args) > 2 else 0.0

    rclpy.init()
    node = GoalSender()
    ok = node.go(x, y, yaw_deg)
    node.destroy_node()
    rclpy.shutdown()
    return 0 if ok else 2


if __name__ == '__main__':
    sys.exit(main())