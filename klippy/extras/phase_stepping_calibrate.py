# Stepper phase calibration
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import contextlib, copy, json, logging, math, os, re, shutil, tempfile, time
import numpy as np
import asyncfilereader, json_compat, queuefile
from .phase_stepping import MAX_AMPLITUDE, PHASE_TABLE_SIZE

BACK_VELOCITY = 400.0     # mm/s travel speed to reach the start point
DEFAULT_HARMONICS = "1,2,4"
DEFAULT_SPEED_FACTORS = (1.0,)
DEFAULT_REPEATS = 2
DEFAULT_VIBRATION = 'XY_TOTAL'
DEFAULT_SPEED_SCOPE = 'SHARED'
CALIBRATION_SETUP_ERROR = '0003-0522-0006-0020'
CALIBRATION_RUN_ERROR = '0003-0522-0006-0021'


def read_vibration(gcmd):
    vibration = gcmd.get('VIBRATION', DEFAULT_VIBRATION).upper()
    if vibration == 'XY':
        vibration = 'XY_TOTAL'
    if vibration not in ('XY_TOTAL', 'PROJECTED'):
        raise gcmd.error('VIBRATION must be XY_TOTAL or PROJECTED')
    return vibration


def read_speed_scope(gcmd):
    legacy = gcmd.get_int('DIRECTIONAL_PEAKS', None, minval=0, maxval=1)
    legacy_scope = {0: 'SHARED', 1: 'PER_DIRECTION'}.get(legacy)
    scope = gcmd.get('SPEED_SCOPE', legacy_scope or DEFAULT_SPEED_SCOPE).upper()
    if scope not in ('SHARED', 'PER_DIRECTION'):
        raise gcmd.error('SPEED_SCOPE must be SHARED or PER_DIRECTION')
    if legacy is not None and scope != legacy_scope:
        raise gcmd.error('SPEED_SCOPE and DIRECTIONAL_PEAKS disagree')
    return scope


@contextlib.contextmanager
def calibration_cleanup(actions, error=None, errors=None):
    if errors is None:
        errors = []
    first = None
    try:
        yield errors
    except Exception as exc:
        error = exc
        raise
    finally:
        for stage, action in actions:
            try:
                action()
            except Exception as exc:
                logging.exception('phase stepping: %s failed', stage)
                failure = dict(stage=stage, error=str(exc))
                if getattr(exc, 'cleanup_errors', None):
                    failure['errors'] = list(exc.cleanup_errors)
                errors.append(failure)
                if first is None:
                    first = exc
        if errors:
            original = error if error is not None else first
            original.cleanup_errors = (getattr(original, 'cleanup_errors', [])
                                       + list(errors))
            if error is None:
                raise first


def calibration_json_default(value):
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError("Calibration result contains unsupported type %s" %
                    type(value).__name__)


def compact_calibration_details(value):
    if isinstance(value, dict):
        return {key: compact_calibration_details(item)
                for key, item in value.items()
                if key not in ('history', 'raw_samples')}
    if isinstance(value, (list, tuple)):
        return [compact_calibration_details(item) for item in value]
    return value


def format_table_json(data):
    source = json_compat.dumps(data)
    tables = {}

    def compact(value):
        if isinstance(value, dict):
            return {key: compact(item) for key, item in value.items()}
        if isinstance(value, list):
            if (len(value) == PHASE_TABLE_SIZE
                    and all(type(item) is int for item in value)):
                marker = '__phase_stepping_table_%d__' % len(tables)
                while marker in source:
                    marker += '_'
                tables[marker] = value
                return marker
            return [compact(item) for item in value]
        return value

    content = json_compat.dumps(compact(data), indent=2)
    for marker, table in tables.items():
        content = content.replace(json_compat.dumps(marker), json_compat.dumps(
            table, separators=(',', ': ')))
    return content + '\n'


def calibration_error(code, message):
    return json.dumps({'coded': code, 'msg': str(message)}, ensure_ascii=True)


def preserve_calibration_error(message):
    try:
        error = json.loads(message)
    except (TypeError, ValueError):
        error = None
    if (isinstance(error, dict)
            and isinstance(error.get('coded'), str)
            and isinstance(error.get('msg'), str)):
        return message
    return calibration_error(CALIBRATION_RUN_ERROR, message)


def table_worst(table):
    peak = max(abs(v) for v in table)
    jump = 0
    prev = table[-1]
    for v in table:
        jump = max(jump, abs(v - prev))
        prev = v
    return peak, jump


def verification_reduction(bare, comp):
    if (bare is None or comp is None or not math.isfinite(bare) or bare < 0.
            or not math.isfinite(comp) or comp < 0.):
        return None, 'invalid measurement'
    if bare == 0.:
        return None, 'zero baseline'
    reduction = 100.0 * (1.0 - comp / bare)
    if not math.isfinite(reduction):
        return None, 'non-finite reduction'
    return reduction, None


def verification_json(data):
    invalid = []

    def clean(value, path):
        if isinstance(value, (np.generic, np.ndarray)):
            value = calibration_json_default(value)
        if isinstance(value, float) and not math.isfinite(value):
            invalid.append(dict(path=path, reason='non-finite value',
                                value=str(value)))
            return None
        if isinstance(value, dict):
            return {key: clean(item, '%s.%s' % (path, key))
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item, '%s.%d' % (path, i))
                    for i, item in enumerate(value)]
        return value

    return clean(data, 'verification'), invalid


def rms(values):
    if not values:
        return 0.
    peak = max(values)
    if peak <= 0.:
        return 0.
    return peak * math.sqrt(sum((v / peak) ** 2 for v in values)
                            / len(values))


def summarize_profile_groups(groups):
    stats, invalid = [], []
    for key, points in sorted(groups.items()):
        if (not points or any(not math.isfinite(bare) or bare < 0.
                              or not math.isfinite(comp) or comp < 0.
                              for _, bare, comp in points)):
            invalid.append(key)
            continue
        bare_rms = rms([bare for _, bare, _ in points])
        comp_rms = rms([comp for _, _, comp in points])
        stats.append((key, bare_rms, comp_rms))

    bare_rms = rms([bare for _, bare, _ in stats])
    comp_rms = rms([comp for _, _, comp in stats])
    ratio = comp_rms / bare_rms if bare_rms > 0. else float('inf')
    reduction = 100.0 * (1.0 - ratio) if math.isfinite(ratio) else None
    reports = []
    for key, before, after in stats:
        group_ratio = after / before if before > 0. else float('inf')
        group_reduction = (100.0 * (1.0 - group_ratio)
                           if math.isfinite(group_ratio) else None)
        reports.append((key, before, after, group_reduction))
    for key in invalid:
        reports.append((key, None, None, None))
    reports.sort(key=lambda item: item[0])
    summary = dict(bare_rms=bare_rms, comp_rms=comp_rms,
                   reduction=reduction, invalid_groups=invalid)
    return reports, summary


def phase_table_scale(per_edge):
    return 4096.0 / (math.pi * per_edge)


def build_time_table_ex(harmonics, clamp=False, limit=MAX_AMPLITUDE,
                        per_edge=4):
    table = [0.0] * 1024
    for n, (mag, pha) in harmonics.items():
        for j in range(1024):
            table[j] += mag * math.sin(n * 2.0 * math.pi * j / 1024.0 + pha)
    scale = phase_table_scale(per_edge)
    out = [int(round(v * scale)) for v in table]
    shrink = 1.0
    while True:
        (peak, jump) = table_worst(out)
        worst = max(peak, jump)
        if worst <= limit:
            return out, shrink
        if not clamp:
            raise ValueError(
                "table exceeds +/-%d (worst entry %d / jump %d); shrink the"
                " magnitudes" % (limit, peak, jump))
        shrink *= limit / float(worst)
        out = [int(round(v * shrink)) for v in out]


def build_time_table(harmonics, clamp=False, limit=MAX_AMPLITUDE,
                     per_edge=4):
    return build_time_table_ex(harmonics, clamp, limit, per_edge)[0]


def checked_search_table(harmonics, limit, per_edge):
    table = build_time_table(harmonics, limit=limit, per_edge=per_edge)
    if any(abs(table[(i + per_edge) % 1024] - v) > 6
           for i, v in enumerate(table)):
        raise ValueError("candidate changes by more than 6 per motor step")
    return tuple(table)


def lockin_amplitude(t, a, freq):
    arg = 2.0 * math.pi * freq * (t - t[0])
    ss = float(np.sum(a * np.sin(arg)))
    cs = float(np.sum(a * np.cos(arg)))
    return 2.0 / len(t) * math.hypot(ss, cs)


def xy_band_rms(data, period):
    count = len(data)
    xy = data[:, 1:3] - np.mean(data[:, 1:3], axis=0)
    window = np.hanning(count)
    spectrum = np.fft.rfft(xy * window[:, None], axis=0)
    power = np.sum(np.abs(spectrum) ** 2, axis=1)
    power *= 2. / (count * float(np.dot(window, window)))
    power[0] *= .5
    if count % 2 == 0:
        power[-1] *= .5
    frequencies = np.fft.rfftfreq(count, period)
    selected = (frequencies >= 5.) & (frequencies <= 800.)
    if not np.any(selected):
        raise ValueError("no samples in the XY scoring band")
    return math.sqrt(float(np.sum(power[selected])))


class CalibrationStatusAlias:
    def __init__(self, calibrator):
        self.calibrator = calibrator

    def get_status(self, eventtime=None):
        return self.calibrator.get_status(eventtime)


class PhaseSteppingCalibration:
    # Printer restarts must not lose an unfinished worker.
    _calculation_worker = None

    def __init__(self, config):
        self.printer = config.get_printer()
        self.gcode = self.printer.lookup_object('gcode')
        self.name = config.get_name()
        if config.has_section('stepper_resonance_calibrate'):
            raise config.error('Configure only one motor calibration backend')
        self.log_path = config.get(
            'log_path', '/userdata/gcodes/phase_stepping_calibrate')
        self.state = 'idle'
        self.last_error = ''
        self.verify_effect = False
        self._calibration_backend = None
        self._calculation = None
        self._calibration_running = False
        self._calibration_cancelled = None
        self._calibration_closed = False

        self.repeats = DEFAULT_REPEATS

        self.scan_min_speed = config.getfloat('scan_min_speed', 5., above=0.)
        self.scan_max_speed = config.getfloat(
            'scan_max_speed', 205., above=self.scan_min_speed)
        self.scan_min_frequency = config.getfloat(
            'scan_min_frequency', 5., above=0.)
        self.scan_max_frequency = config.getfloat(
            'scan_max_frequency', 395., above=self.scan_min_frequency,
            maxval=800.)
        if (not all(math.isfinite(v) for v in (
                self.scan_min_speed, self.scan_max_speed,
                self.scan_min_frequency, self.scan_max_frequency))
                or not 0. < self.scan_min_speed < self.scan_max_speed
                or not 0. < self.scan_min_frequency < self.scan_max_frequency <= 800.):
            raise config.error('Invalid SCAN speed or frequency range')

        self.accel_chip_name = config.get('accel_chip').strip()
        probe_point = config.getfloatlist('probe_points', None, count=3)
        self.center_xy = probe_point[:2] if probe_point is not None else None
        self.x_range = config.getfloatlist('x_range', (
            config.getsection('stepper_x').getfloat('position_min', 0.),
            config.getsection('stepper_x').getfloat('position_max')),
            count=2)
        self.y_range = config.getfloatlist('y_range', (
            config.getsection('stepper_y').getfloat('position_min', 0.),
            config.getsection('stepper_y').getfloat('position_max')),
            count=2)
        self.z_height = probe_point[2] if probe_point is not None else None
        self.distance = config.getfloat('move_distance', 100., above=10.)
        self.move_accel = config.getfloat(
            'move_accel', 4000., above=200., maxval=20000.)
        self.full_steps_override = config.getint(
            'full_steps_per_revolution', None, minval=1)
        pconfig = config.getsection('printer')
        self.kin = pconfig.get('kinematics')
        if self.kin not in ('cartesian', 'corexy'):
            raise config.error(
                "[%s] unsupported kinematics: %s" % (self.name, self.kin))
        self.stepper_info = {}
        for ax in ('stepper_x', 'stepper_y'):
            sct = config.getsection(ax)
            dir_pin = sct.get('dir_pin').strip()
            self.stepper_info[ax] = {
                'rotation_distance': sct.getfloat('rotation_distance',
                                                   above=0.),
                'microsteps': sct.getint('microsteps', 16, minval=1),
                'dir_inverted': dir_pin.startswith('!'),
            }

        self.restore_velocity_limits = None
        self.restore_shaper = None
        self.accel_chip = None
        self.printer.register_event_handler(
            "klippy:connect", self._handle_connect)
        self.printer.register_event_handler(
            "klippy:ready", self._ready)
        self.printer.register_event_handler(
            "klippy:shutdown", self._handle_shutdown)
        self.printer.register_event_handler(
            "klippy:disconnect", self._handle_shutdown)
        self.printer.register_event_handler(
            "pause_resume:cancel", self._handle_cancel)
        self.printer.add_object('stepper_resonance_calibrate',
                                CalibrationStatusAlias(self))
        self.gcode.register_command(
            'STEPPER_RESONANCE_FACTORY_CALIBRATE',
            self.cmd_STEPPER_RESONANCE_FACTORY_CALIBRATE,
            desc=self.cmd_STEPPER_RESONANCE_FACTORY_CALIBRATE_help)

    def _handle_cancel(self):
        if self._calibration_running or self._calculation is not None:
            self._calibration_cancelled = 'Phase calibration cancelled'
            if self._calculation is not None:
                self._calculation.cancel()

    def _handle_shutdown(self):
        self._calibration_closed = True
        self._handle_cancel()

    def _check_cancelled(self):
        if self._calibration_closed:
            raise ValueError('Phase calibration Host is exiting')
        if self._calibration_cancelled:
            raise ValueError(self._calibration_cancelled)

    def _begin_calibration(self, gcmd):
        if (self._calibration_closed or self._calibration_running
                or (self._calculation_worker is not None
                    and self._calculation_worker.is_alive())):
            raise gcmd.error(calibration_error(
                CALIBRATION_SETUP_ERROR,
                'Phase calibration is busy or Host is exiting'))
        self._calculation = None
        self._calibration_cancelled = None
        self._calibration_running = True

    def _handle_connect(self):
        self.accel_chip = None

    def _ready(self):
        self.accel_chip = None
        chip = self.printer.lookup_object(self.accel_chip_name, None)
        if chip is None:
            logging.warning('phase_stepping_calibrate: accelerometer %s'
                            ' is unavailable', self.accel_chip_name)
            return
        if hasattr(chip, 'sensor_identified'):
            chip = chip.sensor_identified
        if chip is None or not callable(
                getattr(chip, 'start_internal_client', None)):
            logging.warning('phase_stepping_calibrate: accelerometer %s'
                            ' is not ready', self.accel_chip_name)
            return
        self.accel_chip = chip

    def _set_velocity_limits(self, accel, cruise_ratio):
        self.gcode.run_script_from_command(
            "SET_VELOCITY_LIMIT ACCEL=%.9f MINIMUM_CRUISE_RATIO=%.9f"
            % (accel, cruise_ratio))

    def _debug_info(self, gcmd, message):
        if gcmd.get_int('DEBUG', 0, minval=0, maxval=1):
            gcmd.respond_info(message)

    def _prepare_test(self, gcmd, shaper_default=0, repeats=None):
        self.repeats = (self._read_repeats(gcmd) if repeats is None
                        else repeats)
        keep_shaper = gcmd.get_int('SHAPER', shaper_default,
                                   minval=0, maxval=1)
        toolhead = self.printer.lookup_object('toolhead')
        status = toolhead.get_status(self.printer.get_reactor().monotonic())
        self.restore_velocity_limits = (status['max_accel'],
                                        status['minimum_cruise_ratio'])
        self.restore_shaper = None
        input_shaper = self.printer.lookup_object('input_shaper', None)
        try:
            if input_shaper is not None and not keep_shaper:
                self.restore_shaper = [s.saved is None
                                       for s in input_shaper.shapers]
                input_shaper.disable_shaping()
                self._debug_info(gcmd, "Input shaper disabled for the test")
            self._set_velocity_limits(self.move_accel, 0.0)
        except Exception:
            try:
                self._end_test()
            except Exception:
                logging.exception("phase stepping: test setup restore failed")
            raise

    def _end_test(self):
        actions = []
        input_shaper = self.printer.lookup_object('input_shaper', None)
        if input_shaper is not None and self.restore_shaper is not None:
            restore = self.restore_shaper
            self.restore_shaper = None
            actions.extend(('restore input shaper', shaper.enable_shaping)
                           for shaper, was_enabled in zip(
                               input_shaper.shapers, restore)
                           if was_enabled)
            actions.append(('apply restored input shapers',
                            input_shaper._update_input_shaping))
        limits = self.restore_velocity_limits
        self.restore_velocity_limits = None
        if limits is not None:
            actions.append(('restore motion limits',
                            lambda: self._set_velocity_limits(*limits)))
        with calibration_cleanup(actions):
            pass

    def _active_input_shaper_axes(self):
        input_shaper = self.printer.lookup_object('input_shaper', None)
        if input_shaper is None:
            return {'x': False, 'y': False}
        active = {'x': False, 'y': False}
        for shaper in input_shaper.shapers:
            active[shaper.axis] = bool(shaper.saved is None
                                       and shaper.params.shaper_freq > 0.
                                       and shaper.n > 1)
        return active

    def _update_move(self, stepper, direction):
        if self.center_xy is None:
            raise ValueError(
                "no test position configured (set [%s] probe_points)"
                % self.name)
        center_x, center_y = self.center_xy
        distance = self.distance
        if self.kin == 'corexy':
            if stepper == 'stepper_x':
                angle = 45.0 if direction == 1 else -135.0
            else:
                angle = -45.0 if direction == 1 else 135.0
        else:
            if stepper == 'stepper_x':
                angle = 0.0 if direction == 1 else 180.0
            else:
                angle = 90.0 if direction == 1 else -90.0
        if (not all(math.isfinite(v) for v in
                    (center_x, center_y, angle, distance))
                or distance <= 0.):
            raise ValueError("MOVE requires finite center, angle, and"
                             " positive distance")
        half = distance / 2.0
        ca, sa = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        start = (center_x - half * ca, center_y - half * sa)
        end = (center_x + half * ca, center_y + half * sa)
        for point in (start, end):
            if not (self.x_range[0] <= point[0] <= self.x_range[1]
                    and self.y_range[0] <= point[1] <= self.y_range[1]):
                raise ValueError(
                    "the move for %s reaches (%.1f, %.1f), outside the"
                    " configured range X%s Y%s; shorten move_distance or"
                    " move the center"
                    % (stepper, point[0], point[1],
                       self.x_range, self.y_range))
        if self.kin == 'corexy':
            vel_ratio = abs(ca + sa) if stepper == 'stepper_x' \
                else abs(ca - sa)
        else:
            vel_ratio = abs(ca) if stepper == 'stepper_x' else abs(sa)
        if vel_ratio < 1e-6:
            raise ValueError(
                "move direction orthogonal to %s (motor would not move)"
                % stepper)
        self.move_vel_ratio = vel_ratio
        self.move_angle = angle
        self.move_start, self.move_end = start, end
        return start, end, angle, vel_ratio

    def _measurement_counters(self):
        reader = getattr(self.accel_chip, 'ffreader', None)
        return dict(errors=getattr(self.accel_chip, 'last_error_count', 0),
                    overflows=(reader.get_last_overflows()
                               if reader is not None else 0))

    def _check_measurement_client(self, client, initial_counters):
        batch = getattr(self.accel_chip, 'batch_bulk', None)
        if batch is not None and client.handle_batch not in batch.client_cbs:
            # Reject captures whose sensor client was removed after an error.
            raise ValueError("accelerometer collection stopped early;"
                             " see klippy.log for the sensor error")
        counters = self._measurement_counters()
        if any(counters[key] < initial_counters[key] for key in counters):
            raise ValueError("accelerometer counters reset during measurement")
        for msg in client.msgs:
            for key in counters:
                value = msg.get(key, initial_counters[key])
                if value < initial_counters[key]:
                    raise ValueError("accelerometer counters reset during"
                                     " measurement")
                counters[key] = max(counters[key], value)
        for key, value in counters.items():
            delta = value - initial_counters[key]
            if delta:
                raise ValueError("accelerometer %s changed by %d during"
                                 " measurement" % (key, delta))

    def _do_move_and_measure(self, vel, comp_state=None):
        self._check_cancelled()
        toolhead = self.printer.lookup_object('toolhead')
        (sx, sy), (ex, ey) = self.move_start, self.move_end
        back_velocity = BACK_VELOCITY
        if comp_state is not None and comp_state['per_edge'] == 1:
            # Limit return speed at 256 microsteps.
            back_velocity = min(back_velocity, 300.)
        # Preserve endpoint and feed precision.
        start = [float('%.3f' % v) for v in (sx, sy, self.z_height)]
        end = [float('%.3f' % v) for v in (ex, ey, self.z_height)]
        back_speed = float('%.3f' % (back_velocity * 60.)) / 60.
        speed = float('%.3f' % (vel * 60.)) / 60.
        toolhead.manual_move(start, back_speed)
        toolhead.wait_moves()
        before_measure = (self._comp_status(comp_state)
                          if comp_state is not None else None)
        aclient = self.accel_chip.start_internal_client()
        error = None
        try:
            initial_counters = self._measurement_counters()
            toolhead.dwell(0.2)
            t_move_start = toolhead.get_last_move_time()
            toolhead.manual_move(end, speed)
            t_move_end = toolhead.get_last_move_time()
            toolhead.dwell(0.2)
            toolhead.wait_moves()
        except Exception as exc:
            error = exc
            raise
        finally:
            def finish_sensor():
                try:
                    aclient.finish_measurements()
                finally:
                    aclient.is_finished = True
            with calibration_cleanup([('finish measurement sensor', finish_sensor)],
                error):
                pass
        self._check_measurement_client(aclient, initial_counters)
        samples = aclient.get_samples()
        return samples, t_move_start, t_move_end, before_measure

    def _analyze_segment(self, samples, t_move_start, t_move_end,
                         move_angle, harmonics, motor_rev, full_steps):
        data = np.asarray(samples, dtype=float)
        if (data.ndim != 2 or data.shape[1] != 4 or len(data) < 64
                or not np.all(np.isfinite(data))):
            raise ValueError("invalid or too few accelerometer samples")
        if (not math.isfinite(t_move_start) or not math.isfinite(t_move_end)
                or t_move_end <= t_move_start):
            raise ValueError("invalid measurement time window")
        intervals = np.diff(data[:, 0])
        if np.any(intervals <= 0.):
            raise ValueError("accelerometer timestamps are not increasing")
        # Allow sample-grid rounding and normal clock-estimation drift.
        period = float(np.median(intervals))
        rate = getattr(getattr(self, 'accel_chip', None), 'data_rate', None)
        if rate is not None:
            if not math.isfinite(rate) or rate <= 0.:
                raise ValueError("invalid accelerometer sample rate")
            period = 1. / rate
        trim = 0.15 * (t_move_end - t_move_start)
        mask = ((data[:, 0] >= t_move_start + trim)
                & (data[:, 0] <= t_move_end - trim))
        data = data[mask]
        if len(data) < 64:
            raise ValueError("too few constant-speed samples")
        if (data[0, 0] > t_move_start + trim + 2. * period
                or data[-1, 0] < t_move_end - trim - 2. * period):
            raise ValueError("accelerometer samples do not cover the"
                             " analysis window")
        if np.any(np.diff(data[:, 0]) > 2.5 * period + 0.000002):
            raise ValueError("accelerometer samples have gaps in the"
                             " analysis window")
        self.last_segment_xy_rms = xy_band_rms(data, period)
        orders = list(harmonics)
        frequencies = [n * motor_rev * (full_steps / 4.)
                       for n in orders]
        angle = math.radians(move_angle)
        projected = (data[:, 1] * math.cos(angle)
                     + data[:, 2] * math.sin(angle))
        amplitudes = [lockin_amplitude(data[:, 0], projected, f)
                      for f in frequencies]
        return [(f, float(a), n) for f, a, n in
                zip(frequencies, amplitudes, orders)]

    def _comp_state(self, stepper):
        ps = self.printer.lookup_object('phase_stepping').steppers[stepper]
        return dict(stepper=stepper, ps=ps, per_edge=ps.per_edge,
                    oid=ps.oid, enable_cmd=ps.enable_cmd)

    def _comp_apply(self, stepper, harmonics):
        limit = self._table_limit(stepper)
        st = self._comp_state(stepper)
        table = build_time_table(harmonics, clamp=True, limit=limit,
                                 per_edge=st['per_edge'])
        status = st['ps'].apply_tables([table, table])
        return status['phase'] & 1023

    def _comp_apply_profile(self, stepper, profile):
        ps = self.printer.lookup_object('phase_stepping').steppers[stepper]
        tables = ps._parse_tables(profile)
        ps.apply_tables(tables)

    def _comp_status(self, st):
        return st['ps'].status()

    def _comp_witness(self, st, before, what):
        after = self._comp_status(st)
        if (not before['enabled'] or not after['enabled']
                or any(after[key] != before[key] for key in
                       ('table_hash', 'per_edge', 'table_limit'))):
            raise self.printer.command_error(
                "%s: compensation state changed during %s"
                % (st['stepper'], what))
        if ('enable_n' in before and
                any(after[key] != before[key] for key in
                    ('enable_n', 'disable_n', 'stop_n'))):
            raise self.printer.command_error(
                "%s: compensation state changed during %s"
                % (st['stepper'], what))
        if 'edges' in before and after['edges'] == before['edges']:
            raise self.printer.command_error(
                "%s: no edge was compensated during %s (fade %d, disabled"
                " %d since) - the measurement describes stock timing"
                % (st['stepper'], what, after['fade_n'] - before['fade_n'],
                   after['disable_n'] - before['disable_n']))
        return after

    def _motor_full_steps(self, stepper):
        return self.printer.lookup_object(
            'phase_stepping').steppers[stepper].full_steps

    def _table_limit(self, stepper):
        return self.printer.lookup_object(
            'phase_stepping').steppers[stepper].max_amplitude

    def _comp_off(self, stepper):
        st = self._comp_state(stepper)
        toolhead = self.printer.lookup_object('toolhead')
        toolhead.wait_moves()
        reactor = self.printer.get_reactor()
        reactor.pause(reactor.monotonic() + 0.05)
        st['enable_cmd'].send([st['oid'], 0, 0])

    def _restore_compensation(self, axis, was_enabled=False):
        manager = self.printer.lookup_object('phase_stepping')
        try:
            manager.steppers[axis].disable()
        except Exception as exc:
            manager._disable_after_error([axis], exc)
        if was_enabled:
            manager._restore_enabled([axis])

    def _measure_current(self, stepper, vel, n, comp_state):
        amps, spreads = self._measure_current_orders(
            stepper, vel, [n], comp_state)
        return amps[n], spreads[n]

    def _keep_verification_repeat(self, direction, band, role):
        # Bound diagnostic storage to peak amplitudes.
        if len(self.final_verification_samples) >= 256:
            self.final_verification_samples_omitted += 1
            return
        self.final_verification_samples.append(dict(
            self.last_order_measurement, direction=direction,
            band=band, role=role))

    def _measure_current_orders(self, stepper, vel, harmonics, comp_state):
        harmonics = tuple(sorted(set(harmonics)))
        if not harmonics:
            raise ValueError("at least one harmonic is required")
        rot = self.stepper_info[stepper]['rotation_distance']
        motor_rev = vel * self.move_vel_ratio / rot
        full_steps = self._motor_full_steps(stepper)
        powers = {n: 0. for n in harmonics}
        samples_by_order = {n: [] for n in harmonics}
        xy_repeats = []
        for _ in range(self.repeats):
            samples, t0, t1, before = self._do_move_and_measure(
                vel, comp_state)
            self.measurement_moves = getattr(self, 'measurement_moves', 0) + 1
            if comp_state is not None:
                self._comp_witness(
                    comp_state, before, "the H%s move at %.1f mm/s"
                    % ('/'.join(map(str, harmonics)), vel))
            targets = self._analyze_segment(
                samples, t0, t1, self.move_angle, harmonics,
                motor_rev, full_steps)
            xy_repeats.append(self.last_segment_xy_rms)
            found = {n: amp for _f_pred, amp, n in targets}
            if any(n not in found for n in harmonics):
                raise ValueError("missing harmonic measurement")
            for n in harmonics:
                powers[n] += found[n] * found[n]
                samples_by_order[n].append(found[n])
        amps = {n: math.sqrt(powers[n] / self.repeats)
                for n in harmonics}
        if any(not math.isfinite(v) for v in amps.values()):
            raise ValueError("%s: non-finite vibration measurement at %.1f"
                             " mm/s" % (stepper, vel))
        spreads = {}
        for n, values in samples_by_order.items():
            mean = sum(values) / len(values)
            spreads[n] = ((max(values) - min(values)) / mean
                          if len(values) > 1 and mean > 0. else None)
        self.last_order_measurement = dict(
            harmonics=list(harmonics), path_speed_mm_s=vel,
            motor_speed_mm_s=vel * self.move_vel_ratio,
            angle_deg=self.move_angle, compensation=comp_state is not None,
            objective=('TANGENT'),
            xy_band_hz=[5., 800.], xy_rms=rms(xy_repeats),
            xy_rms_repeats=xy_repeats,
            amplitude_unit='mm/s^2 peak',
            repeats={str(n): samples_by_order[n] for n in harmonics},
            aggregate_peak={str(n): amps[n] for n in harmonics},
            relative_range={str(n): spreads[n] for n in harmonics})
        return amps, spreads

    def _read_feed_list(self, gcmd, name):
        value = gcmd.get(name, '')
        if not value:
            return None
        try:
            feeds = [float(v) for v in value.split(',')]
        except (ValueError, OverflowError):
            raise gcmd.error("%s needs comma-separated speeds in mm/s" % name)
        if (any(not math.isfinite(v) or v <= 0. for v in feeds)
                or len(set(feeds)) != len(feeds)):
            raise gcmd.error("%s needs unique positive finite speeds"
                             " in mm/s" % name)
        max_velocity = self.printer.lookup_object('toolhead').max_velocity
        if any(v < 1. or v > max_velocity for v in feeds):
            raise gcmd.error("%s speeds must be within 1..%.1f mm/s"
                             % (name, max_velocity))
        return feeds

    def _check_verify_speeds(self, gcmd, orders, verify):
        prefix = 'VERIFY_SPEED_N'
        selected = {}
        for name in gcmd.get_command_parameters():
            if not name.startswith(prefix):
                continue
            suffix = name[len(prefix):]
            if (not suffix.isdigit() or suffix != str(int(suffix))
                    or int(suffix) not in orders):
                raise gcmd.error("%s has no calibrated harmonic" % name)
            if not verify:
                raise gcmd.error("%s requires VERIFY=1" % name)
            feeds = self._read_feed_list(gcmd, name)
            if feeds is None:
                raise gcmd.error("%s needs at least one speed" % name)
            selected[int(suffix)] = feeds
        return selected

    def _check_measurement_frequencies(self, gcmd, axis, speeds):
        rotation = self.stepper_info[axis]['rotation_distance']
        full_steps = self._motor_full_steps(axis)
        for direction in (1, 0):
            _, _, _, ratio = self._update_move(axis, direction)
            for n, feeds in speeds.items():
                for feed in feeds:
                    frequency = (n * feed * ratio / rotation
                                 * full_steps / 4.0)
                    if not 0. < frequency < 800.:
                        raise gcmd.error(
                            "%s dir%d H%d at %.1f mm/s exceeds the IMU"
                            " frequency range" % (axis, direction, n, feed))

    def _verification_points(self, gcmd, defaults):
        points = []
        seen = set()
        for n in sorted(set(n for _, n, _ in defaults)):
            feeds = self._read_feed_list(gcmd, 'VERIFY_SPEED_N%d' % n)
            if feeds is None:
                selected = (point for point in defaults if point[1] == n)
            else:
                selected = (('custom', n, speed) for speed in feeds)
            for point in selected:
                key = point[1:]
                if key not in seen:
                    points.append(point)
                    seen.add(key)
        return points

    def _read_sweep(self, gcmd):
        harmonics = sorted({int(v) for v in
                            gcmd.get('HARMONICS',
                                     DEFAULT_HARMONICS).split(',')})
        if not harmonics or any(n < 1 or n > 16 for n in harmonics):
            raise gcmd.error("HARMONICS must be within 1..16")
        for name in gcmd.get_command_parameters():
            if not name.startswith('SPEED_N'):
                continue
            suffix = name[len('SPEED_N'):]
            if (not suffix.isdigit() or suffix != str(int(suffix))
                    or int(suffix) not in harmonics):
                raise gcmd.error("%s has no calibrated harmonic" % name)
            if not gcmd.get(name):
                raise gcmd.error("%s needs at least one speed" % name)
        speeds = {n: self._read_feed_list(gcmd, 'SPEED_N%d' % n) or []
                  for n in harmonics}
        return harmonics, speeds

    def _read_repeats(self, gcmd):
        return gcmd.get_int('REPEATS', DEFAULT_REPEATS, minval=1, maxval=20)

    def _read_scan_repeats(self, gcmd):
        return gcmd.get_int('SCAN_REPEATS', 1, minval=1, maxval=20)

    def _read_speed_factors(self, gcmd):
        value = gcmd.get('SPEED_FACTORS', None)
        if value is None:
            return DEFAULT_SPEED_FACTORS
        try:
            factors = tuple(float(v) for v in value.split(','))
        except (ValueError, OverflowError):
            raise gcmd.error("SPEED_FACTORS needs comma-separated ratios")
        if (not factors or any(not math.isfinite(f) or f <= 0.
                                for f in factors)
                or len(set(factors)) != len(factors)):
            raise gcmd.error("SPEED_FACTORS needs unique positive finite ratios")
        return factors


    def _merge_direction_tables(self, axis, res):
        inverted = int(self.stepper_info[axis]['dir_inverted'])
        fwd_dir, rev_dir = 1 ^ inverted, 0 ^ inverted
        limit = self._table_limit(axis)
        per_edge = self._comp_state(axis)['per_edge']
        return {"fwd": build_time_table(res[fwd_dir]['base'],
                                        limit=limit, per_edge=per_edge),
                "rev": build_time_table(res[rev_dir]['base'],
                                        limit=limit, per_edge=per_edge)}


    def _final_harmonics(self, axis, results, profile):
        per_edge = self._comp_state(axis)['per_edge']
        scale = phase_table_scale(per_edge)
        inverted = int(self.stepper_info[axis]['dir_inverted'])
        rows = []
        for direction in (1, 0):
            slot = 'fwd' if direction == (1 ^ inverted) else 'rev'
            result = results[direction]
            table = np.asarray(profile[slot], dtype=float)
            if self.kin == 'corexy':
                angle = ((45. if direction else 225.) if axis == 'stepper_x'
                         else (315. if direction else 135.))
            else:
                angle = ((0. if direction else 180.) if axis == 'stepper_x'
                         else (90. if direction else 270.))
            for order, (mag, phase) in sorted(result['base'].items()):
                theta = order * 2. * math.pi * np.arange(1024) / 1024.
                sine = float(2. * np.dot(table, np.sin(theta)) / 1024.)
                cosine = float(2. * np.dot(table, np.cos(theta)) / 1024.)
                amplitude = math.hypot(sine, cosine)
                actual_phase = (math.atan2(cosine, sine) % (2. * math.pi)
                                if amplitude > 1.e-12 else None)
                selected_phase = phase % (2. * math.pi) if mag else None
                rows.append(dict(
                    axis=axis, direction=direction, table_slot=slot,
                    move_angle_deg=angle, harmonic=order, per_edge=per_edge,
                    fit_path_speeds_mm_s=list(result['res'][order]['feeds']),
                    selected_mag_rad=mag, selected_phase_rad=selected_phase,
                    selected_phase_deg=(math.degrees(selected_phase)
                                        if selected_phase is not None else None),
                    table_mag_rad=amplitude / scale,
                    table_mag_units=amplitude, table_phase_rad=actual_phase,
                    table_phase_deg=(math.degrees(actual_phase)
                                     if actual_phase is not None else None),
                    table_shrink=result['shrink']))
        return rows

    def _print_final_harmonics(self, gcmd, candidate, installed):
        if not gcmd.get_int('DEBUG', 0, minval=0, maxval=1):
            return
        gcmd.respond_info(
            '%s harmonic details (%s): angular offset rad, phase rad/deg'
            % (candidate['axis'], 'installed' if installed else 'candidate only'))
        for row in candidate['final_harmonics']:
            def phase_text(prefix):
                phase = row[prefix + '_phase_rad']
                return ('n/a' if phase is None else '%.6f rad / %.2f deg'
                        % (phase, row[prefix + '_phase_deg']))
            gcmd.respond_info(
                '  %(axis)s dir=%(direction)d angle=%(move_angle_deg).1f'
                ' table=%(table_slot)s H%(harmonic)d:' % row
                + ' selected_amp=%.8f phase=%s; table_amp=%.8f phase=%s;'
                ' shrink=%.6f fit_path_speeds=%s mm/s'
                % (row['selected_mag_rad'], phase_text('selected'),
                   row['table_mag_rad'], phase_text('table'),
                   row['table_shrink'], row['fit_path_speeds_mm_s']))

    def _read_file(self, path):
        reader = asyncfilereader.get_async_file_io()
        request = reader.submit_read(path)
        return reader.wait(request, self.printer.get_reactor())

    def _write_file(self, path, content):
        queuefile.sync_write_file(self.printer.get_reactor(), path, content,
                                  safe_write=True)

    def _install_table(self, path, merged):
        content = format_table_json(merged)
        self._write_file(path, content)

    def _verify_profile(self, gcmd, axis, profile, points):
        bare = {}
        self._comp_off(axis)
        gcmd.respond_info(" %s final loaded-table retest: OFF" % axis)
        for direction in (1, 0):
            self._update_move(axis, direction)
            for band, n, speed in points[direction]:
                bare[(direction, band, n, speed)], _ = (
                    self._measure_current(axis, speed, n, None))
                self._keep_verification_repeat(direction, band, 'off')
        gcmd.respond_info(" %s final loaded-table retest: ON" % axis)
        self._comp_apply_profile(axis, profile)
        comp_state = self._comp_state(axis)
        groups = {}
        for direction in (1, 0):
            self._update_move(axis, direction)
            for band, n, speed in points[direction]:
                comp, _ = self._measure_current(
                    axis, speed, n, comp_state)
                self._keep_verification_repeat(direction, band, 'candidate')
                key = (direction, n, band)
                groups.setdefault(key, []).append(
                    (speed, bare[(direction, band, n, speed)], comp))
        reports, summary = summarize_profile_groups(groups)
        gcmd.respond_info(
            " %s IMU A/B (informational): %.2f -> %.2f (%s)" %
            (axis, summary['bare_rms'], summary['comp_rms'],
             'n/a' if summary['reduction'] is None else
             '%.1f%% reduction' % summary['reduction']))
        for key, before, after, reduction in reports:
            if before is None:
                gcmd.respond_info(" %s dir%d H%d %s: invalid IMU samples" %
                                  (axis, key[0], key[1], key[2]))
            else:
                self._debug_info(gcmd,
                    " %s dir%d H%d %s: %.2f -> %.2f (%s)" %
                    (axis, key[0], key[1], key[2], before, after,
                     'n/a' if reduction is None else
                     '%.1f%% reduction' % reduction))
            for speed, bare, comp in groups[key]:
                point_reduction, _ = verification_reduction(bare, comp)
                self._debug_info(gcmd,
                    " %s dir%d H%d %s at %.1f mm/s: %.2f -> %.2f (%s)" %
                    (axis, key[0], key[1], key[2], speed, bare, comp,
                     'n/a' if point_reduction is None else
                     '%.1f%% reduction' % point_reduction))
        return reports, summary, groups

    def _record_verification(self, gcmd, axis, profile, points, verification):
        self.final_verification_samples = []
        self.final_verification_samples_omitted = 0
        try:
            reports, summary, groups = self._verify_profile(
                gcmd, axis, profile, points)
            verification.update(
                status=('incomplete' if summary['invalid_groups'] or not groups
                        else 'measured'), overall=summary,
                groups=[dict(direction=key[0], harmonic=key[1],
                             band=key[2], bare_rms=before, comp_rms=after,
                             reduction=reduction,
                             comparison_valid=reduction is not None,
                             comparison_reason=(verification_reduction(before, after)[1]
                                                if reduction is None else None),
                             points=list(groups[key]))
                        for key, before, after, reduction in reports])
        except Exception as e:
            logging.exception("phase stepping: %s IMU A/B unavailable", axis)
            verification.update(status='measurement failed', error=str(e))
            gcmd.respond_info(" %s final IMU A/B unavailable (%s);"
                              " calibration result retained" % (axis, e))
            failures = []
            with calibration_cleanup([('disable failed verification',
                                       lambda: self._restore_compensation(axis))],
                                       e, failures):
                pass
            if failures:
                verification['cleanup_errors'] = failures
                raise
        finally:
            verification['repeat_measurements'] = self.final_verification_samples
            verification['repeat_records_omitted'] = (
                self.final_verification_samples_omitted)
            cleaned, invalid = verification_json(verification)
            verification.clear()
            verification.update(cleaned)
            if invalid:
                verification['invalid_values'] = invalid
                if verification['status'] == 'measured':
                    verification['status'] = 'incomplete'
            overall = verification.get('overall', {})
            verification['comparison_valid'] = (
                verification['status'] == 'measured'
                and overall.get('reduction') is not None)
            if not verification['comparison_valid']:
                verification['comparison_reason'] = (
                    verification_reduction(overall.get('bare_rms'),
                                           overall.get('comp_rms'))[1]
                    if verification['status'] == 'measured'
                    else verification.get('error',
                        'invalid verification measurements'))

    def _read_speed_mode(self, gcmd):
        mode = gcmd.get('SPEED_MODE', 'SCAN').upper()
        if mode not in ('FIXED', 'SCAN'):
            raise gcmd.error('SPEED_MODE must be FIXED or SCAN')
        return mode

    def _read_reference_speed(self, gcmd, axis):
        value = gcmd.get_float('REFERENCE_REV_S', None, above=0.)
        old = gcmd.get_float('REFERENCE_SPEED', None, above=0.)
        if value is not None and old is not None and value != old:
            raise gcmd.error('REFERENCE_REV_S and REFERENCE_SPEED disagree')
        if value is None:
            value = old
        path = gcmd.get_float('REFERENCE_PATH_MM_S', None, above=0.)
        if path is not None:
            if value is not None:
                raise gcmd.error('Use REFERENCE_REV_S or'
                                 ' REFERENCE_PATH_MM_S, not both')
            if not math.isfinite(path):
                raise gcmd.error('REFERENCE_PATH_MM_S must be finite')
            _, _, _, ratio = self._update_move(axis, 1)
            rotation = self.stepper_info[axis]['rotation_distance']
            value = path * ratio / rotation
        if value is None:
            full_steps = self._motor_full_steps(axis)
            if full_steps == 200:
                value = 4.
        if value is not None and (not math.isfinite(value) or value <= 0.):
            raise gcmd.error('REFERENCE_REV_S must be finite and positive')
        return value

    def _check_options(self, gcmd):
        if gcmd.get('AUTO_SPEED', None) is not None:
            raise gcmd.error('Use SPEED_MODE=FIXED or SPEED_MODE=SCAN')
        removed = sorted(name for name in gcmd.get_command_parameters()
                         if name in ('OBJECTIVE', 'REFINE_PHASE', 'RECORD',
                                     'RECORD_LIMIT_MB', 'TABLES', 'HIGH_FEED', 'QUICK')
                         or name.startswith(('LOW_', 'MIDDLE_', 'FIXED_'))
                         or (name.startswith('REFERENCE_') and name not in
                             ('REFERENCE_SPEED', 'REFERENCE_REV_S',
                              'REFERENCE_PATH_MM_S')))
        if removed:
            raise gcmd.error('Unsupported calibration options: %s'
                             % ', '.join(removed))

    def _parse_calibration_options(self, gcmd):
        self._check_options(gcmd)
        speed_mode = self._read_speed_mode(gcmd)
        options = dict(speed_mode=speed_mode,
                       vibration=read_vibration(gcmd),
                       speed_scope=read_speed_scope(gcmd),
                       scan_repeats=self._read_scan_repeats(gcmd))
        if len(self._read_speed_factors(gcmd)) != 1:
            raise gcmd.error('DFT calibration uses one SPEED_FACTORS value')
        if any(gcmd.get(name, None) is not None for name in
               ('H1_MIN_PATH_SPEED', 'H1_MAX_PATH_SPEED')):
            raise gcmd.error(
                'DFT uses one common MIN_PATH_SPEED/MAX_PATH_SPEED range')
        for name, default in (('DETAIL', 0), ('DEBUG', 0),
                              ('TIMING', 1), ('SPEED_VIS', 1), ('PLAN_ONLY', 0)):
            options[name.lower()] = gcmd.get_int(
                name, default, minval=0, maxval=1)
        self.verify_effect = bool(gcmd.get_int('VERIFY_EFFECT',
            gcmd.get_int('VERIFY', 0, minval=0, maxval=1), minval=0, maxval=1))
        params = gcmd.get_command_parameters()
        if 'VERIFY_EFFECT' in params and 'VERIFY' in params:
            if gcmd.get_int('VERIFY_EFFECT') != gcmd.get_int('VERIFY'):
                raise gcmd.error('VERIFY and VERIFY_EFFECT disagree')
        if any(gcmd.get(name, None) is not None
               for name in ('N_PHASE', 'N_AMP', 'VERIFY_HARMONICS')):
            raise gcmd.error('N_PHASE, N_AMP and VERIFY_HARMONICS'
                             ' are not supported by DFT')
        options['repeats'] = self._read_repeats(gcmd)
        gcmd.get_int('SHAPER', 0, minval=0, maxval=1)
        verify = int(self.verify_effect)
        legacy_gates = sorted(set(gcmd.get_command_parameters()) &
                              {'MIN_REDUCTION', 'MAX_REGRESSION'})
        if legacy_gates:
            gcmd.respond_info("VERIFY is informational; %s ignored" %
                              ', '.join(legacy_gates))
        axes = [a.strip() for a in
                gcmd.get('AXES', 'stepper_x,stepper_y').split(',')
                if a.strip()]
        if not axes or len(set(axes)) != len(axes) or any(
                a not in ('stepper_x', 'stepper_y') for a in axes):
            raise gcmd.error("AXES must list stepper_x and/or stepper_y once")
        install = gcmd.get_int('INSTALL', 1, minval=0, maxval=1)
        scan_only = gcmd.get_int('SCAN_ONLY', 0, minval=0, maxval=1)
        if scan_only:
            if speed_mode != 'SCAN' or install:
                raise gcmd.error(
                    'SCAN_ONLY requires SPEED_MODE=SCAN INSTALL=0')
        max_velocity = self.printer.lookup_object('toolhead').max_velocity
        for prefix in ('', 'H1_'):
            lo = gcmd.get_float(prefix + 'MIN_PATH_SPEED', 1., above=0.)
            hi = gcmd.get_float(prefix + 'MAX_PATH_SPEED', max_velocity, above=lo)
            if not (math.isfinite(lo) and math.isfinite(hi)
                    and 0. < lo < min(hi, max_velocity)):
                raise gcmd.error('Invalid calibration speed range')
        if self.z_height is None or not math.isfinite(self.z_height):
            raise gcmd.error(calibration_error(
                CALIBRATION_SETUP_ERROR, 'probe_points Z must be finite'))
        manager = self.printer.lookup_object('phase_stepping', None)
        if manager is None:
            raise gcmd.error(calibration_error(
                CALIBRATION_SETUP_ERROR, '[phase_stepping] is not configured'))
        sweeps, references = {}, {}
        for axis in axes:
            ps = manager.steppers.get(axis)
            if ps is None or not ps.tables_file:
                raise gcmd.error(calibration_error(
                    CALIBRATION_SETUP_ERROR,
                    "%s needs [phase_stepping %s] tables="
                    % (axis, axis)))
            full_steps = ps.full_steps
            if (self.full_steps_override is not None
                    and self.full_steps_override != full_steps):
                raise gcmd.error(
                    '%s: full_steps_per_revolution=%d conflicts with'
                    ' [%s] full_steps_per_rotation=%d'
                    % (axis, self.full_steps_override, axis, full_steps))
            fixed = self._read_reference_speed(gcmd, axis)
            references[axis] = fixed
            orders, speeds = self._read_sweep(gcmd)
            if (speed_mode == 'FIXED' and fixed is None
                    and full_steps != 200
                    and any(gcmd.get('SPEED_N%d' % n, None) is None
                            for n in orders)):
                raise gcmd.error('SPEED_MODE=FIXED requires '
                                 'REFERENCE_REV_S or SPEED_Nx')
            for n in orders:
                gcmd.get_int('SEGMENTS_N%d' % n, 1, minval=1, maxval=16)
                named = self._read_feed_list(gcmd, 'SPEED_N%d' % n)
                if named is not None and len(named) != 1:
                    raise gcmd.error('DFT uses one SPEED_N value per harmonic')
            from .phase_stepping_scan import require_protocol
            require_protocol(ps)
            if any(v < 1. or v > max_velocity for n in orders
                   if gcmd.get('SPEED_N%d' % n, None) is not None
                   for v in speeds[n]):
                raise gcmd.error("%s sweep speeds must be within 1..%.1f"
                                 " mm/s" % (axis, max_velocity))
            sweeps[axis] = orders, speeds
        verify_orders = {n for orders, _ in sweeps.values() for n in orders}
        verify_speeds = self._check_verify_speeds(
            gcmd, verify_orders, verify)
        for axis in axes:
            orders, speeds = sweeps[axis]
            measured = {n: list(speeds[n]) for n in orders
                        if gcmd.get('SPEED_N%d' % n, None) is not None}
            for n, feeds in verify_speeds.items():
                measured.setdefault(n, []).extend(feeds)
            self._check_measurement_frequencies(gcmd, axis, measured)
        options.update(verify=verify, axes=axes, install=install,
                       sweeps=sweeps, scan_only=scan_only,
                       references=references)
        return options

    def _check_dft_travel(self, gcmd, options):
        from .phase_stepping_scan import DFTCalibration
        factor, = self._read_speed_factors(gcmd)
        for axis in options['axes']:
            reference = options['references'][axis]
            if options['speed_mode'] == 'SCAN':
                reference = None
            backend = DFTCalibration(self, gcmd, axis, None)
            with calibration_cleanup([
                    ('close calibration backend', backend.close)]):
                backend.max_accel = min(backend.max_accel, self.move_accel)
                orders, _ = options['sweeps'][axis]
                for order in orders:
                    feeds = self._read_feed_list(gcmd, 'SPEED_N%d' % order)
                    if feeds is None and reference is not None:
                        feeds = [reference/order*backend.rotation
                                 /backend.ratio*factor]
                    if feeds is None:
                        continue
                    speed, = feeds
                    if not 0. < speed <= backend.toolhead.max_velocity:
                        raise gcmd.error(
                            'DFT calibration speed exceeds configured velocity')
                    for direction in (0, 1):
                        parts = backend.plan_sweep(direction, speed, order, 2.)
                    if options['plan_only'] or options['debug']:
                        gcmd.respond_info('CALIBRATION_PLAN %s H%d'
                            ' path_speed=%.2fmm/s segments=%d'
                            ' X=%s Y=%s center=%s' % (axis, order, speed, len(parts),
                            self.x_range, self.y_range, self.center_xy))

    def _cmd_calibrate(self, gcmd, output_dir, options=None):
        if options is None:
            options = self._parse_calibration_options(gcmd)
        verify, install = options['verify'], options['install']
        scan_only = options['scan_only']
        axes, sweeps = options['axes'], options['sweeps']
        manager = self.printer.lookup_object('phase_stepping')
        self.measurement_moves = 0
        snapshots = self._snapshot_calibration_tables(manager, axes)
        manager.suspend('calibration')
        candidates = []
        error = None
        try:
            self._prepare_test(gcmd, shaper_default=0,
                               repeats=options['repeats'])
            verify_repeats = self.repeats
            gcmd.respond_info(
                'Phase calibration started')
            for axis in axes:
                self._check_cancelled()
                if scan_only:
                    from .phase_stepping_scan import DFTCalibration
                    backend = DFTCalibration(self, gcmd, axis, output_dir)
                    self._calibration_backend = backend
                    with calibration_cleanup([
                            ('close calibration backend', backend.close)]):
                        speeds = backend.select_speeds(sweeps[axis][0])
                        if output_dir is not None:
                            self._write_file(os.path.join(output_dir,
                                'phase_stepping_%s.calibration.json' % axis),
                                json_compat.dumps(dict(axis=axis, scan_only=True,
                                    vibration_objective=options['vibration'],
                                    speed_scope=options['speed_scope'],
                                    sweep_speeds=speeds,
                                    continuous_captures=backend.records), indent=2))
                    continue
                candidates.append(self._calibrate_axis(
                    gcmd, manager.steppers[axis], axis, sweeps[axis],
                    verify_repeats, verify, output_dir, install=install))
        except Exception as exc:
            error = exc
            raise
        finally:
            def finish_test():
                try:
                    self._end_test()
                finally:
                    self._calibration_backend = None
            with calibration_cleanup([
                    ('restore test state', finish_test),
                    ('resume compensation', lambda: manager.resume('calibration'))],
                    error=error):
                pass
        self._check_cancelled()
        if scan_only:
            gcmd.respond_info('SCAN speed check complete; tables unchanged.'
                              + (' Results: %s' % output_dir if output_dir else ''))
            return False, axes
        if install:
            self._apply_calibration_tables(gcmd, manager, candidates,
                snapshots)
        gcmd.respond_info('Phase calibration complete.'
                          + (' Results: %s' % output_dir if output_dir else ''))
        for candidate in candidates:
            self._print_final_harmonics(gcmd, candidate, bool(install))
            gcmd.respond_info('  %s: %s' % (
                candidate['axis'], 'installed and enabled' if install else
                'calibrated; INSTALL=0 left the table unchanged'))
        return bool(install), axes


    cmd_STEPPER_RESONANCE_FACTORY_CALIBRATE_help = (
        "Calibrate stepper phase compensation")

    def _check_output_directory(self, directory):
        # Check write access before starting motion.
        with tempfile.TemporaryFile(prefix='.phase_calibration_',
            dir=directory) as probe:
            probe.write(b'phase calibration write check\n')

    def _create_calibration_directory(self, output_dir):
        name = 'calibration_' + time.strftime('%Y%m%d_%H%M%S')
        index = 1
        while True:
            path = os.path.join(output_dir,
                name if index == 1 else '%s_%d' % (name, index))
            try:
                os.mkdir(path)
                return path
            except FileExistsError:
                index += 1

    def _prune_calibration_history(self, current_dir):
        current_dir = os.path.realpath(current_dir)
        root = os.path.realpath(os.path.dirname(current_dir))
        try:
            with os.scandir(root) as entries:
                runs = [(entry.path == current_dir,
                         entry.stat(follow_symlinks=False).st_mtime_ns,
                         entry.path) for entry in entries
                        if re.fullmatch(r'calibration_\d{8}_\d{6}'
                                        r'(?:_[1-9]\d*|_[a-z0-9_]{8})?', entry.name)
                        and entry.is_dir(follow_symlinks=False)
                        and os.path.dirname(os.path.realpath(entry.path)) == root]
        except OSError:
            logging.exception('phase calibration: cannot list history')
            return
        for _, _, path in sorted(runs, reverse=True)[3:]:
            try:
                if (os.path.dirname(os.path.realpath(path)) != root
                        or os.path.realpath(path) == current_dir):
                    continue
                shutil.rmtree(path)
            except OSError:
                logging.exception('phase calibration: cannot remove %s', path)

    def _exit_calibration_state(self, manager):
        command = 'SET_ACTION_CODE ACTION=IDLE'
        if manager is not None:
            state = str(manager.get_status()['main_state'])
            if state == 'PRINTING':
                command += ' MAIN_STATE=PRINTING'
            else:
                command = 'EXIT_TO_IDLE REQ_FROM_STATE=' + state
        self.gcode.run_script_from_command(command)

    def cmd_STEPPER_RESONANCE_FACTORY_CALIBRATE(self, gcmd):
        self._begin_calibration(gcmd)
        manager = None
        run_state = None
        cleanup_needed = False
        installed = False
        run_dir = None
        self.state = 'idle'
        self.last_error = ''
        try:
            self._check_options(gcmd)
            manager = self.printer.lookup_object('machine_state_manager', None)
            if self.accel_chip is None:
                self._ready()
            if self.accel_chip is None:
                raise gcmd.error(calibration_error(
                    CALIBRATION_SETUP_ERROR,
                    'Phase calibration accelerometer is unavailable'))
            if self.center_xy is None:
                raise gcmd.error(calibration_error(
                    CALIBRATION_SETUP_ERROR, 'probe_points is required'))
            for axis in ('stepper_x', 'stepper_y'):
                self._update_move(axis, 1)
                self._update_move(axis, 0)
            if self.z_height is None or not math.isfinite(self.z_height):
                raise gcmd.error(calibration_error(
                    CALIBRATION_SETUP_ERROR, 'probe_points Z must be finite'))
            # Validate options before changing printer state.
            options = self._parse_calibration_options(gcmd)
            self._check_dft_travel(gcmd, options)
            if options['plan_only']:
                gcmd.respond_info('Phase calibration plan: axes=%s '
                                  'INSTALL=%d, speed factor=%s, '
                                  'scan repeats=%d, VIBRATION=%s '
                                  'SPEED_SCOPE=%s; no motion' %
                                  (options['axes'], options['install'],
                                   self._read_speed_factors(gcmd),
                                   options['scan_repeats'], options['vibration'],
                                   options['speed_scope']))
                return
            save_files = (gcmd.get_int('DEBUG', 0, minval=0, maxval=1)
                          or gcmd.get_int('DETAIL', 0, minval=0, maxval=1)
                          or (not options['install'] and not options['scan_only']))
            if save_files:
                requested_dir = gcmd.get('OUTPUT_DIR', None)
                output_dir = self.log_path if requested_dir is None else requested_dir
                if requested_dir is not None and not os.path.isabs(output_dir):
                    raise gcmd.error('OUTPUT_DIR must be an absolute directory')
                output_dir = os.path.realpath(output_dir)
                if requested_dir is None:
                    os.makedirs(output_dir, exist_ok=True)
                elif not os.path.isdir(output_dir):
                    raise gcmd.error('OUTPUT_DIR does not exist: %s' % output_dir)
                try:
                    self._check_output_directory(output_dir)
                except OSError as exc:
                    raise gcmd.error(calibration_error(
                        CALIBRATION_SETUP_ERROR,
                        'OUTPUT_DIR is not writable: %s (%s)' % (output_dir, exc)))
            self._check_cancelled()
            if manager is not None:
                run_state = str(manager.get_status()['main_state'])
                if run_state == 'IDLE':
                    run_state = 'STEPPER_RESONANCE_CALIBRATE'
                    self.gcode.run_script_from_command(
                        'SET_MAIN_STATE MAIN_STATE=' + run_state)
                    cleanup_needed = True
                elif run_state != 'PRINTING':
                    raise gcmd.error('Phase calibration requires IDLE or PRINTING')
            commands = self.gcode.get_status(
                self.printer.get_reactor().monotonic())['commands']
            if save_files:
                run_dir = self._create_calibration_directory(output_dir)
            self._check_cancelled()
            toolhead = self.printer.lookup_object('toolhead')
            action_scope = (' MAIN_STATE=' + run_state
                            if manager is not None else '')
            if 'SET_ACTION_CODE' in commands:
                self.gcode.run_script_from_command(
                    'SET_ACTION_CODE ACTION=STEPPER_RESONANCE_CALIBRATING'
                    + action_scope)
                cleanup_needed = True
            self.state = 'homing'
            self.gcode.run_script_from_command('G28')
            self._check_cancelled()
            if 'T0' in commands:
                self.gcode.run_script_from_command('T0 A0')
            self._check_cancelled()
            if (manager is not None
                    and str(manager.get_status()['main_state']) != run_state):
                raise gcmd.error('Machine state changed during phase calibration')
            self.state = 'calibrating'
            installed, axes = self._cmd_calibrate(
                gcmd, run_dir, options)
            self._check_cancelled()
            center = [(lo + hi) * 0.5 for lo, hi in
                      (self.x_range, self.y_range)]
            toolhead.manual_move(center + [self.z_height], 50.)
            toolhead.wait_moves()
            if installed and set(axes) == {'stepper_x', 'stepper_y'}:
                gcmd.respond_info('Phase stepping auto-enable is on')
            self.state = 'completed'
        except gcmd.error as e:
            self.state = 'failed'
            self.last_error = preserve_calibration_error(str(e))
            raise gcmd.error(self.last_error)
        except Exception as e:
            self.state = 'failed'
            self.last_error = calibration_error(
                CALIBRATION_RUN_ERROR, 'Phase calibration failed: %s' % e)
            logging.exception('phase_stepping_calibrate: calibration failed')
            raise gcmd.error(self.last_error)
        finally:
            try:
                if cleanup_needed:
                    self._exit_calibration_state(manager)
            except Exception as e:
                logging.exception('phase_stepping_calibrate: state restore failed')
                if installed or self.state != 'failed':
                    message = 'Phase calibration state restore failed: %s' % e
                    if installed:
                        message += ('; calibrated tables are already applied'
                                    ' and have not been rolled back')
                    self.state = 'failed'
                    self.last_error = calibration_error(
                        CALIBRATION_RUN_ERROR, message)
                    raise gcmd.error(self.last_error)
            finally:
                try:
                    if run_dir is not None:
                        try:
                            from . import phase_stepping_scan
                            job = phase_stepping_scan.CalibrationCalculation(
                                self.printer.get_reactor(),
                                self._prune_calibration_history, (run_dir,))
                            job.worker.start()
                            job.wait()
                        except Exception:
                            logging.exception(
                                'phase calibration: history cleanup failed')
                finally:
                    self._calibration_running = False

    def get_status(self, eventtime=None):
        manager = self.printer.lookup_object('phase_stepping', None)
        steppers = manager.steppers if manager is not None else {}
        return {'state': self.state, 'error': self.last_error,
                'auto_enable': manager is not None and manager.auto_enable,
                'calibration_valid': bool(steppers) and all(
                    ps.calibration_valid for ps in steppers.values())}

    def _calibrate_axis(self, gcmd, ps, axis, sweep, verify_repeats,
                        verify, output_dir, install=True):
        save_details = (gcmd.get_int('DEBUG', 0, minval=0, maxval=1)
                        or gcmd.get_int('DETAIL', 0, minval=0, maxval=1))
        was_enabled = bool(ps.status()['enabled'])
        result = None
        error = None
        try:
            gcmd.respond_info("Calibrating %s" % axis)
            self.repeats = verify_repeats
            from .phase_stepping_scan import DFTCalibration
            self._calibration_backend = DFTCalibration(
                self, gcmd, axis, output_dir)
            sweep = (sorted(sweep[0], key=lambda n: (n % 2, n)),
                     self._calibration_backend.select_speeds(sweep[0]))
            search = copy.deepcopy(sweep[1])
            self._debug_info(gcmd, ' %s search feeds=%s; candidate checks=%s'
                              % (axis, search, sweep[1]))
            reactor = self.printer.get_reactor()
            start = reactor.monotonic()
            before = getattr(self, 'measurement_moves', 0)
            fits = self._calibration_backend.run(*sweep)
            search = copy.deepcopy(sweep[1])
            elapsed = reactor.monotonic() - start
            moves = getattr(self, 'measurement_moves', 0) - before
            stages = [dict(seconds=elapsed, measurement_moves=moves,
                           search_speeds=search, check_speeds=sweep[1])]
            if gcmd.get_int('TIMING', 1, minval=0, maxval=1):
                gcmd.respond_info(' %s search: %.1fs, %d measurement moves'
                                  % (axis, elapsed, moves))
            profile = self._merge_direction_tables(axis, fits)
            verification = dict(method='independent loaded-table A/B',
                                performed=bool(verify), status='not requested')
            if verify:
                points = {}
                for direction in (1, 0):
                    defaults = [('calibration', n, v) for n in sweep[0]
                        for v in (sweep[1][n][direction]
                                  if isinstance(sweep[1][n], dict) else sweep[1][n])]
                    points[direction] = self._verification_points(gcmd, defaults)
                self._record_verification(
                    gcmd, axis, profile, points, verification)
            else:
                self._comp_off(axis)
                self._debug_info(gcmd, " %s final IMU A/B skipped (VERIFY_EFFECT=0)"
                                  % axis)
            shaper_axes = self._active_input_shaper_axes()
            verification.update(input_shaper=all(shaper_axes.values()),
                                input_shaper_axes=shaper_axes)
            profile['verify'] = verification
            final_harmonics = self._final_harmonics(axis, fits, profile)
            profile['calibration'] = dict(
                final_harmonics=final_harmonics,
                stage_timings=stages,
                sweep_speeds={str(n): sweep[1][n] for n in sweep[0]},
                speed_fits=fits,
                continuous_captures=(
                    self._calibration_backend.records
                    if self._calibration_backend is not None else []))
            profile = json_compat.loads(json_compat.dumps(profile))
            ps._parse_tables(profile)
            table = ps.table_document(profile)
            candidate = None
            if not install:
                candidate = os.path.join(output_dir,
                    'phase_stepping_candidate_%s.json' % axis)
                self._install_table(candidate, table)
            details_path = None
            if save_details:
                details_path = os.path.join(output_dir,
                    'phase_stepping_%s.calibration.json' % axis)
                details = dict(axis=axis, install_requested=bool(install),
                               verify=verification, calibration=profile['calibration'])
                self._write_file(details_path, json_compat.dumps(
                    compact_calibration_details(details), indent=2))
            self._debug_info(gcmd, " %s summary: %s; candidate: %s" %
                              (axis, details_path, candidate))
            if verify and verification['status'] != 'measured':
                raise ValueError("%s: requested verification %s; tables"
                                 " not installed" %
                                 (axis, verification['status']))
            result = dict(axis=axis, table=table,
                          candidate=candidate, details=details_path,
                          final_harmonics=final_harmonics)
        except Exception as exc:
            logging.exception("phase stepping: %s calibration failed", axis)
            error = exc
        finally:
            self.repeats = verify_repeats
            backend = self._calibration_backend
            self._calibration_backend = None
            cleanup_errors = []
            def close_backend():
                if backend is not None:
                    backend.close()
            def record_failure():
                if not save_details or (error is None and not cleanup_errors):
                    return
                path = os.path.join(output_dir, 'phase_stepping_failure_%s_%s.json' %
                                    (axis, time.strftime('%Y%m%d_%H%M%S')))
                failure = dict(error=str(error) if error is not None
                               else cleanup_errors[0]['error'],
                               cleanup_errors=(getattr(error, 'cleanup_errors', [])
                                               + cleanup_errors),
                               captures=(backend.records
                                         if backend is not None else []))
                self._write_file(path, json_compat.dumps(failure))
            with calibration_cleanup([
                    ('close calibration backend', close_backend),
                    ('restore compensation',
                     lambda: self._restore_compensation(axis, was_enabled)),
                    ('save failure details', record_failure)],
                        error, cleanup_errors):
                pass
        if error is not None:
            raise error
        return result

    def _snapshot_calibration_tables(self, manager, axes):
        snapshots = {}
        for axis in axes:
            ps = manager.steppers[axis]
            try:
                content = self._read_file(ps.tables_file).decode('utf-8')
            except FileNotFoundError:
                content = None
            destination = getattr(ps, 'calibration_tables_file', ps.tables_file)
            try:
                saved = self._read_file(destination).decode('utf-8')
            except FileNotFoundError:
                saved = None
            snapshots[axis] = dict(path=ps.tables_file, content=content,
                                   save_path=destination, save_content=saved,
                                   enabled=bool(ps.status()['enabled']))
        if len({entry['save_path'] for entry in snapshots.values()}) != len(axes):
            raise ValueError("Calibration axes must use separate table files")
        return snapshots


    def _apply_calibration_tables(self, gcmd, manager, candidates, snapshots):
        axes = [candidate['axis'] for candidate in candidates]
        if len(set(axes)) != len(axes) or set(axes) != set(snapshots):
            raise ValueError("Incomplete calibration candidate set")
        previous_auto_enable = manager.auto_enable
        update_auto_enable = (set(axes) == {'stepper_x', 'stepper_y'}
                              and not previous_auto_enable)
        auto_enable_attempted = False
        for candidate in candidates:
            self._check_cancelled()
            axis = candidate['axis']
            ps, old = manager.steppers[axis], snapshots[axis]
            if ps.tables_file != old['path']:
                raise ValueError("%s table path changed during calibration" % axis)
            try:
                actual = self._read_file(old['path']).decode('utf-8')
            except FileNotFoundError:
                actual = None
            if actual != old['content']:
                raise ValueError("%s table changed during calibration" % axis)
            destination = old.get('save_path', old['path'])
            previous = old.get('save_content', old['content'])
            try:
                actual = self._read_file(destination).decode('utf-8')
            except FileNotFoundError:
                actual = None
            if actual != previous:
                raise ValueError('%s calibration destination changed' % axis)
            ps._validate_document(candidate['table'])
            if os.path.dirname(os.path.realpath(destination)) != ps.snapmaker_dir:
                raise ValueError('Formal table must be in %s' % ps.snapmaker_dir)
        attempted = []
        try:
            self._check_cancelled()
            for axis in axes:
                manager.steppers[axis].disable()
            for candidate in candidates:
                axis = candidate['axis']
                # A timed-out write may already have replaced the file.
                attempted.append(axis)
                old = snapshots[axis]
                destination = old.get('save_path', old['path'])
                self._check_cancelled()
                self._install_table(destination, candidate['table'])
                manager.steppers[axis].tables_file = destination
            for axis in axes:
                manager.steppers[axis].enable(required=True)
            if update_auto_enable:
                # Mark the write before calling so timeouts also roll back.
                auto_enable_attempted = True
                manager._save_auto_enable(True)
            self._check_cancelled()
        except Exception as exc:
            errors = []
            # Disable all affected axes before restoring files.
            for axis in axes:
                try:
                    manager.steppers[axis].disable()
                except Exception as restore_error:
                    errors.append('%s disable: %s' % (axis, restore_error))
            for axis in attempted:
                old = snapshots[axis]
                destination = old.get('save_path', old['path'])
                previous = old.get('save_content', old['content'])
                try:
                    if previous is None:
                        queuefile.sync_delete_file(
                            self.printer.get_reactor(), destination)
                    else:
                        self._write_file(destination, previous)
                    try:
                        actual = self._read_file(destination).decode('utf-8')
                    except FileNotFoundError:
                        actual = None
                    if actual != previous:
                        raise ValueError('restored table readback differs')
                except Exception as restore_error:
                    errors.append('%s table restore: %s' % (axis, restore_error))
            for axis in axes:
                ps = manager.steppers[axis]
                ps.tables_file = snapshots[axis]['path']
                ps._refresh_calibration_valid()
            if auto_enable_attempted:
                try:
                    manager._save_auto_enable(previous_auto_enable)
                except Exception as restore_error:
                    errors.append('auto-enable restore: %s' % restore_error)
            if not errors:
                for axis in axes:
                    if snapshots[axis]['enabled']:
                        try:
                            if not manager.steppers[axis].enable():
                                raise ValueError('table was not enabled')
                        except Exception as restore_error:
                            errors.append('%s re-enable: %s' %
                                          (axis, restore_error))
            if errors:
                logging.warning(
                    "phase_stepping: calibration recovery incomplete: %s",
                                '; '.join(errors))
                manager._disable_after_error(axes, exc)
                raise ValueError("Calibration apply failed (%s); recovery"
                                 " incomplete, compensation disabled: %s"
                                 % (exc, '; '.join(errors))) from exc
            raise ValueError("Calibration apply failed (%s); original tables"
                             ", enable states and auto-enable restored" % exc) from exc


def load_config(config):
    return PhaseSteppingCalibration(config)
