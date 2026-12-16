#ifndef __AT32_PHASE_STEPPING_CALIBRATION_TIMER_EXT_H
#define __AT32_PHASE_STEPPING_CALIBRATION_TIMER_EXT_H

#include <stdint.h> // uint32_t

void timer_set_phase_calibration(uint8_t active);
void timer_register_phase_cal_irq(uint32_t irq);
uint8_t timer_phase_calibration_active(void);
uint8_t timer_phase_trace_begin(uint32_t callback);
void timer_phase_trace_end(void);
void timer_phase_trace_reset(void);
void timer_phase_trace_guard(void);
void timer_phase_trace_get(uint32_t values[7]);

#endif
