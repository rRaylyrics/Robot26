/**
 * @brief Network Monitor Implementation
 */
#include "implementation/network_monitor.h"

#include <fstream>
#include <sstream>

namespace system_monitor
{
uint32_t NetworkMonitor::CountConnections(const std::string& path)
{
    std::ifstream file(path);
    if (!file.is_open())
    {
        return 0;
    }
    uint32_t count = 0;
    std::string line;
    bool first = true;
    while (std::getline(file, line))
    {
        if (first)
        {
            first = false;  // 跳过表头
            continue;
        }
        if (!line.empty())
        {
            ++count;
        }
    }
    return count;
}

bool NetworkMonitor::IsAllowedInterface(const std::string& iface) const
{
    return allow_interfaces_.find(iface) != allow_interfaces_.end();
}

std::unordered_map<std::string, NetIoRawData> NetworkMonitor::ReadNetDev()
{
    std::unordered_map<std::string, NetIoRawData> result;
    std::ifstream netdev("/proc/net/dev");
    if (!netdev.is_open())
    {
        return result;
    }

    std::string line;
    while (std::getline(netdev, line))
    {
        std::size_t colon = line.find(':');
        if (colon == std::string::npos)
        {
            continue;  // 跳过两行表头
        }

        std::string iface = line.substr(0, colon);
        std::size_t start = iface.find_first_not_of(" \t");
        std::size_t end = iface.find_last_not_of(" \t");
        if (start == std::string::npos)
        {
            continue;
        }
        iface = iface.substr(start, end - start + 1);

        if (!IsAllowedInterface(iface))
        {
            continue;
        }

        std::istringstream iss(line.substr(colon + 1));
        uint64_t rx_bytes = 0, rx_packets = 0, rx_errs = 0, rx_drop = 0, rx_fifo = 0, rx_frame = 0, rx_compressed = 0,
                 rx_multicast = 0;
        uint64_t tx_bytes = 0, tx_packets = 0, tx_errs = 0, tx_drop = 0;

        if (!(iss >> rx_bytes >> rx_packets >> rx_errs >> rx_drop >> rx_fifo >> rx_frame >> rx_compressed >>
              rx_multicast >> tx_bytes >> tx_packets >> tx_errs >> tx_drop))
        {
            continue;
        }

        NetIoRawData raw;
        raw.interface = iface;
        raw.rx_bytes = rx_bytes;
        raw.tx_bytes = tx_bytes;
        raw.rx_dropped = rx_drop;
        raw.tx_dropped = tx_drop;
        raw.rx_errors = rx_errs;
        raw.tx_errors = tx_errs;
        result[iface] = raw;
    }
    return result;
}

bool NetworkMonitor::Update()
{
    auto now = std::chrono::steady_clock::now();

    NetConnectionCount conn;
    conn.tcp = CountConnections("/proc/net/tcp") + CountConnections("/proc/net/tcp6");
    conn.udp = CountConnections("/proc/net/udp") + CountConnections("/proc/net/udp6");

    if (allow_interfaces_.empty())
    {
        std::lock_guard<std::mutex> lock(stats_mutex_);
        stats_.clear();
        conn_count_ = conn;
        has_prev_ = false;
        return true;
    }

    std::unordered_map<std::string, NetIoRawData> current = ReadNetDev();

    if (!has_prev_)
    {
        prev_raw_ = std::move(current);
        prev_time_ = now;
        has_prev_ = true;
        std::lock_guard<std::mutex> lock(stats_mutex_);
        conn_count_ = conn;
        return true;
    }

    double interval_sec = std::chrono::duration_cast<std::chrono::duration<double>>(now - prev_time_).count();
    if (interval_sec <= 0.0)
    {
        return false;
    }

    std::vector<NetIoStat> stats;
    stats.reserve(current.size());
    for (const auto& [iface, curr] : current)
    {
        auto prev_it = prev_raw_.find(iface);
        if (prev_it == prev_raw_.end())
        {
            continue;
        }
        const NetIoRawData& prev = prev_it->second;

        NetIoStat stat;
        stat.interface = iface;
        stat.rx_bytes_per_sec =
            static_cast<float>(curr.rx_bytes - prev.rx_bytes) / static_cast<float>(interval_sec);
        stat.tx_bytes_per_sec =
            static_cast<float>(curr.tx_bytes - prev.tx_bytes) / static_cast<float>(interval_sec);
        stat.rx_dropped = curr.rx_dropped - prev.rx_dropped;
        stat.tx_dropped = curr.tx_dropped - prev.tx_dropped;
        stat.rx_errors = curr.rx_errors - prev.rx_errors;
        stat.tx_errors = curr.tx_errors - prev.tx_errors;
        stats.push_back(std::move(stat));
    }

    prev_raw_ = std::move(current);
    prev_time_ = now;

    {
        std::lock_guard<std::mutex> lock(stats_mutex_);
        stats_ = std::move(stats);
        conn_count_ = conn;
    }
    return true;
}

std::vector<NetIoStat> NetworkMonitor::GetNetIoStats()
{
    std::lock_guard<std::mutex> lock(stats_mutex_);
    return stats_;
}

NetConnectionCount NetworkMonitor::GetConnectionCount()
{
    std::lock_guard<std::mutex> lock(stats_mutex_);
    return conn_count_;
}
}  // namespace system_monitor
