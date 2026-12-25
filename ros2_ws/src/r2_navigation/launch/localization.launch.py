import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.conditions import IfCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node


def generate_launch_description():
    # Your own package (map, config files live here)
    pkg_share = get_package_share_directory('r2_navigation')
    # Nav2's package (its launch files live here)  <-- this was the bug
    nav2_share = get_package_share_directory('nav2_bringup')

    default_map = os.path.join(pkg_share, 'map', 'level_0')
    default_nav2_params = os.path.join(pkg_share, 'config', 'nav2_params.yaml')
    default_ekf_params = os.path.join(pkg_share, 'config', 'ekf.yaml')
    default_rviz = os.path.join(nav2_share, 'rviz', 'nav2_default_view.rviz')

    use_sim_time = LaunchConfiguration('use_sim_time')
    map_yaml = LaunchConfiguration('map')
    params_file = LaunchConfiguration('params_file')
    ekf_file = LaunchConfiguration('ekf_params_file')
    use_ekf = LaunchConfiguration('use_ekf')
    use_rviz = LaunchConfiguration('rviz')
    rviz_config = LaunchConfiguration('rviz_config')

    # 1) Odometry fusion -> /odometry/filtered (and odom->base_link TF if enabled in ekf.yaml)
    ekf_node = Node(
        package='robot_localization',
        executable='ekf_node',
        name='ekf_filter_node',
        output='screen',
        parameters=[ekf_file, {'use_sim_time': use_sim_time}],
        condition=IfCondition(use_ekf),
    )

    # 2) Nav2 full stack with a saved map:
    #    map_server + AMCL (localization)  AND  planner + controller + BT navigator (navigation)
    nav2 = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            os.path.join(nav2_share, 'launch', 'bringup_launch.py')
        ),
        launch_arguments={
            'slam': 'False',              # we use a saved map, not live SLAM
            'map': map_yaml,
            'params_file': params_file,
            'use_sim_time': use_sim_time,
            'autostart': 'true',
        }.items(),
    )

    # 3) RViz to set the initial pose and click goals
    rviz = Node(
        package='rviz2',
        executable='rviz2',
        name='rviz2',
        arguments=['-d', rviz_config],
        parameters=[{'use_sim_time': use_sim_time}],
        output='screen',
        condition=IfCondition(use_rviz),
    )

    return LaunchDescription([
        DeclareLaunchArgument('map', default_value=default_map,
                              description='Saved map YAML file (e.g. level_0.yaml)'),
        DeclareLaunchArgument('params_file', default_value=default_nav2_params,
                              description='Nav2 parameters file'),
        DeclareLaunchArgument('ekf_params_file', default_value=default_ekf_params,
                              description='EKF configuration file'),
        DeclareLaunchArgument('use_sim_time', default_value='true',
                              description='Use simulation clock'),
        DeclareLaunchArgument('use_ekf', default_value='true',
                              description='Start the EKF here (false if already running elsewhere)'),
        DeclareLaunchArgument('rviz', default_value='true',
                              description='Start RViz'),
        DeclareLaunchArgument('rviz_config', default_value=default_rviz,
                              description='RViz config file'),
        ekf_node,
      #  nav2,
        rviz,
    ])