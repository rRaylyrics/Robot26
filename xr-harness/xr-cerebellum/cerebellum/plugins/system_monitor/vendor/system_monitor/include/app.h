#pragma once
// 标准库
#include <memory>
// 工程库
#include "component/hwinfo/component.h"
// 框架库
#include "frame/application/application.h"
#include "frame/component/event_loop_component.h"
// 协议库
#include "protocol/topic/system_monitor/system_report.h"

// application实例
class SystemMonitorApplication : public xr::frame::Application
{
   public:
    static SystemMonitorApplication& GetInstance();
    bool OnInitialized() override;

   private:
    SystemMonitorApplication() = default;
};
