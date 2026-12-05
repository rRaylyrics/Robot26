#pragma once
#include <cstdint>
#include <mutex>
#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor
{
  /**
   * @brief ROM / 磁盘监控接口
   *        提供存储使用情况的查询接口，单位默认为 MiB。
   */
  class IROMMonitor : public MonitorBase
  {
   public:
    virtual ~IROMMonitor() = default;

    bool Update() override;

    /**
     * @brief 从磁盘中读取ROM信息
     * @return ROM信息
     */
    virtual ROMInfo ReadROMInfo() = 0;

    /**
     * @brief 获取ROM信息
     * @return ROM信息
     */
    ROMInfo GetROMInfo();

    /**
     * @brief 检查ROM是否过高
     * @return true 过高，false 正常
     */
    bool CheckROMHigh();

   protected:
    ROMInfo rom_info_; // ROM信息
    std::mutex rom_info_mutex_; // ROM信息互斥锁

  };
}  // namespace system_monitor
