#include "implementation/nvme_disk_health_monitor.h"

#include <unistd.h>

#include <gtest/gtest.h>

namespace system_monitor
{
namespace
{

TEST(NvmeDiskHealthMonitorTest, ExtractNvmeControllerNameFromNamespaceDevice)
{
    EXPECT_EQ(NvmeDiskHealthMonitor::ExtractNvmeControllerName("nvme0n1"), "nvme0");
    EXPECT_EQ(NvmeDiskHealthMonitor::ExtractNvmeControllerName("nvme1n2"), "nvme1");
    EXPECT_EQ(NvmeDiskHealthMonitor::ExtractNvmeControllerName("nvme0"), "nvme0");
    EXPECT_EQ(NvmeDiskHealthMonitor::ExtractNvmeControllerName("sda"), "");
}

TEST(NvmeDiskHealthMonitorTest, BuildControllerListDeduplicatesNamespaces)
{
    const auto controllers =
        NvmeDiskHealthMonitor::BuildControllerList({"sda", "nvme0n1", "nvme0n2", "nvme1n1"});
    ASSERT_EQ(controllers.size(), 2u);
    EXPECT_EQ(controllers[0], "nvme0");
    EXPECT_EQ(controllers[1], "nvme1");
}

TEST(NvmeDiskHealthMonitorTest, UpdateReadsSmartLogWhenDevicePresent)
{
    NvmeDiskHealthMonitor monitor({"nvme0n1"});
    if (access("/dev/nvme0", R_OK) != 0)
    {
        GTEST_SKIP() << "/dev/nvme0 not readable in test environment";
    }

    ASSERT_TRUE(monitor.Update());
    const auto infos = monitor.GetHealthInfos();
    ASSERT_EQ(infos.size(), 1u);
    EXPECT_EQ(infos[0].controller, "nvme0");
    if (infos[0].valid)
    {
        EXPECT_GE(infos[0].available_spare_percent, 0u);
        EXPECT_LE(infos[0].available_spare_percent, 100u);
    }
}

}  // namespace
}  // namespace system_monitor
