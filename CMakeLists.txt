cmake_minimum_required(VERSION 3.24)

project(db_hotpath VERSION 1.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(Python 3.9 COMPONENTS Interpreter Development.Module REQUIRED)
find_package(pybind11 CONFIG REQUIRED)

pybind11_add_module(db_hotpath MODULE
    src/index/bplus_tree.cpp
    src/python/module.cpp
    src/core/types.cpp
    src/python/index_bindings.cpp
    src/python/python_convert.cpp
    src/python/storage_bindings.cpp
    src/sorting/sort.cpp
    src/storage/engine.cpp
    src/storage/index_store.cpp
    src/storage/snapshot.cpp
    src/storage/table.cpp
)

target_include_directories(db_hotpath PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src")
target_compile_features(db_hotpath PRIVATE cxx_std_20)
target_compile_definitions(db_hotpath PRIVATE
    DB_HOTPATH_ENGINE_VERSION="1.0.0"
    NOMINMAX
    WIN32_LEAN_AND_MEAN
)

if(MSVC)
    target_compile_options(db_hotpath PRIVATE /W4 /permissive- /utf-8 /Zc:__cplusplus)
endif()

install(TARGETS db_hotpath
    LIBRARY DESTINATION .
    RUNTIME DESTINATION .
)
