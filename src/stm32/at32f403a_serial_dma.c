// AT32F403A UART5 DMA receive support
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "autoconf.h" // CONFIG_SERIAL_BAUD
#include "at32f403a_407.h" // UART5
#include "at32f403a_407_dma.h" // dma_init
#include "board/irq.h" // irq_save
#include "board/misc.h" // timer_read_time
#include "board/serial_irq.h" // serial_rx_byte
#include "command.h" // DECL_CONSTANT_STR
#include "sched.h" // DECL_TASK

#define RX_DMA_RING_SIZE 4096
#define RX_DMA_MASK (RX_DMA_RING_SIZE - 1)
#define RX_DMA_CHANNEL DMA1_CHANNEL3
#define RX_DMA_FLEX_ID DMA_FLEXIBLE_UART5_RX
#define RX_DMA_FLAGS (DMA1_FDT3_FLAG | DMA1_HDT3_FLAG | DMA1_DTERR3_FLAG)
#define RX_DMA_WRAP_US (RX_DMA_RING_SIZE * 10000000ULL / CONFIG_SERIAL_BAUD)
_Static_assert((uint64_t)CONFIG_CLOCK_FREQ * RX_DMA_RING_SIZE * 10
               / CONFIG_SERIAL_BAUD < 0x80000000u,
               "Serial receive DMA ring exceeds clock comparison range");

static uint8_t rx_dma_ring[RX_DMA_RING_SIZE], rx_dma_fault;
static uint16_t rx_dma_pos;
static uint32_t rx_dma_read, rx_dma_write, rx_dma_clock;
static uint32_t rx_dma_overruns, rx_dma_errors, rx_dma_uart_errors;
static uint32_t rx_dma_restarts;
DECL_CONSTANT_STR("SERIAL_RX_DMA", "UART5 circ dma1_ch3");

static void
at32_serial_rx_fail(uint32_t *counter)
{
    if (rx_dma_fault)
        return;
    rx_dma_fault = 1;
    (*counter)++;
    usart_interrupt_enable(UART5, USART_RDBF_INT, FALSE);
    usart_interrupt_enable(UART5, USART_IDLE_INT, FALSE);
    usart_interrupt_enable(UART5, USART_ERR_INT, FALSE);
    usart_dma_receiver_enable(UART5, FALSE);
    dma_channel_enable(RX_DMA_CHANNEL, FALSE);
    serial_rx_error();
}

void
at32_serial_rx_dma_error(void)
{
    irqstatus_t flag = irq_save();
    if (DMA1->sts & DMA1_DTERR3_FLAG)
        at32_serial_rx_fail(&rx_dma_errors);
    else
        at32_serial_rx_fail(&rx_dma_uart_errors);
    (void)UART5->sts;
    (void)UART5->dt;
    irq_restore(flag);
}

static int
at32_serial_rx_update(void)
{
    if (rx_dma_fault)
        return 0;
    uint32_t flags = DMA1->sts & RX_DMA_FLAGS;
    uint32_t remaining = RX_DMA_CHANNEL->dtcnt;
    if (flags != (DMA1->sts & RX_DMA_FLAGS)) {
        flags = DMA1->sts & RX_DMA_FLAGS;
        remaining = RX_DMA_CHANNEL->dtcnt;
        if (flags != (DMA1->sts & RX_DMA_FLAGS)) {
            sched_wake_tasks();
            return 0;
        }
    }
    if (flags & DMA1_DTERR3_FLAG) {
        at32_serial_rx_fail(&rx_dma_errors);
        return 0;
    }
    if (remaining > RX_DMA_RING_SIZE) {
        at32_serial_rx_fail(&rx_dma_errors);
        return 0;
    }
    uint16_t pos = (RX_DMA_RING_SIZE - remaining) & RX_DMA_MASK;
    uint32_t now = timer_read_time(), count;
    if (flags & DMA1_FDT3_FLAG) {
        if (pos >= rx_dma_pos
            || ((flags & DMA1_HDT3_FLAG)
                && (uint32_t)(now - rx_dma_clock)
                   >= timer_from_us(RX_DMA_WRAP_US))) {
            at32_serial_rx_fail(&rx_dma_overruns);
            return 0;
        }
        count = RX_DMA_RING_SIZE + pos - rx_dma_pos;
    } else {
        if (pos < rx_dma_pos) {
            sched_wake_tasks();
            return 0;
        }
        count = pos - rx_dma_pos;
    }
    DMA1->clr = flags;
    rx_dma_pos = pos;
    rx_dma_clock = now;
    rx_dma_write += count;
    if ((uint32_t)(rx_dma_write - rx_dma_read) >= RX_DMA_RING_SIZE) {
        at32_serial_rx_fail(&rx_dma_overruns);
        return 0;
    }
    return 1;
}

int
at32_serial_rx_dma_pending(void)
{
    uint16_t pos = (RX_DMA_RING_SIZE - RX_DMA_CHANNEL->dtcnt) & RX_DMA_MASK;
    return pos != rx_dma_pos || (DMA1->sts & RX_DMA_FLAGS);
}

static void
at32_serial_rx_start(void)
{
    usart_interrupt_enable(UART5, USART_RDBF_INT, FALSE);
    usart_interrupt_enable(UART5, USART_IDLE_INT, FALSE);
    usart_interrupt_enable(UART5, USART_ERR_INT, FALSE);
    usart_dma_receiver_enable(UART5, FALSE);
    dma_channel_enable(RX_DMA_CHANNEL, FALSE);
    (void)UART5->sts;
    (void)UART5->dt;
    dma_flag_clear(DMA1_GL3_FLAG);
    dma_data_number_set(RX_DMA_CHANNEL, RX_DMA_RING_SIZE);
    rx_dma_pos = rx_dma_read = rx_dma_write = 0;
    rx_dma_clock = timer_read_time();
    rx_dma_fault = 0;
    dma_channel_enable(RX_DMA_CHANNEL, TRUE);
    usart_dma_receiver_enable(UART5, TRUE);
    usart_interrupt_enable(UART5, USART_ERR_INT, TRUE);
    usart_interrupt_enable(UART5, USART_RDBF_INT, TRUE);
    usart_interrupt_enable(UART5, USART_IDLE_INT, TRUE);
}

void
at32_serial_rx_dma_init(void)
{
    crm_periph_clock_enable(CRM_DMA1_PERIPH_CLOCK, TRUE);
    dma_reset(RX_DMA_CHANNEL);
    dma_init_type di;
    dma_default_para_init(&di);
    di.buffer_size = sizeof(rx_dma_ring);
    di.direction = DMA_DIR_PERIPHERAL_TO_MEMORY;
    di.memory_base_addr = (uint32_t)rx_dma_ring;
    di.memory_data_width = DMA_MEMORY_DATA_WIDTH_BYTE;
    di.memory_inc_enable = TRUE;
    di.peripheral_base_addr = (uint32_t)&UART5->dt;
    di.peripheral_data_width = DMA_PERIPHERAL_DATA_WIDTH_BYTE;
    di.peripheral_inc_enable = FALSE;
    di.priority = DMA_PRIORITY_LOW;
    di.loop_mode_enable = TRUE;
    dma_init(RX_DMA_CHANNEL, &di);
    dma_flexible_config(DMA1, FLEX_CHANNEL3, RX_DMA_FLEX_ID);
    at32_serial_rx_start();
}

void
at32_serial_rx_drain_task(void)
{
    irqstatus_t flag = irq_save();
    int valid = at32_serial_rx_update();
    if (rx_dma_fault) {
        at32_serial_rx_start();
        rx_dma_restarts++;
        irq_restore(flag);
        return;
    }
    if (!valid) {
        irq_restore(flag);
        return;
    }
    if (!(UART5->sts & USART_IDLEF_FLAG))
        usart_interrupt_enable(UART5, USART_IDLE_INT, TRUE);
    uint32_t rd = rx_dma_read, count = rx_dma_write - rd;
    irq_restore(flag);
    if (!count)
        return;
    uint_fast8_t room = serial_rx_room();
    if (count > room)
        count = room;
    uint32_t end = rd + count;
    while (rd != end) {
        serial_rx_byte(rx_dma_ring[rd & RX_DMA_MASK]);
        rd++;
    }
    flag = irq_save();
    if (!at32_serial_rx_update() && !rx_dma_fault)
        at32_serial_rx_fail(&rx_dma_errors);
    if (!rx_dma_fault) {
        rx_dma_read = rd;
        if (count && rx_dma_write != rd)
            sched_wake_tasks();
    }
    irq_restore(flag);
}
DECL_TASK(at32_serial_rx_drain_task);

void
command_get_serial_rx_dma(uint32_t *args)
{
    sendf("serial_rx_dma overruns=%u dma_errors=%u uart_errors=%u restarts=%u",
          rx_dma_overruns, rx_dma_errors, rx_dma_uart_errors, rx_dma_restarts);
}
DECL_COMMAND_FLAGS(command_get_serial_rx_dma, HF_IN_SHUTDOWN,
                   "get_serial_rx_dma");
