cmake_minimum_required(VERSION 3.8)
project(r2_description)

if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

# Find ROS 2 build system
find_package(ament_cmake REQUIRED)

# Install directories to share/<package_name>/
install(
  DIRECTORY urdf meshes launch config map rviz
  DESTINATION share/${PROJECT_NAME}
)

# Keyboard teleop for driving + step up / step down  ->  ros2 run r2_description step_teleop.py
install(
  PROGRAMS 
    scripts/step_teleop.py
    scripts/joint_teleop.py
  
  DESTINATION lib/${PROJECT_NAME}
)

ament_package()
