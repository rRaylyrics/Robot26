#pragma once
#include <cstdint>

#include "interface/iram.h"

namespace system_monitor
{
  /**
   * @brief 通用 RAM 监控器实现，基于 /proc/meminfo 获取数据
   */
  class GeneralRAMMonitor : public IRAMMonitor
  {
   public:
    GeneralRAMMonitor() = default;
    ~GeneralRAMMonitor() override = default;

    RAMInfo ReadRAMInfo() override;
    RAMInfo GetRAMInfo();

  };
}  // namespace system_monitor
