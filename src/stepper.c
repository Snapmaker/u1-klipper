// Handling of stepper drivers.
//
// Copyright (C) 2016-2021  Kevin O'Connor <kevin@koconnor.net>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "autoconf.h" // CONFIG_*
#include "basecmd.h" // oid_alloc
#include "board/gpio.h" // gpio_out_write
#include "board/irq.h" // irq_disable
#include "board/misc.h" // timer_is_before
#include "command.h" // DECL_COMMAND
#include "sched.h" // struct timer
#include "stepper.h" // stepper_event
#include "trsync.h" // trsync_add_signal
#if CONFIG_PHASE_COMP
#include <string.h> // memcpy
#include "board/phase_stepping/calibration.h" // phase_cal_update
#include "board/phase_stepping/calibration_timer_ext.h" // timer_phase_trace_guard
#endif

#if CONFIG_INLINE_STEPPER_HACK && CONFIG_HAVE_STEPPER_BOTH_EDGE
 #define HAVE_SINGLE_SCHEDULE 1
 #define HAVE_EDGE_OPTIMIZATION 1
 #define HAVE_AVR_OPTIMIZATION 0
 DECL_CONSTANT("STEPPER_BOTH_EDGE", 1);
#elif CONFIG_INLINE_STEPPER_HACK && CONFIG_MACH_AVR
 #define HAVE_SINGLE_SCHEDULE 1
 #define HAVE_EDGE_OPTIMIZATION 0
 #define HAVE_AVR_OPTIMIZATION 1
#else
 #define HAVE_SINGLE_SCHEDULE 0
 #define HAVE_EDGE_OPTIMIZATION 0
 #define HAVE_AVR_OPTIMIZATION 0
#endif

struct stepper_move {
    struct move_node node;
    uint32_t interval;
    int16_t add;
    uint16_t count;
    uint8_t flags;
    uint32_t line;
};

enum { MF_DIR=1<<0 };

struct stepper {
    struct timer time;
    uint8_t type;
    uint8_t index;
    uint8_t print_act;
    uint32_t move_line;
    uint32_t interval;
    int16_t add;
    uint32_t count;
    uint32_t next_step_time, step_pulse_ticks;
    struct gpio_out step_pin, dir_pin;
    uint32_t position;
    struct move_queue_head mq;
    struct trsync_signal stop_signal;
    // gcc (pre v6) does better optimization when uint8_t are bitfields
    uint8_t flags : 8;
#if CONFIG_PHASE_COMP
    int8_t phase_comp_table[2][1024];
    uint32_t phase_comp_chunks[2];
    uint32_t phase_comp_phase;
    int32_t phase_comp_residual;
    int32_t phase_comp_chain;
    uint32_t phase_comp_nominal_time;
    uint32_t phase_comp_last_interval;
    uint32_t phase_comp_table_hash;
    uint32_t phase_comp_min_gap;
    uint8_t phase_comp_table_limit;
    uint8_t phase_comp_per_edge;
    uint8_t phase_comp_enabled;
    uint8_t phase_comp_recovering;
#endif
};

enum { POSITION_BIAS=0x40000000 };

#if CONFIG_PHASE_COMP
#define PHASE_COMP_SHIFT 4
#define PHASE_COMP_PERIOD 1024
#define PHASE_COMP_TICKS_PER_US (CONFIG_CLOCK_FREQ / 1000000u)
#define PHASE_COMP_MAX_DT_TICKS ((int32_t)(1000u * PHASE_COMP_TICKS_PER_US))
#define PHASE_COMP_MAX_DEBT_TICKS (10000u * PHASE_COMP_TICKS_PER_US)
#define PHASE_COMP_LONG_INTERVAL (1000000u * PHASE_COMP_TICKS_PER_US)
_Static_assert(PHASE_COMP_TICKS_PER_US > 0
               && PHASE_COMP_LONG_INTERVAL < 0x40000000u,
               "phase comp requires a one second interval below half wrap");
_Static_assert(__builtin_types_compatible_p(
                   __typeof__(PHASE_COMP_MAX_DT_TICKS), int32_t),
               "phase comp dt limit must be signed");
#define PHASE_COMP_TIMER_LEAD (1u * PHASE_COMP_TICKS_PER_US)
static struct stepper *pc_calibration_owner;
#endif

enum {
    SF_LAST_DIR=1<<0, SF_NEXT_DIR=1<<1, SF_INVERT_STEP=1<<2, SF_NEED_RESET=1<<3,
    SF_SINGLE_SCHED=1<<4, SF_HAVE_ADD=1<<5
};

#if CONFIG_PHASE_COMP
static inline void
stepper_phase_comp_advance(struct stepper *s)
{
    uint8_t posdir = !(s->position & 0x80000000);
    if (posdir)
        s->phase_comp_phase -= s->phase_comp_per_edge;
    else
        s->phase_comp_phase += s->phase_comp_per_edge;
}

static inline int32_t
stepper_phase_comp_table_offset(struct stepper *s, int64_t imid)
{
    uint8_t posdir = !(s->position & 0x80000000);
    uint32_t phase = s->phase_comp_phase & (PHASE_COMP_PERIOD - 1);
    int32_t entry = s->phase_comp_table[posdir][phase];
    if (unlikely(pc_calibration_owner == s
                 && pc_calibration.state >= PCAL_SEGMENT
                 && pc_calibration.harmonic
                 && posdir == pc_calibration.dir))
        entry = phase_cal_get_offset(&pc_calibration, phase);
    int32_t entry_q8 = entry * 256;
    if (!entry_q8 && !s->phase_comp_residual)
        return 0;
    int64_t wanted;
    if (likely(imid >= 0 && imid <= 65535 && entry_q8 >= -32768 && entry_q8 <= 32767
               && s->phase_comp_residual >= 0 && s->phase_comp_residual < 4096)) {
        int32_t num = entry_q8 * (int32_t)imid + s->phase_comp_residual;
        int32_t narrow = num >> (PHASE_COMP_SHIFT + 8);
        s->phase_comp_residual = num - narrow * 4096;
        wanted = narrow;
    } else {
        int64_t num = (int64_t)entry_q8 * imid + s->phase_comp_residual;
        wanted = num >> (PHASE_COMP_SHIFT + 8);
        s->phase_comp_residual = (int32_t)(num
            - wanted * (1LL << (PHASE_COMP_SHIFT + 8)));
    }
    int32_t dt;
    if (unlikely(wanted > PHASE_COMP_MAX_DT_TICKS)) {
        dt = PHASE_COMP_MAX_DT_TICKS;
        if (pc_calibration_owner == s)
            phase_cal_note_guard(&pc_calibration, PCAL_GUARD_DT);
    } else if (unlikely(wanted < -PHASE_COMP_MAX_DT_TICKS)) {
        dt = -PHASE_COMP_MAX_DT_TICKS;
        if (pc_calibration_owner == s)
            phase_cal_note_guard(&pc_calibration, PCAL_GUARD_DT);
    } else {
        dt = (int32_t)wanted;
    }
    return dt;
}

static inline uint8_t
stepper_phase_comp_debt_out_of_range(uint32_t delta)
{
    return delta > PHASE_COMP_MAX_DEBT_TICKS
        && delta < (uint32_t)-PHASE_COMP_MAX_DEBT_TICKS;
}

static inline void
stepper_phase_comp_emit(struct stepper *s, uint32_t *ptime, uint32_t prev,
                        uint32_t interval, int32_t requested_offset)
{
    uint32_t old_nominal = s->phase_comp_nominal_time - interval;
    if (unlikely(prev != old_nominal + s->phase_comp_chain)) {
        uint32_t observed = prev - old_nominal;
        if (unlikely(stepper_phase_comp_debt_out_of_range(observed))) {
            shutdown("Phase comp clock mismatch");
        }
        s->phase_comp_chain = (int32_t)observed;
        s->phase_comp_recovering = 1;
    }
    if (unlikely(interval >= PHASE_COMP_LONG_INTERVAL)) {
        *ptime = s->phase_comp_nominal_time;
        s->phase_comp_chain = 0;
        s->phase_comp_recovering = 0;
        return;
    }
    uint32_t requested = s->phase_comp_nominal_time + requested_offset;
    uint32_t gap = interval >> 2;
    if (gap < s->phase_comp_min_gap)
        gap = s->phase_comp_min_gap;
    if (gap < s->step_pulse_ticks)
        gap = s->step_pulse_ticks;
    uint32_t earliest = prev + gap;
    if (unlikely(timer_is_before(requested, earliest))) {
        requested = earliest;
        s->phase_comp_recovering = 1;
        if (pc_calibration_owner == s)
            phase_cal_note_guard(&pc_calibration, PCAL_GUARD_GAP);
    }
    uint32_t lead = PHASE_COMP_TIMER_LEAD;
    if (lead < s->step_pulse_ticks)
        lead = s->step_pulse_ticks;
    if (unlikely(pc_calibration_owner == s)) {
        if (pc_calibration.guard_window) {
            if (pc_calibration.dispatch_late > pc_calibration.dispatch_late_max)
                pc_calibration.dispatch_late_max = pc_calibration.dispatch_late;
        }
    }
    earliest = timer_read_time() + lead;
    if (unlikely(pc_calibration_owner == s)) {
        uint32_t spent = earliest - lead - pc_calibration.compute_begin;
        if (pc_calibration.guard_window) {
            if (spent > pc_calibration.compute_max)
                pc_calibration.compute_max = spent;
            phase_cal_note_lead(&pc_calibration, (int32_t)(requested - earliest));
            if (!pc_calibration.lead_clamps && timer_is_before(requested, earliest)) {
                pc_calibration.first_lead_late = pc_calibration.dispatch_late;
                pc_calibration.first_lead_compute = spent;
#if CONFIG_MACH_AT32F403A
                timer_phase_trace_guard();
#endif
            }
        }
    }
    if (unlikely(timer_is_before(requested, earliest))) {
        requested = earliest;
        s->phase_comp_recovering = 1;
        if (pc_calibration_owner == s)
            phase_cal_note_guard(&pc_calibration, PCAL_GUARD_LEAD);
    }
    *ptime = requested;
    uint32_t debt = requested - s->phase_comp_nominal_time;
    if (unlikely(stepper_phase_comp_debt_out_of_range(debt))) {
        shutdown("Phase comp offset out of range");
    }
    s->phase_comp_chain = (int32_t)debt;
    if (!s->phase_comp_chain)
        s->phase_comp_recovering = 0;
}

static inline void
stepper_phase_comp(struct stepper *s, uint32_t *ptime, uint32_t prev,
                   uint32_t step_interval)
{
    if (unlikely(pc_calibration_owner == s)) {
        pc_calibration.compute_begin = timer_read_time();
        int32_t late = pc_calibration.compute_begin - prev;
        pc_calibration.dispatch_late = late > 0 ? late : 0;
        phase_cal_update(&pc_calibration, s->phase_comp_nominal_time,
                  !(s->position & 0x80000000),
                  s->phase_comp_phase & (PHASE_COMP_PERIOD - 1));
    }
    int32_t dt = 0;
    if (unlikely(step_interval >= PHASE_COMP_LONG_INTERVAL
                 || s->interval >= PHASE_COMP_LONG_INTERVAL)) {
        s->phase_comp_residual = 0;
    } else if (likely(!s->phase_comp_recovering)) {
        int64_t imid = (int64_t)step_interval + s->interval;
        dt = stepper_phase_comp_table_offset(s, imid);
    }
    if (unlikely(pc_calibration_owner == s && s->phase_comp_recovering))
        phase_cal_note_guard(&pc_calibration, PCAL_GUARD_RECOVERY);
    stepper_phase_comp_emit(s, ptime, prev, step_interval, dt);
    s->phase_comp_last_interval = step_interval;
    stepper_phase_comp_advance(s);
}

static inline void
stepper_phase_comp_first(struct stepper *s, uint32_t *ptime, uint32_t prev,
                         struct stepper_move *m)
{
    if (unlikely(pc_calibration_owner == s)) {
        pc_calibration.compute_begin = timer_read_time();
        int32_t late = pc_calibration.compute_begin - prev;
        pc_calibration.dispatch_late = late > 0 ? late : 0;
        phase_cal_update(&pc_calibration, s->phase_comp_nominal_time,
                  !(s->position & 0x80000000),
                  s->phase_comp_phase & (PHASE_COMP_PERIOD - 1));
    }
    uint32_t last = s->phase_comp_last_interval;
    uint8_t boundary = !!(m->flags & MF_DIR) || !last || !m->interval;
    if (last && ((uint64_t)m->interval > 4 * (uint64_t)last
                 || (uint64_t)last > 4 * (uint64_t)m->interval))
        boundary = 1;
    if (m->interval >= PHASE_COMP_LONG_INTERVAL
        || (m->count > 1 && s->interval >= PHASE_COMP_LONG_INTERVAL))
        boundary = 1;
    int32_t dt = 0;
    if (boundary) {
        s->phase_comp_recovering = 1;
        s->phase_comp_residual = 0;
    } else if (likely(!s->phase_comp_recovering)) {
        int64_t imid = (int64_t)m->interval
            + (m->count > 1 ? s->interval : last);
        dt = stepper_phase_comp_table_offset(s, imid);
    }
    if (unlikely(pc_calibration_owner == s && s->phase_comp_recovering))
        phase_cal_note_guard(&pc_calibration, PCAL_GUARD_RECOVERY);
    stepper_phase_comp_emit(s, ptime, prev, m->interval, dt);
    s->phase_comp_last_interval = m->interval;
    stepper_phase_comp_advance(s);
}

#endif

static uint_fast8_t
stepper_load_next(struct stepper *s)
{
    if (move_queue_empty(&s->mq)) {
        s->count = 0;
        return SF_DONE;
    }

    struct move_node *mn = move_queue_pop(&s->mq);
    struct stepper_move *m = container_of(mn, struct stepper_move, node);
    s->add = m->add;
    s->interval = m->interval + m->add;
#if CONFIG_PHASE_COMP
    if (unlikely(s->phase_comp_enabled)) {
        if (m->flags & MF_DIR) {
            s->position = -s->position + m->count;
            gpio_out_toggle_noirq(s->dir_pin);
        } else {
            s->position += m->count;
        }
    }
#endif
    if (HAVE_SINGLE_SCHEDULE && s->flags & SF_SINGLE_SCHED) {
#if CONFIG_PHASE_COMP
        if (unlikely(s->phase_comp_enabled)) {
            uint32_t prev = s->time.waketime;
            s->phase_comp_nominal_time += m->interval;
            stepper_phase_comp_first(s, &s->time.waketime, prev, m);
        } else
#endif
        s->time.waketime += m->interval;
        if (HAVE_AVR_OPTIMIZATION)
            s->flags = m->add ? s->flags|SF_HAVE_ADD : s->flags & ~SF_HAVE_ADD;
        s->count = m->count;
    } else {
        // It is necessary to schedule unstep events and so there are
        // twice as many events.
#if CONFIG_PHASE_COMP
        if (unlikely(s->phase_comp_enabled)) {
            uint32_t prev = s->next_step_time;
            s->phase_comp_nominal_time += m->interval;
            stepper_phase_comp_first(s, &s->next_step_time, prev, m);
        } else
#endif
        s->next_step_time += m->interval;
        s->time.waketime = s->next_step_time;
        s->count = (uint32_t)m->count * 2;
    }
#if CONFIG_PHASE_COMP
    if (likely(!s->phase_comp_enabled)) {
#endif
    if (m->flags & MF_DIR) {
        s->position = -s->position + m->count;
        gpio_out_toggle_noirq(s->dir_pin);
    } else {
        s->position += m->count;
    }
#if CONFIG_PHASE_COMP
    }
#endif
    if (m->line != 0 && m->line != 0xFFFFFFFF && s->print_act)
        s->move_line = m->line;
    move_free(m);
    return SF_RESCHEDULE;
}

// Optimized step function to step on each step pin edge
uint_fast8_t
stepper_event_edge(struct timer *t)
{
    struct stepper *s = container_of(t, struct stepper, time);
    gpio_out_toggle_noirq(s->step_pin);
    uint32_t count = s->count - 1;
    if (likely(count)) {
        s->count = count;
#if CONFIG_PHASE_COMP
        if (unlikely(s->phase_comp_enabled)) {
            uint32_t prev = s->time.waketime;
            uint32_t step_interval = s->interval;
            s->phase_comp_nominal_time += step_interval;
            s->interval += s->add;
            stepper_phase_comp(s, &s->time.waketime, prev, step_interval);
        } else {
#endif
        s->time.waketime += s->interval;
        s->interval += s->add;
#if CONFIG_PHASE_COMP
        }
#endif
        return SF_RESCHEDULE;
    }
    return stepper_load_next(s);
}

#define AVR_STEP_INSNS 40 // minimum instructions between step gpio pulses

// AVR optimized step function
static uint_fast8_t
stepper_event_avr(struct timer *t)
{
    struct stepper *s = container_of(t, struct stepper, time);
    gpio_out_toggle_noirq(s->step_pin);
    uint16_t *pcount = (void*)&s->count, count = *pcount - 1;
    if (likely(count)) {
        *pcount = count;
        s->time.waketime += s->interval;
        gpio_out_toggle_noirq(s->step_pin);
        if (s->flags & SF_HAVE_ADD)
            s->interval += s->add;
        return SF_RESCHEDULE;
    }
    uint_fast8_t ret = stepper_load_next(s);
    gpio_out_toggle_noirq(s->step_pin);
    return ret;
}

// Regular "double scheduled" step function
uint_fast8_t
stepper_event_full(struct timer *t)
{
    struct stepper *s = container_of(t, struct stepper, time);
    gpio_out_toggle_noirq(s->step_pin);
    uint32_t curtime = timer_read_time();
    uint32_t min_next_time = curtime + s->step_pulse_ticks;
    s->count--;
    if (likely(s->count & 1))
        // Schedule unstep event
        goto reschedule_min;
    if (likely(s->count)) {
#if CONFIG_PHASE_COMP
        if (unlikely(s->phase_comp_enabled)) {
            uint32_t prev = s->next_step_time;
            uint32_t step_interval = s->interval;
            s->phase_comp_nominal_time += step_interval;
            s->interval += s->add;
            stepper_phase_comp(s, &s->next_step_time, prev, step_interval);
        } else {
#endif
        s->next_step_time += s->interval;
        s->interval += s->add;
#if CONFIG_PHASE_COMP
        }
#endif
        if (unlikely(timer_is_before(s->next_step_time, min_next_time)))
            // The next step event is too close - push it back
            goto reschedule_min;
        s->time.waketime = s->next_step_time;
        return SF_RESCHEDULE;
    }
    uint_fast8_t ret = stepper_load_next(s);
    if (ret == SF_DONE || !timer_is_before(s->time.waketime, min_next_time))
        return ret;
    // Next step event is too close to the last unstep
    int32_t diff = s->time.waketime - min_next_time;
    if (diff < (int32_t)-timer_from_us(1000))
        shutdown("Stepper too far in past");
reschedule_min:
#if CONFIG_PHASE_COMP
    if (unlikely(s->phase_comp_enabled && s->count && !(s->count & 1))) {
        uint32_t debt = min_next_time - s->phase_comp_nominal_time;
        if (unlikely(stepper_phase_comp_debt_out_of_range(debt))) {
            shutdown("Phase comp pulse guard out of range");
        }
        if (pc_calibration_owner == s)
            phase_cal_note_guard(&pc_calibration, PCAL_GUARD_PULSE);
        s->next_step_time = min_next_time;
        s->phase_comp_chain = (int32_t)debt;
        s->phase_comp_recovering = !!s->phase_comp_chain;
    }
#endif
    s->time.waketime = min_next_time;
    return SF_RESCHEDULE;
}

// Optimized entry point for step function (may be inlined into sched.c code)
uint_fast8_t
stepper_event(struct timer *t)
{
    if (HAVE_EDGE_OPTIMIZATION)
        return stepper_event_edge(t);
    if (HAVE_AVR_OPTIMIZATION)
        return stepper_event_avr(t);
    return stepper_event_full(t);
}

void
command_config_stepper(uint32_t *args)
{
    struct stepper *s = oid_alloc(args[0], command_config_stepper, sizeof(*s));
    int_fast8_t invert_step = args[3];
    s->flags = invert_step > 0 ? SF_INVERT_STEP : 0;
    s->step_pin = gpio_out_setup(args[1], s->flags & SF_INVERT_STEP);
    s->dir_pin = gpio_out_setup(args[2], 0);
    s->position = -POSITION_BIAS;
    s->step_pulse_ticks = args[4];
    s->move_line = 0xFFFFFFFF;
    s->type = args[5];
    s->index = args[6];
    s->print_act = 0;
    move_queue_setup(&s->mq, sizeof(struct stepper_move));
    if (HAVE_EDGE_OPTIMIZATION) {
        if (!s->step_pulse_ticks && invert_step < 0)
            s->flags |= SF_SINGLE_SCHED;
        else
            s->time.func = stepper_event_full;
    } else if (HAVE_AVR_OPTIMIZATION) {
        if (s->step_pulse_ticks <= AVR_STEP_INSNS)
            s->flags |= SF_SINGLE_SCHED;
        else
            s->time.func = stepper_event_full;
    } else if (!CONFIG_INLINE_STEPPER_HACK) {
        s->time.func = stepper_event_full;
    }
}
DECL_COMMAND(command_config_stepper, "config_stepper oid=%c step_pin=%c"
             " dir_pin=%c invert_step=%c step_pulse_ticks=%u"
             " type=%u index=%u");

static struct stepper *
stepper_oid_lookup(uint8_t oid)
{
    return oid_lookup(oid, command_config_stepper);
}

void
command_queue_step(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    struct stepper_move *m = move_alloc();
    m->interval = args[1];
    m->count = args[2];
    if (!m->count)
        shutdown("Invalid count parameter");
    m->add = args[3];
    m->flags = 0;
    m->line = args[4];

    irq_disable();
    uint8_t flags = s->flags;
    if (!!(flags & SF_LAST_DIR) != !!(flags & SF_NEXT_DIR)) {
        flags ^= SF_LAST_DIR;
        m->flags |= MF_DIR;
    }
    if (s->count) {
        s->flags = flags;
        move_queue_push(&m->node, &s->mq);
    } else if (flags & SF_NEED_RESET) {
        move_free(m);
    } else {
        s->flags = flags;
        move_queue_push(&m->node, &s->mq);
        stepper_load_next(s);
        sched_add_timer(&s->time);
    }
    irq_enable();
}
DECL_COMMAND(command_queue_step,
             "queue_step oid=%c interval=%u count=%hu add=%hi line=%u");

void
command_set_next_step_dir(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    uint8_t nextdir = args[1] ? SF_NEXT_DIR : 0;
    irq_disable();
    s->flags = (s->flags & ~SF_NEXT_DIR) | nextdir;
    irq_enable();
}
DECL_COMMAND(command_set_next_step_dir, "set_next_step_dir oid=%c dir=%c");

// Set an absolute time that the next step will be relative to
void
command_reset_step_clock(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    uint32_t waketime = args[1];
    irq_disable();
    if (s->count)
        shutdown("Can't reset time when stepper active");
    s->next_step_time = s->time.waketime = waketime;
#if CONFIG_PHASE_COMP
    if (pc_calibration_owner == s)
        phase_cal_reset(&pc_calibration);
    if (s->phase_comp_enabled) {
        s->phase_comp_nominal_time = waketime;
        s->phase_comp_chain = 0;
        s->phase_comp_last_interval = 0;
        s->phase_comp_residual = 0;
        s->phase_comp_recovering = 0;
    }
#endif
    s->flags &= ~SF_NEED_RESET;
    irq_enable();
}
DECL_COMMAND(command_reset_step_clock, "reset_step_clock oid=%c clock=%u");

// Return the current stepper position.  Caller must disable irqs.
static uint32_t
stepper_get_position(struct stepper *s)
{
    uint32_t position = s->position;
    // If stepper is mid-move, subtract out steps not yet taken
    if (HAVE_SINGLE_SCHEDULE && s->flags & SF_SINGLE_SCHED)
        position -= s->count;
    else
        position -= s->count / 2;
    // The top bit of s->position is an optimized reverse direction flag
    if (position & 0x80000000)
        return -position;
    return position;
}

void
command_stepper_get_position(uint32_t *args)
{
    uint8_t oid = args[0];
    struct stepper *s = stepper_oid_lookup(oid);
    irq_disable();
    uint32_t position = stepper_get_position(s);
    irq_enable();
    sendf("stepper_position oid=%c pos=%i", oid, position - POSITION_BIAS);
}
DECL_COMMAND(command_stepper_get_position, "stepper_get_position oid=%c");

// Stop all moves for a given stepper (caller must disable IRQs)
static void
stepper_stop(struct trsync_signal *tss, uint8_t reason)
{
    struct stepper *s = container_of(tss, struct stepper, stop_signal);
    sched_del_timer(&s->time);
    s->next_step_time = s->time.waketime = 0;
    s->position = -stepper_get_position(s);
    s->count = 0;
    s->flags = (s->flags & (SF_INVERT_STEP|SF_SINGLE_SCHED)) | SF_NEED_RESET;
#if CONFIG_PHASE_COMP
    if (s->phase_comp_enabled || pc_calibration_owner == s) {
        s->phase_comp_chain = 0;
        s->phase_comp_nominal_time = 0;
        s->phase_comp_last_interval = 0;
        s->phase_comp_residual = 0;
        s->phase_comp_recovering = 0;
        s->phase_comp_enabled = 0;
        if (pc_calibration_owner == s) {
            phase_cal_stop_clock();
            phase_cal_reset(&pc_calibration);
            pc_calibration.last_epoch = pc_calibration.epoch;
            pc_calibration.state = PCAL_EMPTY;
            pc_calibration_owner = NULL;
#if CONFIG_MACH_AT32F403A
            timer_set_phase_calibration(0);
#endif
        }
    }
#endif
    gpio_out_write(s->dir_pin, 0);
    if (!(HAVE_EDGE_OPTIMIZATION && s->flags & SF_SINGLE_SCHED))
        gpio_out_write(s->step_pin, s->flags & SF_INVERT_STEP);
    while (!move_queue_empty(&s->mq)) {
        struct move_node *mn = move_queue_pop(&s->mq);
        struct stepper_move *m = container_of(mn, struct stepper_move, node);
        move_free(m);
    }
}

uint16_t get_all_stepper_info(void *buffer, uint16_t max_num, uint8_t is_pl_save) {
    struct stepper *s;
    uint8_t i;
    uint16_t len = 0;
    if (buffer != NULL) {
        foreach_oid(i, s, command_config_stepper) {
            if (len < max_num && s->type != 0xFF) {
                (((struct stepper_info *)buffer) + len)->type  = s->type;
                (((struct stepper_info *)buffer) + len)->index = s->index;
                (((struct stepper_info *)buffer) + len)->line  = s->move_line;
                (((struct stepper_info *)buffer) + len)->position = stepper_get_position(s) - POSITION_BIAS;
                len++;
            }

            if (is_pl_save) {
                move_queue_clear(&s->mq);
                stepper_stop(&s->stop_signal, 0);
            }
        }
    }
    return len;
}

void config_stepper_print_act(uint8_t enable, uint32_t move_line) {
    struct stepper *s;
    uint8_t i;
    foreach_oid(i, s, command_config_stepper) {
        s->print_act = !!enable;
        s->move_line = move_line;
    }
}

// Set the stepper to stop on a "trigger event" (used in homing)
void
command_stepper_stop_on_trigger(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    struct trsync *ts = trsync_oid_lookup(args[1]);
    trsync_add_signal(ts, &s->stop_signal, stepper_stop);
}
DECL_COMMAND(command_stepper_stop_on_trigger,
             "stepper_stop_on_trigger oid=%c trsync_oid=%c");

#if CONFIG_PHASE_COMP

void
command_stepper_set_phase_comp_table(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    if (pc_calibration_owner == s) {
        pc_calibration.error = PCAL_ERR_BUSY;
        phase_cal_send_status(args[0]);
        return;
    }
    uint32_t dir = args[1];
    uint_fast16_t offset = args[2];
    uint_fast8_t data_len = args[3];
    uint8_t *data = command_decode_ptr(args[4]);
    if (dir > 1 || offset >= PHASE_COMP_PERIOD
        || offset % PCAL_CHUNK_BYTES || data_len != PCAL_CHUNK_BYTES)
        shutdown("Invalid phase comp table chunk");
    for (uint_fast8_t i = 0; i < data_len; i++) {
        int8_t v = data[i];
        if (!s->phase_comp_table_limit
            || v < -s->phase_comp_table_limit
            || v > s->phase_comp_table_limit)
            shutdown("Phase comp table entry exceeds configured limit");
    }
    irq_disable();
    if (s->phase_comp_enabled || s->count || !move_queue_empty(&s->mq)) {
        irq_enable();
        shutdown("Disable phase comp before changing its table");
    }
    s->phase_comp_residual = 0;
    s->phase_comp_table_hash = 0;
    if (!offset)
        s->phase_comp_chunks[dir] = 0;
    memcpy(&s->phase_comp_table[dir][offset], data, data_len);
    s->phase_comp_chunks[dir] |= 1u << (offset / PCAL_CHUNK_BYTES);
    irq_enable();
    if (s->phase_comp_chunks[0] != 0xffffffffu
        || s->phase_comp_chunks[1] != 0xffffffffu)
        return;
    uint32_t hash = 2166136261u;
    for (uint_fast8_t d = 0; d < 2; d++)
        for (uint_fast16_t i = 0; i < PHASE_COMP_PERIOD; i++)
            hash = (hash ^ (uint8_t)s->phase_comp_table[d][i])
                * 16777619u;
    s->phase_comp_table_hash = hash;
}
DECL_COMMAND(command_stepper_set_phase_comp_table,
             "stepper_set_phase_comp_table oid=%c dir=%c offset=%hu data=%*s");

enum {
    PC_CONFIG_OK, PC_CONFIG_PER_EDGE, PC_CONFIG_MIN_GAP,
    PC_CONFIG_TABLE_LIMIT, PC_CONFIG_BUSY
};

void
command_stepper_set_phase_comp_config(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    uint32_t per_edge = args[1];
    uint32_t min_gap = args[2];
    uint32_t table_limit = args[3];
    uint8_t error = PC_CONFIG_OK;
    if (pc_calibration_owner == s) {
        pc_calibration.error = PCAL_ERR_BUSY;
        error = PC_CONFIG_BUSY;
    } else if (!per_edge || per_edge > 16 || per_edge & (per_edge - 1)) {
        error = PC_CONFIG_PER_EDGE;
    } else if (!min_gap || min_gap > 25u * PHASE_COMP_TICKS_PER_US) {
        error = PC_CONFIG_MIN_GAP;
    } else if (!table_limit || table_limit > 127) {
        error = PC_CONFIG_TABLE_LIMIT;
    } else {
        irq_disable();
        if (s->phase_comp_enabled || s->count || !move_queue_empty(&s->mq)) {
            irq_enable();
            shutdown("Disable phase comp before changing its config");
        }
        if (s->phase_comp_per_edge != per_edge
            || s->phase_comp_table_limit != table_limit) {
            s->phase_comp_chunks[0] = s->phase_comp_chunks[1] = 0;
            s->phase_comp_table_hash = 0;
        }
        s->phase_comp_per_edge = per_edge;
        s->phase_comp_min_gap = min_gap;
        s->phase_comp_table_limit = table_limit;
        irq_enable();
    }
    sendf("stepper_phase_comp_config oid=%c error=%c per_edge=%u"
          " min_gap_ticks=%u max_amplitude=%c",
          args[0], error, s->phase_comp_per_edge,
          s->phase_comp_min_gap, s->phase_comp_table_limit);
}
DECL_COMMAND(command_stepper_set_phase_comp_config,
             "stepper_set_phase_comp_config oid=%c per_edge=%u"
             " min_gap_ticks=%u max_amplitude=%c");

void
command_stepper_set_phase_comp_enable(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    uint8_t enable = args[1] ? 1 : 0;
    uint32_t phase = args[2];
    irq_disable();
    if (enable && (!s->phase_comp_per_edge
                   || !s->phase_comp_table_limit
                   || s->phase_comp_chunks[0] != 0xffffffffu
                   || s->phase_comp_chunks[1] != 0xffffffffu))
        enable = 0;
    if (s->count || !move_queue_empty(&s->mq)) {
        irq_enable();
        shutdown("Can't change phase comp when stepper active");
    }
    if (s->phase_comp_enabled) {
        s->time.waketime = s->next_step_time =
            s->phase_comp_nominal_time;
    }
    s->phase_comp_nominal_time = HAVE_SINGLE_SCHEDULE
        && (s->flags & SF_SINGLE_SCHED) ? s->time.waketime : s->next_step_time;
    s->phase_comp_chain = 0;
    s->phase_comp_last_interval = 0;
    s->phase_comp_residual = 0;
    s->phase_comp_recovering = 0;
    if (enable)
        s->phase_comp_phase = phase;
    s->phase_comp_enabled = enable;
    irq_enable();
}
DECL_COMMAND(command_stepper_set_phase_comp_enable,
             "stepper_set_phase_comp_enable oid=%c enable=%c phase=%u");

void
command_stepper_get_phase_comp(uint32_t *args)
{
    struct stepper *s = stepper_oid_lookup(args[0]);
    irqstatus_t flag = irq_save();
    uint8_t enabled = s->phase_comp_enabled;
    uint8_t per_edge = s->phase_comp_per_edge;
    uint32_t phase = s->phase_comp_phase;
    uint32_t interval = s->interval;
    int32_t chain = s->phase_comp_chain;
    uint32_t hash = s->phase_comp_table_hash;
    uint8_t limit = s->phase_comp_table_limit;
    irq_restore(flag);
    sendf("stepper_phase_comp_status oid=%c enabled=%c per_edge=%u"
          " phase=%u interval=%u chain=%i table_hash=%u"
          " table_limit=%c",
          args[0], enabled, per_edge, phase, interval, chain, hash, limit);
}
DECL_COMMAND(command_stepper_get_phase_comp,
             "stepper_get_phase_comp oid=%c");

uint8_t
stepper_phase_cal_prepare(uint8_t oid, uint32_t epoch, uint8_t dir, uint32_t hash)
{
    struct stepper *s = stepper_oid_lookup(oid);
    if (pc_calibration_owner || s->count || !move_queue_empty(&s->mq)
        || s->phase_comp_enabled)
        return PCAL_ERR_BUSY;
    if (!s->phase_comp_per_edge || !s->phase_comp_table_limit)
        return PCAL_ERR_RANGE;
    uint8_t error = phase_cal_prepare(&pc_calibration, epoch, dir,
        s->phase_comp_per_edge, s->phase_comp_table_limit, hash);
    if (!error)
        pc_calibration_owner = s;
    return error;
}

uint8_t
stepper_phase_cal_check(uint8_t oid, uint32_t epoch, uint8_t idle)
{
    struct stepper *s = stepper_oid_lookup(oid);
    if (pc_calibration_owner != s)
        return PCAL_ERR_OWNER;
    if (epoch != pc_calibration.epoch)
        return PCAL_ERR_EPOCH;
    if (idle && (s->count || !move_queue_empty(&s->mq)))
        return PCAL_ERR_BUSY;
    return PCAL_OK;
}

uint8_t
stepper_phase_cal_status(uint32_t *pulse_ticks)
{
    struct stepper *s = pc_calibration_owner;
    if (!s)
        return 0;
    if (pulse_ticks)
        *pulse_ticks = s->step_pulse_ticks;
    return PSCAL_ACTIVE | (s->phase_comp_enabled ? PSCAL_ENABLED : 0);
}

void
stepper_phase_cal_release(void)
{
    pc_calibration_owner = NULL;
}

#endif


void
stepper_shutdown(void)
{
    uint8_t i;
    struct stepper *s;
    foreach_oid(i, s, command_config_stepper) {
        move_queue_clear(&s->mq);
        stepper_stop(&s->stop_signal, 0);
    }
}
DECL_SHUTDOWN(stepper_shutdown);
