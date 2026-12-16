// Board timer support for stepper phase calibration
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "autoconf.h" // CONFIG_MACH_AT32F403A
#include "board/internal.h" // NVIC_SetPriority
#include "board/irq.h" // irq_save
#include "board/misc.h" // timer_read_time
#include "command.h" // shutdown
#include "sched.h" // DECL_SHUTDOWN
#include "calibration_timer_ext.h" // timer_set_phase_calibration

static uint8_t timer_phase_calibration;
static uint32_t timer_phase_previous_priority;
static uint8_t timer_phase_irq_count;
static uint8_t timer_phase_irqs[4], timer_phase_irq_priorities[4];
static struct {
    uint32_t callback, start, end, max_callback, max_ticks;
    uint8_t frozen, priority;
} timer_phase_trace;

uint8_t
timer_phase_trace_begin(uint32_t callback)
{
    if (!timer_phase_calibration || timer_phase_trace.frozen)
        return 0;
    timer_phase_trace.callback = callback;
    timer_phase_trace.start = timer_read_time();
    timer_phase_trace.end = timer_phase_trace.start;
    return 1;
}

void
timer_phase_trace_end(void)
{
    if (timer_phase_trace.frozen)
        return;
    uint32_t end = timer_read_time();
    timer_phase_trace.end = end;
    uint32_t elapsed = end - timer_phase_trace.start;
    if (elapsed > timer_phase_trace.max_ticks) {
        timer_phase_trace.max_ticks = elapsed;
        timer_phase_trace.max_callback = timer_phase_trace.callback;
    }
}

void
timer_phase_trace_reset(void)
{
    timer_phase_trace.callback = timer_phase_trace.start =
        timer_phase_trace.end = 0;
    timer_phase_trace.max_callback = timer_phase_trace.max_ticks = 0;
    timer_phase_trace.frozen = timer_phase_trace.priority = 0;
}

void
timer_phase_trace_guard(void)
{
    if (!timer_phase_calibration || timer_phase_trace.frozen)
        return;
    timer_phase_trace.priority = NVIC_GetPriority(SysTick_IRQn);
    timer_phase_trace.frozen = 1;
}

void
timer_phase_trace_get(uint32_t values[7])
{
    values[0] = timer_phase_trace.callback;
    values[1] = timer_phase_trace.start;
    values[2] = timer_phase_trace.end;
    values[3] = timer_phase_trace.max_callback;
    values[4] = timer_phase_trace.max_ticks;
    values[5] = timer_phase_trace.frozen;
    values[6] = timer_phase_trace.frozen ? timer_phase_trace.priority
        : NVIC_GetPriority(SysTick_IRQn);
}

uint8_t
timer_phase_calibration_active(void)
{
    return timer_phase_calibration;
}

void
timer_register_phase_cal_irq(uint32_t irq)
{
    for (uint8_t i = 0; i < timer_phase_irq_count; i++)
        if (timer_phase_irqs[i] == irq)
            return;
    if (irq >= 240 || timer_phase_irq_count == 4 || timer_phase_calibration)
        shutdown("Invalid phase calibration IRQ registration");
    timer_phase_irqs[timer_phase_irq_count++] = irq;
}

void
timer_set_phase_calibration(uint8_t active)
{
    irqstatus_t flag = irq_save();
    if (active && !timer_phase_calibration) {
        timer_phase_previous_priority = NVIC_GetPriority(SysTick_IRQn);
        for (uint8_t i = 0; i < timer_phase_irq_count; i++) {
            uint32_t priority = NVIC_GetPriority(timer_phase_irqs[i]);
            timer_phase_irq_priorities[i] = priority;
            if (!priority)
                NVIC_SetPriority(timer_phase_irqs[i], 1);
        }
        NVIC_SetPriority(SysTick_IRQn, 0);
        timer_phase_calibration = 1;
    } else if (!active && timer_phase_calibration) {
        timer_phase_calibration = 0;
        NVIC_SetPriority(SysTick_IRQn, timer_phase_previous_priority);
        for (uint8_t i = 0; i < timer_phase_irq_count; i++)
            NVIC_SetPriority(timer_phase_irqs[i],
                             timer_phase_irq_priorities[i]);
    }
    irq_restore(flag);
}

#if CONFIG_MACH_AT32F403A
void
timer_phase_calibration_shutdown(void)
{
    timer_set_phase_calibration(0);
}
DECL_SHUTDOWN(timer_phase_calibration_shutdown);
#endif
