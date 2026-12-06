"""Regulation metrics for sampled physical traces with a constant verified reference."""

from math import sqrt


BAND_PERCENT = 2.0
MIN_DWELL_SECONDS = 1.0


def regulation_interval(states, start, stop):
    """Use the last uninterrupted enabled interval covered by the selected window."""
    while stop > start and not states[stop - 1]:
        stop -= 1
    if start == stop:
        return slice(0, 0), "No enabled interval"
    first = stop - 1
    while first > start and states[first - 1]:
        first -= 1
    enable_edge = first > 0 and not states[first - 1]
    return slice(first - start, stop - start), "PI enabled" if enable_edge else "Window start"


def _settling(t, y, valid_count, reference, percent):
    width = abs(reference) * percent / 100 if reference is not None else None
    result = {
        "band_pct": percent,
        "band_low": reference - width if width is not None else None,
        "band_high": reference + width if width is not None else None,
        "settling_status": "no_data", "settling_time_s": None, "settled_at_s": None, "tail_in_band_s": None,
    }
    if not valid_count:
        return result
    if reference is None:
        result["settling_status"] = "no_reference"
        return result
    if valid_count != len(t):
        result["settling_status"] = "missing_data"
        return result
    # Earlier visits to the band cannot establish settling if a later sample leaves it.
    first_in_tail = len(t)
    while first_in_tail and result["band_low"] <= y[first_in_tail - 1] <= result["band_high"]:
        first_in_tail -= 1
    if first_in_tail == len(t):
        result.update(settling_status="not_settled", tail_in_band_s=0.0)
        return result
    duration = t[-1] - t[first_in_tail]
    result["tail_in_band_s"] = duration
    if duration < MIN_DWELL_SECONDS:
        result["settling_status"] = "insufficient_dwell"
    else:
        result.update(settling_status="settled", settling_time_s=t[first_in_tail] - t[0],
                      settled_at_s=t[first_in_tail])
    return result


def tracking_metrics(times, values, reference, interval, origin_label):
    """Summarize the full-resolution trace; absolute markers use the recording clock."""
    if values is None:
        return None
    y = values[interval]
    t = times[interval]
    valid = [i for i, value in enumerate(y) if value is not None]
    result = {
        "reference": reference, "min_dwell_s": MIN_DWELL_SECONDS,
        **_settling(t, y, len(valid), reference, BAND_PERCENT),
        "settling_5pct": _settling(t, y, len(valid), reference, 5.0),
        "origin_label": origin_label, "origin_s": t[0] if t else None, "end_s": t[-1] if t else None,
        "sample_count": len(t), "valid_count": len(valid),
        "peak_value": None, "peak_time_s": None, "peak_elapsed_s": None,
        "peak_above_reference": None, "peak_above_reference_pct": None,
        "final_error": None, "rmse": None, "iae": None,
        "step_status": "no_reference_step", "rise_time_s": None, "step_overshoot_pct": None,
    }
    if not valid:
        return result
    peak = max(valid, key=y.__getitem__)
    result.update(peak_value=y[peak], peak_time_s=t[peak], peak_elapsed_s=t[peak] - t[0])
    if reference is None:
        return result

    excess = max(0.0, y[peak] - reference)
    result.update(peak_above_reference=excess,
                  peak_above_reference_pct=100 * excess / abs(reference) if reference else None,
                  final_error=reference - y[-1] if y[-1] is not None else None)
    if len(valid) != len(t):
        return result

    if t[-1] > t[0]:
        absolute_area = squared_area = 0.0
        previous = y[0] - reference
        for i in range(1, len(t)):
            dt = t[i] - t[i - 1]
            current = y[i] - reference
            absolute_area += dt * (abs(previous) + abs(current)) / 2
            squared_area += dt * (previous ** 2 + current ** 2) / 2
            previous = current
        result.update(iae=absolute_area, rmse=sqrt(squared_area / (t[-1] - t[0])))

    return result
