cmake_minimum_required(VERSION 3.17)
project(FleetFollow LANGUAGES CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_AUTOMOC ON)
set(CMAKE_AUTORCC ON)
find_package(gz-gui8 REQUIRED)
find_package(gz-rendering8 REQUIRED)
find_package(gz-transport13 REQUIRED)
find_package(gz-plugin2 REQUIRED COMPONENTS register)
add_library(FleetFollow SHARED FleetFollow.cc FleetFollow.hh FleetFollow.qrc)
target_link_libraries(FleetFollow PRIVATE gz-gui8::gz-gui8
  gz-rendering8::gz-rendering8 gz-transport13::gz-transport13
  gz-plugin2::register)
