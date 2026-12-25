import os
from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    IncludeLaunchDescription,
    AppendEnvironmentVariable,
    RegisterEventHandler,
)
from launch.conditions import IfCondition
from launch.event_handlers import OnProcessExit
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import Command, LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue

def generate_launch_description():
    description_package = 'r2_description'
    
    # Get the share directory of your package
    pkg_share = get_package_share_directory(description_package)
    
    urdf_file_path = os.path.join(
        pkg_share, 
        'urdf', 
        'r2.urdf'
    )

    # Tell Gazebo Sim where to find your package so it can locate the 'meshes' folder
    set_gazebo_resource_path = AppendEnvironmentVariable(
        'GZ_SIM_RESOURCE_PATH',
        os.path.join(pkg_share, '..')  # Points to the parent share directory containing your package
    )

    # Process URDF file using Command
    # (xacro also expands $(find r2_description) used for the controller yaml)
    robot_description = ParameterValue(
        Command(['xacro ', urdf_file_path]),
        value_type=str
    )

    # Robot State Publisher
    # NOTE: keep the default node name 'robot_state_publisher' -
    # gz_ros2_control reads the robot_description parameter from that node.
    node_robot_state_publisher = Node(
        package='robot_state_publisher',
        executable='robot_state_publisher',
        output='screen',
        parameters=[{
            'robot_description': robot_description,
            'use_sim_time': True
        }]
    )


    # Gazebo Sim Launch
    '''
    gazebo = IncludeLaunchDescription(
        PythonLaunchDescriptionSource([os.path.join(
            get_package_share_directory('ros_gz_sim'), 'launch', 'gz_sim.launch.py')]),
        launch_arguments={'gz_args': '-r empty.sdf'}.items()
    )'''
    arena_world = os.path.join(
    pkg_share, 'map', 'arena.sdf'
    )

    gazebo = IncludeLaunchDescription(
    PythonLaunchDescriptionSource([os.path.join(
        get_package_share_directory('ros_gz_sim'), 'launch', 'gz_sim.launch.py')]),
    launch_arguments={'gz_args': f'-r {arena_world}'}.items()
    )
    # Spawn Robot Node
    spawn_entity = Node(
        package='ros_gz_sim',
        executable='create',
        arguments=['-topic', 'robot_description', '-name', 'r2_bot','-x', '5.3','-y', '1.6','-z', '0.2','-Y', '3.14'],
        output='screen'
    )

    # ROS 2 <-> Gazebo Bridge Node for cmd_vel, odom, and clock
    bridge_yaml_path = os.path.join(
        pkg_share, 'config', 'bridge.yaml'
    )
    
    bridge = Node(
        package='ros_gz_bridge',
        executable='parameter_bridge',
        parameters=[{'config_file': bridge_yaml_path}],
        output='screen',
    )

    # ---- ros2_control controllers (config/r2_controllers.yaml) ----
    # The controller_manager only exists after the robot is spawned in Gazebo,
    # so: spawn robot -> joint_state_broadcaster -> stepper_controller.
    joint_state_broadcaster_spawner = Node(
        package='controller_manager',
        executable='spawner',
        arguments=[
            'joint_state_broadcaster',
            '--controller-manager', '/controller_manager',
            '--controller-manager-timeout', '60',
        ],
        output='screen'
    )

    stepper_controller_spawner = Node(
        package='controller_manager',
        executable='spawner',
        arguments=[
            'stepper_controller',
            '--controller-manager', '/controller_manager',
            '--controller-manager-timeout', '60',
        ],
        output='screen'
    )

    # Vertical expandable controller
    vertical_expandable_controller_spawner = Node(
        package='controller_manager',
        executable='spawner',
        arguments=[
           'vertical_expandable_controller',
           '--controller-manager', '/controller_manager',
           '--controller-manager-timeout', '60',
        ],
        output='screen'
    )

# Vertical gantry controller
    vertical_gantry_controller_spawner = Node(
        package='controller_manager',
        executable='spawner',
        arguments=[
           'vertical_gantry_controller',
           '--controller-manager', '/controller_manager',
           '--controller-manager-timeout', '60',
        ],
        output='screen'
    )

    kfs_gripper_controller_spawner = Node(
            package='controller_manager',
            executable='spawner',
            arguments=[
               'kfs_gripper_controller',
               '--controller-manager', '/controller_manager',
               '--controller-manager-timeout', '60',
            ],
            output='screen'
        )

    spearhead_gripper_controller_spawner = Node(
            package='controller_manager',
            executable='spawner',
            arguments=[
               'spearhead_gripper_controller',
               '--controller-manager', '/controller_manager',
               '--controller-manager-timeout', '60',
            ],
            output='screen'
        )

    horizontal_gantry_controller_spawner = Node(
                package='controller_manager',
                executable='spawner',
                arguments=[
                   'horizontal_gantry_controller',
                   '--controller-manager', '/controller_manager',
                   '--controller-manager-timeout', '60',
               ],
               output='screen'
           )
     
    # Spearhead rotation controller (360-degree spin)
    spearhead_rotation_controller_spawner = Node(
               package='controller_manager',
               executable='spawner',
               arguments=[
                  'spearhead_rotation_controller',
                  '--controller-manager', '/controller_manager',
                  '--controller-manager-timeout', '60',
              ],
              output='screen'
           )

    start_joint_state_broadcaster = RegisterEventHandler(
        OnProcessExit(
            target_action=spawn_entity,
            on_exit=[joint_state_broadcaster_spawner],
        )
    )

    start_stepper_controller = RegisterEventHandler(
        OnProcessExit(
            target_action=joint_state_broadcaster_spawner,
            on_exit=[stepper_controller_spawner],
        )
    )

    # ---- RViz2 ----
    # IMPORTANT: use_sim_time MUST be True. /joint_states and /tf are stamped with the
    # Gazebo clock (~10 s), while a normal rviz2 uses wall time (~1.7e9 s). With a wall-clock
    # RViz every non-static transform is "too old", so only the /tf_static (fixed-joint)
    # links show up and everything that moves is white / at the origin.
    '''
    declare_rviz = DeclareLaunchArgument(
        'rviz', default_value='true',
        description='Start RViz2 (with use_sim_time) together with the simulation'
    )
    rviz_config = os.path.join(pkg_share, 'rviz', 'r2_config.rviz')
    rviz = Node(
        package='rviz2',
        executable='rviz2',
        name='rviz2',
        arguments=['-d', rviz_config],
        parameters=[{'use_sim_time': True}],
        output='screen',
        condition=IfCondition(LaunchConfiguration('rviz')),
    )
    '''
    ekf_params = os.path.join(
        get_package_share_directory('r2_description'), 'config', 'ekf.yaml'
    )
    ekf = Node(
        package='robot_localization',
        executable='ekf_node',
        name='ekf_filter_node',
        output='screen',
        parameters=[ekf_params, {'use_sim_time': True}],
    )
    
    return LaunchDescription([
        
        set_gazebo_resource_path,
        node_robot_state_publisher,
        gazebo,
        spawn_entity,
        bridge,
        start_joint_state_broadcaster,
        start_stepper_controller,
        #declare_rviz,
        ekf,
        #rviz,
        vertical_expandable_controller_spawner,
        vertical_gantry_controller_spawner,
        spearhead_gripper_controller_spawner,
        horizontal_gantry_controller_spawner,
        spearhead_rotation_controller_spawner,
        kfs_gripper_controller_spawner
    ])
