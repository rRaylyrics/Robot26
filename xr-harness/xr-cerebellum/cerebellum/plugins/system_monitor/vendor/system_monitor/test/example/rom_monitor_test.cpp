#include <gtest/gtest.h>
#include "implementation/general_rom_monitor.h"

TEST(ROMMonitorTest, GetROMInfo)
{
  system_monitor::GeneralROMMonitor monitor;
  monitor.Update();
  system_monitor::ROMInfo info = monitor.GetROMInfo();
  std::cout << "total: " << info.total_mb << "MB" << std::endl;
  std::cout << "used: " << info.used_mb << "MB" << std::endl;
  std::cout << std::endl;
}
