/**
 * @brief CPU Monitor Test
 * @author Marcus Wu
 * @date 2025-12-09
 */
#include <chrono>
#include <iomanip>
#include <iostream>
#include <memory>
#include <thread>

#include <gtest/gtest.h>

#include "implementation/x86_cpu_monitor.h"
#include "interface/icpu.h"

class CpuMonitorTest : public ::testing::Test
{
   protected:
    void SetUp() override { cpu_monitor_ = std::make_unique<system_monitor::X86CPUMonitor>(1, 1); }

    std::unique_ptr<system_monitor::X86CPUMonitor> cpu_monitor_;
};

TEST_F(CpuMonitorTest, GetCPUInfo)
{
    ASSERT_NE(cpu_monitor_, nullptr);
    cpu_monitor_->Update();
    std::this_thread::sleep_for(std::chrono::seconds(1));
    cpu_monitor_->Update();
    system_monitor::CPUInfo info = cpu_monitor_->GetCPUInfo();
    EXPECT_GT(info.core_count, 0);
    std::cout << "cpu_count: " << static_cast<int>(info.core_count) << std::endl;
    std::cout << "total_core_usage_percent: " << info.total_core_usage_percent << "%" << std::endl;
    std::cout << "core_usage_percent_list: ";
    for (const auto& usage : info.core_usage_percent_list)
    {
        std::cout << usage << " ";
    }
    std::cout << std::endl;
    std::cout<< "temperature: " << info.core_temp_celsius << "℃" << std::endl;
    std::cout << std::endl;
}

