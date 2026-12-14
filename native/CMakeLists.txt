cmake_minimum_required(VERSION 3.20)
project(rdpdeck_host LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Single-config generators (Ninja, Makefiles) otherwise default to no
# optimisation at all, which makes the decode/copy path noticeably slower.
if(NOT CMAKE_CONFIGURATION_TYPES AND NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

# ---------------------------------------------------------------------------
# FreeRDP development tree
#
# Must contain include/freerdp3, include/winpr3 and lib. Resolve it in this
# order: -DFREERDP_ROOT=..., the FREERDP_ROOT environment variable, then any
# CMAKE_PREFIX_PATH entry that looks like such a tree.
# ---------------------------------------------------------------------------
set(FREERDP_ROOT "" CACHE PATH "FreeRDP development tree (contains include/freerdp3 and lib)")

if(NOT FREERDP_ROOT AND DEFINED ENV{FREERDP_ROOT})
  set(FREERDP_ROOT "$ENV{FREERDP_ROOT}")
endif()

if(NOT FREERDP_ROOT AND CMAKE_PREFIX_PATH)
  foreach(prefix IN LISTS CMAKE_PREFIX_PATH)
    if(EXISTS "${prefix}/include/freerdp3/freerdp/freerdp.h")
      set(FREERDP_ROOT "${prefix}")
      break()
    endif()
  endforeach()
endif()

if(NOT FREERDP_ROOT OR NOT EXISTS "${FREERDP_ROOT}/include/freerdp3/freerdp/freerdp.h")
  message(FATAL_ERROR
    "FreeRDP development tree not found.\n"
    "\n"
    "  Pass it explicitly:\n"
    "    cmake -S native -B native/build -DFREERDP_ROOT=C:/path/to/freerdp\n"
    "\n"
    "  The directory must contain:\n"
    "    include/freerdp3/freerdp/freerdp.h\n"
    "    include/winpr3/winpr/winpr.h\n"
    "    lib/freerdp3.lib, lib/freerdp-client3.lib, lib/winpr3.lib\n"
    "\n"
    "  How to obtain it: README.md -> 'Source build'. If you only want to run\n"
    "  RdpDeck from source, you do NOT need to build this DLL: run\n"
    "    pwsh -File scripts/fetch-deps.ps1\n"
    "  which provides the prebuilt native/runtime including rdpdeck_host.dll.")
endif()

message(STATUS "FREERDP_ROOT = ${FREERDP_ROOT}")

# ---------------------------------------------------------------------------
# Target
# ---------------------------------------------------------------------------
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

# /utf-8 is required: host.cpp contains UTF-8 (Chinese) string literals.
target_compile_options(rdpdeck_host PRIVATE
  /utf-8
  $<$<CONFIG:Release>:/O2 /Ob2 /DNDEBUG>
)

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

# Copy the FreeRDP runtime next to the DLL so it can be loaded in place.
if(EXISTS "${FREERDP_ROOT}/bin")
  add_custom_command(TARGET rdpdeck_host POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_directory
            "${FREERDP_ROOT}/bin" "$<TARGET_FILE_DIR:rdpdeck_host>"
    COMMENT "copying FreeRDP runtime DLLs"
  )
else()
  message(STATUS "FREERDP_ROOT/bin not found; skipping runtime DLL copy")
endif()
