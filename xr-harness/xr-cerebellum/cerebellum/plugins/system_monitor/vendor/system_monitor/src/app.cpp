/**
 * @brief System Monitor Application
 * @author Marcus Wu
 * @date 2025-12-09
 */
#include "app.h"

#include "config/system_monitor_config_singleton.h"
#include "frame/application/application.h"
#include "frame/component/event_loop_component.h"
#include "frame/log/logging.h"
#include "frame/log/logger/stdout_logger.h"

using namespace std::chrono_literals;

// Application Instance
SystemMonitorApplication& SystemMonitorApplication::GetInstance()
{
    static SystemMonitorApplication instance;
    return instance;
}

bool SystemMonitorApplication::OnInitialized()
{
    if (!system_monitor::SystemMonitorConfigSingleton::GetInstance().LoadFromFile("config/system_monitor_config.conf"))
    {
        XRLOG_WARNING(SystemMonitorApplication) << "load system_monitor_config.conf failed, disk/network allowlist disabled";
    }

    AddComponent(std::make_shared<ComputerMonitorEventLoopComponent>());
    return true;
}
