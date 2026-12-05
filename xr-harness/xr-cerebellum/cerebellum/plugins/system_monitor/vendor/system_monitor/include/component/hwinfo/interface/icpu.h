/**
 * @brief CPU Monitor Interface (Pure Virtual Base Class)
 * @author Marcus Wu
 * @date 2025-12-02
 */
#pragma once
#include <cstdint>
#include <memory>
#include <mutex>
#include <vector>

#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor {
/**
 * @note: https://man7.org/linux/man-pages/man5/proc_stat.5.html
 */

/**
 * @brief CPU Monitor抽象接口类
 * 定义CPU监控的统一接口，具体实现由子类完成
 * @note 希望这个类是线程安全的，所有方法都是线程安全的。
 */
class ICPUMonitor : public MonitorBase
{
   public:
    ICPUMonitor() : MonitorBase() { }
    virtual ~ICPUMonitor() = default;

    bool Update() override;
    
    /**
     * @brief 计算CPU核心温度
     * @return CPU核心温度
     */
    virtual float ReadTemperature() = 0;

    /**
     * @brief 获取CPU信息
     * @return CPU信息
     */
    CPUInfo GetCPUInfo();

    /**
     * @brief 检查全核平均 CPU 使用率是否过高
     * @return true 过高，false 正常
     */
    bool CheckCPUHigh();

    /**
     * @brief 检查 CPU 温度是否过高
     * @return true 过高，false 正常或温度不可用
     */
    bool CheckTemperatureHigh();

   protected:
    /**
     * @brief 计算CPU使用率
     * @param prev 前一次CPU使用率数据
     * @param curr 当前CPU使用率数据
     * @return CPU使用率
     */
    float CalculateCPUUsage(const CPULoadRawData& prev, const CPULoadRawData& curr);

    /**
     * @brief 获取CPU核心负载数据
     * @param core_id CPU核心ID
     * @return CPU核心负载数据
     */
    std::vector<CPULoadRawData> ReadProcStat2CPULoadRawDataList();

    /**
     * @brief 设置CPU核心数
     * @return 是否成功
     */
    bool SetCPUCount();

    /**
     * @brief 读取每核当前频率(MHz)
     * @details 优先读取 /sys/devices/system/cpu/cpuN/cpufreq/scaling_cur_freq，
     *          不可用时回退 /proc/cpuinfo 的 "cpu MHz"
     * @return 每核频率列表(MHz)
     */
    std::vector<float> ReadCoreFrequencies();

   protected:
    CPUInfo cpu_info_; // CPU核心信息
    std::vector<CPULoadRawData> prev_cpu_stats_;  // 前一次CPU核心负载原始数据
    // 用于保护cpu_info_的线程安全, 用于保护 cpu_info_ 和 prev_cpu_stats_;
    std::mutex cpu_info_mutex_;
    uint16_t cpu_count_ = 0;  // CPU核心数量

};
}  // namespace system_monitor
