# TMC2209 configuration
#
# Copyright (C) 2019  Stephan Oelze <stephan.oelze@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging
from . import tmc2208, tmc2130, tmc, tmc_uart

TMC_FREQUENCY=12000000.

Registers = dict(tmc2208.Registers)
Registers.update({
    "TCOOLTHRS":    0x14,
    "COOLCONF":     0x42,
    "SGTHRS":       0x40,
    "SG_RESULT":    0x41
})

ReadRegisters = tmc2208.ReadRegisters + ["SG_RESULT"]

Fields = dict(tmc2208.Fields)
Fields["COOLCONF"] = {
    "semin":        0x0F << 0,
    "seup":         0x03 << 5,
    "semax":        0x0F << 8,
    "sedn":         0x03 << 13,
    "seimin":       0x01 << 15
}
Fields["IOIN"] = {
    "enn":          0x01 << 0,
    "ms1":          0x01 << 2,
    "ms2":          0x01 << 3,
    "diag":         0x01 << 4,
    "pdn_uart":     0x01 << 6,
    "step":         0x01 << 7,
    "spread_en":    0x01 << 8,
    "dir":          0x01 << 9,
    "version":      0xff << 24
}
Fields["SGTHRS"] = {
    "sgthrs":       0xFF << 0
}
Fields["SG_RESULT"] = {
    "sg_result":    0x3FF << 0
}
Fields["TCOOLTHRS"] = {
    "tcoolthrs": 0xfffff
}

FieldFormatters = dict(tmc2208.FieldFormatters)


######################################################################
# TMC2209 current helper with MS35XX (domestic clone) chip detection
######################################################################

# IOIN (0x06) VERSION field: 0x21 for genuine TMC2209, 0x20 for the
# domestic MS35XX replacement.
MS_XX_VERSION = 0x20

class TMC2209CurrentHelper(tmc2130.TMCCurrentHelper):
    def __init__(self, config, mcu_tmc):
        super(TMC2209CurrentHelper, self).__init__(config, mcu_tmc)
        self.alt_run_current = config.getfloat(
            'run_current_ms35xx', None, above=0., maxval=tmc2130.MAX_CURRENT)
        self.alt_hold_current = config.getfloat(
            'hold_current_ms35xx', None, above=0., maxval=tmc2130.MAX_CURRENT)
        if self.alt_hold_current is not None and self.alt_run_current is None:
            raise config.error(
                "Option 'hold_current_ms35xx' in section [%s] requires"
                " 'run_current_ms35xx' to be set" % (config.get_name(),))
        self.chip_version = None
        self.chip_detect_failed = False
        self.ms35xx_applied = False
    def _query_ioin(self):
        # Retry a few times on transient uart errors before falling back
        # to the default current (see also TMCErrorCheck._query_register)
        reactor = self.printer.get_reactor()
        count = 0
        while 1:
            try:
                return self.mcu_tmc.get_register("IOIN")
            except self.printer.command_error:
                count += 1
                if count >= 3:
                    return None
                reactor.pause(reactor.monotonic() + 0.050)
    def handle_connect(self):
        if self.alt_run_current is None:
            return
        ioin = self._query_ioin()
        if ioin is None:
            self.chip_detect_failed = True
            logging.warning("TMC2209 %s: failed to read IOIN after retries, "
                            "initializing with default current", self.name)
            return
        self.chip_version = self.fields.get_field("version", ioin)
        if self.chip_version == MS_XX_VERSION:
            hold = self.alt_hold_current
            if hold is None:
                hold = self.req_hold_current
            orig_regs = self.fields.registers.copy()
            orig_hold = self.req_hold_current
            try:
                self.set_current(self.alt_run_current, hold, None)
                self.ms35xx_applied = True
            except self.printer.command_error as e:
                self.fields.registers.clear()
                self.fields.registers.update(orig_regs)
                self.req_hold_current = orig_hold
                logging.warning("TMC2209 %s: failed to apply MS35XX current "
                                "(%s), keeping default current",
                                self.name, str(e))


######################################################################
# TMC2209 printer object
######################################################################

class TMC2209:
    def __init__(self, config):
        # Setup mcu communication
        self.fields = tmc.FieldHelper(Fields, tmc2208.SignedFields,
                                      FieldFormatters)
        self.mcu_tmc = tmc_uart.MCU_TMC_uart(config, Registers, self.fields, 3,
                                             TMC_FREQUENCY)
        # Setup fields for UART
        self.fields.set_field("pdn_disable", True)
        self.fields.set_field("senddelay", 2) # Avoid tx errors on shared uart
        # Allow virtual pins to be created
        tmc.TMCVirtualPinHelper(config, self.mcu_tmc)
        # Register commands
        current_helper = TMC2209CurrentHelper(config, self.mcu_tmc)
        self.current_helper = current_helper
        cmdhelper = tmc.TMCCommandHelper(config, self.mcu_tmc, current_helper)
        cmdhelper.setup_register_dump(ReadRegisters)
        self.cmdhelper = cmdhelper
        self.get_phase_offset = cmdhelper.get_phase_offset
        self.query_phase = cmdhelper._query_phase
        # Setup basic register values
        self.fields.set_field("mstep_reg_select", True)
        tmc.TMCStealthchopHelper(config, self.mcu_tmc)
        tmc.TMCVcoolthrsHelper(config, self.mcu_tmc)
        # Allow other registers to be set from the config
        set_config_field = self.fields.set_config_field
        # GCONF
        set_config_field(config, "multistep_filt", True)
        # CHOPCONF
        set_config_field(config, "toff", 3)
        set_config_field(config, "hstrt", 5)
        set_config_field(config, "hend", 0)
        set_config_field(config, "tbl", 2)
        # COOLCONF
        set_config_field(config, "semin", 0)
        set_config_field(config, "seup", 0)
        set_config_field(config, "semax", 0)
        set_config_field(config, "sedn", 0)
        set_config_field(config, "seimin", 0)
        # IHOLDIRUN
        set_config_field(config, "iholddelay", 8)
        # PWMCONF
        set_config_field(config, "pwm_ofs", 36)
        set_config_field(config, "pwm_grad", 14)
        set_config_field(config, "pwm_freq", 1)
        set_config_field(config, "pwm_autoscale", True)
        set_config_field(config, "pwm_autograd", True)
        set_config_field(config, "pwm_reg", 8)
        set_config_field(config, "pwm_lim", 12)
        # TPOWERDOWN
        set_config_field(config, "tpowerdown", 20)
        # SGTHRS
        set_config_field(config, "sgthrs", 0)
    def get_status(self, eventtime=None):
        res = self.cmdhelper.get_status(eventtime)
        ch = self.current_helper
        # chip_version: None = not probed (no alt current configured),
        # "unknown" = probe failed after retries, "0xNN" = IOIN VERSION
        if ch.chip_detect_failed:
            res['chip_version'] = "unknown"
        elif ch.chip_version is None:
            res['chip_version'] = None
        else:
            res['chip_version'] = "0x%02x" % ch.chip_version
        # True only if MS35XX was detected and the alt current write passed
        # the IFCNT verification
        res['ms35xx_current_applied'] = ch.ms35xx_applied
        return res


def load_config_prefix(config):
    return TMC2209(config)
