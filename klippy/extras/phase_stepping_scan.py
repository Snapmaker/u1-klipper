# Single-table calibration capture and MCU protocol
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import hashlib, io, logging, math, os, struct, threading, uuid
import numpy as np
import json_compat
from . import phase_stepping_dft as dft
from .phase_stepping_calibrate import (calibration_cleanup,
    read_speed_scope, read_vibration)

TAU = 2. * math.pi
TURN = 1 << 32
Q16 = 1 << 16
MAX_EDGES = 2000000
PCAL_EMPTY = 0
PCAL_UPLOAD = 1
PCAL_READY = 2
PCAL_SEGMENT = 3
PCAL_ARMED = 4
PCAL_RUNNING = 5
PCAL_FROZEN = 6
PCAL_INVALID = 7
STATUS_FMT = ('stepper_phase_cal_status oid=%c epoch=%u state=%c error=%c'
          ' segment=%u flags=%u count=%u evaluated=%u amplitude=%i'
          ' phase=%u background_hash=%u dir=%c stride=%c')
RESULT_FMT = ('stepper_phase_cal_result oid=%c epoch=%u segment=%u'
          ' start_clock=%u end_clock=%u last_clock=%u start_phase=%u'
          ' last_phase=%u count=%u evaluated=%u')
GUARDS_FMT = ('stepper_phase_cal_guards oid=%c epoch=%u segment=%u flags=%u'
          ' dt_clamps=%u gap_clamps=%u lead_clamps=%u pulse_clamps=%u'
          ' recovery_steps=%u slew_violations=%u')
LONG_CLOCK_FMT = ('stepper_phase_cal_long_clock oid=%c epoch=%u segment=%u mode=%c'
              ' clock=%u elapsed_lo=%u elapsed_hi=%u end_lo=%u end_hi=%u'
              ' start_offset=%u gap_max=%u gap_limit=%u polls=%u')




class StepHistoryError(ValueError):
    pass




def require_protocol(ps):
    constants = ps.mcu_stepper.get_mcu().get_constants()
    if (int(constants.get('PHASE_CALIBRATION_VERSION', 0)) != 2
            or int(constants.get('PHASE_CALIBRATION_LONG_CLOCK', 0)) != 1
            or not callable(getattr(ps.mcu_stepper,
                                    'queue_stepper_command', None))):
        raise ValueError('Single-table calibration requires matching'
                         ' Host and MCU protocol v2 with LONG_CLOCK')
    if ps.per_edge not in (4, 8, 16):
        raise ValueError('Calibration currently supports'
                         ' 16, 32 and 64 microsteps')


def extend_clock(clock, reference):
    delta = ((int(clock) - (reference & 0xffffffff) + 0x80000000)
             & 0xffffffff) - 0x80000000
    return reference + delta


def step_history(stepper, first, last):
    pages, cursor = [], last
    while first < cursor:
        data, count = stepper.dump_steps(128, first, cursor)
        if not count:
            break
        page = [dict(first_clock=int(row.first_clock),
                     last_clock=int(row.last_clock),
                     start_position=int(row.start_position),
                     step_count=int(row.step_count), interval=int(row.interval),
                     add=int(row.add)) for row in data[0:count]]
        pages.append(page)
        if count < 128:
            break
        following = page[-1]['first_clock']
        if following >= cursor:
            raise ValueError('STEP history cursor did not advance')
        if following <= first:
            if page[-1]['last_clock'] <= first:
                raise ValueError('STEP history terminal packet is outside range')
            break
        cursor = following
    return [row for page in reversed(pages) for row in reversed(page)]


def _history_int(value):
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError('Invalid STEP history integer')
    return int(value)


def _history_index(clock_at, count, target):
    low, high = 0, count
    while low < high:
        mid = (low + high) // 2
        if clock_at(mid) < target:
            low = mid + 1
        else:
            high = mid
    return low


def history_clocks(history, first, last, direction):
    first, last = _history_int(first), _history_int(last)
    limit = (1 << 63) - 1
    if not -limit - 1 <= first <= last <= limit:
        raise ValueError('Invalid STEP history window')
    parts, total, position, previous = [], 0, None, None
    for row in history:
        try:
            start, end, pos, steps, interval, add = (
                _history_int(row[key]) for key in ('first_clock', 'last_clock',
                    'start_position', 'step_count', 'interval', 'add'))
        except (KeyError, TypeError, IndexError):
            raise ValueError('Invalid STEP history packet') from None
        count = abs(steps)
        if not 0 < count <= MAX_EDGES:
            raise ValueError('Invalid STEP history size')
        if (not 0 <= start <= end <= limit
                or not -limit - 1 <= pos <= limit
                or not -limit - 1 <= pos + steps <= limit
                or not -(1 << 31) <= interval < 1 << 31
                or not -(1 << 31) <= add < 1 << 31):
            raise ValueError('Invalid STEP history range')
        def clock_at(index):
            return start + index*interval + index*(index+1)//2*add
        if clock_at(count - 1) != end:
            raise ValueError('STEP packet endpoint differs')
        if count > 1 and min(interval + add, interval + (count-1)*add) <= 0:
            raise ValueError('Invalid STEP progression')
        if position is not None and position != pos:
            raise ValueError('STEP history position is discontinuous')
        position = pos + steps
        if end < first or start > last:
            continue
        low = _history_index(clock_at, count, first)
        high = _history_index(clock_at, count, last + 1)
        if low == high:
            continue
        if direction is not None and int(steps > 0) != direction:
            raise ValueError('Unexpected STEP direction')
        begin = clock_at(low)
        if previous is not None and begin <= previous:
            raise ValueError('Invalid STEP progression')
        previous = clock_at(high - 1)
        total += high - low
        if total > MAX_EDGES:
            raise ValueError('Invalid STEP history size')
        parts.append((interval, add, low, high, begin))
    clocks = np.empty(total, dtype=np.int64)
    offset = 0
    for interval, add, low, high, begin in parts:
        size = high - low
        target = clocks[offset:offset+size]
        target[0] = begin
        if size > 1:
            # Sum positive intervals without overflowing quadratic terms.
            target[1:] = np.arange(low+1, high, dtype=np.int64)
            target[1:] *= add
            target[1:] += interval
            np.cumsum(target[1:], out=target[1:])
            target[1:] += begin
        offset += size
    return clocks


def shaper_support(printer):
    before = after = 0.
    obj = printer.lookup_object('input_shaper', None)
    for axis in (() if obj is None else obj.shapers):
        count, weights, times = axis.get_shaper()
        if count <= 1:
            continue
        total = sum(weights)
        if total <= 0. or len(weights) != count or len(times) != count:
            raise ValueError('Invalid input shaper')
        times = [-t for t in times]
        center = sum(a * t for a, t in zip(weights, times)) / total
        before = max(before, center - min(times))
        after = max(after, max(times) - center)
    return before, after


def band_metrics(data, period):
    count = len(data)
    n = np.arange(1 - count, count, 2)
    window = np.add(.5, np.multiply(.5, np.cos(
        np.divide(np.multiply(math.pi, n), count - 1))))
    xy = np.subtract(data[:, 1:3], np.mean(data[:, 1:3], axis=0))
    spectrum = np.fft.rfft(np.multiply(xy, window[:, None]), axis=0)
    power = np.sum(np.square(np.abs(spectrum)), axis=1)
    power = np.multiply(power, 2. / (count * float(np.dot(window, window))))
    power[0] *= .5
    if not count % 2:
        power[-1] *= .5
    frequencies = np.fft.rfftfreq(count, period)
    def band(low, high):
        selected = np.logical_and(frequencies > low, frequencies <= high)
        return math.sqrt(float(np.sum(power[selected])))
    return dict(primary_5_395=band(5., 395.),
                auxiliary_above_395=band(395., 800.),
                observed_upper_hz=float(frequencies[-1]),
                auxiliary_is_diagnostic=True)


class MCUPhaseCalibration:
    def __init__(self, ps):
        require_protocol(ps)
        self.ps, self.stepper = ps, ps.mcu_stepper
        self.mcu = self.stepper.get_mcu()
        self.reactor = ps.printer.get_reactor()
        self.oid, self.epoch, self.segment = ps.oid, 0, 0
        self.owned = False
        self.prepare_sent = False
        self.reply_error = None
        self.commands = {}
        formats = dict(
            prepare=('stepper_phase_cal_prepare oid=%c epoch=%u dir=%c'
                     ' background_hash=%u'),
            chunk=('stepper_phase_cal_chunk oid=%c epoch=%u offset=%hu'
                   ' data=%*s'),
            commit='stepper_phase_cal_commit oid=%c epoch=%u',
            segment=('stepper_phase_cal_segment oid=%c epoch=%u segment=%u'
                     ' harmonic=%c amp_start=%i amp_end=%i phase_start=%u'
                     ' phase_delta_lo=%u phase_delta_hi=%i count=%u'),
            arm=('stepper_phase_cal_arm_long oid=%c epoch=%u segment=%u'
                 ' clock=%u duration_lo=%u duration_hi=%u'),
            release='stepper_phase_cal_release oid=%c epoch=%u')
        for name, fmt in formats.items():
            self.commands[name] = self.mcu.lookup_command(fmt)
        self.query = self.mcu.lookup_query_command(
            'stepper_phase_cal_get oid=%c epoch=%u', STATUS_FMT, oid=self.oid)
        self.result_query = self.mcu.lookup_query_command(
            'stepper_phase_cal_get_result oid=%c epoch=%u', RESULT_FMT, oid=self.oid)
        self.guards_query = self.mcu.lookup_query_command(
            'stepper_phase_cal_get_guards oid=%c epoch=%u', GUARDS_FMT, oid=self.oid)
        self.long_query = self.mcu.lookup_query_command(
            'stepper_phase_cal_get_long_clock oid=%c epoch=%u', LONG_CLOCK_FMT,
            oid=self.oid)

    def _handle_status(self, row):
        if (row['epoch'] != self.epoch or row['error']
                or (row['state'] != PCAL_EMPTY and row['flags'])):
            self.reply_error = dict(row)

    def _query_status(self, epoch):
        try:
            return self.query.send([self.oid, epoch])
        finally:
            # Native query helpers remove their temporary response callback.
            if self.prepare_sent:
                self.mcu.register_response(self._handle_status,
                                           STATUS_FMT.split()[0], self.oid)

    def status(self, state, pending=()):
        deadline = self.reactor.monotonic() + 2.
        for _ in range(16):
            if state != PCAL_EMPTY and self.reply_error is not None:
                raise ValueError('MCU calibration rejected: %s' % self.reply_error)
            row = self._query_status(self.epoch)
            if (row['error'] or (row['state'] != PCAL_EMPTY and row['flags'])
                    or row['state'] == PCAL_INVALID):
                raise ValueError('MCU calibration rejected: %s' % row)
            if row['epoch'] == self.epoch and row['state'] == state:
                return row
            if row['epoch'] != self.epoch or row['state'] not in pending:
                raise ValueError('Unexpected calibration ownership/state: %s' % row)
            now = self.reactor.monotonic()
            if now >= deadline:
                break
            self.reactor.pause(min(deadline, now + .02))
        raise ValueError('MCU calibration state timed out')

    def prepare(self, background, slot):
        current = self._query_status(0)
        if current['state'] != PCAL_EMPTY:
            raise ValueError('MCU calibration workspace is already owned')
        self.epoch = int(current['epoch']) + 1
        previous_epoch = int(current['epoch'])
        if not 0 < self.epoch < TURN:
            raise ValueError('MCU calibration epoch exhausted')
        data = struct.pack('<1024i', *background)
        digest = 2166136261
        for byte in data:
            digest = ((digest ^ byte) * 16777619) & 0xffffffff
        replies = []
        self.mcu.register_response(lambda row: replies.append(dict(row)),
                                   STATUS_FMT.split()[0], self.oid)
        try:
            self.prepare_sent = True
            self.commands['prepare'].send_wait_ack(
                [self.oid, self.epoch, slot, digest])
            deadline = self.reactor.monotonic() + 2.
            while self.reactor.monotonic() < deadline:
                while replies:
                    row = replies.pop(0)
                    if row['error'] or row['flags']:
                        raise ValueError('MCU PREPARE rejected: %s' % row)
                    if (row['epoch'] == self.epoch
                            and row['state'] == PCAL_UPLOAD):
                        self.owned = True
                        break
                    if (row['epoch'] != previous_epoch
                            or row['state'] != PCAL_EMPTY):
                        raise ValueError(
                            'Unexpected MCU PREPARE ownership: %s' % row)
                if self.owned:
                    break
                self.reactor.pause(min(deadline,
                                       self.reactor.monotonic() + .02))
            if not self.owned:
                raise ValueError('MCU PREPARE reply missing; not retried')
            for offset in range(0, 1024, 8):
                self.commands['chunk'].send([self.oid, self.epoch, offset,
                                             data[offset * 4:(offset + 8) * 4]])
            self.commands['commit'].send_wait_ack([self.oid, self.epoch])
            for row in replies:
                if row['epoch'] != self.epoch or row['error'] or row['flags']:
                    raise ValueError('MCU background upload rejected: %s' % row)
        finally:
            self.mcu.register_response(None, STATUS_FMT.split()[0], self.oid)
        row = self.status(PCAL_READY, pending=(PCAL_UPLOAD,))
        if (row['background_hash'] != digest or row['dir'] != slot
                or row['stride'] != self.ps.per_edge):
            raise ValueError('MCU background/direction/geometry differs')

    def set_segment(self, n, a0, a1, p0, p1, count):
        self.segment = 1
        delta = p1 - p0
        self.commands['segment'].send_wait_ack([
            self.oid, self.epoch, self.segment, n, a0, a1, p0 & 0xffffffff,
            delta & 0xffffffff, delta >> 32, count])
        row = self.status(PCAL_SEGMENT, pending=(PCAL_READY,))
        if row['segment'] != self.segment or row['count'] != count:
            raise ValueError('MCU parameter descriptor differs')

    def arm(self, first, last):
        max_duration = (1 << 63) - 1 - 0xffffffff
        if (type(first) is not int or type(last) is not int
                or first < 0 or not first < last
                or last - first > max_duration):
            raise ValueError('Invalid phase calibration clock range')
        duration = last - first
        fields = (self.commands['arm'].get_command_tag(), self.oid,
                  self.epoch, self.segment, first & 0xffffffff,
                  duration & 0xffffffff, duration >> 32)
        if any(type(v) is not int or not 0 <= v <= 0xffffffff
               for v in fields):
            raise ValueError('Invalid phase calibration fields')
        self.stepper.queue_stepper_command(fields)
        self.duration = duration

    def result(self):
        status = self.status(PCAL_FROZEN,
                             pending=(PCAL_SEGMENT, PCAL_ARMED, PCAL_RUNNING))
        result = self.result_query.send([self.oid, self.epoch])
        guards = self.guards_query.send([self.oid, self.epoch])
        proof = self.long_query.send([self.oid, self.epoch])
        for row in (result, guards, proof):
            if row['epoch'] != self.epoch or row['segment'] != self.segment:
                raise ValueError('MCU returned another parameter segment')
        if any(guards[key] for key in ('flags', 'dt_clamps', 'gap_clamps',
                                      'lead_clamps', 'pulse_clamps',
                                      'recovery_steps', 'slew_violations')):
            raise ValueError('MCU calibration guard fired: %s' % guards)
        elapsed = (int(proof['elapsed_hi']) << 32) | int(proof['elapsed_lo'])
        end = (int(proof['end_hi']) << 32) | int(proof['end_lo'])
        if (proof['mode'] != 1 or end - proof['start_offset'] != self.duration
                or not 0 < proof['gap_limit'] < 0x40000000
                or not 0 <= proof['gap_max'] <= proof['gap_limit']
                or not end <= elapsed <= end + proof['gap_limit']
                or proof['polls'] <= 0):
            raise ValueError('MCU long-clock proof is incomplete')
        return status, result, guards, proof

    def close(self):
        if not self.prepare_sent:
            return
        # A lost ACK does not establish whether PREPARE was executed.
        row = self._query_status(0)
        if row['state'] != PCAL_EMPTY:
            if row['epoch'] != self.epoch:
                raise ValueError('Cannot release another calibration session')
            try:
                self.commands['release'].send_wait_ack([self.oid, self.epoch])
            except Exception as exc:
                failures = []
                with calibration_cleanup([
                        ('confirm released session',
                         lambda: self.status(PCAL_EMPTY))],
                        exc, failures):
                    pass
                if failures:
                    raise
            else:
                self.status(PCAL_EMPTY)
        self.owned = False
        self.prepare_sent = False
        self.mcu.register_response(None, STATUS_FMT.split()[0], self.oid)


class CalibrationCalculation:
    def __init__(self, reactor, func, args):
        self.reactor = reactor
        self.completion = reactor.completion()
        self.cancelled = False
        self.result = None
        self.notify_error = None
        self.worker = threading.Thread(target=self._work, args=(func, args),
                                       daemon=True)

    def _notify(self, eventtime=0.):
        try:
            if not self.completion.test():
                self.completion.complete(None)
        except Exception as exc:
            self.notify_error = exc

    def _work(self, func, args):
        try:
            self.result = None, func(*args)
        except BaseException as exc:
            self.result = exc, None
        finally:
            if self.cancelled:
                self.result = None
            else:
                try:
                    self.reactor.register_async_callback(self._notify)
                except Exception as exc:
                    self.notify_error = exc

    def cancel(self):
        self.cancelled = True
        self.result = None
        self._notify()

    def wait(self):
        while self.worker.is_alive():
            if self.cancelled:
                raise ValueError('Phase calibration calculation cancelled')
            now = self.reactor.monotonic()
            if self.completion.test():
                self.reactor.pause(now + .01)
            else:
                self.completion.wait(now + 1.)
        if self.cancelled:
            raise ValueError('Phase calibration calculation cancelled')
        self._notify()
        error, result = self.result
        if error is not None:
            if not isinstance(error, Exception):
                raise ValueError('Phase calibration calculation aborted: %s'
                                 % type(error).__name__) from error
            raise error
        if self.notify_error is not None:
            raise self.notify_error
        return result


class PhaseCalibrationCapture:
    def __init__(self, cal, gcmd, axis, output_dir):
        self.cal, self.gcmd, self.axis = cal, gcmd, axis
        self.printer = cal.printer
        self.reactor = self.printer.get_reactor()
        self.toolhead = self.printer.lookup_object('toolhead')
        self.ps = self.printer.lookup_object('phase_stepping').steppers[axis]
        require_protocol(self.ps)
        self.stepper, self.stride = self.ps.mcu_stepper, self.ps.per_edge
        self.full_steps = self.ps.full_steps
        self.mcu = self.stepper.get_mcu()
        self.step_dist = self.stepper.get_step_dist()
        self.inverted = int(self.stepper.get_dir_inverted()[0])
        self.scale = 4096. / (math.pi * self.stride)
        self.before, self.after = shaper_support(self.printer)
        self.records = []
        self.output_dir = output_dir
        self.run_id = uuid.uuid4().hex
        self.capture_id = 0
        self.detail = gcmd.get_int('DETAIL', 0, minval=0, maxval=1)
        self.speed_vis = gcmd.get_int('SPEED_VIS', 1, minval=0, maxval=1)
        self.debug = gcmd.get_int('DEBUG', 0, minval=0, maxval=1)

    def calculate(self, func, *args):
        self.cal._check_cancelled()
        if (self.cal._calculation is not None
                or (self.cal._calculation_worker is not None
                    and self.cal._calculation_worker.is_alive())):
            raise ValueError('Previous calibration calculation is still running')
        job = CalibrationCalculation(self.reactor, func, args)
        self.cal._calculation = job
        type(self.cal)._calculation_worker = job.worker
        try:
            job.worker.start()
            return job.wait()
        finally:
            job.cancel()
            if not job.worker.is_alive():
                self.cal._calculation = None

    def _record(self, evidence, samples=None):
        self.capture_id += 1
        name = 'phase_scan_%s_%s_%04d' % (self.axis, self.run_id, self.capture_id)
        record = dict(evidence, capture_id=name, schema=1, save_errors=[])
        summary = dict(capture_id=name, record=None, record_complete=False,
                       capture_complete=False, valid=record.get('valid', False),
                       cleanup_complete=record.get('cleanup_complete', True),
                       kind=record['kind'], seconds=record.get('seconds'))
        self.records.append(summary)
        def save_raw():
            if samples is None or not self.detail:
                return
            path = os.path.join(self.output_dir, name + '.npy')
            record['raw'] = dict(path=path, dtype=str(samples.dtype),
                                shape=list(samples.shape), complete=False)
            def write():
                buffer = io.BytesIO()
                np.save(buffer, samples, allow_pickle=False)
                data = buffer.getvalue()
                digest = hashlib.sha256(data).hexdigest()
                with open(path, 'xb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                return digest
            record['raw']['sha256'] = self.calculate(write)
            record['raw']['complete'] = True
        def save_record():
            if not self.detail and not self.debug and 'windows' in record:
                windows = record.pop('windows')
                record['window_count'] = (sum(len(v) for v in windows.values())
                                          if isinstance(windows, dict)
                                          else len(windows))
            if not self.detail and not self.debug:
                if not record.get('valid', False):
                    summary['evidence'] = record
                return
            path = os.path.join(self.output_dir, name + '.json')
            self.cal._write_file(path, json_compat.dumps(record))
            summary['record'] = path
        try:
            with calibration_cleanup([('save raw capture', save_raw),
                                      ('save capture metadata', save_record)],
                                     errors=record['save_errors']):
                pass
        finally:
            summary['record_complete'] = not record['save_errors']
            summary['capture_complete'] = (summary['valid']
                                            and summary['cleanup_complete']
                                            and summary['record_complete'])
            if record['save_errors']:
                summary['save_errors'] = record['save_errors']
                summary['evidence'] = record
        if self.debug:
            self.gcmd.respond_info('CALIBRATION_CAPTURE %s valid=%s complete=%s' %
                (name, summary['valid'], summary['capture_complete']))

    def _samples(self, client, counters):
        self.cal._check_measurement_client(client, counters)
        data = np.asarray(client.get_samples(), dtype=float)
        if (data.ndim != 2 or data.shape[1] != 4 or len(data) < 64
                or not np.all(np.isfinite(data))
                or np.max(np.abs(data[:, 1:])) >= 153770.):
            raise ValueError('Invalid or saturated accelerometer samples')
        delta = np.diff(data[:, 0])
        period = float(np.median(delta))
        if period <= 0. or np.any(delta <= 0.) or np.max(delta) > 2.5 * period:
            raise ValueError('Accelerometer timestamps are discontinuous')
        return data, period

    def _clocks(self, begin, end, direction=None):
        first = int(self.mcu.print_time_to_clock(begin))
        last = int(self.mcu.print_time_to_clock(end))
        history = step_history(self.stepper, first - 1, last + 1)
        return history_clocks(history, first, last, direction), history

    def _times(self, clocks):
        first = self.mcu.clock_to_print_time(int(clocks[0]))
        last = self.mcu.clock_to_print_time(int(clocks[-1]))
        period = (last - first) / int(clocks[-1] - clocks[0])
        return np.add(first, np.multiply(np.subtract(clocks, clocks[0]),
                                        period))

    def _frequency(self, path_speed, harmonic=1):
        return (path_speed * self.cal.move_vel_ratio / self.step_dist
                * self.stride / 1024. * harmonic)

    def _other_motor(self, first, last, evidence):
        if self.cal.kin != 'corexy':
            return
        for stepper in self.toolhead.get_kinematics().get_steppers():
            if (stepper.get_name() not in ('stepper_x', 'stepper_y')
                    or stepper is self.stepper):
                continue
            mcu = stepper.get_mcu()
            lo = int(mcu.print_time_to_clock(first))
            hi = int(mcu.print_time_to_clock(last))
            history = step_history(stepper, lo - 1, hi + 1)
            clocks = history_clocks(history, lo, hi, None)
            if len(clocks):
                evidence['other_motor'] = dict(name=stepper.get_name(),
                    count=len(clocks), first_clock=int(clocks[0]),
                    last_clock=int(clocks[-1]), step_history=history)
                raise ValueError('Other CoreXY motor moved during measurement')

    def _finish_client(self, client, evidence=None):
        try:
            client.finish_measurements()
        except Exception as exc:
            if evidence is not None:
                evidence['client_close_error'] = str(exc)
            raise
        finally:
            client.is_finished = True

    def _finish_capture(self, evidence, data, error, client=None, session=None,
                        restore=None):
        failures = ([] if 'client_close_error' not in evidence else
                    [dict(stage='finish sensor',
                        error=evidence['client_close_error'])])
        actions = [('wait for capture motion', self.toolhead.wait_moves)]
        if client is not None:
            actions.append(('finish sensor',
                            lambda: self._finish_client(client, evidence)))
        if restore is not None:
            actions.append(('restore velocity limits',
                            lambda: self.cal._set_velocity_limits(*restore)))
        actions.append(('disable compensation',
                        lambda: self.cal._restore_compensation(self.axis)))
        if session is not None:
            actions.append(('release calibration session', session.close))
        def record():
            evidence['cleanup_complete'] = not failures
            if failures:
                evidence['cleanup_errors'] = list(failures)
            self._record(evidence, data)
        actions.append(('record capture', record))
        with calibration_cleanup(actions, error, failures):
            pass

    def _capture(self, direction, speed, harmonic, base, params, duration):
        for attempt in range(3):
            try:
                return self._capture_once(direction, speed, harmonic, base,
                                          params, duration)
            except StepHistoryError as exc:
                if attempt == 2 or getattr(exc, 'cleanup_errors', None):
                    raise
                failures = []
                with calibration_cleanup([('save retry record', lambda: self._record(
                        dict(kind='capture_retry', valid=False, direction=direction,
                             harmonic=harmonic, retry=attempt+1, error=str(exc))))],
                        exc, failures):
                    pass
                if failures:
                    raise
                self.gcmd.respond_info('%s H%d: STEP history mismatch;'
                    ' repeating capture %d/2'
                    % (self.axis, harmonic, attempt+1))

    def _capture_once(self, direction, speed, harmonic, base, params,
                      duration):
        cal, toolhead = self.cal, self.toolhead
        cal._check_cancelled()
        started = self.reactor.monotonic()
        a0, a1, p0, p1 = params
        ratio = cal.move_vel_ratio
        length = speed * (duration + .4) + speed * speed / toolhead.max_accel
        if length > getattr(self, 'travel_limit', cal.distance) + 1.e-6:
            raise ValueError('Continuous segment exceeds configured travel')
        angle = math.radians(cal.move_angle)
        tangent = math.cos(angle), math.sin(angle)
        center = [(a + b) * .5 for a, b in zip(cal.move_start, cal.move_end)]
        start = [c - length * .5 * d for c, d in zip(center, tangent)]
        end = [c + length * .5 * d for c, d in zip(center, tangent)]
        count = int(math.ceil(duration * speed * ratio / self.step_dist))
        if not 0 < count < MAX_EDGES:
            raise ValueError('Continuous segment exceeds STEP resource limit')
        raw = [0.] * 1024
        for n, (mag, phase) in base.items():
            for q in range(1024):
                raw[q] += mag * self.scale * math.sin(TAU * n * q / 1024. + phase)
        raw = [int(round(value * Q16)) for value in raw]
        cal._comp_off(self.axis)
        toolhead.manual_move([*start, cal.z_height],
            min(300., toolhead.max_velocity))
        toolhead.wait_moves()
        phase = cal._comp_apply(self.axis, base)
        state = cal._comp_state(self.axis)
        cal._comp_off(self.axis)
        session = MCUPhaseCalibration(self.ps)
        client = None
        data = None
        error = None
        binding = {}
        evidence = dict(kind='continuous', direction=direction, harmonic=harmonic,
                        path_speed=speed, amplitude=[a0, a1],
                        phase=[p0, p1], count=count)
        try:
            session.prepare(raw, direction ^ self.inverted)
            av = [int(round(v * Q16)) for v in (a0, a1)]
            pv = [int(round(v / TAU * TURN)) for v in (p0, p1)]
            session.set_segment(harmonic, *av, *pv, count)
            state['enable_cmd'].send_wait_ack([state['oid'], 1, phase])
            identity = cal._comp_status(state)
            if not identity['enabled']:
                raise ValueError('MCU refused calibration table enable')
            client = cal.accel_chip.start_internal_client()
            counters = cal._measurement_counters()
            toolhead.dwell(.2)
            markers = [self.marker()]
            cal.measurement_moves = getattr(cal, "measurement_moves", 0) + 1
            toolhead.manual_move([*end, cal.z_height], speed)
            move = toolhead.lookahead.get_last()
            if move is None:
                raise ValueError('Calibration move flushed before timing binding')

            def bind(end_time):
                try:
                    if abs(move.cruise_v - speed) > 1.e-6:
                        raise ValueError('Planner limited calibration speed')
                    begin = end_time - move.accel_t - move.cruise_t - move.decel_t
                    padding = .2
                    tail = .19
                    safe_start = begin + move.accel_t + padding
                    safe_end = end_time - move.decel_t - tail
                    scan_end = (safe_start + count * self.step_dist
                                / (speed * ratio) + .004)
                    if scan_end > safe_end:
                        raise ValueError(
                            'Planner has insufficient stable scan window')
                    first = int(self.mcu.print_time_to_clock(safe_start))
                    last = int(self.mcu.print_time_to_clock(scan_end))
                    session.arm(first, last)
                    binding.update(begin=begin, end=end_time, first=first, last=last,
                                   signal_start=safe_start, signal_end=scan_end-.004)
                except Exception as exc:
                    binding['error'] = str(exc)

            toolhead.register_lookahead_callback(bind)
            toolhead.get_last_move_time()
            toolhead.dwell(.2)
            markers.append(self.marker())
            toolhead.dwell(.2)
            toolhead.wait_moves()
            finished_client = client
            client = None
            self._finish_client(finished_client, evidence)
            data, period = self._samples(finished_client, counters)
            if not binding or binding.get('error'):
                raise ValueError('Continuous scan was not armed: %s' % binding)
            status, result, guards, proof = session.result()
            evidence.update(status=status, result=result, guards=guards,
                            long_clock=proof, binding=binding,
                            sample_count=len(data))
            if (status['count'] != count or status['evaluated'] != count + 1
                    or status['segment'] != session.segment):
                raise ValueError('MCU returned a different completed segment')
            if (status['amplitude'] != av[1]
                    or status['phase'] != (pv[1] & 0xffffffff)
                    or result['count'] != count or result['evaluated'] != count + 1):
                raise ValueError(
                    'MCU did not complete the requested parameter segment')
            cal._comp_witness(state, identity, 'continuous scan')
            first = extend_clock(result['start_clock'], binding['first'])
            last = extend_clock(result['last_clock'], binding['last'])
            history = step_history(self.stepper, first - 1, last + 1)
            clocks = history_clocks(history, first, last, direction)
            slot = direction ^ self.inverted
            sign = -1 if slot else 1
            last_phase = (result['start_phase'] + sign * self.stride * count) & 1023
            if (len(clocks) != count + 1 or int(clocks[0]) != first
                    or int(clocks[-1]) != last
                    or result['last_phase'] != last_phase):
                evidence.update(step_history=history,
                    history_count=len(clocks), expected_last_phase=last_phase)
                raise StepHistoryError(
                    'MCU segment and actual STEP history disagree')
            times = self._times(clocks)
            measured = count * self.step_dist / float(times[-1] - times[0])
            if abs(measured / (speed * ratio) - 1.) > max(.002, 2. / count):
                raise ValueError(
                    'Actual STEP speed differs from selected scan speed')
            evidence['actual_motor_mm_s'] = measured
            self._other_motor(float(times[0]), float(times[-1]), evidence)
            il, ir = np.searchsorted(data[:, 0], (times[0], times[-1]), side='left')
            selected = data[il:ir]
            if (len(selected) < 32 or selected[0, 0] - times[0] > 2. * period
                    or times[-1] - selected[-1, 0] > 2. * period
                    or self._frequency(speed, harmonic) >= .5 / period):
                raise ValueError(
                    'Sensor does not cover/support the continuous segment')
            evidence['bands'] = band_metrics(selected, period)
            response, annotation = self.analyze_param(data, period, speed,
                harmonic, duration, binding, markers)
            evidence.update(valid=True, response=response, annotation=annotation,
                analysis='DFT motor_harmonic_dft_sweep',
                seconds=self.reactor.monotonic()-started)
            return response
        except Exception as exc:
            error = exc
            evidence.update(valid=False, error=str(exc))
            raise
        finally:
            self._finish_capture(evidence, data, error, client, session)


class DFTCalibration(PhaseCalibrationCapture):
    def __init__(self, cal, gcmd, axis, output_dir):
        super().__init__(cal, gcmd, axis, output_dir)
        self.rotation, _ = self.stepper.get_rotation_distance()
        self.cal._update_move(axis, 1)
        self.ratio = cal.move_vel_ratio
        self.max_accel = self.toolhead.max_accel
        if self.full_steps not in (200, 400):
            raise ValueError('DFT profiles require 200- or 400-step motors')
        self.vibration_objective = read_vibration(gcmd)
        self.engine = dft.Calibration(self.capture_param_sweep, self.full_steps)
        self.original_center = cal.center_xy
        cal.center_xy = ((cal.x_range[0]+cal.x_range[1])*.5,
                         (cal.y_range[0]+cal.y_range[1])*.5)

    def close(self):
        self.cal.center_xy = self.original_center

    def project(self, data):
        if self.cal.kin == 'corexy':
            sign = 1. if self.axis == 'stepper_x' else -1.
            return np.multiply(np.add(np.multiply(data[:, 1], sign), data[:, 2]),
                               math.sqrt(.5)).astype(np.float32)
        return data[:, 1 if self.axis == 'stepper_x' else 2].astype(np.float32)

    def _vibration_signal(self, data, projected):
        return data[:, 1:3] if self.vibration_objective == 'XY_TOTAL' else projected

    @staticmethod
    def _xy_sweep(combine, sweep, signal, *args):
        x = sweep(signal[:, 0], *args)
        y = sweep(signal[:, 1], *args)
        return combine(x, y, dtype=np.float32).tolist()

    def _vibration_response(self, combine, sweep, signal, *args):
        if self.vibration_objective == 'XY_TOTAL':
            return self.calculate(self._xy_sweep, combine, sweep, signal, *args)
        return self.calculate(sweep, signal, *args)

    def marker(self):
        # Use the same marker for outward and return moves.
        toolhead, cal = self.toolhead, self.cal
        cal._check_cancelled()
        begin = toolhead.get_last_move_time()
        position = list(toolhead.get_position())
        angle = math.radians(cal.move_angle)
        delta = .004 * self.rotation / self.ratio
        target = [position[0]+delta*math.cos(angle),
                  position[1]+delta*math.sin(angle), cal.z_height]
        restore = toolhead.max_accel, toolhead.min_cruise_ratio
        with calibration_cleanup([
                ('restore marker limits',
                 lambda: cal._set_velocity_limits(*restore))]):
            cal._set_velocity_limits(min(self.max_accel,
                1000.*self.rotation/self.ratio), 0.)
            toolhead.manual_move(target, 2.*self.rotation/self.ratio)
            toolhead.manual_move(position, 2.*self.rotation/self.ratio)
            toolhead.get_last_move_time()
        return begin

    def motion_limits(self):
        scale = self.rotation / self.ratio
        return dict(parameter_accel_requested=100.*scale,
                    parameter_accel_used=min(self.max_accel, 100.*scale),
                    marker_accel_requested=1000.*scale,
                    marker_accel_used=min(self.max_accel, 1000.*scale))

    def check_travel(self, length, direction):
        distance = self.cal.distance
        try:
            self.cal.distance = length
            self.cal._update_move(self.axis, direction)
        finally:
            self.cal.distance = distance
        center = self.cal.center_xy
        angle = math.radians(self.cal.move_angle)
        half = length/2.+.01*self.rotation/self.ratio
        for sign in (-1., 1.):
            x = center[0]+sign*half*math.cos(angle)
            y = center[1]+sign*half*math.sin(angle)
            if not (self.cal.x_range[0] <= x <= self.cal.x_range[1]
                    and self.cal.y_range[0] <= y <= self.cal.y_range[1]):
                raise ValueError('DFT fixed-duration motion exceeds configured XY range;'
                                 ' change the calibration center or speed range')
        self.travel_limit = length+.001

    def plan_sweep(self, direction, speed, harmonic, duration):
        # Include the outward markers, acceleration and both settling margins.
        self.cal._update_move(self.axis, direction)
        angle = math.radians(self.cal.move_angle)
        available = math.inf
        for center, limits, tangent in zip(self.cal.center_xy,
                (self.cal.x_range, self.cal.y_range),
                (math.cos(angle), math.sin(angle))):
            if abs(tangent) > 1.e-9:
                available = min(available,
                    2.*min(center-limits[0], limits[1]-center)/abs(tangent))
        available -= .02*self.rotation/self.ratio
        acceleration = self.motion_limits()['parameter_accel_used']
        capacity = (available-speed*speed/acceleration)/speed-.4
        minimum = self.gcmd.get_int('SEGMENTS_N%d' % harmonic, 1,
                                    minval=1, maxval=16)
        if not 1 <= minimum <= 16:
            raise ValueError('SEGMENTS_Nx must be within 1..16')
        minimum = max(1, int(math.ceil(minimum*duration/dft.FINE_DURATION)))
        window = dft.WINDOW_PERIODS/(speed*self.ratio/self.rotation
                                     *self.full_steps/4.)
        # Each seam is measured on both sides with a complete DFT window.
        overlap = window+.01
        for count in range(minimum, 17):
            parts = [(max(0., duration*i/count-overlap),
                      min(duration, duration*(i+1)/count+overlap))
                     for i in range(count)]
            if max(end-start for start, end in parts) <= capacity:
                if min(end-start for start, end in parts) < 2.*window:
                    break
                return parts
        raise ValueError(
            'DFT scan cannot fit configured XY range with complete windows')

    def capture_segments(self, direction, speed, harmonic, base, params,
                         duration, parts):
        curves, geometry = [], []
        center = self.cal.center_xy
        angle = math.radians(self.cal.move_angle)
        tangent = math.cos(angle), math.sin(angle)
        try:
            for start, end in parts:
                lo, hi = start/duration, end/duration
                a0, a1, p0, p1 = params
                values = (a0+(a1-a0)*lo, a0+(a1-a0)*hi,
                          p0+(p1-p0)*lo, p0+(p1-p0)*hi)
                length = speed*(end-start+.4)+speed*speed/self.toolhead.max_accel
                # Preserve each parameter's position on the original trajectory.
                # Clamp only the center shift needed to stay inside the XY box.
                desired = speed*((start+end-duration)*.5)
                lower, upper = -math.inf, math.inf
                half = length*.5+.01*self.rotation/self.ratio
                for c, limits, t in zip(center,
                        (self.cal.x_range, self.cal.y_range), tangent):
                    if abs(t) > 1.e-9:
                        bounds = sorted(((limits[0]+half*abs(t)-c)/t,
                                         (limits[1]-half*abs(t)-c)/t))
                        lower, upper = max(lower, bounds[0]), min(upper, bounds[1])
                if lower > upper:
                    raise ValueError('DFT segment cannot fit configured XY range')
                shift = min(upper, max(lower, desired))
                self.cal.center_xy = tuple(c+shift*t
                    for c, t in zip(center, tangent))
                geometry.append(dict(center=self.cal.center_xy, length=length,
                    requested_shift=desired, actual_shift=shift))
                self.check_travel(length, direction)
                self.segment_range = start, end, duration
                response = self._capture(direction, speed, harmonic, base,
                                         values, end-start)
                curves.append(dft.response_array(response))
        finally:
            self.cal.center_xy = center
            self.segment_range = None
        # Interpolate DFT magnitudes onto the paired search parameter grid.
        size = max(3, int(math.ceil(duration/self.bin_period)))
        positions = np.linspace(0., duration, size)
        combined = np.empty(size, dtype=np.float32)
        for i, ((start, end), response) in enumerate(zip(parts, curves)):
            if len(response) < 3:
                raise ValueError('DFT segment has insufficient response bins')
            keep = (positions >= duration*i/len(parts))
            if i+1 < len(parts):
                keep &= positions < duration*(i+1)/len(parts)
            combined[keep] = np.interp(positions[keep],
                np.linspace(start, end, len(response)), response)
        self._record(dict(kind='dft_segmented_sweep', valid=True,
            direction=direction, harmonic=harmonic, path_speed=speed,
            duration=duration, ranges=parts, response=combined.tolist(),
            window_periods=dft.WINDOW_PERIODS, geometry=geometry))
        return combined.tolist()

    def capture_param_sweep(self, direction, speed, harmonic, base,
                            a0, a1, p0, p1, duration):
        if self.before > .2 or self.after > .2:
            raise ValueError(
                'Input shaper exceeds DFT settling margin; use SHAPER=0')
        # Quantize the start and delta separately.
        def rounded(value):
            return math.copysign(math.floor(abs(value)+.5), value)
        magnitude_scale = 4096.*256./float(dft.TAU)
        ma = rounded(a0*magnitude_scale)
        md = rounded((a1-a0)*magnitude_scale)
        pa = rounded(p0*4096./float(dft.TAU))
        pd = rounded((p1-p0)*4096./float(dft.TAU))
        params = (ma/magnitude_scale*self.scale, (ma+md)/magnitude_scale*self.scale,
                  pa/4096.*float(dft.TAU), (pa+pd)/4096.*float(dft.TAU))
        # Keep the requested range; reject instead of clipping.
        maximum = max(abs(params[0]), abs(params[1]))
        if (maximum+sum(abs(m)*self.scale for m, _ in base.values())
                > self.ps.max_amplitude):
            raise ValueError(
                'DFT magnitude range exceeds the configured STEP offset limit')
        acceleration = min(self.max_accel, 100.*self.rotation/self.ratio)
        length = speed*(duration+.4)+speed*speed/acceleration
        parts = self.plan_sweep(direction, speed, harmonic, duration)
        if len(parts) == 1:
            self.check_travel(length, direction)
        restore = self.toolhead.max_accel, self.toolhead.min_cruise_ratio
        self.cal._set_velocity_limits(acceleration, 0.)
        try:
            if len(parts) > 1:
                return self.capture_segments(direction, speed, harmonic, base,
                                             params, duration, parts)
            return self._capture(direction, speed, harmonic,
                                 base, params, duration)
        finally:
            self.cal._set_velocity_limits(*restore)

    def analyze_param(self, data, period, speed, harmonic, duration,
        binding, markers):
        origin = float(data[0, 0])
        annotation = dict(start_marker=markers[0]-origin,
            end_marker=markers[1]-origin,
            signal_start=binding['signal_start']-origin,
            signal_end=binding['signal_end']-origin, sampling_freq=1./period)
        signal = self.project(data)
        start, end = self.calculate(dft.locate_signal, signal, 1./period, annotation)
        annotation['signal_bounds'] = [int(start), int(end)]
        motor_speed = speed*self.ratio/self.rotation
        segment_range = getattr(self, 'segment_range', None)
        full_duration = segment_range[2] if segment_range is not None else duration
        step = max(1, int(full_duration*motor_speed*self.full_steps
                          /4./dft.PARAM_BINS))
        if segment_range is not None:
            fs = dft.F32(1./period)
            cycle = dft.F32(1./dft.F32(dft.F32(motor_speed)
                                       *dft.F32(self.full_steps)/dft.F32(4.)))
            self.bin_period = max(1, int(dft.F32(dft.F32(step)*cycle*fs)))/float(fs)
            annotation['segment_range'] = segment_range
        annotation['vibration_objective'] = self.vibration_objective
        signal = self._vibration_signal(data, signal)
        response = self._vibration_response(np.hypot, dft.harmonic_dft_sweep,
            signal, start, end, 1./period,
            motor_speed, self.full_steps, harmonic, dft.WINDOW_PERIODS, step)
        return response, annotation

    def capture_speed_sweep(self, direction, low, high):
        cal, toolhead = self.cal, self.toolhead
        cal._check_cancelled()
        path_distance = 5.*self.rotation/self.ratio
        acceleration = (high*high-low*low)/path_distance
        entry_accel = min(self.max_accel, 100.*self.rotation/self.ratio)
        entry_distance = low*low/(2.*entry_accel)
        if acceleration > self.max_accel:
            raise ValueError('DFT speed ramp exceeds configured acceleration')
        length = path_distance+2.*entry_distance
        self.check_travel(length, direction)
        angle = math.radians(cal.move_angle)
        tangent = math.cos(angle), math.sin(angle)
        start = [c-length*.5*d for c, d in zip(cal.center_xy, tangent)]
        cal._comp_off(self.axis)
        toolhead.manual_move([*start, cal.z_height],
            min(300., toolhead.max_velocity))
        toolhead.wait_moves()
        identity = cal._comp_status(cal._comp_state(self.axis))
        client = None
        restore = toolhead.max_accel, toolhead.min_cruise_ratio
        binding, ramps, position = {}, [], list(start)
        evidence = dict(kind='dft_speed', direction=direction,
                        scan_repeat=getattr(self, 'scan_repeat', 1),
                        motor_speed_range=[low*self.ratio/self.rotation,
                                           high*self.ratio/self.rotation])
        data = None
        error = None
        try:
            client = cal.accel_chip.start_internal_client()
            counters = cal._measurement_counters()
            toolhead.dwell(.2)
            markers = [self.marker()]
            toolhead.dwell(.2)
            segments = ((entry_distance, low, entry_accel),
                        (path_distance/2., high, acceleration),
                        (path_distance/2., high, acceleration),
                        (entry_distance, low, entry_accel))
            cal.measurement_moves = getattr(cal, 'measurement_moves', 0) + 1
            for i, (distance, speed, accel) in enumerate(segments):
                cal._set_velocity_limits(accel, 0.)
                position = [p+distance*d for p, d in zip(position, tangent)]
                toolhead.manual_move([*position, cal.z_height], speed)
                move = toolhead.lookahead.get_last()
                if move is None:
                    raise ValueError('DFT trajectory flushed before binding')
                if i in (1, 2):
                    ramps.append(move)
                def bind(end_time, index=i):
                    if index == 0:
                        binding['signal_start'] = end_time
                    elif index == 2:
                        binding['signal_end'] = end_time
                toolhead.register_lookahead_callback(bind)
            toolhead.get_last_move_time()
            toolhead.dwell(.2)
            markers.append(self.marker())
            toolhead.dwell(.2)
            toolhead.wait_moves()
            finished = client
            client = None
            self._finish_client(finished, evidence)
            data, period = self._samples(finished, counters)
            for move, v0, v1 in ((ramps[0], low, high), (ramps[1], high, low)):
                if (abs(move.start_v-v0) > 1.e-5 or abs(move.end_v-v1) > 1.e-5
                        or move.cruise_t > 1.e-5):
                    raise ValueError('Native planner changed the DFT speed ramp')
            current = cal._comp_status(cal._comp_state(self.axis))
            if (identity['enabled'] or current['enabled']
                    or identity['table_hash'] != current['table_hash']):
                raise ValueError('DFT speed observation background changed')
            clocks, history = self._clocks(binding['signal_start'],
                                          binding['signal_end'], direction)
            if len(clocks) < 64:
                raise ValueError(
                    'DFT speed observation has insufficient STEP evidence')
            evidence.update(binding=binding, step_count=len(clocks))
            self._other_motor(binding['signal_start'], binding['signal_end'],
                evidence)
            origin = float(data[0, 0])
            annotation = dict(start_marker=markers[0]-origin,
                end_marker=markers[1]-origin,
                signal_start=binding['signal_start']-origin,
                signal_end=binding['signal_end']-origin, sampling_freq=1./period)
            signal = self.project(data)
            first, last, offset = self.calculate(
                dft.locate_signal, signal, 1./period, annotation, True)
            self.speed_alignment[direction] = offset
            evidence.update(valid=True, annotation=annotation,
                            signal_bounds=[first, last], step_packets=len(history),
                            fractional_offset_samples=offset)
            evidence['vibration_objective'] = self.vibration_objective
            return self._vibration_signal(data, signal), first, last, 1./period
        except Exception as exc:
            error = exc
            evidence.update(valid=False, error=str(exc))
            raise
        finally:
            self._finish_capture(evidence, data, error, client, restore=restore)

    def _capture_speed_sweeps(self, low, high):
        shaper = self.printer.lookup_object('input_shaper', None)
        restore = ([] if shaper is None else
                   [s for s in shaper.shapers if s.saved is None and s.n])
        actions = [('restore speed-scan shaper', axis.enable_shaping)
                   for axis in restore]
        if restore:
            actions.append(('apply restored shapers', shaper._update_input_shaping))
        self.speed_alignment = {}
        with calibration_cleanup(actions):
            if restore:
                shaper.disable_shaping()
            return (self.capture_speed_sweep(1, low, high),
                    self.capture_speed_sweep(0, low, high))

    def _build_speed_curves(self, orders, captures, low, high, scale):
        forward, backward = captures
        half_window = max((high-low)/scale/((last-first)/fs)
                          * dft.SPEED_WINDOW
                          for _, first, last, fs in (forward, backward))
        step = ((forward[2]-forward[1])//2)/forward[3]/dft.SPEED_BINS
        curves, response_legs = {}, {}
        for n in orders:
            combined = None
            legs = response_legs[n] = []
            for direction, capture in ((1, forward), (0, backward)):
                signal, first, last, fs = capture
                offset = getattr(self, 'speed_alignment', {}).get(direction, 0.)
                up, down = self._vibration_response(np.add, dft.speed_dft_sweep,
                    signal, first, last, fs,
                    low/scale, high/scale, self.full_steps, n,
                    dft.SPEED_WINDOW, step, offset)
                if len(up) != len(down):
                    raise ValueError('DFT speed ramps have different bin counts')
                legs.append(dict(direction=direction, up=up, down=down,
                                 fractional_offset_samples=offset,
                                 sampling_freq=fs,
                                 ramp_seconds=(last-first)/fs/2.))
                if combined is None:
                    combined = np.zeros(len(up), dtype=np.float32)
                size = min(len(combined), len(up))
                combined[:size] = np.add(combined[:size],
                    np.add(up[:size], down[:size],
                    dtype=np.float32), dtype=np.float32)
            positions = [float(dft.F32(dft.F32(low/scale)
                + dft.F32(dft.F32(i)*dft.F32((high-low)/scale)
                            / dft.F32(len(combined)-1))))
                         for i in range(len(combined))]
            curves[n] = positions, combined
        return curves, response_legs, half_window

    def _average_speed_curves(self, scans, low, high, scale):
        curves, raw_legs, averaged_legs = {}, {}, {}
        for n in scans[0][0]:
            legs = raw_legs[n] = []
            for repeat, (_, responses) in enumerate(scans):
                if [leg['direction'] for leg in responses[n]] != [1, 0]:
                    raise ValueError('Invalid speed-scan directions')
                for leg in responses[n]:
                    size = len(leg['up'])
                    if size < 3 or len(leg['down']) != size:
                        raise ValueError('Invalid speed-scan response size')
                    points = [float(dft.F32(dft.F32(low/scale)
                        + dft.F32(dft.F32(i)*dft.F32((high-low)/scale)
                                    / dft.F32(size-1)))) for i in range(size)]
                    if (not np.all(np.isfinite(points))
                            or not np.all(np.diff(points) > 0.)
                            or any(not np.all(np.isfinite(leg[key]))
                                   for key in ('up', 'down'))):
                        raise ValueError('Invalid speed-scan response')
                    legs.append(dict(leg, scan_repeat=repeat+1,
                                     motor_rev_s=points))
            grid = np.asarray(scans[0][0][n][0], dtype=np.float64)
            first = max(leg['motor_rev_s'][0] for leg in legs)
            last = min(leg['motor_rev_s'][-1] for leg in legs)
            grid = grid[np.logical_and(grid >= first, grid <= last)]
            if (len(grid) < 3 or not np.all(np.isfinite(grid))
                    or not np.all(np.diff(grid) > 0.)):
                raise ValueError('Speed scans have no common speed grid')
            combined = np.zeros(len(grid), dtype=np.float32)
            means = averaged_legs[n] = []
            for direction in (1, 0):
                mean = dict(direction=direction, motor_rev_s=grid.tolist())
                for key in ('up', 'down'):
                    values = np.zeros(len(grid), dtype=np.float32)
                    for leg in legs:
                        if leg['direction'] == direction:
                            aligned = np.interp(grid, leg['motor_rev_s'],
                                                leg[key]).astype(np.float32)
                            values = np.add(values, aligned, dtype=np.float32)
                    mean[key] = np.divide(values, dft.F32(len(scans)),
                                          dtype=np.float32).tolist()
                combined = np.add(combined,
                    np.add(mean['up'], mean['down'], dtype=np.float32),
                    dtype=np.float32)
                means.append(mean)
            curves[n] = grid.tolist(), combined
        return curves, raw_legs, averaged_legs

    def _scan_speed_curves(self, orders, low, high, scale):
        repeats = self.cal._read_scan_repeats(self.gcmd)
        self.gcmd.respond_info('SCAN %s: repeats=%d' % (self.axis, repeats))
        scans, sampling_freqs, half_window = [], [], 0.
        for repeat in range(repeats):
            self.cal._check_cancelled()
            self.scan_repeat = repeat+1
            captures = self._capture_speed_sweeps(low, high)
            sampling_freqs.extend(capture[3] for capture in captures)
            curves, legs, window = self._build_speed_curves(
                orders, captures, low, high, scale)
            scans.append((curves, legs))
            half_window = max(half_window, window)
        averaged = None
        if repeats > 1:
            curves, legs, averaged = self._average_speed_curves(
                scans, low, high, scale)
        return curves, legs, half_window, sampling_freqs, averaged

    def select_speeds(self, orders, check_travel=True):
        speed_scope = read_speed_scope(self.gcmd)
        directional = speed_scope == 'PER_DIRECTION'
        factors = self.cal._read_speed_factors(self.gcmd)
        if len(factors) != 1:
            raise ValueError('DFT calibration uses a single peak-speed shift')
        selected = {n: self.cal._read_feed_list(self.gcmd, 'SPEED_N%d' % n)
                    for n in orders}
        automatic = [n for n in sorted(orders) if selected[n] is None]
        speed_mode = self.cal._read_speed_mode(self.gcmd)
        reference = self.cal._read_reference_speed(self.gcmd, self.axis)
        fallback_reference = reference
        if speed_mode == 'SCAN':
            reference = None
        fixed = list(automatic) if reference is not None else []
        if reference is not None:
            for n in automatic:
                selected[n] = [reference/n*self.rotation/self.ratio*factors[0]]
            self._record(dict(kind='dft_fixed_speed', valid=True,
                reference_motor_rev_s=reference, peak_speed_shift=factors[0],
                path_speeds={n: values[0] for n, values in selected.items()
                             if n in automatic}))
            automatic = []
        if automatic:
            scale = self.rotation/self.ratio
            low = self.gcmd.get_float('MIN_PATH_SPEED', self.cal.scan_min_speed,
                                      above=0.)
            high = self.gcmd.get_float('MAX_PATH_SPEED', self.cal.scan_max_speed,
                                       above=low)
            min_freq = self.gcmd.get_float('SCAN_MIN_FREQ',
                                           self.cal.scan_min_frequency, above=0.)
            requested_max_freq = self.gcmd.get_float(
                'SCAN_MAX_FREQ', self.cal.scan_max_frequency,
                above=min_freq, maxval=800.)
            if (not all(math.isfinite(v) for v in (
                    low, high, min_freq, requested_max_freq))
                    or not 0. < low < high
                    or not 0. < min_freq < requested_max_freq <= 800.):
                raise ValueError('Invalid SCAN speed or frequency range')
            if high > self.toolhead.max_velocity:
                raise ValueError('DFT speed range exceeds configured velocity')
            curves, response_legs, half_window, sampling_freqs, averaged = (
                self._scan_speed_curves(automatic, low, high, scale))
            max_freq = min(requested_max_freq, min(sampling_freqs)/2.)
            if max_freq <= min_freq:
                raise ValueError('SCAN frequency range exceeds sampling bandwidth')
            evidence = dict(kind='dft_speed_selection', valid=False,
                vibration_objective=self.vibration_objective,
                speed_scope=speed_scope,
                curves={n: dict(motor_rev_s=x, response=[float(v) for v in y])
                        for n, (x, y) in curves.items()},
                        response_legs=response_legs,
                peak_speed_shift=factors[0],
                requested_frequency_range_hz=[min_freq, requested_max_freq],
                frequency_range_hz=[min_freq, max_freq], usable_motor_rev_s={},
                fallback_reference_rev_s=fallback_reference,
                scan_repeats=len(sampling_freqs)//2,
                averaged_response_legs=averaged)
            if directional:
                return self._select_directional_speeds(
                    selected, curves, averaged or response_legs, half_window,
                    sampling_freqs, min_freq, max_freq, fallback_reference,
                    factors[0], evidence, check_travel, (low/scale, high/scale))
            error = None
            try:
                # Keep H1 separate from joint H2/H4 matching.
                grouped = {}
                for n, (x, y) in curves.items():
                    if n == 1:
                        continue
                    x = np.asarray(x)
                    # Reject ramp edges and windows outside the analysis band.
                    margin = half_window + float(np.max(np.diff(x)))
                    first = max(x[0], min_freq*4./self.full_steps/n)+margin
                    last = min(x[-1], max_freq*4./self.full_steps/n)-margin
                    keep = np.logical_and(x >= first, x <= last)
                    grouped[n] = x[keep], y[keep]
                    evidence['usable_motor_rev_s'][n] = [float(first), float(last)]
                candidates = {n: (dft.find_speed_peaks(y)
                                  if len(y) >= 3 else [])
                    for n, (_, y) in grouped.items()}
                fallbacks = {n: 'no reliable speed peak'
                             for n, found in candidates.items() if not found}
                grouped = {n: curve for n, curve in grouped.items()
                           if n not in fallbacks}
                peaks = (dft.find_harmonic_peaks(grouped, candidates=candidates)
                         if grouped else [])
                shoulders = evidence['shallow_peaks'] = {}
                for n, peak in peaks:
                    x, y = grouped[n]
                    index = int(np.argmin(np.abs(x-peak)))
                    depth = dft.peak_local_depth(y, index)
                    if depth < .2:
                        shoulders[n] = dict(motor_rev_s=peak, local_depth=depth)
                        self.gcmd.respond_info(
                            'SCAN %s H%d: shallow peak motor_rev_s=%.3f'
                            ' (depth %.1f%%); retained'
                            % (self.axis, n, peak, depth*100.))
                if 1 in curves:
                    # Use measured peaks only, before default fallbacks.
                    anchors = [n*peak for n, peak in peaks if n in (2, 4)]
                    reference = sum(anchors)/len(anchors) if anchors else None
                    reference_band = None
                    measured = dict(peaks)
                    minimum = 1.5*measured[2] if 2 in measured else None
                    if minimum is not None:
                        evidence['h1_min_motor_rev_s'] = minimum
                    if 2 in measured and 4 in measured:
                        # Hann resolution bounds the outlier check.
                        window = min(2*int(dft.F32(dft.F32(dft.SPEED_WINDOW)
                            * dft.F32(fs)/dft.F32(2.)))/fs
                                     for fs in sampling_freqs)
                        resolution = 8./self.full_steps/window
                        support = [(n*measured[n]-n*half_window-resolution,
                                    n*measured[n]+n*half_window+resolution)
                                   for n in (2, 4)]
                        if max(v[0] for v in support) <= min(v[1] for v in support):
                            margin = half_window+resolution
                            reference_band = [min(anchors)-margin,
                                              max(anchors)+margin]
                    try:
                        x, y = curves[1]
                        x = np.asarray(x)
                        keep = np.logical_and(x >= min_freq*4./self.full_steps,
                                              x <= max_freq*4./self.full_steps)
                        if np.count_nonzero(keep) < 3:
                            raise dft.SpeedPeakError(
                                'no H1 data in SCAN frequency range')
                        peak, details = dft.find_h1_speed_peak(
                            x[keep], y[keep], half_window, reference,
                            reference_band, min_rev_s=minimum)
                        evidence['h1_selection'] = details
                        peaks.append((1, peak))
                    except dft.SpeedPeakError as exc:
                        fallbacks[1] = str(exc)
                measured = list(peaks)
                for n, reason in sorted(fallbacks.items()):
                    if fallback_reference is None:
                        raise dft.SpeedPeakError(
                            'SCAN H%d: %s; set REFERENCE_REV_S for fallback'
                            % (n, reason))
                    peaks.append((n, fallback_reference/n))
                    self.gcmd.respond_info(
                        'SCAN %s H%d: %s; fallback reference_rev_s=%.3f'
                        % (self.axis, n, reason, fallback_reference))
                peaks.sort()
                for n, peak in peaks:
                    selected[n] = [peak*scale*factors[0]]
                evidence.update(valid=True, selected_peaks=measured,
                    selected_speeds_rev_s=dict(peaks), fallbacks=fallbacks)
            except Exception as exc:
                error = exc
                evidence['error'] = str(exc)
                raise
            finally:
                with calibration_cleanup([('save speed selection',
                    lambda: self._record(evidence))],
                                         error=error):
                    pass
        for n, values in sorted(selected.items()):
            if len(values) != 1:
                raise ValueError('DFT calibration uses one speed per harmonic')
            if not math.isfinite(values[0]) or values[0] <= 0.:
                raise ValueError('DFT calibration speed must be finite and positive')
            if values[0] > self.toolhead.max_velocity:
                raise ValueError('DFT calibration speed exceeds configured velocity')
            if check_travel:
                acceleration = self.motion_limits()['parameter_accel_used']
                length = values[0]*(dft.FINE_DURATION+.4) + values[0]**2/acceleration
                parts = self.plan_sweep(1, values[0], n, dft.FINE_DURATION)
                self.plan_sweep(0, values[0], n, dft.FINE_DURATION)
                if self.debug:
                    self.gcmd.respond_info('CALIBRATION_TRAVEL %s H%d segments=%d'
                        ' full_path=%.3f X=%s Y=%s center=%s'
                        % (self.axis, n, len(parts), length, self.cal.x_range,
                           self.cal.y_range, self.cal.center_xy))
            if self.speed_vis:
                if n in automatic:
                    mode = ('scan/fallback' if n in evidence['fallbacks']
                            else 'scan')
                    if n == 1 and mode == 'scan' and evidence.get(
                            'h1_selection', {}).get('reference_used'):
                        mode = 'scan/checked'
                    self.gcmd.respond_info('CALIBRATION_SPEED %s H%d %s:'
                        ' path_speed=%.2fmm/s motor_rev_s=%.3f %.1fHz'
                        % (self.axis, n, mode, values[0],
                           values[0]*self.ratio/self.rotation,
                           self._frequency(values[0], n)))
                else:
                    self.gcmd.respond_info('CALIBRATION_SPEED %s H%d %s:'
                        ' path_speed=%.2fmm/s motor_rev_s=%.3f %.1fHz'
                        % (self.axis, n, 'fixed' if n in fixed else 'explicit',
                           values[0], values[0]*self.ratio/self.rotation,
                           self._frequency(values[0], n)))
        self.cal._check_measurement_frequencies(self.gcmd, self.axis, selected)
        if check_travel:
            limits = self.motion_limits()
            self._record(dict(kind='dft_platform_limits', valid=True, **limits))
            if self.debug:
                self.gcmd.respond_info('DFT_MOTION_LIMITS parameter_accel=%.3f/%.3f'
                    ' marker_accel=%.3f/%.3f (used/requested mm/s^2)'
                    % (limits['parameter_accel_used'],
                    limits['parameter_accel_requested'],
                       limits['marker_accel_used'],
                       limits['marker_accel_requested']))
        return selected

    def _select_directional_speeds(self, selected, curves, response_legs,
                                   half_window, sampling_freqs, min_freq,
                                   max_freq, reference, factor, evidence,
                                   check_travel, motor_speed_range):
        speeds = {n: {d: list(values) if values is not None else None
                      for d in (1, 0)} for n, values in selected.items()}
        evidence.update(directional_peaks=True, directions={})
        window = min(2*int(dft.F32(dft.F32(dft.SPEED_WINDOW)
                     * dft.F32(fs)/dft.F32(2.)))/fs for fs in sampling_freqs)
        resolution = 8./self.full_steps/window
        error = None
        try:
            for direction in (1, 0):
                legs, own_curves = {}, {}
                for n, (x, _) in curves.items():
                    matches = [leg for leg in response_legs[n]
                               if leg['direction'] == direction]
                    if len(matches) != 1:
                        raise ValueError('Invalid directional speed-scan legs')
                    leg = legs[n] = matches[0]
                    # Independent captures may have different bin counts.
                    # Repeated scans already carry their interpolated grid.
                    size = len(leg['up'])
                    if size < 3 or len(leg['down']) != size:
                        raise ValueError('Invalid directional speed-scan size')
                    if 'motor_rev_s' in leg:
                        x = leg['motor_rev_s']
                    else:
                        low, high = motor_speed_range
                        x = [float(dft.F32(dft.F32(low) + dft.F32(
                            dft.F32(i)*dft.F32(high-low)/dft.F32(size-1))))
                             for i in range(size)]
                    if len(x) != size:
                        raise ValueError('Invalid directional speed coordinates')
                    own_curves[n] = (x, np.add(leg['up'], leg['down'],
                                               dtype=np.float32))
                peaks, details = dft.select_direction_peaks(
                    own_curves, legs, half_window, resolution,
                    self.full_steps, min_freq, max_freq)
                details['curves'] = {n: dict(motor_rev_s=list(x),
                    response=[float(v) for v in y]) for n, (x, y) in own_curves.items()}
                details['selected_peaks'] = dict(peaks)
                evidence['directions'][direction] = details
                for n, reason in sorted(details['fallbacks'].items()):
                    if reference is None:
                        raise ValueError('SCAN dir%d H%d: %s; set REFERENCE_REV_S'
                                         ' for fallback' % (direction, n, reason))
                    peaks[n] = reference/n
                details['selected_speeds_rev_s'] = dict(peaks)
                for n, peak in peaks.items():
                    speeds[n][direction] = [peak*self.rotation/self.ratio*factor]
                for n in sorted(speeds):
                    values = speeds[n][direction]
                    if len(values) != 1:
                        raise ValueError('DFT uses one speed per direction/harmonic')
                    speed = values[0]
                    if not math.isfinite(speed) or not 0. < speed <= self.toolhead.max_velocity:
                        raise ValueError('Invalid directional DFT calibration speed')
                    if check_travel:
                        self.plan_sweep(direction, speed, n, dft.FINE_DURATION)
                    source = ('explicit' if selected[n] is not None else
                              'scan/fallback' if n in details['fallbacks'] else
                              'scan/checked' if n in details['joint_corrected'] else 'scan')
                    if self.speed_vis:
                        self.gcmd.respond_info('CALIBRATION_SPEED %s dir%d H%d %s:'
                            ' path_speed=%.2fmm/s motor_rev_s=%.3f %.1fHz'
                            % (self.axis, direction, n, source, speed,
                               speed*self.ratio/self.rotation, self._frequency(speed, n)))
                self.cal._check_measurement_frequencies(self.gcmd, self.axis,
                    {n: feeds[direction] for n, feeds in speeds.items()})
            evidence.update(valid=True, selected_path_speeds=speeds)
            if check_travel:
                self._record(dict(kind='dft_platform_limits', valid=True,
                                  **self.motion_limits()))
            return speeds
        except Exception as exc:
            error = exc
            evidence['error'] = str(exc)
            raise
        finally:
            with calibration_cleanup([('save directional speed selection',
                                      lambda: self._record(evidence))], error=error):
                pass

    def _phase_check(self, harmonic, speed, fits, attempt, source):
        uncertain = []
        for direction, fit in fits.items():
            if not 0. <= fit['score'] <= 1.:
                raise ValueError('DFT H%d dir%d calibration score %.6f exceeds 1'
                                 % (harmonic, direction, fit['score']))
            difference = fit['phase_difference_rad']
            scatter = 2.*fit['mag']*math.sin(difference*.5)
            suspect = (difference > math.pi/2.
                       and scatter > fit['rough_magnitude'])
            if suspect:
                uncertain.append(direction)
            logging.info('phase calibration: %s H%d dir%d attempt=%d %s'
                         ' up=%.1f down=%.1f delta=%.1f offset=%.1f retry=%d',
                         self.axis, harmonic, direction, attempt, source,
                         math.degrees(fit['phase_up_rad']),
                         math.degrees(fit['phase_down_rad']),
                         math.degrees(difference),
                         math.degrees(fit['phase_offset_rad']), bool(suspect))
        return uncertain

    def _search_harmonic(self, harmonic, speed, backgrounds, directions=None):
        fits, uncertain = {}, (1, 0) if directions is None else directions
        for attempt in range(4):
            self.cal._check_cancelled()
            offset = float(dft.TAU)*attempt/4.
            if attempt:
                self.gcmd.respond_info('%s H%d: phase recheck %d/3, dir=%s'
                    % (self.axis, harmonic, attempt,
                       ','.join(map(str, uncertain))))
            try:
                if not fits:
                    options = dict(phase_offset=offset) if attempt else {}
                    if directions is not None:
                        options['directions'] = directions
                    fits = self.engine.calibrate_harmonic(
                        harmonic, speed, backgrounds, **options)
                else:
                    for direction in uncertain:
                        fits.update(self.engine.calibrate_harmonic(
                            harmonic, speed, backgrounds,
                            directions=(direction,), phase_offset=offset,
                            rough=fits[direction]['rough_magnitude']))
            except ValueError as exc:
                if (getattr(exc, 'cleanup_errors', None)
                        or not str(exc).startswith((
                            'DFT cannot_find_peaks',
                            'DFT magnitude_out_of_bounds'))):
                    raise
                self.gcmd.respond_info('DFT H%d search retry: %s' %
                                       (harmonic, exc))
                continue
            uncertain = self._phase_check(harmonic, speed, fits, attempt,
                                           'selected')
            if not uncertain:
                return fits, speed
        self.cal._check_cancelled()
        explicit = self.cal._read_feed_list(self.gcmd,
                                            'SPEED_N%d' % harmonic)
        if explicit is None:
            reference = self.cal._read_reference_speed(self.gcmd, self.axis)
            if reference is None:
                raise ValueError('DFT phase recheck needs REFERENCE_REV_S')
            factor = self.cal._read_speed_factors(self.gcmd)[0]
            speed = reference/harmonic*self.rotation/self.ratio*factor
        if not math.isfinite(speed) or not 0. < speed <= self.toolhead.max_velocity:
            raise ValueError('DFT fallback speed exceeds configured velocity')
        self.cal._check_measurement_frequencies(
            self.gcmd, self.axis, {harmonic: [speed]})
        self.gcmd.respond_info('CALIBRATION_SPEED %s H%d phase fallback:'
            ' path_speed=%.2fmm/s motor_rev_s=%.3f %.1fHz'
            % (self.axis, harmonic, speed, speed*self.ratio/self.rotation,
               self._frequency(speed, harmonic)))
        options = {} if directions is None else dict(directions=directions)
        fits = self.engine.calibrate_harmonic(harmonic, speed, backgrounds, **options)
        if self._phase_check(harmonic, speed, fits, 4, 'fallback'):
            raise ValueError('DFT H%d phase remains inconsistent at fallback'
                             ' speed; existing tables retained' % harmonic)
        return fits, speed


    def run(self, harmonics, speeds):
        if any(isinstance(values, dict) for values in speeds.values()):
            return self._run_directional(harmonics, speeds)
        from .phase_stepping_calibrate import checked_search_table
        results = {d: dict(base={}, res={}, shrink=1., table_peak=0) for d in (1, 0)}
        for harmonic in sorted(harmonics, key=lambda n: (n % 2, n)):
            self.gcmd.respond_info("%s: calibrating H%d" % (self.axis, harmonic))
            if len(speeds[harmonic]) != 1:
                raise ValueError(
                    'DFT calibration uses one selected speed per harmonic')
            speed = speeds[harmonic][0]
            backgrounds = {d: results[d]['base'] for d in (1, 0)}
            fits, speed = self._search_harmonic(harmonic, speed, backgrounds)
            speeds[harmonic] = [speed]
            for direction in (1, 0):
                fit = fits[direction]
                result = results[direction]
                result['base'][harmonic] = fit['mag'], fit['pha']
                table = checked_search_table(result['base'], self.ps.max_amplitude,
                                             self.stride)
                result['table_peak'] = max(map(abs, table))
                result['res'][harmonic] = dict(mag=fit['mag'], pha=fit['pha'],
                    score=fit['score'], rough_magnitude=fit['rough_magnitude'],
                    feeds=[speed])
                if self.debug:
                    self.gcmd.respond_info('DFT_CALIBRATION %s H%d dir%d'
                        ' path_speed=%.2fmm/s motor_rev_s=%.3f %.1fHz'
                        ' mag=%.8f pha=%.6f score=%.6f'
                        % (self.axis, harmonic, direction, speed,
                           speed*self.ratio/self.rotation,
                           self._frequency(speed, harmonic), fit['mag'],
                           fit['pha'], fit['score']))
        return results

    def _run_directional(self, harmonics, speeds):
        from .phase_stepping_calibrate import checked_search_table
        results = {d: dict(base={}, res={}, shrink=1., table_peak=0) for d in (1, 0)}
        for harmonic in sorted(harmonics, key=lambda n: (n % 2, n)):
            for direction in (1, 0):
                speed, = speeds[harmonic][direction]
                backgrounds = {d: results[d]['base'] for d in (1, 0)}
                self.gcmd.respond_info('%s: calibrating H%d dir%d at %.3f mm/s'
                    % (self.axis, harmonic, direction, speed))
                fits, speed = self._search_harmonic(
                    harmonic, speed, backgrounds, directions=(direction,))
                speeds[harmonic][direction] = [speed]
                fit, result = fits[direction], results[direction]
                result['base'][harmonic] = fit['mag'], fit['pha']
                table = checked_search_table(result['base'], self.ps.max_amplitude,
                                             self.stride)
                result['table_peak'] = max(map(abs, table))
                result['res'][harmonic] = dict(fit, feeds=[speed])
                self._record(dict(kind='dft_direction_fit', valid=True,
                    direction=direction, harmonic=harmonic, path_speed=speed, fit=fit))
        return results
