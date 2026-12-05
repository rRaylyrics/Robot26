/**
 * @brief X86 CPU Monitor Implementation
 * @author Marcus Wu
 * @date 2025-12-09
 */
#include "implementation/x86_cpu_monitor.h"
#include <algorithm>
#include <fstream>
#include <limits>
#include <sstream>
#include <string>
#include <thread>

namespace system_monitor {
X86CPUMonitor::X86CPUMonitor(uint8_t pub_rate, uint8_t sampling_rate) : ICPUMonitor()
{
    (void)sampling_rate;

    // 先拿到cpu数
    if (!SetCPUCount())
    {
        cpu_count_ = 0;
        throw std::runtime_error("Failed to set CPU count");
    }

    prev_cpu_stats_.assign(cpu_count_, CPULoadRawData{});

    // 先采样一次，确保数据正确
    Update();
}

// 检查hwmon设备是否是CPU温度传感器
bool X86CPUMonitor::IsCPUSensor(const std::string& hwmon_name)
{
    std::string name_lower = hwmon_name;
    std::transform(name_lower.begin(), name_lower.end(), name_lower.begin(), ::tolower);

    return (name_lower.find("k10temp") != std::string::npos || name_lower.find("coretemp") != std::string::npos ||
            name_lower.find("x86_pkg_temp") != std::string::npos || name_lower.find("cpu") != std::string::npos);
}

std::string X86CPUMonitor::FindCPUHwmonPath()
{
    for (int hwmon = 0; hwmon < 20; ++hwmon)  // 最多读取20个hwmon设备，一般不会超过20
    {
        std::ostringstream name_path;
        name_path << "/sys/class/hwmon/hwmon" << hwmon << "/name";
        std::ifstream name_file(name_path.str());

        if (!name_file.is_open())
        {
            continue;
        }

        std::string hwmon_name;
        if (!std::getline(name_file, hwmon_name) || !IsCPUSensor(hwmon_name))
        {
            continue;
        }

        return "/sys/class/hwmon/hwmon" + std::to_string(hwmon);
    }

    return std::string();
}

float X86CPUMonitor::ReadTemperature()
{
    std::string hwmon_temp_file_path = FindCPUHwmonPath() + "/temp1_input";
    std::ifstream temp_file(hwmon_temp_file_path);
    if (!temp_file.is_open())
    {
        return -1.0f;
    }

    std::string line;
    if (!std::getline(temp_file, line))
    {
        return -1.0f;
    }

    try
    {
        int temp_millic = std::stoi(line);
        float temp_celsius = static_cast<float>(temp_millic) / 1000.0f;  // 转换为摄氏度
        return temp_celsius;
    }
    catch (...)
    {
        return -1.0f;
    }
}

}  // namespace system_monitor
