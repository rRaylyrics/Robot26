/**
 * @brief Process Monitor Implementation
 * @details 遍历 /proc/[pid] 计算各进程 CPU/内存占用，取 Top-N。
 *          性能优化：单次 stat 读取(CPU+RSS)、低层 IO、cmdline 仅对 Top-N 读取并按 pid 缓存。
 */
#pragma once
#include <sys/types.h>

#include <cstddef>
#include <cstdint>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

#include "data_struct/computer_hardware.h"
#include "interface/monitor_base.h"

namespace system_monitor
{
/**
 * @brief 进程监控器，通用 Linux /proc 实现
 * @note 线程安全：快照读写用 mutex 保护
 */
class ProcessMonitor : public MonitorBase
{
   public:
    // cmdline 最大保留长度(字节)，超出截断
    static constexpr std::size_t kMaxCmdlineBytes = 128;

    explicit ProcessMonitor(std::size_t top_n = 10) : MonitorBase(), top_n_(top_n) {}
    ~ProcessMonitor() override = default;

    bool Update() override;

    /**
     * @brief 获取 CPU 占用最高的 Top-N 进程(降序)
     */
    std::vector<ProcStat> GetTopCpuProcesses();

    /**
     * @brief 获取内存占用最高的 Top-N 进程(降序)
     */
    std::vector<ProcStat> GetTopMemoryProcesses();

   private:
    // /proc/[pid]/stat 单次读取解析结果
    struct ProcStatData
    {
        uint64_t cpu_jiffies;  // utime + stime
        uint64_t rss_bytes;    // 常驻内存字节数
        uint64_t starttime;    // 进程启动时刻(jiffies)，用于检测 PID 复用
    };

    // cmdline 缓存项，starttime 用于识别 PID 复用
    struct CmdlineCacheEntry
    {
        uint64_t starttime;
        std::string cmdline;
    };

    /**
     * @brief 读取 /proc/stat 首行的 CPU 总 jiffies
     */
    static uint64_t ReadTotalCpuJiffies();

    /**
     * @brief 读取 /proc/meminfo 的 MemTotal(kB)
     */
    static uint64_t ReadTotalMemoryKb();

    /**
     * @brief 读取 /proc/[pid]/cmdline 完整命令行，失败时回退 comm
     */
    static std::string ReadProcCmdline(uint32_t pid);

    /**
     * @brief 单次读取 /proc/[pid]/stat，解析出 CPU jiffies、RSS、starttime
     */
    static bool ReadProcStat(uint32_t pid, ProcStatData& out);

    /**
     * @brief 用低层 IO 将小文件读入栈缓冲并 null 结尾
     * @return 读取字节数，失败返回 -1
     */
    static ssize_t ReadFileToBuffer(const char* path, char* buf, size_t buf_size);

   private:
    std::size_t top_n_;
    std::unordered_map<uint32_t, uint64_t> prev_pid_jiffies_;
    uint64_t prev_total_jiffies_ = 0;
    bool has_prev_ = false;
    // pid -> cmdline 缓存，仅保存上一周期 Top-N 命中的进程
    std::unordered_map<uint32_t, CmdlineCacheEntry> cmdline_cache_;
    std::vector<ProcStat> top_cpu_;
    std::vector<ProcStat> top_mem_;
    std::mutex stats_mutex_;
};
}  // namespace system_monitor
