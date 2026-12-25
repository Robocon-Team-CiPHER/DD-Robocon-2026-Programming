import os

from launch import LaunchDescription
from launch.actions import IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from ament_index_python.packages import get_package_share_directory


def generate_launch_description():

    r2_description_path = get_package_share_directory('r2_description')

    r2_slam_path = get_package_share_directory('r2_slam')

    r2_nav2_path = get_package_share_directory('r2_navigation')


    gazebo_launch = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            os.path.join(r2_description_path, 'launch', 'r2.launch.py')
        )
    )

    slam_launch = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            os.path.join(r2_slam_path, 'launch', 'online_async_launch.py')
        )
    )

    nav2_launch =  IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            os.path.join(r2_nav2_path, 'launch', 'localization.launch.py')
        )
    )

    return LaunchDescription([
        gazebo_launch,
        slam_launch,
        #nav2_launch
    ])