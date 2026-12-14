cmake_minimum_required(VERSION 3.20)
project(rdpdeck_host LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# 依赖：我们自己编的 FreeRDP
if(NOT DEFINED FREERDP_ROOT)
  set(FREERDP_ROOT "D:/build/freerdp-out")
endif()
message(STATUS "FREERDP_ROOT = ${FREERDP_ROOT}")

add_library(rdpdeck_host SHARED src/host.cpp)

target_compile_definitions(rdpdeck_host PRIVATE
  RDPDECK_HOST_EXPORTS
  UNICODE _UNICODE
  WIN32_LEAN_AND_MEAN NOMINMAX
)

target_include_directories(rdpdeck_host PRIVATE
  "${FREERDP_ROOT}/include/freerdp3"
  "${FREERDP_ROOT}/include/winpr3"
)

target_compile_options(rdpdeck_host PRIVATE /utf-8)

target_link_directories(rdpdeck_host PRIVATE "${FREERDP_ROOT}/lib")

target_link_libraries(rdpdeck_host PRIVATE
  freerdp-client3
  freerdp3
  winpr3
  user32 gdi32 ws2_32
)

set_target_properties(rdpdeck_host PROPERTIES
  PREFIX ""
  OUTPUT_NAME "rdpdeck_host"
)

# 把运行时依赖拷贝到输出目录
add_custom_command(TARGET rdpdeck_host POST_BUILD
  COMMAND ${CMAKE_COMMAND} -E copy_directory
          "${FREERDP_ROOT}/bin" "$<TARGET_FILE_DIR:rdpdeck_host>"
  COMMENT "copying FreeRDP runtime DLLs"
)