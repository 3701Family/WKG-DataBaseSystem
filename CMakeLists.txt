cmake_minimum_required(VERSION 3.24)

project(db_hotpath VERSION 1.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(Python 3.9 COMPONENTS Interpreter Development.Module REQUIRED)
find_package(pybind11 CONFIG REQUIRED)
if(NOT WIN32)
    find_package(OpenSSL REQUIRED COMPONENTS Crypto)
endif()

set(DB_HOTPATH_CORE_SOURCES
    src/cpp/core/types.cpp
    src/cpp/index/bplus_tree.cpp
    src/cpp/sorting/sort.cpp
    src/cpp/storage/engine.cpp
    src/cpp/storage/crypto.cpp
    src/cpp/storage/index_store.cpp
    src/cpp/storage/snapshot.cpp
    src/cpp/storage/table.cpp
    src/cpp/storage/wal.cpp
)

pybind11_add_module(db_hotpath MODULE
    src/cpp/bindings/index_bindings.cpp
    src/cpp/bindings/module.cpp
    src/cpp/bindings/python_convert.cpp
    src/cpp/bindings/storage_bindings.cpp
    ${DB_HOTPATH_CORE_SOURCES}
)

target_include_directories(db_hotpath PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src/cpp")
target_compile_features(db_hotpath PRIVATE cxx_std_20)
target_compile_definitions(db_hotpath PRIVATE
    DB_HOTPATH_ENGINE_VERSION="1.0.0"
    NOMINMAX
    WIN32_LEAN_AND_MEAN
)
if(WIN32)
    target_link_libraries(db_hotpath PRIVATE bcrypt)
else()
    target_link_libraries(db_hotpath PRIVATE OpenSSL::Crypto)
endif()

if(MSVC)
    target_compile_options(db_hotpath PRIVATE /W4 /permissive- /utf-8 /Zc:__cplusplus)
endif()

install(TARGETS db_hotpath
    LIBRARY DESTINATION .
    RUNTIME DESTINATION .
)

include(CTest)
if(BUILD_TESTING)
    add_executable(db_hotpath_native_tests
        tests/cpp/db_hotpath/native_tests.cpp
        ${DB_HOTPATH_CORE_SOURCES}
    )
    target_include_directories(db_hotpath_native_tests PRIVATE
        "${CMAKE_CURRENT_SOURCE_DIR}/src/cpp"
    )
    target_compile_features(db_hotpath_native_tests PRIVATE cxx_std_20)
    target_compile_definitions(db_hotpath_native_tests PRIVATE
        NOMINMAX
        WIN32_LEAN_AND_MEAN
    )
    if(WIN32)
        target_link_libraries(db_hotpath_native_tests PRIVATE bcrypt)
    else()
        target_link_libraries(db_hotpath_native_tests PRIVATE OpenSSL::Crypto)
    endif()
    if(MSVC)
        target_compile_options(db_hotpath_native_tests PRIVATE
            /W4 /permissive- /utf-8 /Zc:__cplusplus
        )
    endif()
    add_test(NAME db_hotpath_native COMMAND db_hotpath_native_tests)
    set_tests_properties(db_hotpath_native PROPERTIES TIMEOUT 120)
endif()
