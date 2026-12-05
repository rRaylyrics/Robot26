#pragma once
// 标准库
#include <memory>
// 工程库
#include "implementation/disk_io_monitor.h"
#include "implementation/general_ram_monitor.h"
#include "implementation/general_rom_monitor.h"
#include "implementation/network_monitor.h"
#include "implementation/nvme_disk_health_monitor.h"
#include "implementation/process_monitor.h"
#include "implementation/x86_cpu_monitor.h"
// 框架库
#include "frame/component/event_loop_component.h"
#include "frame/timer/timer_task.h"
// 协议库
#include "protocol/msg/status_code.hpp"
#include "protocol/msg/system_report.hpp"
#include "protocol/topic/application/status_code.h"
#include "protocol/topic/system_monitor/process_load.h"
#include "protocol/topic/system_monitor/system_report.h"

// 计算机监控事件循环组件
class ComputerMonitorEventLoopComponent : public xr::frame::EventLoopComponent
{
   public:
    ComputerMonitorEventLoopComponent();
    bool OnInitialized() override;
    bool OnStart() override;
    void OnStop() override;

   private:
    /**
     * @brief Sampling Task
     * @details Update all monitor data
     */
    void SamplingTask();

    /**
     * @brief System Report Publish Event
     * @details Publish the system report to the topic
     */
    void SystemReportPublishEvent();

    /**
     * @brief Status Code Publish Event
     * @details Publish the status code to the topic
     */
    void StatusCodePublishEvent();

    /**
     * @brief Process Load Publish Event
     * @details 低频采样并发布 CPU/内存占用最高的 Top-N 进程
     */
    void ProcessPublishEvent();

    /**
     * @brief NVMe Disk Health Log Event
     * @details 低频读取 NVMe SMART 并按优先级输出健康日志
     */
    void NvmeDiskHealthLogEvent();

    /**
     * @brief 检查 CPU/RAM/ROM 是否超阈值并打日志
     */
    void CheckHighAndLog();

    /**
     * @brief Get the computer status
     * @details Get the computer status
     * @return The computer status
     */
    protocol::msg::StatusCode GetComputerStatus();

    int publish_count_ = 0;
    std::shared_ptr<system_monitor::X86CPUMonitor> cpu_monitor_;
    std::shared_ptr<system_monitor::GeneralRAMMonitor> ram_monitor_;
    std::shared_ptr<system_monitor::GeneralROMMonitor> rom_monitor_;
    std::shared_ptr<system_monitor::DiskIoMonitor> disk_io_monitor_;
    std::shared_ptr<system_monitor::NvmeDiskHealthMonitor> nvme_disk_health_monitor_;
    std::shared_ptr<system_monitor::NetworkMonitor> network_monitor_;
    std::shared_ptr<system_monitor::ProcessMonitor> process_monitor_;
    // GPU monitor removed
    // std::shared_ptr<system_monitor::AMDGPUMonitor> gpu_monitor_;
    // event loop task handler
    xr::frame::TimerTaskHandler::SharedPtr sampling_task_handler_;
    xr::frame::TimerTaskHandler::SharedPtr publisher_timer_;
    xr::frame::TimerTaskHandler::SharedPtr status_timer_;
    xr::frame::TimerTaskHandler::SharedPtr process_timer_;
    xr::frame::TimerTaskHandler::SharedPtr nvme_health_timer_;
    xr::frame::Publisher<xr::system_monitor::topic::SystemReport>::SharedPtr system_report_publisher_;
    xr::frame::Publisher<xr::application::topic::StatusCode>::SharedPtr status_code_publisher_;
    xr::frame::Publisher<xr::system_monitor::topic::ProcessLoad>::SharedPtr process_load_publisher_;
};
