#include "implementation/general_rom_monitor.h"

#include <sys/statvfs.h>

namespace system_monitor
{
  namespace
  {
    constexpr uint64_t kBytesPerMB = 1024 * 1024;
  }  // namespace

  ROMInfo GeneralROMMonitor::ReadROMInfo()
  {
    struct statvfs stat;
    if (statvfs(path_.c_str(), &stat) != 0)
    {
      return ROMInfo{0, 0};
    }
    uint64_t frsize = static_cast<uint64_t>(stat.f_frsize);
    
    ROMInfo rom_info;
    rom_info.total_mb = static_cast<uint64_t>(stat.f_blocks) * frsize / kBytesPerMB;
    rom_info.used_mb = (static_cast<uint64_t>(stat.f_blocks) - static_cast<uint64_t>(stat.f_bfree)) * frsize / kBytesPerMB;
    return rom_info;
  }

  ROMInfo GeneralROMMonitor::GetROMInfo()
  {
    return rom_info_;
  }

}  // namespace system_monitor
