#include "component.h"
#include <chrono>
#include <cstddef>
#include <functional>
#include <vector>

#include "config/system_monitor_config_singleton.h"
#include "frame/log/logging.h"
#include "frame/metrics/metrics.h"

#include "protocol/msg/domain_enum.hpp"
#include "protocol/msg/error_level_enum.hpp"
#include "protocol/msg/monitor_unit_enum.hpp"
#include "protocol/msg/state_enum.hpp"
#include "protocol/msg/status_code.hpp"
#include "protocol/msg/system_monitor_unit_enum.hpp"

using namespace std::chrono_literals;
using MonitorMsg = protocol::msg::SystemMonitorUnitEnum;

namespace
{
// 进程 Top-N 采样/发布周期(开销主要来源，低频)
constexpr auto kProcessPeriod = 5s;
// NVMe SMART 健康日志周期
constexpr auto kNvmeHealthLogPeriod = 20min;
// CPU/内存占用进程 Top-N 数量
constexpr std::size_t kTopN = 10;
// 1s 发布定时器每触发该次数，写一条 LOG_INFO 落盘
constexpr int kMetricsLogInterval = 60;

void RecordSystemMetrics(const system_monitor::CPUInfo& cpu_info,
                         const system_monitor::RAMInfo& ram_info,
                         const system_monitor::ROMInfo& rom_info)
{
    if (cpu_info.core_count > 0)
    {
        const double cpu_load_percent =
            static_cast<double>(cpu_info.total_core_usage_percent) /
            static_cast<double>(cpu_info.core_count);
        METRICS_GAUGE("system_monitor.cpu_load", cpu_load_percent);
    }
    if (cpu_info.core_temp_celsius >= 0.0f)
    {
        METRICS_GAUGE("system_monitor.cpu_core_temp", static_cast<double>(cpu_info.core_temp_celsius));
    }
    if (ram_info.total_mb > 0)
    {
        const double ram_usage_percent = static_cast<double>(ram_info.used_mb) * 100.0 /
                                         static_cast<double>(ram_info.total_mb);
        METRICS_GAUGE("system_monitor.ram_usage_percent", ram_usage_percent);
    }
    if (rom_info.total_mb > 0)
    {
        const double rom_usage_percent = static_cast<double>(rom_info.used_mb) * 100.0 /
                                         static_cast<double>(rom_info.total_mb);
        METRICS_GAUGE("system_monitor.rom_usage_percent", rom_usage_percent);
    }
}
}  // namespace

ComputerMonitorEventLoopComponent::ComputerMonitorEventLoopComponent()
    : xr::frame::EventLoopComponent("system_monitor_event_loop_component")
{
    std::vector<std::string> disk_devices;
    std::vector<std::string> network_interfaces;
    const auto& config = system_monitor::SystemMonitorConfigSingleton::GetInstance().GetConfig();
    if (config.has_monitor_config())
    {
        const auto& monitor_config = config.monitor_config();
        disk_devices.reserve(monitor_config.disk_devices_size());
        for (int i = 0; i < monitor_config.disk_devices_size(); ++i)
        {
            disk_devices.push_back(monitor_config.disk_devices(i));
        }
        network_interfaces.reserve(monitor_config.network_interfaces_size());
        for (int i = 0; i < monitor_config.network_interfaces_size(); ++i)
        {
            network_interfaces.push_back(monitor_config.network_interfaces(i));
        }
    }

    cpu_monitor_ = std::make_shared<system_monitor::X86CPUMonitor>(1, 1);
    rom_monitor_ = std::make_shared<system_monitor::GeneralROMMonitor>();
    ram_monitor_ = std::make_shared<system_monitor::GeneralRAMMonitor>();
    disk_io_monitor_ = std::make_shared<system_monitor::DiskIoMonitor>(disk_devices);
    nvme_disk_health_monitor_ = std::make_shared<system_monitor::NvmeDiskHealthMonitor>(disk_devices);
    network_monitor_ = std::make_shared<system_monitor::NetworkMonitor>(network_interfaces);
    process_monitor_ = std::make_shared<system_monitor::ProcessMonitor>(kTopN);
    // gpu_monitor_ = std::make_shared<system_monitor::AMDGPUMonitor>();
}

bool ComputerMonitorEventLoopComponent::OnInitialized()
{
    // 创建系统监控信息发布
    system_report_publisher_ = CreatePublisher<xr::system_monitor::topic::SystemReport>();
    // 创建状态码发布器
    status_code_publisher_ = CreatePublisher<xr::application::topic::StatusCode>();
    // 创建进程负载发布器
    process_load_publisher_ = CreatePublisher<xr::system_monitor::topic::ProcessLoad>();
    // 创建定时发布任务
    sampling_task_handler_ = GetEventLoopThread()->AddTimerTask(
        "system_monitor_timer_task", std::bind(&ComputerMonitorEventLoopComponent::SamplingTask, this), 1s);
    publisher_timer_ = GetEventLoopThread()->AddTimerTask(
        "system_report_pub_timer_task", std::bind(&ComputerMonitorEventLoopComponent::SystemReportPublishEvent, this),
        1s);
    status_timer_ = GetEventLoopThread()->AddTimerTask(
        "status_code_pub_timer_task", std::bind(&ComputerMonitorEventLoopComponent::StatusCodePublishEvent, this), 1s);
    // 进程 Top-N 独立低频采样与发布
    process_timer_ = GetEventLoopThread()->AddTimerTask(
        "process_load_pub_timer_task", std::bind(&ComputerMonitorEventLoopComponent::ProcessPublishEvent, this),
        kProcessPeriod);
    nvme_health_timer_ = GetEventLoopThread()->AddTimerTask(
        "nvme_disk_health_log_timer_task",
        std::bind(&ComputerMonitorEventLoopComponent::NvmeDiskHealthLogEvent, this), kNvmeHealthLogPeriod);

    return true;
}

void ComputerMonitorEventLoopComponent::CheckHighAndLog()
{
    const auto& config = system_monitor::SystemMonitorConfigSingleton::GetInstance().GetConfig();
    if (ram_monitor_ && ram_monitor_->CheckRAMHigh())
    {
        XRLOG_WARNING(ComputerMonitor) << "RAM high usage,used_mb="
            << ram_monitor_->GetRAMInfo().used_mb << "MB,total_mb=" 
            << ram_monitor_->GetRAMInfo().total_mb << "MB";
    }
    if (rom_monitor_ && rom_monitor_->CheckROMHigh())
    {
        XRLOG_WARNING(ComputerMonitor) << "ROM high usage,used_mb=" 
            << rom_monitor_->GetROMInfo().used_mb << "MB,total_mb=" 
            << rom_monitor_->GetROMInfo().total_mb << "MB";
    }
    if (cpu_monitor_ && cpu_monitor_->CheckCPUHigh())
    {
        XRLOG_WARNING(ComputerMonitor) << "CPU high usage, total_core_usage_percent=" 
            << cpu_monitor_->GetCPUInfo().total_core_usage_percent << "%";
    }
    if (cpu_monitor_ && cpu_monitor_->CheckTemperatureHigh())
    {
        XRLOG_WARNING(ComputerMonitor) << "CPU overheat,core_temp_celsius=" 
            << cpu_monitor_->GetCPUInfo().core_temp_celsius << "C";
    }
}

void ComputerMonitorEventLoopComponent::SamplingTask()
{
    cpu_monitor_->Update();
    ram_monitor_->Update();
    // gpu_monitor_ -> Update();
    rom_monitor_->Update();
    disk_io_monitor_->Update();
    network_monitor_->Update();
    RecordSystemMetrics(cpu_monitor_->GetCPUInfo(), ram_monitor_->GetRAMInfo(), rom_monitor_->GetROMInfo());
    // 检查有没有异常，有异常直接打log
    CheckHighAndLog();
}

void ComputerMonitorEventLoopComponent::SystemReportPublishEvent()
{
    protocol::msg::SystemReport data;
    system_monitor::CPUInfo cpu_info = cpu_monitor_->GetCPUInfo();
    system_monitor::RAMInfo ram_info = ram_monitor_->GetRAMInfo();
    data.cpu_load_percent = cpu_info.total_core_usage_percent / cpu_info.core_count;
    data.core_temp_celsius = cpu_info.core_temp_celsius;
    data.memory_usage_mb = ram_info.used_mb;
    data.gpu_load_percent = 0.0;

    // 便宜指标扩展：每核 CPU 频率
    data.cpu_freq_mhz = cpu_info.core_freq_mhz;

    // 便宜指标扩展：磁盘 I/O
    std::vector<system_monitor::DiskIoStat> disk_stats = disk_io_monitor_->GetDiskIoStats();
    data.disk_io.reserve(disk_stats.size());
    for (const auto& disk : disk_stats)
    {
        protocol::msg::DiskIoInfo info;
        info.device = disk.device;
        info.read_bytes_per_sec = disk.read_bytes_per_sec;
        info.write_bytes_per_sec = disk.write_bytes_per_sec;
        info.io_util_percent = disk.io_util_percent;
        data.disk_io.push_back(std::move(info));
    }

    // 便宜指标扩展：网络带宽/丢包
    std::vector<system_monitor::NetIoStat> net_stats = network_monitor_->GetNetIoStats();
    data.network_io.reserve(net_stats.size());
    for (const auto& net : net_stats)
    {
        protocol::msg::NetworkIoInfo info;
        info.interface = net.interface;
        info.rx_bytes_per_sec = net.rx_bytes_per_sec;
        info.tx_bytes_per_sec = net.tx_bytes_per_sec;
        info.rx_dropped = net.rx_dropped;
        info.tx_dropped = net.tx_dropped;
        info.rx_errors = net.rx_errors;
        info.tx_errors = net.tx_errors;
        data.network_io.push_back(std::move(info));
    }

    // 便宜指标扩展：连接数
    system_monitor::NetConnectionCount conn = network_monitor_->GetConnectionCount();
    data.tcp_connection_count = conn.tcp;
    data.udp_connection_count = conn.udp;

    if (++publish_count_ >= kMetricsLogInterval)
    {
        publish_count_ = 0;
        const system_monitor::ROMInfo rom_info = rom_monitor_->GetROMInfo();
        const float ram_percent = ram_info.total_mb > 0
                                      ? static_cast<float>(ram_info.used_mb) * 100.0f /
                                            static_cast<float>(ram_info.total_mb)
                                      : 0.0f;
        const float rom_percent = rom_info.total_mb > 0
                                      ? static_cast<float>(rom_info.used_mb) * 100.0f /
                                            static_cast<float>(rom_info.total_mb)
                                      : 0.0f;
        XRLOG_INFO(ComputerMonitor) << "system metrics: cpu_load_percent=" << data.cpu_load_percent
                                    << "%, core_temp_celsius=" << data.core_temp_celsius
                                    << "C, ram_used_mb=" << ram_info.used_mb << "/" << ram_info.total_mb << "MB ("
                                    << ram_percent << "%)"
                                    << ", rom_used_mb=" << rom_info.used_mb << "/" << rom_info.total_mb << "MB ("
                                    << rom_percent << "%)";
    }

    system_report_publisher_->Publish(data);
}

void ComputerMonitorEventLoopComponent::NvmeDiskHealthLogEvent()
{
    if (!nvme_disk_health_monitor_)
    {
        return;
    }
    nvme_disk_health_monitor_->Update();
    nvme_disk_health_monitor_->LogHealthReport();
}

void ComputerMonitorEventLoopComponent::ProcessPublishEvent()
{
    process_monitor_->Update();

    protocol::msg::ProcessLoad data;
    data.header.stamp = Node()->GetNodeImpl()->get_clock()->now();

    std::vector<system_monitor::ProcStat> top_cpu = process_monitor_->GetTopCpuProcesses();
    std::vector<system_monitor::ProcStat> top_mem = process_monitor_->GetTopMemoryProcesses();

    auto to_msg = [](const system_monitor::ProcStat& p) {
        protocol::msg::ProcessInfo info;
        info.pid = p.pid;
        info.cmdline = p.cmdline;
        info.cpu_percent = p.cpu_percent;
        info.memory_percent = p.memory_percent;
        info.memory_rss_mb = p.memory_rss_mb;
        return info;
    };

    data.top_cpu_processes.reserve(top_cpu.size());
    for (const auto& p : top_cpu)
    {
        data.top_cpu_processes.push_back(to_msg(p));
    }
    data.top_memory_processes.reserve(top_mem.size());
    for (const auto& p : top_mem)
    {
        data.top_memory_processes.push_back(to_msg(p));
    }

    process_load_publisher_->Publish(data);
}

void ComputerMonitorEventLoopComponent::StatusCodePublishEvent()
{
    protocol::msg::StatusCode status_msg = GetComputerStatus();
    status_code_publisher_->Publish(status_msg);
}

protocol::msg::StatusCode ComputerMonitorEventLoopComponent::GetComputerStatus()
{
    protocol::msg::StatusCode msg;
    msg.header.stamp = Node()->GetNodeImpl()->get_clock()->now();

    // 设置domain和unit
    msg.domain = protocol::msg::DomainEnum::MONITOR;
    msg.unit = protocol::msg::MonitorUnitEnum::SYSTEM_MONITOR;
    msg.state_code = protocol::msg::StateEnum::STATE_RUNNING;

    if (ram_monitor_ && ram_monitor_->CheckRAMHigh())
    {
        protocol::msg::UnitError err;
        err.error_code = static_cast<uint8_t>(MonitorMsg::RAM_HIGH_USAGE);
        err.level = protocol::msg::ErrorLevelEnum::LEVEL_WARNING;
        msg.error_code.push_back(err);
    }

    if (rom_monitor_ && rom_monitor_->CheckROMHigh())
    {
        protocol::msg::UnitError err2;
        err2.error_code = static_cast<uint8_t>(MonitorMsg::ROM_HIGH_USAGE);
        err2.level = protocol::msg::ErrorLevelEnum::LEVEL_WARNING;
        msg.error_code.push_back(err2);
    }
    return msg;
}
bool ComputerMonitorEventLoopComponent::OnStart()
{
    return true;
}

void ComputerMonitorEventLoopComponent::OnStop()
{
    if (sampling_task_handler_)
    {
        sampling_task_handler_->Cancel();
    }
    if (publisher_timer_)
    {
        publisher_timer_->Cancel();
    }
    if (status_timer_)
    {
        status_timer_->Cancel();
    }
    if (process_timer_)
    {
        process_timer_->Cancel();
    }
    if (nvme_health_timer_)
    {
        nvme_health_timer_->Cancel();
    }
}
