# Single-table calibration with paired DFT sweep responses
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import math
import numpy as np

F32 = np.float32
TAU = F32(2. * F32(math.pi))
FINE_DURATION = 2.
MIN_MAGNITUDE = .008
MAX_MAGNITUDE = .4
MAGNITUDE_QUOTIENT = 2.
SPEED_BINS = 400
PARAM_BINS = 400
WINDOW_PERIODS = 10
SPEED_WINDOW = .1
_QUARTER_ANGLES = np.divide(np.multiply(F32(F32(math.pi)/F32(2.)),
    np.arange(1025, dtype=np.float32)), F32(1024.))
_QUARTER_SINE = np.floor(
    32768.*np.sin(_QUARTER_ANGLES.astype(np.float64))+.5).astype(np.int32)


def response_array(values):
    values = np.asarray(values, dtype=np.float32)
    if values.ndim != 1 or not len(values) or not np.all(np.isfinite(values)):
        raise ValueError('Invalid DFT calibration response')
    return values


def find_peaks(values, min_prominence=.2):
    values = response_array(values)
    if len(values) < 3:
        return []
    left = np.minimum.accumulate(values)
    right = np.minimum.accumulate(values[::-1])[::-1]
    maximum = F32(np.max(values))
    peaks = []
    for i in range(len(values)-2, 0, -1):
        if not (values[i] > values[i-1] and values[i] > values[i+1]):
            continue
        difference = F32(values[i]-min(left[i], right[i]))
        prominence = F32(difference/maximum) if maximum else math.nan
        if prominence < min_prominence:
            continue
        index = 0
        while index < len(peaks) and not prominence > peaks[index][2]:
            index += 1
        peak = i, float(values[i]), float(prominence)
        if len(peaks) < 4:
            peaks.insert(index, peak)
        elif index < 4:
            peaks.pop()
            peaks.insert(index, peak)
    if not peaks:
        i = int(np.argmax(values))
        peaks.append((i, float(values[i]), 1.))
    return peaks


def find_harmonic_peaks(curves, peak_finder=find_peaks, candidates=None):
    if not curves:
        raise ValueError('DFT no_peaks_found')
    orders, peaks = list(curves), {}
    for n, (positions, values) in curves.items():
        positions = response_array(positions)
        if len(positions) != len(values):
            raise ValueError('Invalid DFT speed coordinates')
        found = (peak_finder(values, .2) if candidates is None
                 else candidates[n])
        peaks[n] = [float(positions[i]) for i, _, _ in found]
        if not peaks[n]:
            raise ValueError('DFT no_peaks_found')
    best, best_badness = None, math.inf
    for anchor_n in orders:
        for anchor in peaks[anchor_n]:
            nominal = F32(F32(anchor)*F32(anchor_n))
            selected, total = [], F32(0.)
            for n in orders:
                position = min(peaks[n],
                    key=lambda p: abs(F32(F32(p)*F32(n)-nominal)))
                selected.append((n, position))
                total = F32(total+F32(F32(n)*F32(position)))
            fundamental = F32(total/F32(len(orders)))
            badness = F32(0.)
            for n, position in selected:
                delta = F32(F32(position)-F32(fundamental/F32(n)))
                badness = F32(badness+F32(delta*delta))
            if badness < best_badness:
                best, best_badness = selected, float(badness)
    return best


class SpeedPeakError(ValueError):
    pass


def peak_local_depth(values, index):
    height = float(values[index])
    first = last = index
    while first and values[first-1] <= height:
        first -= 1
    while last+1 < len(values) and values[last+1] <= height:
        last += 1
    floor = max(np.min(values[first:index+1]),
                np.min(values[index:last+1]))
    return (height-float(floor))/height if height > 0. else 0.


def find_speed_peaks(values, min_prominence=.2):
    values = response_array(values)
    if len(values) < 3 or np.max(values) <= 0.:
        return []
    peaks = []
    for peak in find_peaks(values, min_prominence):
        i, height, _ = peak
        if not (0 < i < len(values)-1 and values[i] > values[i-1]
                and values[i] > values[i+1]):
            continue
        if height > 0.:
            peaks.append(peak)
    return peaks


def find_h1_speed_peak(positions, values, half_window,
                       reference_rev_s=None, reference_band=None,
                       min_rev_s=None):
    positions = response_array(positions)
    values = response_array(values)
    if (len(positions) != len(values) or len(values) < 3
            or np.any(np.diff(positions) <= 0.)
            or not math.isfinite(half_window) or half_window <= 0.):
        raise ValueError('Invalid H1 speed sweep coordinates')
    if reference_rev_s is not None and (
            not math.isfinite(reference_rev_s) or reference_rev_s <= 0.):
        raise ValueError('Invalid H1 frequency reference')
    if min_rev_s is not None and (
            not math.isfinite(min_rev_s) or min_rev_s <= 0.):
        raise ValueError('Invalid H1 minimum speed')
    # A full DFT window must fit inside the speed ramp.
    margin = half_window + float(np.max(np.diff(positions)))
    first, last = float(positions[0]) + margin, float(positions[-1]) - margin
    keep = np.logical_and(positions >= first, positions <= last)
    x, y = positions[keep], values[keep]
    if len(y) < 3 or np.max(y) <= 0.:
        raise SpeedPeakError('no complete H1 DFT window')
    left = np.minimum.accumulate(y)
    right = np.minimum.accumulate(y[::-1])[::-1]
    indices = [i for i in range(1, len(y) - 1)
               if y[i] > y[i - 1] and y[i] > y[i + 1]]
    if not indices:
        raise SpeedPeakError('no interior H1 speed peak')
    # An edge tail is not a candidate and must not suppress interior peaks.
    maximum = F32(max(y[i] for i in indices))
    peaks = []
    for i in indices:
        prominence = float(F32(F32(y[i] - min(left[i], right[i]))
                               / maximum))
        if prominence >= .2:
            peaks.append(dict(motor_rev_s=float(x[i]),
                              prominence=prominence))
    # Do not turn an endpoint maximum or a monotonic curve into a peak.
    if not peaks:
        raise SpeedPeakError('no reliable interior H1 speed peak')
    peaks.sort(key=lambda peak: peak['prominence'], reverse=True)
    if min_rev_s is not None:
        peaks = [p for p in peaks if p['motor_rev_s'] > min_rev_s]
        if not peaks:
            raise SpeedPeakError('no reliable H1 peak above 1.5 x H2'
                                 ' (%.3f rev/s)' % min_rev_s)
    peaks = peaks[:4]
    selected = peaks[0]
    # Harmonic context only checks an outlier, never ranks normal H1 peaks.
    reference_used = False
    if reference_band is not None:
        low, high = reference_band
        if not (math.isfinite(low) and math.isfinite(high) and low < high):
            raise ValueError('Invalid H1 reference band')
        if not low <= selected['motor_rev_s'] <= high:
            supported = [p for p in peaks if low <= p['motor_rev_s'] <= high]
            if supported:
                selected = supported[0]
                reference_used = True
    return selected['motor_rev_s'], dict(
        method=('harmonic checked H1 outlier' if reference_used
                else 'independent H1 speed peaks'),
        window_half_width_rev_s=half_window,
        reference_rev_s=reference_rev_s,
        reference_band_rev_s=reference_band, reference_used=reference_used,
        strongest_motor_rev_s=peaks[0]['motor_rev_s'],
        usable_motor_rev_s=[first, last], candidates=peaks)


def find_evenly_spaced_peaks(values, start, end, spacing=TAU):
    values = response_array(values)
    if len(values) <= 1:
        return math.nan
    start, end, spacing = F32(start), F32(end), F32(spacing)
    per_sample = F32(F32(end-start)/F32(len(values)-1))
    if per_sample <= 0.:
        return math.nan
    chunk = int(math.floor(float(F32(spacing/per_sample))+.5))
    if not 0 < chunk < len(values):
        return math.nan
    summed = np.zeros(chunk, dtype=np.float32)
    count = 0
    for i in range(0, len(values)-chunk+1, chunk):
        summed = np.add(summed, values[i:i+chunk], dtype=np.float32)
        count += 1
    if not count:
        return math.nan
    index = int(np.argmax(summed))
    return float(F32(start+F32(F32(index)*F32(end-start)/F32(len(values)-1))))


def combine_responses(up, down):
    up, down = response_array(up), response_array(down)
    size = min(len(up), len(down))
    # Subtract both DFT magnitudes, reversing the descending parameter sweep.
    response = np.negative(up)
    response[:size] = np.subtract(response[:size], down[::-1][:size],
        dtype=np.float32)
    return response


def best_phase(response, phase_offset=0.):
    position = find_evenly_spaced_peaks(response, -1., F32(2.*TAU+1.))
    if not math.isfinite(position):
        raise ValueError('DFT cannot_find_peaks_in_phase_sweep')
    if phase_offset:
        position = float(F32(F32(position)+F32(phase_offset)))
    return float(F32(math.fmod(position, float(TAU))))


def best_magnitude(response, guessed_magnitude):
    response = response_array(response)
    index = int(np.argmax(response))
    magnitude = F32(F32(index) * F32(2. * F32(guessed_magnitude))
                    / F32(len(response)-1))
    # An empty minimum range selects its first index.
    baseline = float(np.min(response[:index])) if index else float(response[0])
    if baseline == 0.:
        raise ValueError('DFT magnitude score has a zero baseline')
    score = F32(response[index] / F32(baseline))
    return float(magnitude), float(score)


class MagnitudeSearch:
    def __init__(self, minimum=MIN_MAGNITUDE, quotient=MAGNITUDE_QUOTIENT):
        self.quotient = F32(quotient)
        self.magnitude = F32(minimum)
        self.minimum = math.inf
        self.best = math.inf
        self.worse = 0

    def observe(self, values):
        values = response_array(values)
        margin = len(values) // 10
        minimum = float(np.min(values[margin:len(values)-margin]))
        if minimum < self.minimum:
            self.minimum, self.best, self.worse = minimum, float(self.magnitude), 0
        else:
            self.worse += 1
        if self.worse >= 2:
            return self.best
        self.magnitude = F32(self.magnitude * self.quotient)
        if self.magnitude >= F32(MAX_MAGNITUDE):
            if self.worse:
                return self.best
            raise ValueError('DFT magnitude_out_of_bounds')
        return None


def _signal_values(signal, indices):
    result = np.zeros(len(indices), dtype=np.float32)
    keep = np.logical_and(indices >= 0, indices < len(signal))
    result[keep] = signal[indices[keep]]
    return result


def _correlation(signal, indices, arguments):
    # DFT sin_lut: 4096 phases, Q15 quarter-wave table, half-away rounding.
    phase = np.trunc(np.divide(np.multiply(F32(4096.),
                         np.fmod(arguments, TAU)), TAU)).astype(np.int64)
    samples = _signal_values(signal, indices)
    return np.column_stack((np.multiply(samples, sin_lut(phase).astype(np.float32)),
                            np.multiply(samples,
                                sin_lut(phase+1024).astype(np.float32))))


def sin_lut(phase):
    phase = np.mod(phase, 4096)
    index = np.where(phase <= 1024, phase,
            np.where(phase <= 2048, 2048-phase,
            np.where(phase <= 3072, phase-2048, 4096-phase)))
    return np.multiply(_QUARTER_SINE[index], np.where(phase <= 2048, 1, -1))


def harmonic_dft_sweep(signal, start, end, sampling_freq, motor_speed,
                       motor_steps, harmonic, window_periods, step_periods):
    signal = response_array(signal)
    fs, speed = F32(sampling_freq), F32(motor_speed)
    period = F32(1. / F32(speed * F32(motor_steps) / F32(4.)))
    frequency = F32(speed * F32(harmonic) * F32(motor_steps) / F32(4.))
    half = int(F32(F32(window_periods) * period / F32(2.) * fs))
    step = max(1, int(F32(F32(step_periods) * period * fs)))
    if half < 1 or end <= start or frequency >= fs / 2.:
        raise ValueError('DFT DFT window or frequency is unsupported')
    indices = np.arange(-half, end-start+half, dtype=np.int64)
    arguments = np.multiply(np.multiply(np.multiply(TAU, indices.astype(np.float32)),
                                        frequency), F32(1. / fs))
    correlations = _correlation(signal, indices+start, arguments)
    size = half * 2 + 1
    buffer = np.zeros((size, 2), dtype=np.float32)
    sums, cursor = np.zeros(2, dtype=np.float32), 0
    result = []
    for i, item in enumerate(correlations):
        sums = np.subtract(sums, buffer[cursor], dtype=np.float32)
        buffer[cursor] = item
        sums = np.add(sums, item, dtype=np.float32)
        cursor = (cursor+1) % size
        j = i-half*2
        if j >= 0 and j % step == 0:
            value = F32(F32(np.sqrt(F32(sums[0]*sums[0]+sums[1]*sums[1])))
                        * F32(2.) / F32(size))
            result.append(float(value))
    return result


def speed_dft_sweep(signal, start, end, sampling_freq, start_speed, top_speed,
                    motor_steps, harmonic, window_seconds, step_seconds,
                    fractional_offset=0.):
    if not math.isfinite(fractional_offset) or not -1. <= fractional_offset <= 0.:
        raise ValueError('Invalid speed sweep sample offset')
    signal = response_array(signal)
    fs = F32(sampling_freq)
    size = end-start
    ramp_samples = size // 2
    ramp_duration = F32(F32(size) / fs / F32(2.))
    start_frequency = F32(F32(harmonic) * F32(start_speed)
                          * F32(motor_steps) / F32(4.))
    top_frequency = F32(F32(harmonic) * F32(top_speed)
                        * F32(motor_steps) / F32(4.))
    acceleration = F32((top_frequency-start_frequency) / ramp_duration)
    half = int(F32(F32(window_seconds) * fs / F32(2.)))
    step = max(1, int(F32(F32(step_seconds) * fs)))
    if half < 1 or ramp_samples < 1:
        raise ValueError('DFT speed sweep is too short')
    indices = np.arange(-half, size+half, dtype=np.int64)
    time = np.multiply(np.subtract(indices.astype(np.float32),
                                   F32(fractional_offset)), F32(1. / fs))
    argument = np.empty(len(indices), dtype=np.float32)
    frequency = np.empty(len(indices), dtype=np.float32)
    before = time < 0.
    up = np.logical_and(time >= 0., time < ramp_duration)
    down = time >= ramp_duration
    argument[before] = TAU * start_frequency * time[before]
    frequency[before] = start_frequency
    t = time[up]
    argument[up] = TAU * start_frequency * t + F32(math.pi) * acceleration * t * t
    frequency[up] = start_frequency + acceleration * t
    t = np.subtract(time[down], ramp_duration)
    argument[down] = TAU * top_frequency * t - F32(math.pi) * acceleration * t * t
    frequency[down] = top_frequency-acceleration*t
    correlations = _correlation(signal, indices+start, argument)
    correlations[frequency >= fs / F32(2.)] = 0.
    length = half*2+1
    hann_x = np.multiply(TAU, np.arange(length, dtype=np.float32)) / F32(length-1)
    cosines = np.asarray([F32(math.cos(float(x))) for x in hann_x], dtype=np.float32)
    hann = np.multiply(F32(.5), np.subtract(F32(1.), cosines))
    results = []
    for initial, direction in ((0, 1), (size-1, -1)):
        buffer = np.zeros((length, 2), dtype=np.float32)
        cursor, values = 0, []
        for i in range(half*2+ramp_samples):
            index = initial+direction*(i-half)+half
            buffer[cursor] = correlations[index]
            cursor = (cursor+1) % length
            j = i-half*2
            if j >= 0 and j % step == 0:
                ordered = np.concatenate((buffer[cursor:], buffer[:cursor]))
                sums = np.add.accumulate(np.multiply(ordered, hann[:, None]),
                                         axis=0, dtype=np.float32)[-1]
                speed = F32(F32(start_speed) + F32(
                    F32(F32(top_speed)-F32(start_speed))
                    * F32(j)/F32(ramp_samples)))
                value = F32(F32(sums[0]*sums[0]+sums[1]*sums[1])/speed)
                values.append(float(value))
        results.append(values)
    return results


def locate_signal(signal, sampling_freq, annotation, fractional=False):
    signal = response_array(signal)
    fs = F32(sampling_freq)
    offset = int(F32(F32(annotation['end_marker']-annotation['start_marker']) * fs))
    first = int(F32(F32(annotation['start_marker']-.05) * fs))
    last = int(F32(F32(annotation['start_marker']+.05) * fs))
    half = int(F32(fs * F32(.005))) // 2

    def energy(begin):
        initial = _signal_values(signal, np.arange(begin-half, begin+half))
        total = F32(0.)
        for value in initial:
            total = F32(total + F32(value*value))
        values = [total]
        for i in range(last-first):
            a, b = _signal_values(signal, np.array([begin+i-half-1, begin+i+half]))
            total = F32(F32(total-F32(a*a)) + F32(b*b))
            values.append(total)
        return np.asarray(values, dtype=np.float32)

    combined = np.add(energy(first), energy(first+offset), dtype=np.float32)
    total = F32(0.)
    for value in combined:
        total = F32(total+value)
    mean = F32(total / F32(len(combined)))
    peaks = np.flatnonzero(combined > mean)
    if not len(peaks):
        raise ValueError('DFT signal markers are not observable')
    marker = first+int(peaks[0])
    start = marker+int(F32(
        F32(annotation['signal_start']-annotation['start_marker']) * fs))
    end = marker+int(F32(
        F32(annotation['signal_end']-annotation['start_marker']) * fs))
    if start < 0 or end > len(signal) or end <= start:
        raise ValueError('DFT signal markers are outside the capture')
    if fractional:
        index = int(peaks[0])
        offset = 0.
        if index:
            offset = float((mean-combined[index-1])
                           / (combined[index]-combined[index-1]))-1.
        return start, end, offset
    return start, end


def fit_speed_peak_reference(positions, values, index):
    """Bounded five-bin quadratic peak-top fit, used only as a reference."""
    first, last = max(0, index-2), min(len(values), index+3)
    x = np.asarray(positions[first:last], dtype=float)
    y = np.asarray(values[first:last], dtype=float)
    evidence = dict(valid=False, method='local quadratic peak-top reference',
                    measured_motor_rev_s=float(positions[index]),
                    window_motor_rev_s=[float(x[0]), float(x[-1])])
    if len(x) < 3 or not np.all(np.diff(x) > 0.):
        evidence['reason'] = 'insufficient distinct peak-top samples'
        return evidence
    scale, height = float(x[-1]-x[0]), float(np.max(np.abs(y)))
    if not np.all(np.isfinite(y)) or height <= 0.:
        evidence['reason'] = 'invalid peak-top response'
        return evidence
    center = float(positions[index])
    t = (x-center)/scale
    matrix = np.column_stack((t*t, t, np.ones(len(t))))
    try:
        coeff, _, rank, _ = np.linalg.lstsq(matrix, y/height, rcond=None)
    except np.linalg.LinAlgError:
        evidence['reason'] = 'peak-top fit failed'
        return evidence
    a, b, c = coeff
    if rank != 3 or not np.all(np.isfinite(coeff)) or a >= 0.:
        evidence['reason'] = 'peak-top fit is not concave'
        return evidence
    vertex = -b/(2.*a)
    speed = center+scale*vertex
    if not float(x[0]) <= speed <= float(x[-1]):
        evidence['reason'] = 'fitted peak is outside measured fit window'
        return evidence
    evidence.update(valid=True, motor_rev_s=float(speed),
        fitted_response=float((a*vertex*vertex+b*vertex+c)*height),
        normalized_rms_error=float(np.sqrt(np.mean((matrix@coeff-y/height)**2))))
    return evidence


def select_direction_peaks(curves, legs, half_window, resolution,
                           full_steps, min_freq, max_freq):
    """Measured peaks first; harmonic context can only reject unsupported peaks.

    All inputs belong to one logical direction. A single-leg peak is retained.
    Correction needs no leg support for the initial peak, both-leg support
    for a real alternative, and compatible fitted harmonic references.
    Fits never set the calibration speed or relax the measured H1/H2 floor.
    """
    candidates, usable, reasons = {}, {}, {}
    for n, (positions, values) in curves.items():
        x, y = response_array(positions), response_array(values)
        margin = half_window + float(np.max(np.diff(x)))
        first = max(float(x[0]), min_freq*4./full_steps/n) + margin
        last = min(float(x[-1]), max_freq*4./full_steps/n) - margin
        keep = (x >= first) & (x <= last)
        x, y = x[keep], y[keep]
        usable[n] = [first, last]
        if len(y) < 3:
            candidates[n] = []
            reasons[n] = 'no complete DFT window in frequency range'
            continue
        if n == 1:
            # Reuse the existing H1 prominence definition on the valid window.
            indices = [i for i in range(1, len(y)-1)
                       if y[i] > y[i-1] and y[i] > y[i+1]]
            left, right = np.minimum.accumulate(y), np.minimum.accumulate(y[::-1])[::-1]
            maximum = F32(max((y[i] for i in indices), default=0.))
            found = [(i, float(y[i]), float(F32(F32(y[i]-min(left[i], right[i]))/maximum)))
                     for i in indices] if maximum > 0. else []
            found = sorted((p for p in found if p[2] >= .2),
                           key=lambda p: p[2], reverse=True)
        else:
            found = find_speed_peaks(y)
        leg_peaks, leg_values = [], []
        for key in ('up', 'down'):
            values = response_array(legs[n][key])[keep]
            leg_values.append(values)
            leg_peaks.append([float(x[i]) for i, _, _ in find_speed_peaks(values)])
        width = half_window + resolution/n
        candidates[n] = [dict(motor_rev_s=float(x[i]), height=height,
                              prominence=prominence,
                              fitted_reference=fit_speed_peak_reference(x, y, i),
                              support_radius_rev_s=width,
                              up_response=float(leg_values[0][i]),
                              down_response=float(leg_values[1][i]),
                              leg_peak_speeds_rev_s=leg_peaks,
                              leg_support=sum(any(abs(float(x[i])-p) <= width
                                                  for p in peaks)
                                              for peaks in leg_peaks))
                         for i, height, prominence in found]
        if not found:
            reasons[n] = 'no reliable interior speed peak'

    def compatible(n, p, m, q):
        pfit, qfit = p['fitted_reference'], q['fitted_reference']
        if not pfit['valid'] or not qfit['valid']:
            return False
        tolerance = (n+m)*half_window + 2.*resolution
        return abs(n*pfit['motor_rev_s']-m*qfit['motor_rev_s']) <= tolerance

    selected = {n: peaks[0] for n, peaks in candidates.items() if peaks and n != 1}
    initial = dict(selected)
    corrected = []

    def assist(n, anchors):
        primary = selected[n]
        if (primary['leg_support'] or not primary['fitted_reference']['valid']
                or not anchors
                or all(compatible(n, primary, m, p) for m, p in anchors)):
            return
        for alternate in candidates[n][1:]:
            if (alternate['leg_support'] == 2
                    and alternate['fitted_reference']['valid'] and all(
                    compatible(n, alternate, m, p) for m, p in anchors)):
                selected[n] = alternate
                corrected.append(n)
                return

    # Freeze original anchors to avoid order-dependent circular corrections.
    for n in (2, 4):
        if n in selected:
            assist(n, [(m, p) for m, p in initial.items()
                       if m in (2, 4) and m != n and p['leg_support'] == 2
                       and p['fitted_reference']['valid']])
    minimum = 1.5*selected[2]['motor_rev_s'] if 2 in selected else None
    if 1 in candidates:
        candidates[1] = [p for p in candidates[1]
                         if minimum is None or p['motor_rev_s'] > minimum][:4]
        if candidates[1]:
            selected[1] = candidates[1][0]
            anchors = [(n, selected[n]) for n in (2, 4) if n in selected]
            if (len(anchors) == 2 and all(p['leg_support'] == 2 for _, p in anchors)
                    and compatible(2, selected[2], 4, selected[4])):
                assist(1, anchors)
        else:
            reasons[1] = (reasons.get(1) or 'no reliable H1 peak above 1.5 x H2')
    return {n: p['motor_rev_s'] for n, p in selected.items()}, dict(
        candidates=candidates, usable_motor_rev_s=usable,
        auxiliary_reference='local quadratic fits; measured speed retained',
        h1_min_motor_rev_s=minimum, joint_corrected=corrected,
        fallbacks=reasons, selected_support={n: p['leg_support']
                                            for n, p in selected.items()})


class Calibration:
    # Acquire ordered DFT bins.
    def __init__(self, acquire, motor_steps):
        self.acquire = acquire
        self.motor_steps = motor_steps

    def calibrate_harmonic(self, harmonic, speed, backgrounds,
                           directions=(1, 0), phase_offset=0., rough=None):
        if rough is None:
            search = (MagnitudeSearch(.016, 1.4) if self.motor_steps == 200
                      else MagnitudeSearch())
            direction = directions[0]
            while True:
                response = self.acquire(direction, speed, harmonic,
                    backgrounds[direction],
                    float(search.magnitude), float(search.magnitude), -1.,
                    float(F32(2.*TAU+1.)), FINE_DURATION/2.)
                rough = search.observe(response)
                if rough is not None:
                    break
                direction = directions[(directions.index(direction)+1) % len(directions)]
        phases, magnitudes, scores = {}, {}, {}
        phase_legs = {direction: [] for direction in directions}
        for up in (True, False):
            for direction in directions:
                p0, p1 = -1., float(F32(2.*TAU+1.))
                if phase_offset:
                    p0 = float(F32(F32(p0)+F32(phase_offset)))
                    p1 = float(F32(F32(p1)+F32(phase_offset)))
                if not up:
                    p0, p1 = p1, p0
                phase_legs[direction].append(self.acquire(
                    direction, speed, harmonic, backgrounds[direction],
                    rough, rough, p0, p1, FINE_DURATION))
        differences, phase_estimates = {}, {}
        for direction in directions:
            upward, downward = phase_legs[direction]
            phases[direction] = best_phase(
                combine_responses(upward, downward), phase_offset)
            a = best_phase(np.negative(response_array(upward)), phase_offset)
            b = best_phase(np.negative(response_array(downward)[::-1]),
                           phase_offset)
            differences[direction] = abs(
                (a-b+math.pi) % (2.*math.pi)-math.pi)
            phase_estimates[direction] = a, b
        amplitude_legs = {direction: [] for direction in directions}
        for up in (True, False):
            for direction in directions:
                a0, a1 = (0., float(F32(2.*F32(rough))))
                if not up:
                    a0, a1 = a1, a0
                amplitude_legs[direction].append(self.acquire(
                    direction, speed, harmonic, backgrounds[direction], a0, a1,
                    phases[direction], phases[direction], FINE_DURATION))
        for direction in directions:
            magnitudes[direction], scores[direction] = best_magnitude(
                combine_responses(*amplitude_legs[direction]), rough)
            if magnitudes[direction] < 1./4096. and scores[direction] > 1.:
                scores[direction] = 1.
        return {direction: dict(mag=magnitudes[direction], pha=phases[direction],
                               score=scores[direction], rough_magnitude=rough,
                               phase_difference_rad=differences[direction],
                               phase_up_rad=phase_estimates[direction][0],
                               phase_down_rad=phase_estimates[direction][1],
                               phase_offset_rad=phase_offset)
                for direction in directions}
