#include "interface/iram.h"
#include "config/system_monitor_config_singleton.h"
#include <mutex>

namespace system_monitor
{
namespace {
constexpr float kDefaultRAMHighThresholdPercent = 90.0f;

float GetRAMHighThresholdPercent()
{
    const auto& config = SystemMonitorConfigSingleton::GetInstance().GetConfig();
    if (config.has_monitor_config() && config.monitor_config().has_ram_high_threshold_percent())
    {
        return config.monitor_config().ram_high_threshold_percent();
    }
    return kDefaultRAMHighThresholdPercent;
}
}  // namespace

    bool IRAMMonitor::Update()
    {
        std::lock_guard<std::mutex> lock(ram_info_mutex_);
        ram_info_ = ReadRAMInfo();
        if (ram_info_.total_mb == 0)
        {
            // TODO:这里打印log
            return false;
        }
        return true;
    }

    bool IRAMMonitor::CheckRAMHigh()
    {
        std::lock_guard<std::mutex> lock(ram_info_mutex_);
        if (ram_info_.total_mb == 0)
        {
            return false;
        }
        float usage_percent = static_cast<float>(ram_info_.used_mb) / 
                              static_cast<float>(ram_info_.total_mb) * 100.0f;
        return usage_percent > GetRAMHighThresholdPercent();
    }

    RAMInfo IRAMMonitor::GetRAMInfo()
    {
        std::lock_guard<std::mutex> lock(ram_info_mutex_);
        return ram_info_;
    }
}