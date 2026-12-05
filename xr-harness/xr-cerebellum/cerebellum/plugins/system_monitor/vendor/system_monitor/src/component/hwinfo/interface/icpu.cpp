/**
 * @brief CPU Monitor Implementation
 * @author Marcus Wu
 * @date 2025-12-09
 */
#include "interface/icpu.h"
#include "config/system_monitor_config_singleton.h"
#include <vector>
#include <fstream>
#include <limits>
#include <numeric>
#include <sstream>
#include <string>
#include <thread>

namespace system_monitor {
namespace {
constexpr float kDefaultCPUHighThresholdPercent = 90.0f;
constexpr float kDefaultTemperatureHighThresholdCelsius = 85.0f;

float GetCPUHighThresholdPercent()
{
    const auto& config = SystemMonitorConfigSingleton::GetInstance().GetConfig();
    if (config.has_monitor_config() && config.monitor_config().has_cpu_high_threshold_percent())
    {
        return config.monitor_config().cpu_high_threshold_percent();
    }
    return kDefaultCPUHighThresholdPercent;
}

float GetTemperatureHighThresholdCelsius()
{
    const auto& config = SystemMonitorConfigSingleton::GetInstance().GetConfig();
    if (config.has_monitor_config() && config.monitor_config().has_cpu_temperature_high_threshold_celsius())
    {
        return config.monitor_config().cpu_temperature_high_threshold_celsius();
    }
    return kDefaultTemperatureHighThresholdCelsius;
}
}  // namespace

std::vector<CPULoadRawData> ICPUMonitor::ReadProcStat2CPULoadRawDataList()
{
    std::vector<CPULoadRawData> stats(cpu_count_);
    // 打开cpu状态文件
    std::ifstream stat_file("/proc/stat");
    if (!stat_file.is_open())
    {
        return stats;
    }
    // 获取cpu 运行时钟信息
    std::string line;
    uint8_t cpu_index = 0;
    while (std::getline(stat_file, line) && cpu_index < cpu_count_)
    {
        if (line.length() <= 3 || line.compare(0, 3, "cpu") != 0 || line[3] == ' ')
        {
            continue;
        }
        if (line[3] < '0' || line[3] > '9')
        {
            continue;
        }

        std::istringstream iss(line);
        std::string cpu_label;
        if (!(iss >> cpu_label) || cpu_label.length() < 4 || cpu_label.compare(0, 3, "cpu") != 0)
        {
            continue;
        }

        // 获取cpu编号
        unsigned int cpu_num = 0;
        try
        {
            cpu_num = std::stoul(cpu_label.substr(3));
        }
        catch (...)
        {
            continue;
        }

        if (cpu_num >= cpu_count_ || cpu_num >= stats.size())
        {
            continue;
        }

        uint64_t user = 0, nice = 0, system = 0, idle = 0, iowait = 0;
        uint64_t irq = 0, softirq = 0, steal = 0, guest = 0, guest_nice = 0;

        if (!(iss >> user >> nice >> system >> idle >> iowait >> irq >> softirq >> steal))
        {
            continue;
        }

        iss >> guest >> guest_nice;

        stats[cpu_num] = {user, nice, system, idle, iowait, irq, softirq, steal, guest, guest_nice, 0};
        stats[cpu_num].total = user + nice + system + idle + iowait + irq + softirq + steal;
        ++cpu_index;
    }

    return stats;
}

bool ICPUMonitor::Update()
{
    std::vector<float> cpu_usages;

    std::vector<CPULoadRawData> cpu_data_list = ReadProcStat2CPULoadRawDataList();
    if (cpu_data_list.size() != cpu_count_)
    {
        return false;
    }

    // 计算CPU使用率
    for (size_t i = 0; i < cpu_data_list.size() && i < prev_cpu_stats_.size(); ++i)
    {
        cpu_usages.push_back(CalculateCPUUsage(prev_cpu_stats_[i], cpu_data_list[i]));
    }
    prev_cpu_stats_ = cpu_data_list;

    std::vector<float> core_freqs = ReadCoreFrequencies();

    {
        std::lock_guard<std::mutex> lock(cpu_info_mutex_);
        cpu_info_.core_count = cpu_count_;
        cpu_info_.core_temp_celsius = ReadTemperature();
        cpu_info_.total_core_usage_percent = std::accumulate(cpu_usages.begin(), cpu_usages.end(), 0.0f);
        cpu_info_.core_usage_percent_list = std::move(cpu_usages);
        cpu_info_.core_freq_mhz = std::move(core_freqs);
    }

    return true;
}

std::vector<float> ICPUMonitor::ReadCoreFrequencies()
{
    std::vector<float> freqs;
    freqs.reserve(cpu_count_);

    // 优先从 sysfs 读取每核 scaling_cur_freq(单位 kHz)
    bool sysfs_ok = true;
    for (uint16_t core = 0; core < cpu_count_; ++core)
    {
        std::ostringstream freq_path;
        freq_path << "/sys/devices/system/cpu/cpu" << core << "/cpufreq/scaling_cur_freq";
        std::ifstream freq_file(freq_path.str());
        if (!freq_file.is_open())
        {
            sysfs_ok = false;
            break;
        }
        uint64_t freq_khz = 0;
        if (!(freq_file >> freq_khz))
        {
            sysfs_ok = false;
            break;
        }
        freqs.push_back(static_cast<float>(freq_khz) / 1000.0f);  // kHz -> MHz
    }

    if (sysfs_ok && freqs.size() == cpu_count_)
    {
        return freqs;
    }

    // 回退：从 /proc/cpuinfo 读取 "cpu MHz"
    freqs.clear();
    std::ifstream cpuinfo("/proc/cpuinfo");
    if (!cpuinfo.is_open())
    {
        return freqs;
    }
    std::string line;
    while (std::getline(cpuinfo, line))
    {
        if (line.compare(0, 7, "cpu MHz") != 0)
        {
            continue;
        }
        std::size_t colon = line.find(':');
        if (colon == std::string::npos)
        {
            continue;
        }
        try
        {
            freqs.push_back(std::stof(line.substr(colon + 1)));
        }
        catch (...)
        {
            // 忽略解析失败的行
        }
    }
    return freqs;
}

float ICPUMonitor::CalculateCPUUsage(const CPULoadRawData& prev, const CPULoadRawData& curr)
{
    uint64_t total_diff = curr.total - prev.total;
    uint64_t idle_diff = (curr.idle + curr.iowait) - (prev.idle + prev.iowait);

    if (total_diff == 0)
    {
        return 0.0f;
    }

    // 100.0f 为 百分比，转换为百分比
    float usage_percent = static_cast<float>(total_diff - idle_diff) * 100.0f / static_cast<float>(total_diff);
    if (usage_percent > 100.0f)
    {
        usage_percent = 100.0f;
    }

    // 保留一位小数
    return static_cast<float>(static_cast<int>(usage_percent * 10.0f + 0.5f)) / 10.0f;
}

bool ICPUMonitor::SetCPUCount()
{
    unsigned int count = std::thread::hardware_concurrency();
    if (count == 0)
    {
        return false;
    }

    if (count <= std::numeric_limits<uint16_t>::max())
    {
        cpu_count_ = static_cast<uint16_t>(count);
    }
    else
    {
        cpu_count_ = std::numeric_limits<uint16_t>::max();
    }
    return true;
}

CPUInfo ICPUMonitor::GetCPUInfo()
{
    std::lock_guard<std::mutex> lock(cpu_info_mutex_);
    return cpu_info_;
}

bool ICPUMonitor::CheckCPUHigh()
{
    std::lock_guard<std::mutex> lock(cpu_info_mutex_);
    if (cpu_info_.core_count == 0)
    {
        return false;
    }
    const float avg_usage =
        cpu_info_.total_core_usage_percent / static_cast<float>(cpu_info_.core_count);
    return avg_usage > GetCPUHighThresholdPercent();
}

bool ICPUMonitor::CheckTemperatureHigh()
{
    std::lock_guard<std::mutex> lock(cpu_info_mutex_);
    if (cpu_info_.core_temp_celsius < 0.0f)
    {
        return false;
    }
    return cpu_info_.core_temp_celsius > GetTemperatureHighThresholdCelsius();
}

}  // namespace system_monitor
