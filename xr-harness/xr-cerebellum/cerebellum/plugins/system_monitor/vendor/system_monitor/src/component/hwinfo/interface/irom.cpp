#include "interface/irom.h"
#include "config/system_monitor_config_singleton.h"
#include <mutex>

namespace system_monitor
{
namespace {
constexpr float kDefaultROMHighThresholdPercent = 90.0f;

float GetROMHighThresholdPercent()
{
    const auto& config = SystemMonitorConfigSingleton::GetInstance().GetConfig();
    if (config.has_monitor_config() && config.monitor_config().has_rom_high_threshold_percent())
    {
        return config.monitor_config().rom_high_threshold_percent();
    }
    return kDefaultROMHighThresholdPercent;
}
}  // namespace

    bool IROMMonitor::Update()
    {
        std::lock_guard<std::mutex> lock(rom_info_mutex_);
        rom_info_ = ReadROMInfo();
        if (rom_info_.total_mb == 0)
        {
            // TODO:这里打印log
            return false;
        }
        return true;
    }

    bool IROMMonitor::CheckROMHigh()
    {
        std::lock_guard<std::mutex> lock(rom_info_mutex_);
        if (rom_info_.total_mb == 0)
        {
            return false;
        }
        float usage_percent = static_cast<float>(rom_info_.used_mb) / 
                              static_cast<float>(rom_info_.total_mb) * 100.0f;
        return usage_percent > GetROMHighThresholdPercent();
    }

    ROMInfo IROMMonitor::GetROMInfo()
    {
        std::lock_guard<std::mutex> lock(rom_info_mutex_);
        return rom_info_;
    }

}