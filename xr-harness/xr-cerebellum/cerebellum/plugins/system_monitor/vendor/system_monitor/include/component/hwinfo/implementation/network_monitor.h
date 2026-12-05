/**
 * @brief Network Monitor Implementation
 * @details 基于 /proc/net/dev 差分计算白名单网卡带宽与丢包，
 *          基于 /proc/net/{tcp,tcp6,udp,udp6} 统计连接数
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
 * @brief 网络监控器，通用 Linux /proc 实现
 * @note 线程安全：快照读写用 mutex 保护；白名单为空时不采样 network_io
 */
class NetworkMonitor : public MonitorBase
{
   public:
    explicit NetworkMonitor(const std::vector<std::string>& allow_interfaces = {}) : MonitorBase()
    {
        allow_interfaces_.insert(allow_interfaces.begin(), allow_interfaces.end());
    }
    ~NetworkMonitor() override = default;

    bool Update() override;

    /**
     * @brief 获取网卡速率/丢包快照
     */
    std::vector<NetIoStat> GetNetIoStats();

    /**
     * @brief 获取 TCP/UDP 连接数快照
     */
    NetConnectionCount GetConnectionCount();

   private:
    /**
     * @brief 读取 /proc/net/dev 的原始计数(仅白名单网卡)
     */
    std::unordered_map<std::string, NetIoRawData> ReadNetDev();

    /**
     * @brief 统计一个 /proc/net/* 文件的连接条目数(去掉表头)
     */
    static uint32_t CountConnections(const std::string& path);

    bool IsAllowedInterface(const std::string& iface) const;

   private:
    std::unordered_set<std::string> allow_interfaces_;
    std::unordered_map<std::string, NetIoRawData> prev_raw_;
    std::chrono::steady_clock::time_point prev_time_;
    bool has_prev_ = false;
    std::vector<NetIoStat> stats_;
    NetConnectionCount conn_count_{0, 0};
    std::mutex stats_mutex_;
};
}  // namespace system_monitor
