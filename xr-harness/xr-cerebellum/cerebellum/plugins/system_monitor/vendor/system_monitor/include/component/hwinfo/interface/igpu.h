#pragma once
#include <cstdint>
#include <mutex>
#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor
{
  /**
   * @brief GPU Monitor Interface
   *        提供GPU监控的查询接口，包括温度和占用率。
   */
  class IGPUMonitor : public MonitorBase
  {
   public:
    IGPUMonitor() : MonitorBase() { }
    virtual ~IGPUMonitor() = default;
    
    bool Update() override;
    
    /**
     * @brief 从文件中读取GPU信息
     * @return GPU信息
     */
    virtual GPUInfo ReadGPUInfo() = 0;

    /**
     * @brief 获取GPU信息
     * @return GPU信息
     */
    GPUInfo GetGPUInfo();

    protected:
     GPUInfo gpu_info_; // GPU信息
     std::mutex gpu_info_mutex_; // GPU信息互斥锁
  };
}  // namespace system_monitor

