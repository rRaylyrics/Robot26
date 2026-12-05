#include "implementation/general_ram_monitor.h"

#include <fstream>
#include <string>
#include <unordered_map>

namespace system_monitor
{
  namespace
  {
    constexpr uint64_t kKBPerMB = 1024;

    bool ParseMeminfo(uint64_t& total_kb, uint64_t& available_kb)
    {
      std::ifstream meminfo("/proc/meminfo");
      if (!meminfo.is_open())
      {
        return false;
      }

      std::unordered_map<std::string, uint64_t> info;
      std::string key, unit;
      uint64_t value = 0;
      while (meminfo >> key >> value >> unit)
      {
        // key ends with ':'
        if (!key.empty() && key.back() == ':')
        {
          key.pop_back();
        }
        info[key] = value;  // value is in kB
      }

      if (info.find("MemTotal") == info.end() || info.find("MemAvailable") == info.end())
      {
        return false;
      }
      total_kb = info["MemTotal"];
      available_kb = info["MemAvailable"];
      return true;
    }
  }  // namespace

  RAMInfo GeneralRAMMonitor::ReadRAMInfo()
  {
    uint64_t total_kb = 0;
    uint64_t available_kb = 0;
    if (!ParseMeminfo(total_kb, available_kb) || total_kb == 0)
    {
      return RAMInfo{0, 0};
    }

    RAMInfo ram_info;
    ram_info.total_mb = static_cast<uint64_t>(total_kb) / kKBPerMB;
    ram_info.used_mb = static_cast<uint64_t>(total_kb - available_kb) / kKBPerMB;
    return ram_info;
  }

  RAMInfo GeneralRAMMonitor::GetRAMInfo()
  {
    return ram_info_;
  }

}  // namespace system_monitor
