#include <gtest/gtest.h>
#include "implementation/general_ram_monitor.h"

TEST(RAMMonitorTest, GetRAMInfo)
{
  system_monitor::GeneralRAMMonitor monitor;
  monitor.Update();
  system_monitor::RAMInfo info = monitor.GetRAMInfo();
  std::cout << "total: " << info.total_mb << "MB" << std::endl;
  std::cout << "used: " << info.used_mb << "MB" << std::endl;
  std::cout << std::endl;
}
