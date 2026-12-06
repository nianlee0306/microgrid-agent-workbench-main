"""Standard PI comparison on an explicitly assumed first-order plant."""

from math import expm1, isfinite, sqrt

from .physical_response import commanded_speed_rpm


DT = 0.05  # Nominal update period in the supplied source controller scripts.
STEP_AT = 1.0
HORIZON = 100.0  # Seconds after the step.


def improves_step(baseline, trial):
    """Require earlier confirmed settling and at most the incumbent's overshoot."""
    before, after = baseline["settling_time_s"], trial["settling_time_s"]
    old_peak, new_peak = baseline["overshoot_pct"], trial["overshoot_pct"]
    return (after is not None and isfinite(after) and (before is None or after < before)
            and all(value is not None and isfinite(value) for value in (old_peak, new_peak))
            and new_peak <= old_peak)


def _first_crossing(progress, threshold, dt):
    """Interpolate the first upward crossing on the post-step sample clock."""
    if progress[0] >= threshold:
        return 0.0
    for i, (previous, current) in enumerate(zip(progress, progress[1:])):
        if previous < threshold <= current:
            return dt * (i + (threshold - previous) / (current - previous))
    return None


def _step_metrics(output, initial, reference, dt):
    amplitude = reference - initial
    progress = [(value - initial) / amplitude for value in output]
    max_progress = max(progress)
    peak = progress.index(max_progress)
    overshoot = max_progress - 1 if max_progress > 1 + 1e-10 else 0.0
    # A maximum at the end of a rising record does not locate a peak.
    located_peak = overshoot > 0 and peak < len(output) - 1
    outside = max((i for i, value in enumerate(progress) if abs(1 - value) > .02 + 1e-12), default=-1)
    settled = outside + 1 if outside + 1 < len(output) else None
    t10 = _first_crossing(progress, .10, dt)
    t90 = _first_crossing(progress, .90, dt)
    errors = [reference - value for value in output]
    abs_error_area = .5 * dt * sum(abs(a) + abs(b) for a, b in zip(errors, errors[1:]))
    squared_error_area = .5 * dt * sum(a * a + b * b for a, b in zip(errors, errors[1:]))
    metrics = {
        "overshoot_pct": 100 * overshoot, "peak_value": output[peak],
        "peak_time_s": dt * peak if located_peak else None,
        "settling_time_s": dt * settled if settled is not None else None,
        "rise_time_s": t90 - t10 if t90 is not None and t10 is not None else None,
        "t10_s": t10, "t90_s": t90, "final_error": errors[-1], "iae": abs_error_area,
        "rmse": sqrt(squared_error_area / ((len(output) - 1) * dt)),
    }
    return metrics, peak, settled


def modelled_step_response(scenario, profile, gains):
    frequency = scenario == "frequency"
    initial = 50.0 if frequency else 1.0
    reference = initial * 1.01
    tau = 1.3 if frequency else .7
    plant_factor = -expm1(-DT / tau)
    step_index = round(STEP_AT / DT)
    last = step_index + round(HORIZON / DT)
    values = []
    y, u, integral = initial, profile.bias, 0.0
    for i in range(last + 1):
        values.append(y)  # Measured at t_i, before updating the controller for the next interval.
        target = reference if i >= step_index else initial
        error = target - y
        if not frequency:
            error /= target  # Source voltage controller normalizes by its current reference.
        u, integral, _ = profile.update(gains, error, DT, u, integral)
        equilibrium = commanded_speed_rpm(u) / 30 if frequency else u / profile.bias
        y += plant_factor * (equilibrium - y)

    metrics, peak, settled = _step_metrics(values[step_index:], initial, reference, DT)
    include = {0, step_index - 1, step_index, step_index + peak, last}
    if settled is not None:
        include.update((max(step_index, step_index + settled - 1), step_index + settled))
    indices = sorted(include.union(range(0, last + 1, 4)))
    mapping = ("Steady-state frequency follows the source AO2-to-speed calibration, converted at 30 rpm/Hz."
               if frequency else "Steady-state per-unit stator voltage is assumed proportional to duty / bias.")
    half_band = .02 * abs(reference - initial)
    return {
        "title": "Frequency step response" if frequency else "Voltage step response",
        "backend": "Python model", "unit": "Hz" if frequency else "pu",
        "step_at_s": STEP_AT, "initial_reference": initial, "reference": reference,
        "band_low": reference - half_band, "band_high": reference + half_band,
        "horizon_s": HORIZON, "controller_period_s": DT, "plant_time_constant_s": tau,
        "assumptions": (f"Illustrative first-order plant with an assumed {tau:g} s time constant. {mapping} "
                        "An ideal 50 ms controller clock uses the source PI limits and anti-windup. "
                        "The benchmark compares gains with a 1% reference step."),
        "metrics": metrics,
        "trace": {"time_s": [i * DT for i in indices], "output": [values[i] for i in indices],
                  "reference": [reference if i >= step_index else initial for i in indices]},
    }
