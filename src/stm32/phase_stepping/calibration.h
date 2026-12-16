// Continuous stepper phase calibration
#ifndef __STM32_PHASE_STEPPING_CALIBRATION_H
#define __STM32_PHASE_STEPPING_CALIBRATION_H

#include <stdint.h> // uint32_t

#define PCAL_PERIOD 1024
#define PCAL_CHUNK_BYTES 32
#define PCAL_MAX_COUNT 0x00ffffffu
enum phase_cal_state {
    PCAL_EMPTY, PCAL_UPLOAD, PCAL_READY, PCAL_SEGMENT,
    PCAL_ARMED, PCAL_RUNNING, PCAL_FROZEN, PCAL_INVALID
};

enum phase_cal_error {
    PCAL_OK, PCAL_ERR_OWNER, PCAL_ERR_EPOCH, PCAL_ERR_BUSY,
    PCAL_ERR_STATE, PCAL_ERR_RANGE, PCAL_ERR_INCOMPLETE, PCAL_ERR_HASH,
    PCAL_ERR_LATE, PCAL_ERR_DUPLICATE, PCAL_ERR_DIRECTION,
    PCAL_ERR_DEADLINE, PCAL_ERR_RESET, PCAL_ERR_CLOCK
};

enum phase_cal_guard {
    PCAL_GUARD_DT = 1, PCAL_GUARD_GAP = 2, PCAL_GUARD_LEAD = 4,
    PCAL_GUARD_PULSE = 8, PCAL_GUARD_RECOVERY = 16, PCAL_GUARD_SLEW = 32,
    PCAL_GUARD_DIRECTION = 64, PCAL_GUARD_DEADLINE = 128
};

struct phase_calibration_dda {
    int64_t value, quotient;
    uint32_t remainder, accumulated, denominator;
};

struct phase_calibration {
    int32_t background[PCAL_PERIOD];
    uint32_t chunks[4], background_hash, epoch, last_epoch, segment;
    uint32_t count, evaluated, start_clock, end_clock, last_clock;
    uint32_t start_phase, last_phase, flags, dt_clamps, gap_clamps;
    uint32_t lead_clamps, pulse_clamps, recovery_steps, slew_violations;
    uint32_t current_clock, first_guard_clock, first_guard_flags;
    uint32_t compute_begin, compute_max;
    uint32_t dispatch_late, dispatch_late_max, first_lead_late,
        first_lead_compute;
    int32_t min_lead_slack;
    int8_t fixed_entries[PCAL_PERIOD];
    struct phase_calibration_dda amplitude, phase;
    uint8_t state, error, dir, stride, table_limit, harmonic, have_entry;
    uint8_t guard_window;
    uint8_t committed;
    int32_t previous_entry;
    int32_t cached_entry;
    uint16_t cached_phase;
    uint8_t cache_valid;
    uint8_t static_segment;
    uint64_t long_elapsed, long_end_elapsed;
    uint32_t long_clock, long_start_offset, long_max_gap, long_polls;
    uint32_t long_gap_max;
    uint8_t long_mode, long_live;
};

uint8_t phase_cal_prepare(struct phase_calibration *c, uint32_t epoch,
    uint8_t dir, uint8_t stride, uint8_t limit, uint32_t hash);
uint8_t phase_cal_chunk(struct phase_calibration *c, uint32_t epoch,
    uint16_t offset, const uint8_t *data, uint8_t len);
uint8_t phase_cal_commit(struct phase_calibration *c, uint32_t epoch);
uint8_t phase_cal_schedule(struct phase_calibration *c, uint32_t epoch,
    uint32_t segment, uint32_t start_clock, uint32_t end_clock, uint32_t now,
    uint32_t lead);
uint8_t phase_cal_schedule_long(struct phase_calibration *c, uint32_t epoch,
    uint32_t segment, uint32_t start_clock, uint64_t duration, uint32_t now,
    uint32_t lead, uint32_t max_gap);
void phase_cal_update(struct phase_calibration *c, uint32_t nominal_clock,
    uint8_t dir, uint16_t table_phase);
int32_t phase_cal_get_offset(struct phase_calibration *c,
    uint16_t table_phase);
void phase_cal_note_guard(struct phase_calibration *c, uint8_t flag);
void phase_cal_note_lead(struct phase_calibration *c, int32_t slack);
void phase_cal_poll(struct phase_calibration *c, uint32_t now);
void phase_cal_reset(struct phase_calibration *c);
uint8_t phase_cal_release(struct phase_calibration *c, uint32_t epoch);

extern struct phase_calibration pc_calibration;
void phase_cal_send_status(uint8_t oid);
void phase_cal_stop_clock(void);

enum { PSCAL_ACTIVE = 1, PSCAL_ENABLED = 2 };
uint8_t stepper_phase_cal_prepare(uint8_t oid, uint32_t epoch,
    uint8_t dir, uint32_t hash);
uint8_t stepper_phase_cal_check(uint8_t oid, uint32_t epoch,
    uint8_t idle);
uint8_t stepper_phase_cal_status(uint32_t *pulse_ticks);
void stepper_phase_cal_release(void);

#endif
