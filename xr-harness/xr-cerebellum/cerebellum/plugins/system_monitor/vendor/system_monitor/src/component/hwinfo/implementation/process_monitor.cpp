/**
 * @brief Process Monitor Implementation
 */
#include "implementation/process_monitor.h"

#include <dirent.h>
#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

#include "frame/log/logging.h"

namespace system_monitor
{
namespace
{
bool IsAllDigits(const char* s)
{
    if (s == nullptr || *s == '\0')
    {
        return false;
    }
    for (const char* p = s; *p != '\0'; ++p)
    {
        if (std::isdigit(static_cast<unsigned char>(*p)) == 0)
        {
            return false;
        }
    }
    return true;
}

long GetPageSize()
{
    static const long page_size = []() {
        long ps = sysconf(_SC_PAGESIZE);
        return ps > 0 ? ps : 4096;
    }();
    return page_size;
}

std::string TruncateCmdline(const char* buf, std::size_t len)
{
    if (len > ProcessMonitor::kMaxCmdlineBytes)
    {
        len = ProcessMonitor::kMaxCmdlineBytes;
    }
    return std::string(buf, len);
}
}  // namespace

ssize_t ProcessMonitor::ReadFileToBuffer(const char* path, char* buf, size_t buf_size)
{
    if (buf_size == 0)
    {
        return -1;
    }
    int fd = ::open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
    {
        return -1;
    }
    ssize_t total = 0;
    while (static_cast<size_t>(total) < buf_size - 1)
    {
        ssize_t r = ::read(fd, buf + total, buf_size - 1 - static_cast<size_t>(total));
        if (r < 0)
        {
            if (errno == EINTR)
            {
                continue;
            }
            ::close(fd);
            return -1;
        }
        if (r == 0)
        {
            break;
        }
        total += r;
    }
    ::close(fd);
    buf[total] = '\0';
    return total;
}

uint64_t ProcessMonitor::ReadTotalCpuJiffies()
{
    char buf[512];
    ssize_t n = ReadFileToBuffer("/proc/stat", buf, sizeof(buf));
    if (n <= 0)
    {
        XRLOG_WARNING(ProcessMonitor) << "read /proc/stat failed, errno=" << errno;
        return 0;
    }
    // 首行格式："cpu  user nice system idle ..."
    const char* p = buf;
    if (std::strncmp(p, "cpu", 3) != 0)
    {
        XRLOG_WARNING(ProcessMonitor) << "parse /proc/stat failed: missing cpu line";
        return 0;
    }
    p += 3;
    uint64_t total = 0;
    while (*p != '\0' && *p != '\n')
    {
        while (*p == ' ' || *p == '\t')
        {
            ++p;
        }
        if (*p == '\0' || *p == '\n')
        {
            break;
        }
        char* endp = nullptr;
        uint64_t val = std::strtoull(p, &endp, 10);
        if (endp == p)
        {
            break;
        }
        total += val;
        p = endp;
    }
    if (total == 0)
    {
        XRLOG_WARNING(ProcessMonitor) << "parse /proc/stat failed: total jiffies is 0";
    }
    return total;
}

uint64_t ProcessMonitor::ReadTotalMemoryKb()
{
    char buf[256];
    ssize_t n = ReadFileToBuffer("/proc/meminfo", buf, sizeof(buf));
    if (n <= 0)
    {
        XRLOG_WARNING(ProcessMonitor) << "read /proc/meminfo failed, errno=" << errno;
        return 0;
    }
    // MemTotal 是 /proc/meminfo 首行
    const char* p = std::strstr(buf, "MemTotal:");
    if (p == nullptr)
    {
        XRLOG_WARNING(ProcessMonitor) << "parse /proc/meminfo failed: MemTotal not found";
        return 0;
    }
    p += std::strlen("MemTotal:");
    while (*p == ' ' || *p == '\t')
    {
        ++p;
    }
    char* endp = nullptr;
    uint64_t val = std::strtoull(p, &endp, 10);
    if (endp == p)
    {
        XRLOG_WARNING(ProcessMonitor) << "parse /proc/meminfo failed: invalid MemTotal value";
        return 0;
    }
    return val;
}

bool ProcessMonitor::ReadProcStat(uint32_t pid, ProcStatData& out)
{
    char path[64];
    std::snprintf(path, sizeof(path), "/proc/%u/stat", pid);
    char buf[1024];
    ssize_t n = ReadFileToBuffer(path, buf, sizeof(buf));
    if (n <= 0)
    {
        // 进程退出时 open/read 失败属常态，不打日志
        return false;
    }

    // comm 字段可能含空格与括号，从最后一个 ')' 之后开始解析更稳妥
    char* rparen = std::strrchr(buf, ')');
    if (rparen == nullptr)
    {
        XRLOG_WARNING_EVERY_N(ProcessMonitor, 50) << "parse /proc/" << pid << "/stat failed: missing ')'";
        return false;
    }

    // 括号后 token 序号(1-based)与 stat 字段号关系：field = token + 2
    // utime=field14->token12, stime=field15->token13,
    // starttime=field22->token20, rss(pages)=field24->token22
    const char* p = rparen + 1;
    int index = 0;
    uint64_t utime = 0;
    uint64_t stime = 0;
    uint64_t starttime = 0;
    uint64_t rss_pages = 0;
    while (*p != '\0')
    {
        while (*p == ' ' || *p == '\t' || *p == '\n')
        {
            ++p;
        }
        if (*p == '\0')
        {
            break;
        }
        ++index;
        if (index == 12 || index == 13 || index == 20 || index == 22)
        {
            char* endp = nullptr;
            uint64_t val = std::strtoull(p, &endp, 10);
            if (endp == p)
            {
                XRLOG_WARNING_EVERY_N(ProcessMonitor, 50)
                    << "parse /proc/" << pid << "/stat failed: invalid token at index " << index;
                return false;
            }
            switch (index)
            {
                case 12:
                    utime = val;
                    break;
                case 13:
                    stime = val;
                    break;
                case 20:
                    starttime = val;
                    break;
                case 22:
                    rss_pages = val;
                    break;
                default:
                    break;
            }
            p = endp;
            if (index == 22)
            {
                break;  // 已拿到所需最后字段，提前结束
            }
        }
        else
        {
            while (*p != '\0' && *p != ' ' && *p != '\t' && *p != '\n')
            {
                ++p;
            }
        }
    }

    if (index < 22)
    {
        XRLOG_WARNING_EVERY_N(ProcessMonitor, 50)
            << "parse /proc/" << pid << "/stat failed: only got " << index << " tokens after ')'";
        return false;
    }

    out.cpu_jiffies = utime + stime;
    out.starttime = starttime;
    out.rss_bytes = rss_pages * static_cast<uint64_t>(GetPageSize());
    return true;
}

std::string ProcessMonitor::ReadProcCmdline(uint32_t pid)
{
    char path[64];
    // 只读最多 kMaxCmdlineBytes，多读无意义
    char buf[kMaxCmdlineBytes + 1];
    std::snprintf(path, sizeof(path), "/proc/%u/cmdline", pid);
    ssize_t n = ReadFileToBuffer(path, buf, sizeof(buf));
    if (n > 0)
    {
        // cmdline 各参数以 '\0' 分隔，转成空格拼接
        for (ssize_t i = 0; i < n; ++i)
        {
            if (buf[i] == '\0')
            {
                buf[i] = ' ';
            }
        }
        while (n > 0 && buf[n - 1] == ' ')
        {
            --n;
        }
        if (n > 0)
        {
            return TruncateCmdline(buf, static_cast<std::size_t>(n));
        }
    }

    // 回退到 comm 短名
    std::snprintf(path, sizeof(path), "/proc/%u/comm", pid);
    n = ReadFileToBuffer(path, buf, sizeof(buf));
    if (n > 0)
    {
        while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r'))
        {
            --n;
        }
        if (n > 0)
        {
            return TruncateCmdline(buf, static_cast<std::size_t>(n));
        }
    }

    XRLOG_WARNING_EVERY_N(ProcessMonitor, 20)
        << "read cmdline/comm failed for pid=" << pid << ", errno=" << errno;
    return std::string();
}

bool ProcessMonitor::Update()
{
    uint64_t total_jiffies = ReadTotalCpuJiffies();
    uint64_t total_mem_kb = ReadTotalMemoryKb();
    if (total_jiffies == 0 || total_mem_kb == 0)
    {
        XRLOG_WARNING(ProcessMonitor) << "skip process update: total_jiffies=" << total_jiffies
                                      << " total_mem_kb=" << total_mem_kb;
        return false;
    }

    static const double ncpu = []() {
        long n = sysconf(_SC_NPROCESSORS_ONLN);
        return n > 0 ? static_cast<double>(n) : 1.0;
    }();

    DIR* proc_dir = opendir("/proc");
    if (proc_dir == nullptr)
    {
        XRLOG_WARNING(ProcessMonitor) << "opendir /proc failed, errno=" << errno;
        return false;
    }

    struct PidSample
    {
        uint32_t pid;
        uint64_t cpu_jiffies;
        uint64_t rss_bytes;
        uint64_t starttime;
    };
    std::vector<PidSample> samples;
    std::unordered_map<uint32_t, uint64_t> current_pid_jiffies;

    struct dirent* entry = nullptr;
    while ((entry = readdir(proc_dir)) != nullptr)
    {
        if (!IsAllDigits(entry->d_name))
        {
            continue;
        }
        uint32_t pid = static_cast<uint32_t>(std::strtoul(entry->d_name, nullptr, 10));

        ProcStatData sd;
        if (!ReadProcStat(pid, sd))
        {
            continue;  // 进程可能已退出
        }

        current_pid_jiffies[pid] = sd.cpu_jiffies;
        samples.push_back(PidSample{pid, sd.cpu_jiffies, sd.rss_bytes, sd.starttime});
    }
    closedir(proc_dir);

    // 首次采样只建立基线
    if (!has_prev_)
    {
        prev_pid_jiffies_ = std::move(current_pid_jiffies);
        prev_total_jiffies_ = total_jiffies;
        has_prev_ = true;
        return true;
    }

    uint64_t total_delta = (total_jiffies > prev_total_jiffies_) ? (total_jiffies - prev_total_jiffies_) : 0;

    std::unordered_map<uint32_t, uint64_t> pid_starttime;
    pid_starttime.reserve(samples.size());
    std::vector<ProcStat> procs;
    procs.reserve(samples.size());
    for (const auto& sample : samples)
    {
        pid_starttime[sample.pid] = sample.starttime;

        ProcStat stat;
        stat.pid = sample.pid;
        // cmdline 延后到 Top-N 选出后再读取
        stat.memory_rss_mb = sample.rss_bytes / (1024ULL * 1024ULL);
        stat.memory_percent = (total_mem_kb > 0)
                                  ? static_cast<float>(static_cast<double>(sample.rss_bytes) /
                                                       (static_cast<double>(total_mem_kb) * 1024.0) * 100.0)
                                  : 0.0f;

        float cpu_percent = 0.0f;
        auto prev_it = prev_pid_jiffies_.find(sample.pid);
        if (prev_it != prev_pid_jiffies_.end() && total_delta > 0 && sample.cpu_jiffies >= prev_it->second)
        {
            uint64_t proc_delta = sample.cpu_jiffies - prev_it->second;
            cpu_percent = static_cast<float>(static_cast<double>(proc_delta) / static_cast<double>(total_delta) *
                                             ncpu * 100.0);
        }
        stat.cpu_percent = cpu_percent;
        procs.push_back(std::move(stat));
    }

    prev_pid_jiffies_ = std::move(current_pid_jiffies);
    prev_total_jiffies_ = total_jiffies;

    // Top-N by CPU
    std::vector<ProcStat> top_cpu = procs;
    std::size_t n_cpu = std::min(top_n_, top_cpu.size());
    std::partial_sort(top_cpu.begin(), top_cpu.begin() + n_cpu, top_cpu.end(),
                      [](const ProcStat& a, const ProcStat& b) { return a.cpu_percent > b.cpu_percent; });
    top_cpu.resize(n_cpu);

    // Top-N by memory
    std::vector<ProcStat> top_mem = std::move(procs);
    std::size_t n_mem = std::min(top_n_, top_mem.size());
    std::partial_sort(top_mem.begin(), top_mem.begin() + n_mem, top_mem.end(),
                      [](const ProcStat& a, const ProcStat& b) { return a.memory_rss_mb > b.memory_rss_mb; });
    top_mem.resize(n_mem);

    // cmdline 仅对 Top-N 读取，并按 pid+starttime 缓存，跨周期复用
    std::unordered_map<uint32_t, CmdlineCacheEntry> next_cache;
    auto resolve_cmdline = [&](ProcStat& s) {
        auto nit = next_cache.find(s.pid);
        if (nit != next_cache.end())
        {
            s.cmdline = nit->second.cmdline;  // 本周期已解析(如同时进 CPU/内存榜)
            return;
        }
        uint64_t starttime = 0;
        auto pit = pid_starttime.find(s.pid);
        if (pit != pid_starttime.end())
        {
            starttime = pit->second;
        }
        std::string cmd;
        auto cit = cmdline_cache_.find(s.pid);
        if (cit != cmdline_cache_.end() && cit->second.starttime == starttime)
        {
            cmd = cit->second.cmdline;  // 命中缓存(同一进程)，免读文件
        }
        else
        {
            cmd = ReadProcCmdline(s.pid);
        }
        s.cmdline = cmd;
        next_cache.emplace(s.pid, CmdlineCacheEntry{starttime, std::move(cmd)});
    };
    for (auto& s : top_cpu)
    {
        resolve_cmdline(s);
    }
    for (auto& s : top_mem)
    {
        resolve_cmdline(s);
    }
    // 缓存只保留本周期 Top-N 命中的进程，天然有界(<= 2*top_n)
    cmdline_cache_ = std::move(next_cache);

    {
        std::lock_guard<std::mutex> lock(stats_mutex_);
        top_cpu_ = std::move(top_cpu);
        top_mem_ = std::move(top_mem);
    }
    return true;
}

std::vector<ProcStat> ProcessMonitor::GetTopCpuProcesses()
{
    std::lock_guard<std::mutex> lock(stats_mutex_);
    return top_cpu_;
}

std::vector<ProcStat> ProcessMonitor::GetTopMemoryProcesses()
{
    std::lock_guard<std::mutex> lock(stats_mutex_);
    return top_mem_;
}
}  // namespace system_monitor
