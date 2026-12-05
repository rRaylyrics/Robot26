/**
 * @brief X86 CPU Monitor Implementation
 * @author Marcus Wu
 * @date 2025-12-02
 */
#pragma once
#include <cstdint>
#include <mutex>
#include <string>
#include <vector>

#include "interface/icpu.h"

namespace system_monitor {

/**
 * @brief X86 CPU监控器实现类
 * 基于/proc/stat文件监控x86架构CPU
 */
class X86CPUMonitor : public ICPUMonitor
{
   public:
    X86CPUMonitor(uint8_t pub_rate, uint8_t sampling_rate);
    ~X86CPUMonitor() = default;

    /**
     * @brief 获取CPU温度
     * @return CPU温度（摄氏度），失败返回-1.0f
     */
    float ReadTemperature() override;

   private:
    /**
     * @brief 查找CPU hwmon路径
     * @return CPU hwmon路径
     */
    static std::string FindCPUHwmonPath();

    /**
     * @brief 检查hwmon设备是否是CPU传感器
     * @param hwmon_name hwmon设备名称
     * @return 是否是CPU传感器
     */
    static bool IsCPUSensor(const std::string& hwmon_name);
};
}  // namespace system_monitor
