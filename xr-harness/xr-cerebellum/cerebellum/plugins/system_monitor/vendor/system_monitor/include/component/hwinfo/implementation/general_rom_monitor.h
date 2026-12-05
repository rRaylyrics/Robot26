#pragma once
#include <cstdint>
#include <string>

#include "interface/irom.h"

namespace system_monitor
{
  /**
   * @brief 通用 ROM/磁盘 监控器实现，基于 statvfs 获取数据
   */
  class GeneralROMMonitor : public IROMMonitor
  {
   public:
    explicit GeneralROMMonitor(const std::string& path = "/") : path_(path) {}
    ~GeneralROMMonitor() override = default;

    ROMInfo ReadROMInfo() override;
    ROMInfo GetROMInfo();

   private:
    std::string path_;
  };
}  // namespace system_monitor
