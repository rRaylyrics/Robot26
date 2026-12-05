/**
 * @brief NVMe Disk Health Monitor Implementation
 */
#include "implementation/nvme_disk_health_monitor.h"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <filesystem>
#include <iomanip>
#include <sstream>

#include <endian.h>
#include <fcntl.h>
#include <sys/ioctl.h>
#include <unistd.h>

#include <linux/nvme_ioctl.h>

#include "frame/log/logging.h"
#include "implementation/nvme_smart_log.h"

namespace system_monitor
{
namespace
{
constexpr uint32_t kNvmeNsidAll = 0xFFFFFFFFu;
constexpr uint8_t kNvmeAdminGetLogPage = 0x02;
constexpr uint8_t kNvmeLogLidSmart = 0x02;
constexpr double kBytesPerDataUnit = 512.0 * 1000.0;
constexpr double kTbDivisor = 1e12;

uint64_t Le128ToU64(const uint8_t* data)
{
    uint64_t value = 0;
    for (int i = 7; i >= 0; --i)
    {
        value = (value << 8) | data[i];
    }
    return value;
}

float SmartTemperatureToCelsius(const uint8_t* temp_bytes)
{
    const uint16_t kelvin = static_cast<uint16_t>(temp_bytes[0]) | (static_cast<uint16_t>(temp_bytes[1]) << 8);
    if (kelvin == 0)
    {
        return -1.0f;
    }
    return static_cast<float>(kelvin) - 273.15f;
}

double DataUnitsWrittenToTb(const uint8_t* data_units_written)
{
    const uint64_t units = Le128ToU64(data_units_written);
    return static_cast<double>(units) * kBytesPerDataUnit / kTbDivisor;
}

bool ReadSmartLog(int fd, NvmeSmartLog* smart_log)
{
    if (smart_log == nullptr)
    {
        return false;
    }

    std::memset(smart_log, 0, sizeof(*smart_log));

    nvme_passthru_cmd cmd {};
    cmd.opcode = kNvmeAdminGetLogPage;
    cmd.nsid = kNvmeNsidAll;
    cmd.addr = reinterpret_cast<uint64_t>(smart_log);
    cmd.data_len = sizeof(*smart_log);
    cmd.cdw10 = kNvmeLogLidSmart | (((sizeof(*smart_log) / 4u) - 1u) << 16);

    if (ioctl(fd, NVME_IOCTL_ADMIN_CMD, &cmd) != 0)
    {
        return false;
    }
    return true;
}

std::string CriticalWarningDescription(uint8_t critical_warning)
{
    if (critical_warning == 0)
    {
        return "none";
    }

    std::ostringstream oss;
    oss << "0x" << std::hex << std::uppercase << static_cast<unsigned>(critical_warning) << std::dec << " [";
    bool first = true;
    auto append_flag = [&](const char* name) {
        if (!first)
        {
            oss << ", ";
        }
        first = false;
        oss << name;
    };

    if (critical_warning & kNvmeSmartCritSpare)
    {
        append_flag("spare_below_threshold");
    }
    if (critical_warning & kNvmeSmartCritTemperature)
    {
        append_flag("temperature_threshold");
    }
    if (critical_warning & kNvmeSmartCritDegraded)
    {
        append_flag("reliability_degraded");
    }
    if (critical_warning & kNvmeSmartCritMedia)
    {
        append_flag("media_read_only");
    }
    if (critical_warning & kNvmeSmartCritVolatileMemory)
    {
        append_flag("volatile_memory_backup_failed");
    }
    if (critical_warning & kNvmeSmartCritPmrRo)
    {
        append_flag("pmr_read_only");
    }
    oss << "]";
    return oss.str();
}

bool HasPriorityOneIssue(const NvmeDiskHealthInfo& info)
{
    if (!info.valid)
    {
        return false;
    }
    if (info.critical_warning != 0)
    {
        return true;
    }
    if (info.media_errors > 0)
    {
        return true;
    }
    if (info.available_spare_percent < info.available_spare_threshold_percent)
    {
        return true;
    }
    return false;
}

}  // namespace

NvmeDiskHealthMonitor::NvmeDiskHealthMonitor(const std::vector<std::string>& disk_devices)
{
    const auto controllers = BuildControllerList(disk_devices);
    controllers_.insert(controllers.begin(), controllers.end());
}

std::string NvmeDiskHealthMonitor::ExtractNvmeControllerName(const std::string& device)
{
    if (device.rfind("nvme", 0) != 0)
    {
        return {};
    }

    const auto pos = device.find('n', 4);
    if (pos == std::string::npos)
    {
        return device;
    }
    return device.substr(0, pos);
}

std::vector<std::string> NvmeDiskHealthMonitor::BuildControllerList(const std::vector<std::string>& disk_devices)
{
    std::vector<std::string> controllers;
    for (const auto& device : disk_devices)
    {
        const std::string controller = ExtractNvmeControllerName(device);
        if (!controller.empty())
        {
            controllers.push_back(controller);
        }
    }

    std::sort(controllers.begin(), controllers.end());
    controllers.erase(std::unique(controllers.begin(), controllers.end()), controllers.end());
    if (!controllers.empty())
    {
        return controllers;
    }
    return DiscoverNvmeControllers();
}

std::vector<std::string> NvmeDiskHealthMonitor::DiscoverNvmeControllers()
{
    std::vector<std::string> controllers;
    const std::filesystem::path nvme_class_path("/sys/class/nvme");
    if (!std::filesystem::exists(nvme_class_path))
    {
        return controllers;
    }

    for (const auto& entry : std::filesystem::directory_iterator(nvme_class_path))
    {
        if (!entry.is_directory())
        {
            continue;
        }
        const std::string name = entry.path().filename().string();
        if (name.rfind("nvme", 0) == 0)
        {
            controllers.push_back(name);
        }
    }

    std::sort(controllers.begin(), controllers.end());
    return controllers;
}

NvmeDiskHealthInfo NvmeDiskHealthMonitor::ReadControllerHealth(const std::string& controller) const
{
    NvmeDiskHealthInfo info;
    info.controller = controller;
    info.device_path = "/dev/" + controller;

    const int fd = open(info.device_path.c_str(), O_RDONLY);
    if (fd < 0)
    {
        XRLOG_WARNING(NvmeDiskHealthMonitor)
            << "open nvme device failed, path=" << info.device_path << ", errno=" << std::strerror(errno);
        return info;
    }

    NvmeSmartLog smart_log {};
    if (!ReadSmartLog(fd, &smart_log))
    {
        close(fd);
        XRLOG_WARNING(NvmeDiskHealthMonitor)
            << "read nvme smart log failed, controller=" << controller << ", errno=" << std::strerror(errno);
        return info;
    }
    close(fd);

    info.valid = true;
    info.critical_warning = smart_log.critical_warning;
    info.media_errors = Le128ToU64(smart_log.media_errors);
    info.available_spare_percent = smart_log.avail_spare;
    info.available_spare_threshold_percent = smart_log.spare_thresh;
    info.percentage_used = smart_log.percent_used;
    info.unsafe_shutdowns = Le128ToU64(smart_log.unsafe_shutdowns);
    info.power_cycles = Le128ToU64(smart_log.power_cycles);
    info.temperature_celsius = SmartTemperatureToCelsius(smart_log.temperature);
    info.critical_composite_temperature_time_min = le32toh(smart_log.critical_comp_time);
    info.warning_composite_temperature_time_min = le32toh(smart_log.warning_temp_time);
    info.data_units_written_tb = DataUnitsWrittenToTb(smart_log.data_units_written);
    info.power_on_hours = Le128ToU64(smart_log.power_on_hours);
    info.error_log_entries = Le128ToU64(smart_log.num_err_log_entries);
    return info;
}

bool NvmeDiskHealthMonitor::Update()
{
    std::vector<NvmeDiskHealthInfo> infos;
    infos.reserve(controllers_.size());

    for (const auto& controller : controllers_)
    {
        infos.push_back(ReadControllerHealth(controller));
    }

    {
        std::lock_guard<std::mutex> lock(mutex_);
        health_infos_ = std::move(infos);
    }
    return true;
}

std::vector<NvmeDiskHealthInfo> NvmeDiskHealthMonitor::GetHealthInfos() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return health_infos_;
}

void NvmeDiskHealthMonitor::LogHealthReport() const
{
    const auto infos = GetHealthInfos();
    if (controllers_.empty())
    {
        XRLOG_INFO(NvmeDiskHealthMonitor) << "NVMe health report skipped: no NVMe controller configured or discovered";
        return;
    }

    for (const auto& info : infos)
    {
        if (!info.valid)
        {
            XRLOG_WARNING(NvmeDiskHealthMonitor)
                << "NVMe health report [" << info.controller << "]: SMART log unavailable, device="
                << info.device_path;
            continue;
        }

        const float unsafe_shutdown_ratio =
            info.power_cycles > 0 ? static_cast<float>(info.unsafe_shutdowns) * 100.0f /
                                        static_cast<float>(info.power_cycles)
                                  : 0.0f;

        std::ostringstream p1;
        p1 << "critical_warning=" << CriticalWarningDescription(info.critical_warning)
           << ", media_errors=" << info.media_errors << ", available_spare=" << static_cast<int>(info.available_spare_percent)
           << "%, available_spare_threshold=" << static_cast<int>(info.available_spare_threshold_percent) << "%";

        std::ostringstream p2;
        p2 << "percentage_used=" << static_cast<int>(info.percentage_used)
           << "%, unsafe_shutdowns=" << info.unsafe_shutdowns << ", power_cycles=" << info.power_cycles
           << ", unsafe_shutdown_ratio=" << std::fixed << std::setprecision(1) << unsafe_shutdown_ratio << "%";
        if (info.temperature_celsius >= 0.0f)
        {
            p2 << ", temperature=" << std::fixed << std::setprecision(1) << info.temperature_celsius << "C";
        }
        else
        {
            p2 << ", temperature=N/A";
        }
        p2 << ", critical_composite_temperature_time=" << info.critical_composite_temperature_time_min
           << "min, warning_composite_temperature_time=" << info.warning_composite_temperature_time_min << "min";

        std::ostringstream p3;
        p3 << std::fixed << std::setprecision(2) << "data_units_written=" << info.data_units_written_tb << "TB"
           << ", power_on_hours=" << info.power_on_hours << "h"
           << ", error_log_entries=" << info.error_log_entries;

        if (HasPriorityOneIssue(info))
        {
            XRLOG_ERROR(NvmeDiskHealthMonitor)
                << "NVMe health P1 [" << info.controller << "]: " << p1.str()
                << " | action: backup data and inspect hardware immediately";
        }
        else
        {
            XRLOG_INFO(NvmeDiskHealthMonitor) << "NVMe health P1 [" << info.controller << "]: " << p1.str();
        }

        XRLOG_INFO(NvmeDiskHealthMonitor) << "NVMe health P2 [" << info.controller << "]: " << p2.str();
        XRLOG_INFO(NvmeDiskHealthMonitor) << "NVMe health P3 [" << info.controller << "]: " << p3.str();
    }
}

}  // namespace system_monitor
