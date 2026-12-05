#pragma once

#include "frame/config/config_singleton.h"
#include "proto/system_monitor_config.pb.h"

namespace system_monitor
{
using SystemMonitorConfigSingleton = xr::frame::ConfigSingleton<system_monitor::config::SystemMonitorConfig>;
}  // namespace system_monitor
