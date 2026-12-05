file(GLOB_RECURSE TEST_SRCS "*.cpp")

find_package(ament_cmake_gtest REQUIRED)
find_package(ament_cmake_gmock REQUIRED)

ament_add_gmock(${PROJECT_NAME}_test test_main.cpp ${TEST_SRCS})
target_include_directories(${PROJECT_NAME}_test PUBLIC
    ${PROJECT_SOURCE_DIR}/include
    ${PROJECT_SOURCE_DIR}/include/component/hwinfo
    ${CMAKE_BINARY_DIR}/test)
target_link_libraries(${PROJECT_NAME}_test ${PROJECT_NAME}_lib)
