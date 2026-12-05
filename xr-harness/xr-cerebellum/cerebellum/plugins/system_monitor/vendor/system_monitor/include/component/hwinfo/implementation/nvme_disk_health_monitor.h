/**
 * @brief NVMe Disk Health Monitor
 * @details 基于 libnvme 读取 SMART/Health Log，周期性输出磁盘健康日志
 */
#pragma once

#include <mutex>
#include <string>
#include <unordered_set>
#include <vector>

#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor
{
/**
 * @brief NVMe 磁盘健康监控器
 * @note 通过 /dev/nvmeX 读取 SMART Log；白名单为空时自动发现 /sys/class/nvme 下全部控制器
 */
class NvmeDiskHealthMonitor : public MonitorBase
{
   public:
    explicit NvmeDiskHealthMonitor(const std::vector<std::string>& disk_devices = {});
    ~NvmeDiskHealthMonitor() override = default;

    bool Update() override;

    std::vector<NvmeDiskHealthInfo> GetHealthInfos() const;

    /** @brief 按优先级分段输出 NVMe 健康日志 */
    void LogHealthReport() const;

    static std::string ExtractNvmeControllerName(const std::string& device);
    static std::vector<std::string> BuildControllerList(const std::vector<std::string>& disk_devices);

   private:
    static std::vector<std::string> DiscoverNvmeControllers();

    NvmeDiskHealthInfo ReadControllerHealth(const std::string& controller) const;

   private:
    std::unordered_set<std::string> controllers_;
    std::vector<NvmeDiskHealthInfo> health_infos_;
    mutable std::mutex mutex_;
};

}  // namespace system_monitor
