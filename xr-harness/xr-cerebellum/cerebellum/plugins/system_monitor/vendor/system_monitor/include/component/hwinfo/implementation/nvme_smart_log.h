/**
 * @brief NVMe SMART log layout (Log Identifier 02h)
 */
#pragma once

#include <cstdint>

namespace system_monitor
{
#pragma pack(push, 1)
struct NvmeSmartLog
{
    uint8_t critical_warning;
    uint8_t temperature[2];
    uint8_t avail_spare;
    uint8_t spare_thresh;
    uint8_t percent_used;
    uint8_t endu_grp_crit_warn_sumry;
    uint8_t rsvd7[25];
    uint8_t data_units_read[16];
    uint8_t data_units_written[16];
    uint8_t host_reads[16];
    uint8_t host_writes[16];
    uint8_t ctrl_busy_time[16];
    uint8_t power_cycles[16];
    uint8_t power_on_hours[16];
    uint8_t unsafe_shutdowns[16];
    uint8_t media_errors[16];
    uint8_t num_err_log_entries[16];
    uint32_t warning_temp_time;
    uint32_t critical_comp_time;
    uint16_t temp_sensor[8];
    uint32_t thm_temp1_trans_count;
    uint32_t thm_temp2_trans_count;
    uint32_t thm_temp1_total_time;
    uint32_t thm_temp2_total_time;
    uint8_t rsvd232[280];
};
#pragma pack(pop)

static_assert(sizeof(NvmeSmartLog) == 512, "NvmeSmartLog must be 512 bytes");

constexpr uint8_t kNvmeSmartCritSpare = 1u << 0;
constexpr uint8_t kNvmeSmartCritTemperature = 1u << 1;
constexpr uint8_t kNvmeSmartCritDegraded = 1u << 2;
constexpr uint8_t kNvmeSmartCritMedia = 1u << 3;
constexpr uint8_t kNvmeSmartCritVolatileMemory = 1u << 4;
constexpr uint8_t kNvmeSmartCritPmrRo = 1u << 5;

}  // namespace system_monitor
