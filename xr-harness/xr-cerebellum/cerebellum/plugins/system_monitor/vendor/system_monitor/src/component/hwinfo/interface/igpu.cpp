#include "interface/igpu.h"
#include <mutex>

namespace system_monitor
{
    bool IGPUMonitor::Update()
    {
        std::lock_guard<std::mutex> lock(gpu_info_mutex_);
        gpu_info_ = ReadGPUInfo();
        return true;
    }

    GPUInfo IGPUMonitor::GetGPUInfo()
    {
        std::lock_guard<std::mutex> lock(gpu_info_mutex_);
        return gpu_info_;
    }

}