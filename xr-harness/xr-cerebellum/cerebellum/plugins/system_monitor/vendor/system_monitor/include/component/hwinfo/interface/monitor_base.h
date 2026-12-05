/**
 * @brief Monitor Base Class
 * @author Marcus Wu
 * @date 2025-12-09
 */
#pragma once
#include <cstdint>

namespace system_monitor {
/**
 * @brief 监控基类
 * @note 希望这个类是线程安全的，所有方法都是线程安全的。
 */
class MonitorBase
{
   public:
    MonitorBase();
    virtual ~MonitorBase() = default;
    virtual bool Update() = 0;

   private:
    uint8_t pub_rate_;
    uint8_t sampling_rate_;
};
}  // namespace system_monitor
