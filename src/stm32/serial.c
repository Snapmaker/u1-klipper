// STM32 serial
//
// Copyright (C) 2019  Kevin O'Connor <kevin@koconnor.net>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "autoconf.h" // CONFIG_SERIAL_BAUD
#include "board/armcm_boot.h" // armcm_enable_irq
#include "board/serial_irq.h" // serial_rx_byte
#include "board/irq.h" // irq_save
#include "command.h" // DECL_CONSTANT_STR
#include "internal.h" // enable_pclock
#include "sched.h" // DECL_INIT
#if CONFIG_PHASE_COMP
#include "board/phase_stepping/calibration_timer_ext.h" // timer_register_phase_cal_irq
#endif

// Select the configured serial port
#if CONFIG_STM32_SERIAL_USART1
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PA10,PA9");
  #define GPIO_Rx GPIO('A', 10)
  #define GPIO_Tx GPIO('A', 9)
  #define USARTx USART1
  #define USARTx_IRQn USART1_IRQn
#elif CONFIG_STM32_SERIAL_USART1_ALT_PB7_PB6
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PB7,PB6");
  #define GPIO_Rx GPIO('B', 7)
  #define GPIO_Tx GPIO('B', 6)
  #define USARTx USART1
  #define USARTx_IRQn USART1_IRQn
#elif CONFIG_STM32_SERIAL_USART2
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PA3,PA2");
  #define GPIO_Rx GPIO('A', 3)
  #define GPIO_Tx GPIO('A', 2)
  #define USARTx USART2
  #define USARTx_IRQn USART2_IRQn
#elif CONFIG_STM32_SERIAL_USART2_ALT_PD6_PD5
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PD6,PD5");
  #define GPIO_Rx GPIO('D', 6)
  #define GPIO_Tx GPIO('D', 5)
  #define USARTx USART2
  #define USARTx_IRQn USART2_IRQn
#elif CONFIG_STM32_SERIAL_USART3
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PB11,PB10");
  #define GPIO_Rx GPIO('B', 11)
  #define GPIO_Tx GPIO('B', 10)
  #define USARTx USART3
  #define USARTx_IRQn USART3_IRQn
#elif CONFIG_STM32_SERIAL_USART3_ALT_PD9_PD8
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PD9,PD8");
  #define GPIO_Rx GPIO('D', 9)
  #define GPIO_Tx GPIO('D', 8)
  #define USARTx USART3
  #define USARTx_IRQn USART3_IRQn
#elif CONFIG_STM32_SERIAL_AT_USART5_PB8_PB9 || CONFIG_STM32_USBCANBUS_PA11_PA12_AND_SERIAL_USART5_PB8_PB9
  DECL_CONSTANT_STR("RESERVE_PINS_serial", "PB9,PB8");
  #define GPIO_Rx GPIO('B', 8)
  #define GPIO_Tx GPIO('B', 9)
  #define USARTx UART5
  #define USARTx_IRQn UART5_IRQn
#endif

#if CONFIG_AT32_SERIAL_RX_DMA
#define CR1_FLAGS (USART_CR1_UE | USART_CR1_RE | USART_CR1_TE   \
                   | USART_CR1_RXNEIE | USART_CR1_IDLEIE)
#else
#define CR1_FLAGS (USART_CR1_UE | USART_CR1_RE | USART_CR1_TE   \
                   | USART_CR1_RXNEIE)
#endif

void
USARTx_IRQHandler(void)
{
    uint32_t sr = USARTx->SR;
#if CONFIG_AT32_SERIAL_RX_DMA
    if (sr & (USART_SR_ORE | USART_SR_FE | USART_SR_NE))
        at32_serial_rx_dma_error();
    else {
        if (sr & USART_SR_IDLE) {
            if ((USARTx->CR1 & USART_CR1_IDLEIE)
                || at32_serial_rx_dma_pending()) {
                USARTx->CR1 &= ~USART_CR1_IDLEIE;
                sched_wake_tasks();
            }
        } else if (!(USARTx->CR1 & USART_CR1_IDLEIE)) {
            USARTx->CR1 |= USART_CR1_IDLEIE;
        }
        if (sr & USART_SR_RXNE)
            sched_wake_tasks();
    }
#else
    if (sr & (USART_SR_RXNE | USART_SR_ORE)) {
        // The ORE flag is automatically cleared by reading SR, followed
        // by reading DR.
        serial_rx_byte(USARTx->DR);
    }
#endif
    if (sr & USART_SR_TXE && USARTx->CR1 & USART_CR1_TXEIE) {
        uint8_t data;
        int ret = serial_get_tx_byte(&data);
        if (ret) {
#if CONFIG_AT32_SERIAL_RX_DMA
            USARTx->CR1 &= ~USART_CR1_TXEIE;
#else
            USARTx->CR1 = CR1_FLAGS;
#endif
        } else
            USARTx->DR = data;
    }
}

void
serial_enable_tx_irq(void)
{
#if CONFIG_AT32_SERIAL_RX_DMA
    irqstatus_t flag = irq_save();
    USARTx->CR1 |= USART_CR1_TXEIE;
    irq_restore(flag);
#else
    USARTx->CR1 = CR1_FLAGS | USART_CR1_TXEIE;
#endif
}

void
serial_init(void)
{
    enable_pclock((uint32_t)USARTx);

    uint32_t pclk = get_pclock_frequency((uint32_t)USARTx);
    uint32_t div = DIV_ROUND_CLOSEST(pclk, CONFIG_SERIAL_BAUD);
    USARTx->BRR = (((div / 16) << USART_BRR_DIV_Mantissa_Pos)
                   | ((div % 16) << USART_BRR_DIV_Fraction_Pos));
#if CONFIG_AT32_SERIAL_RX_DMA
    at32_serial_rx_dma_init();
#endif
    USARTx->CR1 = CR1_FLAGS;
    armcm_enable_irq(USARTx_IRQHandler, USARTx_IRQn, 0);
#if CONFIG_PHASE_COMP && CONFIG_MACH_AT32F403A
    timer_register_phase_cal_irq(USARTx_IRQn);
#endif

    gpio_peripheral(GPIO_Rx, GPIO_FUNCTION(7), 1);
    gpio_peripheral(GPIO_Tx, GPIO_FUNCTION(7), 0);

  #if CONFIG_STM32_SERIAL_AT_USART5_PB8_PB9 || CONFIG_STM32_USBCANBUS_PA11_PA12_AND_SERIAL_USART5_PB8_PB9
    extern void mcu_uart_gpio_remap();
    mcu_uart_gpio_remap();
  #endif
}
DECL_INIT(serial_init);
