/**
 * @brief Disk I/O Monitor Implementation
 * @details 基于 /proc/diskstats 差分计算白名单内块设备的读写速率与利用率
 */
#pragma once
#include <chrono>
#include <mutex>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor
{
/**
 * @brief 磁盘 I/O 监控器，通用 /proc/diskstats 实现
 * @note 线程安全：快照读写用 mutex 保护；白名单为空时不采样
 */
class DiskIoMonitor : public MonitorBase
{
   public:
    explicit DiskIoMonitor(const std::vector<std::string>& allow_devices = {}) : MonitorBase()
    {
        allow_devices_.insert(allow_devices.begin(), allow_devices.end());
    }
    ~DiskIoMonitor() override = default;

    bool Update() override;

    /**
     * @brief 获取磁盘 I/O 速率快照
     * @return 白名单内设备的读写速率与利用率
     */
    std::vector<DiskIoStat> GetDiskIoStats();

   private:
    /**
     * @brief 读取 /proc/diskstats 的原始计数(仅白名单设备)
     */
    std::unordered_map<std::string, DiskIoRawData> ReadDiskStats();

    /**
     * @brief 判断是否为需要跳过的虚拟设备(loop/ram/zram 等)
     */
    static bool IsVirtualDevice(const std::string& device);

    bool IsAllowedDevice(const std::string& device) const;

   private:
    std::unordered_set<std::string> allow_devices_;
    std::unordered_map<std::string, DiskIoRawData> prev_raw_;
    std::chrono::steady_clock::time_point prev_time_;
    bool has_prev_ = false;
    std::vector<DiskIoStat> stats_;
    std::mutex stats_mutex_;
};
}  // namespace system_monitor
