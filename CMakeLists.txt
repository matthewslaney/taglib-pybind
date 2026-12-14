cmake_minimum_required(VERSION 3.24)  # FetchContent's DOWNLOAD_EXTRACT_TIMESTAMP
project(taglib_pybind LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

# TagLib, built into the module as a static library (TagLib may be used under the MPL 1.1, which allows that; its
# licence and source notice go with the wheel), with the fixes in patches/ applied until TagLib releases them.
# An sdist carries the archive in third_party/, so building it needs no download; TAGLIB_PYBIND_TAGLIB_ARCHIVE may
# point at another copy of the same archive.
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/third_party/taglib-2.3.2.tar.gz")
  set(taglib_archive "${CMAKE_CURRENT_SOURCE_DIR}/third_party/taglib-2.3.2.tar.gz")
else()
  set(taglib_archive "https://github.com/taglib/taglib/releases/download/v2.3.2/taglib-2.3.2.tar.gz")
endif()
set(TAGLIB_PYBIND_TAGLIB_ARCHIVE "${taglib_archive}" CACHE STRING "TagLib source archive (URL or path)")
message(STATUS "TagLib source: ${TAGLIB_PYBIND_TAGLIB_ARCHIVE}")
find_package(Git REQUIRED)  # applies patches/ to TagLib's source
include(FetchContent)
FetchContent_Declare(taglib
  URL "${TAGLIB_PYBIND_TAGLIB_ARCHIVE}"
  URL_HASH SHA256=3ca2d8afaa7f1cf7f6ed10e511ebc368bfacd6dcaa3dbfa690b89e502e8963dc
  DOWNLOAD_EXTRACT_TIMESTAMP TRUE
  PATCH_COMMAND "${GIT_EXECUTABLE}" apply "${CMAKE_CURRENT_SOURCE_DIR}/patches/0001-rfind-matches-across-buffers.patch")
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(BUILD_BINDINGS OFF CACHE BOOL "" FORCE)
set(BUILD_TESTING OFF CACHE BOOL "" FORCE)
set(BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
set(VISIBILITY_HIDDEN ON CACHE BOOL "" FORCE)
set(WITH_ZLIB OFF CACHE BOOL "" FORCE)  # only for compressed ID3v2 frames, which almost nothing writes (a tag
                                        # with one isn't saved: see src/taglib_pybind.cpp)
foreach(format APE ASF DSF MATROSKA MOD SHORTEN TRUEAUDIO)
  set(WITH_${format} OFF CACHE BOOL "" FORCE)
endforeach()
# With MSVC, link the C++ runtime (its standard library and VCRuntime) into the module, TagLib included, instead of
# loading msvcp140.dll and vcruntime140.dll: a machine may lack them, or have them older than the compiler, which
# Microsoft doesn't support, and a wheel that bundles them bundles whichever copy the build machine had. The Universal
# CRT, part of Windows 10 and later and the one Python uses, stays a DLL (the link options below); this is the "hybrid
# CRT". pybind11 gives such a build its own ABI tag, so it never shares state with modules that use the DLLs.
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
FetchContent_MakeAvailable(taglib)

find_package(pybind11 CONFIG REQUIRED)
pybind11_add_module(taglib_pybind src/taglib_pybind.cpp src/file_io.cpp)
target_link_libraries(taglib_pybind PRIVATE tag)
if(WIN32)
  target_link_libraries(taglib_pybind PRIVATE advapi32)
endif()
if(MSVC)
  target_compile_options(taglib_pybind PRIVATE /W4)
  target_link_options(taglib_pybind PRIVATE
    "/NODEFAULTLIB:libucrt$<$<CONFIG:Debug>:d>.lib" "/DEFAULTLIB:ucrt$<$<CONFIG:Debug>:d>.lib")
else()
  target_compile_options(taglib_pybind PRIVATE -Wall -Wextra -Wpedantic)
endif()
# TagLib's target only names its headers' installed location, so point at them in the source tree
foreach(dir taglib taglib/toolkit taglib/mpeg taglib/mpeg/id3v2 taglib/mpeg/id3v2/frames taglib/mpeg/id3v1 taglib/ogg
            taglib/ogg/vorbis taglib/ogg/opus taglib/flac taglib/mp4 taglib/riff taglib/riff/wav)
  target_include_directories(taglib_pybind PRIVATE "${taglib_SOURCE_DIR}/${dir}")
endforeach()
target_include_directories(taglib_pybind PRIVATE "${taglib_BINARY_DIR}" "${taglib_BINARY_DIR}/taglib")
install(TARGETS taglib_pybind LIBRARY DESTINATION . COMPONENT taglib_pybind)
