# Stepper phase compensation
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import hashlib, json, logging, math, os
import asyncfilereader, queuefile
from . import stepper_enable

PHASE_TABLE_SIZE = 1024
TABLE_CHUNK = 32
MAX_AMPLITUDE = 16
PHASE_CONFIG_FILE = "phase_stepping.json"
DEFAULT_PHASE_CONFIG = {'auto_enable': True}
TRINAMIC_DRIVERS = ["tmc2130", "tmc2208", "tmc2209", "tmc2240", "tmc2660",
    "tmc5160"]
STATUS_FMT = ("stepper_phase_comp_status oid=%c enabled=%c per_edge=%u"
              " phase=%u interval=%u chain=%i table_hash=%u"
              " table_limit=%c")
STATUS_DIAG_FMT = ("stepper_phase_comp_status oid=%c enabled=%c per_edge=%u"
              " phase=%u interval=%u chain=%i max_chain=%i edges=%u"
              " fade_n=%u clamp_n=%u rev_n=%u unwind_n=%u inv_n=%u"
              " enable_n=%u disable_n=%u stop_n=%u drop_clamp_n=%u"
              " dt_cap_n=%u table_hash=%u table_limit=%c")
POOL_FMT = "phase_comp_diag_pool total=%u free=%u tracked=%u free_min=%u"


class TableError(Exception):
    pass


def table_checksum(data):
    payload = {key: value for key, value in data.items() if key != 'sha256'}
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'),
                     ensure_ascii=True, allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def table_hash(tables):
    # MCU direction 0 is reverse, direction 1 is forward (FNV-1a).
    value = 2166136261
    for table in reversed(tables):
        for entry in table:
            value = ((value ^ (entry & 0xff)) * 16777619) & 0xffffffff
    return value


class PhaseStepper:
    def __init__(self, config, manager):
        self.printer = config.get_printer()
        self.manager = manager
        self.stepper_name = ' '.join(config.get_name().split()[1:])
        sconfig = config.getsection(self.stepper_name)
        self.full_steps = sconfig.getint('full_steps_per_rotation', 200,
                                        minval=1)
        self.snapmaker_dir = manager.snapmaker_dir
        table_name = 'phase_compensation_step_%s.json' % self.stepper_name
        tables = config.get('tables', table_name)
        name = os.path.basename(tables)
        legacy_prefix = 'phase_compensation_step_%s_ms' % self.stepper_name
        if (name.startswith(legacy_prefix) and name.endswith('.json')
                and name[len(legacy_prefix):-5].isdigit()):
            tables = os.path.join(os.path.dirname(tables), table_name)
        if not os.path.isabs(tables):
            tables = os.path.join(self.snapmaker_dir, tables)
        self.tables_file = os.path.realpath(tables)
        self.calibration_tables_file = os.path.join(
            self.snapmaker_dir, table_name)
        self.table_error = None
        self.calibration_valid = False
        self.active_metadata = None
        self.amplitude_reference16 = config.getfloat(
            'max_amplitude_16', None, above=0.)
        legacy = config.get('max_amplitude', None)
        if legacy is not None and self.amplitude_reference16 is not None:
            raise config.error(
                'Choose max_amplitude OR max_amplitude_16, never both')
        self.legacy_amplitude_limit = (
            config.getint('max_amplitude', MAX_AMPLITUDE, minval=1, maxval=127)
            if self.amplitude_reference16 is None else None)
        self.max_amplitude = (self.legacy_amplitude_limit
                              if self.legacy_amplitude_limit is not None
                              else 1)
        self.min_gap = config.getfloat('min_gap', 2.,
                                       minval=0.5, maxval=20.)
        self.phase_active = False
        self.expected_hash = None
        self.mcu_stepper = None
        self.tmc = None
        self.oid = None
        self.per_edge = None
        self.config_cmd = self.table_cmd = self.enable_cmd = None
        self.status_cmd = self.pool_cmd = None
        self.diagnostics = False
        self.status_mutex = self.printer.get_reactor().mutex()
        self.printer.register_event_handler(
            'klippy:mcu_identify', self._handle_mcu_identify)
        self.printer.register_event_handler(
            'klippy:connect', self._handle_connect)

    def _handle_mcu_identify(self):
        self.phase_active = False
        self.calibration_valid = False
        self.manager._update_monitor()
        self.expected_hash = None
        kin = self.printer.lookup_object('toolhead').get_kinematics()
        for s in kin.get_steppers():
            if s.get_name() == self.stepper_name:
                self.mcu_stepper = s
                break
        if self.mcu_stepper is None:
            raise self.printer.config_error(
                "phase_stepping: %s is not a kinematics stepper"
                % self.stepper_name)
        for driver in TRINAMIC_DRIVERS:
            self.tmc = self.printer.lookup_object(
                '%s %s' % (driver, self.stepper_name), None)
            if self.tmc is not None:
                break
        if self.tmc is None:
            raise self.printer.config_error(
                "phase_stepping: no trinamic driver for %s"
                % self.stepper_name)
        _, phases = self.tmc.get_phase_offset()
        if phases < 64 or phases & (phases - 1):
            raise self.printer.config_error(
                "phase_stepping: %s: %d phases per electrical cycle is "
                "not a power of two >= 64 (microsteps below 16?)"
                % (self.stepper_name, phases))
        self.per_edge = 1024 // phases
        try:
            microsteps = self._configure_geometry()
        except ValueError as exc:
            raise self.printer.config_error(
                'phase_stepping: %s: %s' % (self.stepper_name, exc))
        logging.info('phase_stepping geometry %s microsteps=%d stride=%d '
                     'amplitude_reference16=%s actual_limit=%d',
                     self.stepper_name, microsteps, self.per_edge,
                     self.amplitude_reference16, self.max_amplitude)
        self.oid = self.mcu_stepper.get_oid()

    def _configure_geometry(self):
        if type(self.per_edge) is not int or self.per_edge not in (1, 2, 4, 8, 16):
            raise ValueError('Unsupported phase stride')
        microsteps = 256 // self.per_edge
        reference = self.amplitude_reference16
        if reference is None:
            limit = self.legacy_amplitude_limit
            if limit is None:
                limit = MAX_AMPLITUDE
            if type(limit) is not int or not 1 <= limit <= 127:
                raise ValueError('max_amplitude must be an integer from 1 to 127')
        else:
            if self.legacy_amplitude_limit is not None:
                raise ValueError('Choose max_amplitude or max_amplitude_16')
            if (type(reference) not in (int, float)
                    or not math.isfinite(reference) or reference <= 0.):
                raise ValueError('max_amplitude_16 must be positive and finite')
            requested = reference * (microsteps / 16.)
            limit = max(1., min(127., requested))
            if limit != requested:
                logging.warning('phase_stepping: %s: amplitude limit %.6g'
                                ' clamped to %.6g at %d microsteps',
                                self.stepper_name, requested, limit, microsteps)
            limit = math.floor(limit + 1.e-12)
        self.max_amplitude = limit
        stepper = self.mcu_stepper
        distance = stepper.get_step_dist()
        rotation, steps = stepper.get_rotation_distance()
        if (not all(math.isfinite(v) and v > 0. for v in (rotation, steps))
                or not math.isclose(rotation / steps, distance,
                                    rel_tol=1.e-10, abs_tol=1.e-14)):
            raise ValueError('Rotation distance and step distance differ')
        if self.tmc.get_phase_offset()[1] != 4 * microsteps:
            raise ValueError('Driver phase count and microsteps differ')
        clock_hz = int(stepper.get_mcu().get_constants()['CLOCK_FREQ'])
        if (type(distance) not in (int, float)
                or not math.isfinite(distance) or distance <= 0.
                or clock_hz <= 0 or type(self.min_gap) not in (int, float)
                or not math.isfinite(self.min_gap) or self.min_gap <= 0.):
            raise ValueError('Invalid motor geometry')
        return microsteps

    def _handle_connect(self):
        mcu = self.mcu_stepper.get_mcu()
        self.config_cmd = mcu.lookup_query_command(
            "stepper_set_phase_comp_config oid=%c per_edge=%u"
            " min_gap_ticks=%u max_amplitude=%c",
            "stepper_phase_comp_config oid=%c error=%c per_edge=%u"
            " min_gap_ticks=%u max_amplitude=%c", oid=self.oid)
        self.table_cmd = mcu.lookup_command(
            "stepper_set_phase_comp_table oid=%c dir=%c offset=%hu"
            " data=%*s")
        self.enable_cmd = mcu.lookup_command(
            "stepper_set_phase_comp_enable oid=%c enable=%c phase=%u")
        self.diagnostics = bool(mcu.get_constants().get(
            'PHASE_COMP_DIAGNOSTICS'))
        status_fmt = STATUS_DIAG_FMT if self.diagnostics else STATUS_FMT
        self.status_cmd = mcu.lookup_query_command(
            "stepper_get_phase_comp oid=%c", status_fmt, oid=self.oid)
        if self.diagnostics:
            self.pool_cmd = mcu.lookup_query_command(
                "get_phase_comp_diag_pool", POOL_FMT)
        enable = self.printer.lookup_object('stepper_enable').lookup_enable(
            self.stepper_name)
        enable.register_state_callback(self._motor_state_changed)
        enable.register_disable_callback(self._prepare_motor_disable)
        self._refresh_calibration_valid()

    def _prepare_motor_disable(self, print_time):
        if self.printer.is_shutdown():
            return print_time
        toolhead = self.printer.lookup_object('toolhead')
        try:
            toolhead.flush_step_generation()
            try:
                enabled = self.status()['enabled']
            except self.printer.command_error:
                logging.exception(
                    "phase_stepping: %s status query failed before motor disable",
                    self.stepper_name)
                # Query failure must not prevent disabling.
                enabled = True
            if enabled:
                through = max(print_time, toolhead.step_gen_time
                              + stepper_enable.DISABLE_STALL_TIME)
                if through > toolhead.print_time:
                    toolhead.dwell(through - toolhead.print_time)
                self.disable(allow_query_failure=True)
        except Exception:
            self.phase_active = False
            self.manager._update_monitor()
            raise
        return toolhead.get_last_move_time()

    def _motor_state_changed(self, print_time, enabled):
        if not enabled:
            # A powered-down driver needs a fresh phase read before reuse.
            self.phase_active = False
            self.manager._update_monitor()

    def status(self):
        with self.status_mutex:
            return self.status_cmd.send([self.oid])

    def status_text(self, st=None):
        if st is None:
            st = self.status()
        if not self.diagnostics:
            return ("%s[on=%d ph=%d iv=%d ch=%d tbl=%08x limit=%d]"
                    % (self.stepper_name, st['enabled'], st['phase'] & 1023,
                       st['interval'], st['chain'], st['table_hash'],
                       st['table_limit']))
        return ("%s[on=%d ph=%d iv=%d ch=%d mx=%d e=%d fd=%d cl=%d rv=%d"
                " uw=%d dl=%d dc=%d inv=%d en=%d dis=%d st=%d tbl=%08x"
                " limit=%d]"
                % (self.stepper_name, st['enabled'], st['phase'] & 1023,
                   st['interval'], st['chain'], st['max_chain'],
                   st['edges'], st['fade_n'], st['clamp_n'], st['rev_n'],
                   st['unwind_n'], st['drop_clamp_n'], st['dt_cap_n'],
                   st['inv_n'], st['enable_n'], st['disable_n'], st['stop_n'],
                   st['table_hash'], st['table_limit']))

    def table_metadata(self):
        return dict(version=1, stepper=self.stepper_name,
                    microsteps=256 // self.per_edge,
                    full_steps_per_rotation=self.full_steps,
                    dir_inverted=bool(self.mcu_stepper.get_dir_inverted()[0]))

    def table_document(self, data, calibration=None):
        fwd, rev = self._parse_tables(data)
        document = dict(self.table_metadata(), fwd=fwd, rev=rev)
        if calibration is not None:
            document['calibration'] = calibration
        document['sha256'] = table_checksum(document)
        return document

    def _validate_document(self, data):
        if not isinstance(data, dict):
            raise ValueError('table must contain a JSON object')
        metadata = self.table_metadata()
        # Check legacy encoding fields when present.
        legacy = dict(format='phase_compensation', compensation='step',
                      phase_count=PHASE_TABLE_SIZE,
                      encoding='step_offset_1_16', direction='mcu_dir')
        metadata.update((key, value) for key, value in legacy.items()
                        if key in data)
        for key, expected in metadata.items():
            actual = data.get(key)
            if type(actual) is not type(expected) or actual != expected:
                raise ValueError('%s mismatch: table=%r, current=%r'
                                 % (key, actual, expected))
        checksum = data.get('sha256')
        if not isinstance(checksum, str) or checksum != table_checksum(data):
            raise ValueError('table SHA256 mismatch or missing checksum')
        return self._parse_tables(data)

    def _load_tables(self, path=None):
        if path is None:
            path = self.tables_file
        try:
            if os.path.dirname(os.path.realpath(path)) != self.snapmaker_dir:
                raise ValueError('table must be in %s' % self.snapmaker_dir)
            reader = asyncfilereader.get_async_file_io()
            request = reader.submit_read(path, parse_json=True)
            data = reader.wait(request, self.printer.get_reactor())
            tables = self._validate_document(data)
        except Exception as e:
            if path == self.tables_file:
                self.calibration_valid = False
            self.table_error = str(e)
            logging.warning('phase_stepping: %s: skipped table %s: %s',
                            self.stepper_name, path, e)
            raise TableError(str(e)) from e
        if path == self.tables_file:
            self.calibration_valid = True
        self.table_error = None
        return tables

    def _refresh_calibration_valid(self):
        try:
            self._load_tables()
        except TableError:
            pass

    def _parse_tables(self, data):
        if not isinstance(data, dict):
            raise self.printer.command_error(
                "phase_stepping: %s: tables file must contain an object"
                % self.stepper_name)
        obsolete = {'speed_profile', 'low_mm_s', 'middle_mm_s',
                    'high_mm_s', 'low_fwd', 'low_rev', 'middle_fwd',
                    'middle_rev', 'high_fwd', 'high_rev'}
        if obsolete.intersection(data):
            raise self.printer.command_error(
                'phase_stepping: %s: only one fwd/rev table is supported; '
                'recalibrate or explicitly export a single table'
                % self.stepper_name)
        raw_tables = [(key, data.get(key)) for key in ('fwd', 'rev')]
        tables = []
        for key, table in raw_tables:
            if (not isinstance(table, list)
                    or len(table) != PHASE_TABLE_SIZE):
                raise self.printer.command_error(
                    "phase_stepping: %s: table '%s' must be a list of "
                    "%d entries" % (self.stepper_name, key,
                                    PHASE_TABLE_SIZE))
            limit = self.max_amplitude
            if any(type(v) is not int for v in table):
                raise self.printer.command_error(
                    "phase_stepping: %s: table '%s' must contain only"
                    " integer entries" % (self.stepper_name, key))
            if any(v < -limit or v > limit for v in table):
                raise self.printer.command_error(
                    "phase_stepping: %s: table '%s' has entries outside "
                    "-%d..%d" % (self.stepper_name, key,
                                              limit, limit))
            prev = table[-1]
            for v in table:
                if abs(v - prev) > limit:
                    raise self.printer.command_error(
                        "phase_stepping: %s: table '%s' has adjacent "
                        "entries differing by more than %d"
                        % (self.stepper_name, key, limit))
                prev = v
            # Validate table jumps at the MCU phase stride.
            if self.per_edge is not None:
                for phase, v in enumerate(table):
                    next_v = table[(phase + self.per_edge)
                                   % PHASE_TABLE_SIZE]
                    if abs(next_v - v) > 6:
                        raise self.printer.command_error(
                            "phase_stepping: %s: table '%s' changes by more"
                            " than 6 over one motor step at phase %d"
                            % (self.stepper_name, key, phase))
            tables.append(table)
        return tables

    def _send_table(self, table, direction):
        for offset in range(0, PHASE_TABLE_SIZE, TABLE_CHUNK):
            chunk = bytes(x & 0xff for x in
                          table[offset:offset + TABLE_CHUNK])
            self.table_cmd.send([self.oid, direction, offset, chunk])

    def apply_tables(self, tables, settle=0.3, check_delay=0.05):
        # Temporary calibration tables must not change the selected profile.
        if len(tables) != 2:
            raise self.printer.command_error(
                'phase_stepping: forward and reverse tables are required')
        tables = self._parse_tables(dict(zip(('fwd', 'rev'), tables)))
        expected = table_hash(tables)
        enable = self.printer.lookup_object('stepper_enable').lookup_enable(
            self.stepper_name)
        if not enable.is_motor_enabled():
            raise self.printer.command_error(
                "phase_stepping: %s motors are off" % self.stepper_name)
        self.printer.lookup_object('toolhead').wait_moves()
        reactor = self.printer.get_reactor()
        reactor.pause(reactor.monotonic() + settle)
        phase = self.tmc.query_phase()
        reactor.pause(reactor.monotonic() + check_delay)
        phase2 = self.tmc.query_phase()
        if phase != phase2 or not 0 <= phase < PHASE_TABLE_SIZE:
            raise self.printer.command_error(
                "phase_stepping: %s driver phase is invalid or moving"
                % self.stepper_name)
        self.enable_cmd.send([self.oid, 0, 0])
        self.expected_hash = None
        try:
            mcu = self.mcu_stepper.get_mcu()
            expected_config = (self.per_edge,
                               int(mcu.seconds_to_clock(self.min_gap * 1e-6)),
                               self.max_amplitude)
            config = self.config_cmd.send([self.oid] + list(expected_config))
            if config['error']:
                reason = {1: 'invalid per_edge', 2: 'invalid min_gap_ticks',
                          3: 'invalid max_amplitude', 4: 'calibration busy'}
                raise self.printer.command_error(
                    "phase_stepping: %s MCU rejected config: %s (%s)"
                    % (self.stepper_name,
                       reason.get(config['error'], 'unknown error %d'
                                  % config['error']), expected_config))
            actual_config = tuple(config[key] for key in
                                  ('per_edge', 'min_gap_ticks', 'max_amplitude'))
            if actual_config != expected_config:
                raise self.printer.command_error(
                    "phase_stepping: %s MCU config mismatch (%s != %s)"
                    % (self.stepper_name, actual_config, expected_config))
            self._send_table(tables[0], 1)
            self._send_table(tables[1], 0)
            actual = self.status()['table_hash']
            if actual != expected:
                raise self.printer.command_error(
                    "phase_stepping: %s table hash mismatch (%08x != %08x)"
                    % (self.stepper_name, actual, expected))
            self.enable_cmd.send([self.oid, 1, phase])
            status = self.status()
            if not status['enabled'] or status['table_hash'] != expected:
                raise self.printer.command_error(
                    "phase_stepping: %s did not enable the verified table"
                    % self.stepper_name)
            self.expected_hash = expected
            return status
        except Exception:
            try:
                self.enable_cmd.send([self.oid, 0, 0])
            except Exception:
                logging.exception("phase_stepping: cannot disable failed upload")
            raise

    def enable(self, required=False):
        try:
            tables = self._load_tables()
        except TableError:
            # Retain a running table only while its motor identity still fits.
            if (self.phase_active
                    and self.active_metadata != self.table_metadata()):
                self.disable()
            if required:
                raise
            return False
        enable = self.printer.lookup_object('stepper_enable').lookup_enable(
            self.stepper_name)
        if not enable.is_motor_enabled():
            raise self.printer.command_error(
                "phase_stepping: %s motors are off" % self.stepper_name)
        if self.phase_active:
            status = self.status()
            if status['enabled']:
                expected = table_hash(tables)
                if (self.active_metadata == self.table_metadata()
                        and status['table_hash'] == expected):
                    self.expected_hash = expected
                    self.manager._update_monitor()
                    return True
                self.disable()
        status = self.apply_tables(tables)
        self.phase_active = True
        self.active_metadata = self.table_metadata()
        self.manager._update_monitor()
        logging.info("phase_stepping: %s enabled (per_edge %d, min_gap %.1fus) %s",
                     self.stepper_name, self.per_edge, self.min_gap,
                     self.status_text(status))
        return True

    def disable(self, allow_query_failure=False):
        toolhead = self.printer.lookup_object('toolhead')
        toolhead.wait_moves()
        reactor = self.printer.get_reactor()
        reactor.pause(reactor.monotonic() + 0.05)
        self.enable_cmd.send([self.oid, 0, 0])
        try:
            params = self.status()
        except self.printer.command_error:
            if not allow_query_failure:
                raise
            logging.exception(
                "phase_stepping: %s status query failed during motor disable",
                self.stepper_name)
            params = None
        if params is not None and params['enabled']:
            raise self.printer.command_error(
                "phase_stepping: %s did not disable" % self.stepper_name)
        self.phase_active = False
        self.manager._update_monitor()
        if params is not None:
            logging.info("phase_stepping: %s disabled %s", self.stepper_name,
                         self.status_text(params))


class PhaseStepping:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.steppers = {}
        self.snapmaker_dir = os.path.realpath(
            self.printer.get_snapmaker_config_dir())
        self.state_path = os.path.join(self.snapmaker_dir, PHASE_CONFIG_FILE)
        try:
            state = self.printer.load_snapmaker_config_file(
                self.state_path, DEFAULT_PHASE_CONFIG,
                create_if_not_exist=True)
        except Exception:
            logging.exception("phase_stepping: cannot load %s",
                              self.state_path)
            state = DEFAULT_PHASE_CONFIG
        if not isinstance(state, dict):
            logging.warning("phase_stepping: invalid state in %s",
                            self.state_path)
            state = DEFAULT_PHASE_CONFIG
        self.auto_enable = state.get('auto_enable')
        if type(self.auto_enable) is not bool:
            logging.warning("phase_stepping: invalid auto_enable in %s",
                            self.state_path)
            self.auto_enable = False
        logging.info("phase_stepping: auto_enable=%d from %s",
                     self.auto_enable, self.state_path)
        self.monitor_interval = 0.
        self._monitor_section = None
        self.monitor_timer = None
        self.monitor_running = False
        self.monitor_failed = False
        self._suspended = set()
        self._resume_enabled = None
        self.printer.register_event_handler('klippy:ready', self._handle_ready)
        self.printer.register_event_handler('klippy:shutdown',
                                            self._update_monitor)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_command(
            'PHASE_STEPPING_ENABLE', self.cmd_ENABLE,
            desc=self.cmd_ENABLE_help)
        gcode.register_command(
            'PHASE_STEPPING_DISABLE', self.cmd_DISABLE,
            desc=self.cmd_DISABLE_help)
        gcode.register_command(
            'PHASE_STEPPING_AUTO_ENABLE', self.cmd_AUTO_ENABLE,
            desc=self.cmd_AUTO_ENABLE_help)
        gcode.register_command(
            'PHASE_STEPPING_STATUS', self.cmd_STATUS,
            desc=self.cmd_STATUS_help)

    def add_stepper(self, ps, config):
        interval = config.getfloat('monitor_interval', None, minval=0.)
        if interval is not None:
            if not math.isfinite(interval):
                raise config.error("monitor_interval must be finite")
            if (self._monitor_section is not None
                    and interval != self.monitor_interval):
                raise config.error(
                    "monitor_interval differs between [%s] and [%s]"
                    % (self._monitor_section, config.get_name()))
            self.monitor_interval = interval
            self._monitor_section = config.get_name()
        self.steppers[ps.stepper_name] = ps

    def _disable_all(self):
        error = None
        for name in sorted(self.steppers):
            try:
                ps = self.steppers[name]
                if ps.status()['enabled']:
                    ps.disable()
                else:
                    ps.phase_active = False
            except Exception as e:
                logging.exception("phase_stepping: cannot disable %s", name)
                if error is None:
                    error = e
        self._update_monitor()
        if error is not None:
            raise error

    def _enable_all(self):
        return self._restore_enabled(self.steppers)

    def _disable_after_error(self, names, error):
        unconfirmed = []
        for name in sorted(names):
            ps = self.steppers[name]
            try:
                ps.disable()
            except Exception as exc:
                logging.exception("phase_stepping: cannot disable %s", name)
                try:
                    if ps.status()['enabled']:
                        ps.expected_hash = None
                        unconfirmed.append('%s: %s' % (name, exc))
                    else:
                        ps.phase_active = False
                except Exception as status_error:
                    logging.exception("phase_stepping: cannot confirm %s off",
                                      name)
                    ps.expected_hash = None
                    unconfirmed.append('%s: %s' % (name, status_error))
        self._update_monitor()
        if unconfirmed:
            raise self.printer.command_error(
                'phase_stepping: %s; cannot confirm compensation off: %s'
                % (error, '; '.join(unconfirmed))) from error
        return False

    def _restore_enabled(self, names):
        names = sorted(names)
        try:
            for name in names:
                if not self.steppers[name].enable():
                    raise TableError('%s table was not enabled' % name)
        except Exception as error:
            logging.exception("phase_stepping: cannot enable compensation")
            return self._disable_after_error(names, error)
        return True

    def suspend(self, reason):
        if reason in self._suspended:
            return
        if not self._suspended:
            try:
                enabled = {name: bool(ps.phase_active and
                                      ps.status()['enabled'])
                           for name, ps in self.steppers.items()}
                self._disable_all()
            except Exception as e:
                raise self.printer.command_error(
                    "phase_stepping: cannot suspend for %s: %s"
                    % (reason, e))
            self._resume_enabled = enabled
        self._suspended.add(reason)

    def resume(self, reason):
        if reason not in self._suspended:
            return
        self._suspended.remove(reason)
        if self._suspended:
            return
        enabled = self._resume_enabled or {}
        self._resume_enabled = None
        self._restore_enabled(name for name in enabled if enabled[name])

    def _handle_ready(self):
        if self.monitor_timer is not None:
            return
        reactor = self.printer.get_reactor()
        self.monitor_timer = reactor.register_timer(self._monitor)
        self._update_monitor()

    def _ready_to_enable(self):
        toolhead = self.printer.lookup_object('toolhead')
        eventtime = self.printer.get_reactor().monotonic()
        homed = toolhead.get_kinematics().get_status(eventtime)['homed_axes']
        enable = self.printer.lookup_object('stepper_enable')
        return ('x' in homed and 'y' in homed
                and all(enable.lookup_enable(name).is_motor_enabled()
                        for name in self.steppers))

    def _is_homing_override_active(self):
        homing = self.printer.lookup_object('homing_xyz_override', None)
        return homing is not None and homing.is_homing

    def notify_g28_begin(self):
        self._disable_all()

    def notify_g28_end(self):
        if (not self._suspended and self.auto_enable
                and not self.printer.is_shutdown() and self._ready_to_enable()):
            self._restore_enabled(self.steppers)

    def _save_auto_enable(self, enabled):
        state = {'auto_enable': enabled}
        try:
            queuefile.sync_write_file(
                self.printer.get_reactor(), self.state_path,
                json.dumps(state, indent=4), safe_write=True)
        except Exception as e:
            raise self.printer.command_error(
                "phase_stepping: cannot save %s: %s" % (self.state_path, e))
        self.auto_enable = enabled
        if self._suspended and not enabled:
            self._resume_enabled = {}

    cmd_ENABLE_help = "Enable phase compensation on configured axes"
    def cmd_ENABLE(self, gcmd):
        try:
            if self._suspended or self._is_homing_override_active():
                raise gcmd.error(
                    "phase_stepping: calibration or homing is in progress")
            if gcmd.get('PROFILE', None) is not None:
                self._enable_profile(gcmd)
            elif gcmd.get('STEPPER', None) is None:
                self._enable_all()
            else:
                selected = []
                self._foreach(gcmd, selected.append)
                self._restore_enabled(ps.stepper_name for ps in selected)
        except self.printer.command_error:
            raise
        except Exception as e:
            logging.exception("phase_stepping: enable failed")
            raise gcmd.error("phase_stepping: enable failed: %s" % e)

    def _enable_profile(self, gcmd):
        profile = gcmd.get('PROFILE')
        if (not profile or not profile.isascii()
                or any(not (c.isalnum() or c in '_-') for c in profile)):
            raise gcmd.error('PROFILE needs a simple name containing letters,'
                             ' digits, underscores or dashes')
        selected = []
        self._foreach(gcmd, selected.append)
        before, paths = [], []
        for ps in selected:
            path = os.path.join(os.path.dirname(ps.tables_file),
                'phase_stepping_%s_%s.json' % (profile, ps.stepper_name))
            try:
                ps._load_tables(path)
            except TableError:
                return False
            before.append((ps, ps.tables_file))
            paths.append(path)
        self.printer.lookup_object('toolhead').wait_moves()
        stepper_enable = self.printer.lookup_object('stepper_enable')
        disabled = [ps.stepper_name for ps in selected
                    if not stepper_enable.lookup_enable(
                        ps.stepper_name).is_motor_enabled()]
        if disabled:
            raise gcmd.error('phase_stepping: motors are off (%s); home or'
                             ' enable motors before selecting a profile'
                             % ', '.join(disabled))
        try:
            for ps in selected:
                ps.disable()
            for ps, path in zip(selected, paths):
                ps.tables_file = path
            for ps in selected:
                if not ps.enable(required=True):
                    raise TableError('%s table was not enabled'
                                     % ps.stepper_name)
        except Exception as error:
            logging.exception("phase_stepping: profile %s failed", profile)
            try:
                return self._disable_after_error(
                    (ps.stepper_name for ps in selected), error)
            finally:
                for ps, path in before:
                    ps.tables_file = path
                    ps._refresh_calibration_valid()
        gcmd.respond_info('phase_stepping: profile=%s enabled on %s'
                          ' (selection lasts until restart)'
                          % (profile, ', '.join(ps.stepper_name for ps in selected)))
        return True

    cmd_DISABLE_help = "Disable phase compensation"
    def cmd_DISABLE(self, gcmd):
        try:
            if gcmd.get('STEPPER', None) is None:
                self._disable_all()
                if self._suspended:
                    self._resume_enabled = {}
            else:
                def disable_stepper(ps):
                    ps.disable()
                    if self._suspended:
                        self._resume_enabled[ps.stepper_name] = False
                self._foreach(gcmd, disable_stepper)
        except self.printer.command_error:
            raise
        except Exception as e:
            logging.exception("phase_stepping: disable failed")
            raise gcmd.error("phase_stepping: disable failed: %s" % e)

    cmd_AUTO_ENABLE_help = "Set persistent phase compensation auto enable"
    def cmd_AUTO_ENABLE(self, gcmd):
        enabled = gcmd.get_int('ENABLE', None, minval=0, maxval=1)
        if enabled is None:
            gcmd.respond_info("phase_stepping: auto_enable=%d" % self.auto_enable)
            return
        try:
            if not enabled:
                self._disable_all()
                self._save_auto_enable(False)
                gcmd.respond_info("phase_stepping: auto_enable=0")
                return
            if self._suspended or self._is_homing_override_active():
                self._save_auto_enable(True)
                gcmd.respond_info("phase_stepping: auto_enable=1"
                                  " (pending G28)")
                return
            ready = self._ready_to_enable()
            if ready:
                self._enable_all()
            self._save_auto_enable(True)
            gcmd.respond_info("phase_stepping: auto_enable=1%s" %
                              (" (pending G28)" if not ready else ""))
        except self.printer.command_error:
            raise
        except Exception as e:
            logging.exception("phase_stepping: auto enable failed")
            raise gcmd.error("phase_stepping: auto enable failed: %s" % e)

    cmd_STATUS_help = "Report phase compensation status"
    def cmd_STATUS(self, gcmd):
        try:
            toolhead = self.printer.lookup_object('toolhead')
            eventtime = self.printer.get_reactor().monotonic()
            homed = toolhead.get_kinematics().get_status(eventtime)['homed_axes']
            enables = self.printer.lookup_object('stepper_enable')
            gcmd.respond_info(
                "phase_stepping: auto_enable=%d suspended=%d homing=%d"
                " homed_axes=%s" % (self.auto_enable, bool(self._suspended),
                                    self._is_homing_override_active(),
                                    homed or 'none'))
            for name in sorted(self.steppers):
                ps = self.steppers[name]
                status = ps.status()
                powered = enables.lookup_enable(name).is_motor_enabled()
                expected = ps.expected_hash
                verified = (expected is not None
                            and status['table_hash'] == expected)
                if status['enabled']:
                    state = 'active'
                elif self._suspended:
                    state = 'calibrating'
                elif self._is_homing_override_active():
                    state = 'homing'
                elif not self.auto_enable:
                    state = 'auto_disabled'
                elif 'x' not in homed or 'y' not in homed:
                    state = 'pending_home'
                elif not powered:
                    state = 'motor_off'
                else:
                    state = 'disabled'
                gcmd.respond_info(
                    "%s: enabled=%d motor_enabled=%d table_loaded=%d"
                    " table_verified=%d table_hash=%08x expected_hash=%s"
                    " state=%s tables=%s"
                    % (name, status['enabled'], powered,
                       bool(status['table_hash']) or verified, verified,
                       status['table_hash'],
                       'unknown' if expected is None else '%08x' % expected,
                       state, ps.tables_file))
                if ps.table_error:
                    gcmd.respond_info('%s: last_table_error=%s'
                                      % (name, ps.table_error))
        except self.printer.command_error:
            raise
        except Exception as e:
            logging.exception("phase_stepping: status query failed")
            raise gcmd.error("phase_stepping: status query failed: %s" % e)

    def _monitor_enabled(self):
        return (self.monitor_interval > 0. and not self.printer.is_shutdown()
                and any(ps.phase_active for ps in self.steppers.values()))

    def _update_monitor(self):
        if self.monitor_timer is None or self.monitor_running:
            return
        reactor = self.printer.get_reactor()
        waketime = reactor.NEVER
        if self._monitor_enabled():
            waketime = reactor.monotonic() + self.monitor_interval
        self.monitor_failed = False
        reactor.update_timer(self.monitor_timer, waketime)

    def _monitor(self, eventtime):
        reactor = self.printer.get_reactor()
        if not self._monitor_enabled():
            return reactor.NEVER
        self.monitor_running = True
        try:
            self._log_state()
            self.monitor_failed = False
        except Exception as e:
            if not self.monitor_failed:
                self.monitor_failed = True
                logging.warning("phase_stepping: state log failed: %s", e)
        finally:
            self.monitor_running = False
        if not self._monitor_enabled():
            return reactor.NEVER
        return reactor.monotonic() + self.monitor_interval

    def _log_state(self):
        parts, queried = [], set()
        for name in sorted(self.steppers):
            ps = self.steppers[name]
            if not ps.phase_active:
                continue
            status = ps.status()
            if not ps.phase_active:
                continue
            if not status['enabled']:
                logging.warning("phase_stepping: %s is no longer compensating %s",
                                name, ps.status_text(status))
                ps.phase_active = False
                continue
            parts.append(ps.status_text(status))
            mcu = ps.mcu_stepper.get_mcu()
            if ps.pool_cmd is not None and mcu not in queried:
                queried.add(mcu)
                pool = ps.pool_cmd.send()
                parts.append('pool free=%d tracked=%d min=%d'
                             % (pool['free'], pool['tracked'], pool['free_min']))
        if parts:
            logging.debug("phase_stepping: %s", ' '.join(parts))

    def _foreach(self, gcmd, action):
        only = gcmd.get('STEPPER', None)
        if only is not None:
            only = only.lower()
            if only in ('x', 'y'):
                only = 'stepper_' + only
            if only not in self.steppers:
                raise gcmd.error("phase_stepping: invalid STEPPER '%s'" % only)
        for name, ps in self.steppers.items():
            if only is None or only == name:
                action(ps)


def load_config_prefix(config):
    printer = config.get_printer()
    manager = printer.lookup_object('phase_stepping', None)
    if manager is None:
        manager = PhaseStepping(config)
        printer.add_object('phase_stepping', manager)
    ps = PhaseStepper(config, manager)
    manager.add_stepper(ps, config)
    return ps
