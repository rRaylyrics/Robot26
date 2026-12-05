cmake_minimum_required(VERSION 3.8)
project(system_monitor VERSION 1.0.0 LANGUAGES CXX)

# 导入第三方库环境变量
include("/opt/xr/3rd_party/cmake/env_setting.cmake")
env_setting()

# release用-O3优化，debug用-O0优化
if (CMAKE_BUILD_TYPE STREQUAL "Release")
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -O3 -g")
else()
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -O0 -g")
endif()

find_package(ament_cmake REQUIRED)
find_package(framework REQUIRED)
find_package(protocol REQUIRED)

# 导入各种3rd lib
# find_package(gflags REQUIRED)
find_package(Protobuf REQUIRED)
# find_package(trro_gateway REQUIRED)
# find_package(trro_controller REQUIRED)

# 编译protobuf文件
protobuf_generate_cpp_target(PROTO_SRCS PROTO_HDRS "${CMAKE_CURRENT_SOURCE_DIR}/src" "protobuf_generate")
include_directories(
    ${CMAKE_BINARY_DIR}/protobuf_generate
)
add_library(${PROJECT_NAME}_protobuf STATIC ${PROTO_SRCS} ${PROTO_HDRS})
target_link_libraries(${PROJECT_NAME}_protobuf PUBLIC
    ${Protobuf_LIBRARIES})

# proto编译头文件产物安装到install/include下，头文件会按照.proto存放的目录结构进行安装
install(
    DIRECTORY ${CMAKE_BINARY_DIR}/protobuf_generate/
    DESTINATION include
    FILES_MATCHING
    PATTERN "*.h"
)

# 编译项目本体
# include: app.h / config; include/component/hwinfo: hwinfo 组件内相对路径
include_directories(
    include
    include/component/hwinfo
    src
)

file(GLOB_RECURSE SRC_FILES "${CMAKE_CURRENT_SOURCE_DIR}/src/*.cpp")
list(REMOVE_ITEM SRC_FILES "${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp")
add_library(${PROJECT_NAME}_lib STATIC ${SRC_FILES})

# 注意ament_target_dependencies和target_link_libraries使用同样的scope，否则无法通过编译
ament_target_dependencies(${PROJECT_NAME}_lib PUBLIC
    framework
    protocol
)
target_link_libraries(${PROJECT_NAME}_lib PUBLIC
    ${gflags_LIBRARIES}
    ${PROJECT_NAME}_protobuf)

# 编译项目本体
add_executable(${PROJECT_NAME} "${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp")
target_link_libraries(${PROJECT_NAME} PUBLIC
    ${PROJECT_NAME}_lib
)
# 生成breakpad符号，用于产生详细的crash信息
generate_sym(${PROJECT_NAME})

# 编译单元测试
if (BUILD_TEST)
    enable_testing()
    if (EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/test)
        add_subdirectory(test)
    else()
        message(WARNING "BUILD_TEST=ON but ${CMAKE_CURRENT_SOURCE_DIR}/src/test is missing; skipping tests")
    endif()
endif()

# 安装头文件
install(
    DIRECTORY include/
    DESTINATION include/${PROJECT_NAME}
    FILES_MATCHING PATTERN "*.h"
)

# 安装库文件
install(
    TARGETS ${PROJECT_NAME}_lib ${PROJECT_NAME}_protobuf
    EXPORT export_${PROJECT_NAME}
    ARCHIVE DESTINATION lib
    LIBRARY DESTINATION lib
    RUNTIME DESTINATION bin
    INCLUDES DESTINATION include
)

# 将编译好的bin安装到lib下
install(
    TARGETS ${PROJECT_NAME}
    DESTINATION lib/${PROJECT_NAME}
)

# 将config install到install/lib下
install(DIRECTORY
    config
    DESTINATION lib/${PROJECT_NAME})

# 导出头文件路径，使其他包可以通过 #include "system_monitor/..." 引用
ament_export_include_directories(include)
ament_export_targets(export_${PROJECT_NAME} HAS_LIBRARY_TARGET)
ament_export_dependencies(framework protocol)

ament_package()
