#pragma once
#include <cstdint>
#include <string>
#include <vector>

namespace system_monitor
{
    struct CPULoadRawData
    {
        uint64_t user;
        uint64_t nice;
        uint64_t system;
        uint64_t idle;
        uint64_t iowait;
        uint64_t irq;
        uint64_t softirq;
        uint64_t steal;
        uint64_t guest;
        uint64_t guest_nice;
        uint64_t total;
    };

    struct CPUInfo
    {
        uint16_t core_count; // 核心数量
        float core_temp_celsius; // 单位：℃
        float total_core_usage_percent; // 单位：%,所有核心使用率之和
        std::vector<float> core_usage_percent_list; // 核心使用率列表
        std::vector<float> core_freq_mhz; // 每核当前频率，单位：MHz
    };

    struct RAMInfo
    {
        uint64_t total_mb; // 单位：MB
        uint64_t used_mb; // 单位：MB
    };

    struct GPUInfo
    {
        float gpu_temp_celsius; // 单位：℃
        float gpu_usage_percent; // 单位：%
    };

    struct ROMInfo
    {
        uint64_t total_mb; // 单位：MB
        uint64_t used_mb; // 单位：MB
    };

    // /proc/diskstats 单设备原始计数
    struct DiskIoRawData
    {
        std::string device;
        uint64_t read_sectors; // 累计读扇区数
        uint64_t write_sectors; // 累计写扇区数
        uint64_t io_ticks_ms; // 设备处于 I/O 状态的累计毫秒数
    };

    // 单设备 I/O 速率快照
    struct DiskIoStat
    {
        std::string device;
        float read_bytes_per_sec;
        float write_bytes_per_sec;
        float io_util_percent; // 基于 io_ticks 差分的设备繁忙占比
    };

    // NVMe SMART / Health 快照（Log Identifier 02h）
    struct NvmeDiskHealthInfo
    {
        std::string controller;                       // 如 nvme0
        std::string device_path;                      // 如 /dev/nvme0
        bool valid = false;                           // SMART 读取是否成功
        uint8_t critical_warning = 0;                 // 位掩码，非 0 表示严重问题
        uint64_t media_errors = 0;                    // 不可恢复介质错误次数
        uint8_t available_spare_percent = 0;          // 剩余备用块百分比
        uint8_t available_spare_threshold_percent = 0;// 备用块告警阈值
        uint8_t percentage_used = 0;                  // 已使用寿命百分比
        uint64_t unsafe_shutdowns = 0;                // 非正常断电次数
        uint64_t power_cycles = 0;                    // 上电次数
        float temperature_celsius = -1.0f;            // 当前温度(℃)，不可用为 -1
        uint32_t critical_composite_temperature_time_min = 0; // 超过临界温度累计时间(分钟)
        uint32_t warning_composite_temperature_time_min = 0;  // 超过警告温度累计时间(分钟)
        double data_units_written_tb = 0.0;           // 写入数据量(TB)
        uint64_t power_on_hours = 0;                  // 通电小时数
        uint64_t error_log_entries = 0;               // 错误日志条目数
    };

    // /proc/net/dev 单网卡原始计数
    struct NetIoRawData
    {
        std::string interface;
        uint64_t rx_bytes;
        uint64_t tx_bytes;
        uint64_t rx_dropped;
        uint64_t tx_dropped;
        uint64_t rx_errors;
        uint64_t tx_errors;
    };

    // 单网卡速率/丢包快照
    struct NetIoStat
    {
        std::string interface;
        float rx_bytes_per_sec;
        float tx_bytes_per_sec;
        uint64_t rx_dropped; // 采样窗口内增量
        uint64_t tx_dropped;
        uint64_t rx_errors;
        uint64_t tx_errors;
    };

    // 网络连接数
    struct NetConnectionCount
    {
        uint32_t tcp;
        uint32_t udp;
    };

    // /proc/[pid]/stat 单进程原始计数
    struct ProcRawData
    {
        uint32_t pid;
        uint64_t cpu_jiffies; // utime + stime
    };

    // 单进程负载快照
    struct ProcStat
    {
        uint32_t pid;
        std::string cmdline;
        float cpu_percent; // 采样窗口内 CPU 占用(可 >100 表示多核)
        float memory_percent; // 占系统总内存百分比
        uint64_t memory_rss_mb;
    };
}
