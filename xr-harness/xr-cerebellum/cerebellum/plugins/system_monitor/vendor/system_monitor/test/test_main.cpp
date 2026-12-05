/**
 * @brief GTest main entry point for system_monitor tests
 * @author Marcus Wu
 * @date 2025-12-02
 */

#include <gtest/gtest.h>

int main(int argc, char** argv)
{
    // 初始化 Google Test 框架
    ::testing::InitGoogleTest(&argc, argv);

    // 运行所有测试用例
    return RUN_ALL_TESTS();
}
