#pragma once
#include <cstdint>
#include <vector>
#include <mutex>
#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor
{
  /**
   * @brief RAM Monitor Interface
   *        提供内存使用情况的查询接口，单位默认为 MiB。
   */
  class IRAMMonitor: public MonitorBase
  {
   public:
    virtual ~IRAMMonitor() = default;

    bool Update() override;

    /**
     * @brief 从文件中读取RAM信息
     * @return RAM信息
     */
     virtual RAMInfo ReadRAMInfo() = 0;

    /**
     * @brief 获取RAM信息
     * @return RAM信息
     */
    RAMInfo GetRAMInfo();

    /**
     * @brief 检查RAM是否过高
     * @return true 过高，false 正常
     */
    bool CheckRAMHigh();


    protected:
      RAMInfo ram_info_; // RAM信息
      std::mutex ram_info_mutex_; // RAM信息互斥锁
  };
}  // namespace system_monitor
