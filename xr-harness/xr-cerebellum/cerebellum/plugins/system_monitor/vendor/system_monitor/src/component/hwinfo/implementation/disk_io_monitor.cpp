/**
 * @brief Disk I/O Monitor Implementation
 */
#include "implementation/disk_io_monitor.h"

#include <fstream>
#include <sstream>

namespace system_monitor
{
namespace
{
// /proc/diskstats 扇区固定按 512 字节统计
constexpr uint64_t kSectorSize = 512;
}  // namespace

bool DiskIoMonitor::IsVirtualDevice(const std::string& device)
{
    static const char* kPrefixes[] = {"loop", "ram", "zram", "fd", "sr", "dm-"};
    for (const char* prefix : kPrefixes)
    {
        if (device.compare(0, std::string(prefix).size(), prefix) == 0)
        {
            return true;
        }
    }
    return false;
}

bool DiskIoMonitor::IsAllowedDevice(const std::string& device) const
{
    return allow_devices_.find(device) != allow_devices_.end();
}

std::unordered_map<std::string, DiskIoRawData> DiskIoMonitor::ReadDiskStats()
{
    std::unordered_map<std::string, DiskIoRawData> result;
    std::ifstream diskstats("/proc/diskstats");
    if (!diskstats.is_open())
    {
        return result;
    }

    std::string line;
    while (std::getline(diskstats, line))
    {
        std::istringstream iss(line);
        uint64_t major = 0;
        uint64_t minor = 0;
        std::string device;
        uint64_t reads_completed = 0;
        uint64_t reads_merged = 0;
        uint64_t sectors_read = 0;
        uint64_t ms_reading = 0;
        uint64_t writes_completed = 0;
        uint64_t writes_merged = 0;
        uint64_t sectors_written = 0;
        uint64_t ms_writing = 0;
        uint64_t ios_in_progress = 0;
        uint64_t io_ticks_ms = 0;

        if (!(iss >> major >> minor >> device >> reads_completed >> reads_merged >> sectors_read >> ms_reading >>
              writes_completed >> writes_merged >> sectors_written >> ms_writing >> ios_in_progress >> io_ticks_ms))
        {
            continue;
        }

        if (!IsAllowedDevice(device) || IsVirtualDevice(device))
        {
            continue;
        }

        DiskIoRawData raw;
        raw.device = device;
        raw.read_sectors = sectors_read;
        raw.write_sectors = sectors_written;
        raw.io_ticks_ms = io_ticks_ms;
        result[device] = raw;
    }
    return result;
}

bool DiskIoMonitor::Update()
{
    if (allow_devices_.empty())
    {
        std::lock_guard<std::mutex> lock(stats_mutex_);
        stats_.clear();
        has_prev_ = false;
        return true;
    }

    auto now = std::chrono::steady_clock::now();
    std::unordered_map<std::string, DiskIoRawData> current = ReadDiskStats();

    if (!has_prev_)
    {
        prev_raw_ = std::move(current);
        prev_time_ = now;
        has_prev_ = true;
        return true;
    }

    double interval_sec = std::chrono::duration_cast<std::chrono::duration<double>>(now - prev_time_).count();
    if (interval_sec <= 0.0)
    {
        return false;
    }

    std::vector<DiskIoStat> stats;
    stats.reserve(current.size());
    for (const auto& [device, curr] : current)
    {
        auto prev_it = prev_raw_.find(device);
        if (prev_it == prev_raw_.end())
        {
            continue;  // 新出现的设备，等下一周期再算差分
        }
        const DiskIoRawData& prev = prev_it->second;

        DiskIoStat stat;
        stat.device = device;
        stat.read_bytes_per_sec =
            static_cast<float>((curr.read_sectors - prev.read_sectors) * kSectorSize) / static_cast<float>(interval_sec);
        stat.write_bytes_per_sec = static_cast<float>((curr.write_sectors - prev.write_sectors) * kSectorSize) /
                                   static_cast<float>(interval_sec);

        double io_ticks_delta_ms = static_cast<double>(curr.io_ticks_ms - prev.io_ticks_ms);
        double util = io_ticks_delta_ms / (interval_sec * 1000.0) * 100.0;
        if (util > 100.0)
        {
            util = 100.0;
        }
        if (util < 0.0)
        {
            util = 0.0;
        }
        stat.io_util_percent = static_cast<float>(util);
        stats.push_back(std::move(stat));
    }

    prev_raw_ = std::move(current);
    prev_time_ = now;

    {
        std::lock_guard<std::mutex> lock(stats_mutex_);
        stats_ = std::move(stats);
    }
    return true;
}

std::vector<DiskIoStat> DiskIoMonitor::GetDiskIoStats()
{
    std::lock_guard<std::mutex> lock(stats_mutex_);
    return stats_;
}
}  // namespace system_monitor
