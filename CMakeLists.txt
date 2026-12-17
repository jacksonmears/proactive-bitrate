cmake_minimum_required(VERSION 3.20)
project(adaptive_media LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(PkgConfig REQUIRED)
pkg_check_modules(GSTREAMER REQUIRED IMPORTED_TARGET
    gstreamer-1.0 gstreamer-base-1.0 gstreamer-rtp-1.0)

add_executable(media_sender src/sender/main.cpp)
target_include_directories(media_sender PRIVATE "${CMAKE_SOURCE_DIR}/src")
target_link_libraries(media_sender PRIVATE PkgConfig::GSTREAMER)

add_executable(media_receiver src/receiver/main.cpp)
target_link_libraries(media_receiver PRIVATE PkgConfig::GSTREAMER)

# run_experiment.py looks for the binaries in bin/
set_target_properties(media_sender media_receiver PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_SOURCE_DIR}/bin")
