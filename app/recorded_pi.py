"""Replay the PI update in the supplied PI9063 controllers using logged control inputs."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from functools import cached_property
from hashlib import sha256
from math import ceil, isfinite, sqrt
from statistics import fmean

from .offline import MATLAB_BACKEND, PYTHON_BACKEND, _call_fixed_matlab, _engine_call, _engine_reason
from .physical_response import physical_response
from .step_response import improves_step, modelled_step_response


class ReplayError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    script: str
    kp: float
    ki: float
    bias: float
    low: float
    high: float
    rate: float
    kaw: float = 2.0

    @property
    def gains(self):
        return {"kp": self.kp, "ki": self.ki}

    @property
    def trial_bounds(self):
        # Experiment bounds relative to the source gains, in their original units.
        return {key: [0.5 * value, 1.5 * value] for key, value in self.gains.items()}

    def update(self, gains, error, dt, command, integral):
        """One enabled PI update, including actuator slew and anti-windup."""
        raw = self.bias + gains["kp"] * error + integral
        bounded = min(self.high, max(self.low, raw))
        change = self.rate * dt
        command = min(command + change, max(command - change, bounded))
        integral += dt * (gains["ki"] * error + self.kaw * (command - raw))
        if not isfinite(raw) or not isfinite(integral):
            raise ReplayError("A PI input or update interval exceeds the supported numeric range.")
        return command, integral, raw != bounded


FREQUENCY = Profile("PI9063_PWM_Frequency_Controller_normal.m", .030, .050, 4.13, 3.80, 4.50, .10)
VOLTAGE = (
    Profile("PI9063_StatorVoltage_Controller_before_adjusted.m", .05, .10, .85, .70, .92, .02),
    Profile("PI9063_StatorVoltage_Controller_adjusted.m", .05, .10, .85, .80, .95, .02),
)
CHANNELS = {
    "frequency": ("frequency_error_hz", "Hz", "ao2_command_v", "V"),
    "voltage": ("voltage_error_pu", "pu", "duty_command", "fraction"),
}
# Source summaries export double-precision commands. Allow numerical serialization error.
BASELINE_TOLERANCE = 1e-7


def _replay(profile, gains, errors, intervals, states):
    command, integral, previous_state = profile.bias, 0.0, False
    commands, clipping = [], []
    for error, dt, enabled in zip(errors, intervals, states):
        if enabled and not previous_state:
            integral = command - profile.bias - gains["kp"] * error
        previous_state = enabled
        limited = False
        if enabled and dt > 0:
            command, integral, limited = profile.update(gains, error, dt, command, integral)
        commands.append(command)
        clipping.append(limited)
    return commands, clipping


class RecordedPI:
    def __init__(self, store, run_id, scenario):
        self.store = store
        meta = store.get_run(run_id)
        if meta.get("synthetic") is not False or meta["source_format"] != f"matlab_{scenario}_summary":
            raise ReplayError(f"Select a recorded MATLAB {scenario} PI summary for this Agent.")
        error_id, error_unit, command_id, unit = CHANNELS[scenario]
        required = {error_id: error_unit, "control_dt_s": "s", command_id: unit, "controller_state": "state"}
        if not required.keys() <= meta["signals"].keys():
            raise ReplayError("Re-import the original summary CSV with its PI error, control interval, command and enable columns.")
        if meta["axis"] != "elapsed_seconds" or any(
            meta["signals"][key]["unit"] != expected or meta["signals"][key]["unit_conflict"]
            for key, expected in required.items()
        ):
            raise ReplayError("Recorded PI replay requires elapsed seconds and verified command, error and interval units.")
        window = store.get_window(run_id, signal_ids=list(required))
        self.times = window["axis_values"]
        values = window["values"]
        self.errors, self.intervals, self.measured = values[error_id], values["control_dt_s"], values[command_id]
        states = values["controller_state"]
        if len(self.times) < 2 or any(
            len(series) != len(self.times) for series in (self.errors, self.intervals, self.measured, states)
        ) or any(
            type(value) not in (int, float) or not isfinite(value)
            for series in (self.times, self.errors, self.intervals, self.measured) for value in series
        ) or any(right <= left for left, right in zip(self.times, self.times[1:])):
            raise ReplayError("The recording needs complete, strictly time-ordered PI inputs and commands.")
        if any(state not in ("Enabled", "Disabled") for state in states):
            raise ReplayError("The recording contains an unknown controller enable state.")
        self.states = [state == "Enabled" for state in states]
        if self.intervals[0] != 0 or any(
            dt < 0 or (dt > 0 and not enabled) for dt, enabled in zip(self.intervals, self.states)
        ):
            raise ReplayError("PI replay requires the source startup and a consistent recorded control-update clock.")
        self.updates = sum(dt > 0 for dt in self.intervals)
        if not self.updates:
            raise ReplayError("The selected recording contains no enabled PI updates.")

        self.scenario = scenario
        profiles = VOLTAGE
        if scenario == "frequency":
            # The three supplied frequency scripts have identical PI laws and parameters.
            profile = FREQUENCY
            for speed in ("1400", "1600"):
                if f"fdia_{speed}" in meta["filename"].casefold():
                    profile = replace(profile, script=f"PI9063_PWM_Frequency_Controller_FDIA_{speed}rpm.m")
            profiles = (profile,)
        declared_script = meta.get("controller_script")
        if scenario == "voltage" and declared_script == "PI9063_StatorVoltage_Controller_FDIA_PhysicalDuty.m":
            profiles = (replace(VOLTAGE[1], script=declared_script),)
        elif scenario == "frequency" and declared_script in (
            FREQUENCY.script, "PI9063_PWM_Frequency_Controller_FDIA_1400rpm.m",
            "PI9063_PWM_Frequency_Controller_FDIA_1600rpm.m",
        ):
            profiles = (replace(FREQUENCY, script=declared_script),)
        elif declared_script:
            profiles = tuple(profile for profile in profiles if profile.script == declared_script)
        matching = []
        for profile in profiles:
            baseline, _ = _replay(profile, profile.gains, self.errors, self.intervals, self.states)
            residual = max(abs(sim - obs) for sim, obs in zip(baseline, self.measured))
            if residual <= BASELINE_TOLERANCE:
                matching.append((profile, residual))
        if not matching:
            raise ReplayError("The supplied controller profiles cannot reproduce the recorded commands. Check the source version and CSV.")
        if len(matching) != 1:
            raise ReplayError("Multiple voltage controller limit profiles reproduce this recording. The source version is ambiguous.")
        self.profile, residual = matching[0]
        self.recording = {
            "run_id": run_id, "label": meta["label"], "filename": meta["filename"],
            "source_script": self.profile.script, "command_unit": unit, "error_unit": error_unit,
            "sample_count": len(self.times), "update_count": self.updates,
            "start": self.times[0], "end": self.times[-1], "evidence_id": window["evidence_id"],
            "baseline_max_abs_deviation": residual, "baseline_tolerance": BASELINE_TOLERANCE,
        }

    @cached_property
    def physical_window(self):
        keys = {"frequency_actual_hz", "frequency_feedback_hz", "speed_estimated_rpm",
                "v_positive_rms", "voltage_feedback_rms", "va_rms", "vb_rms", "vc_rms",
                "commanded_frequency_hz", "commanded_speed_rpm", "ao1_command_v"}
        run_id = self.recording["run_id"]
        recorded = self.store.get_run(run_id)["signals"]
        return self.store.get_window(run_id, signal_ids=[key for key in recorded if key in keys])

    def simulate(self, gains, backend="python", matlab_directory=None, *, start=None, end=None, include_physical=False):
        if backend not in {"python", "matlab_offline"}:
            raise ReplayError("Select the Python or offline MATLAB controller backend.")
        profile = self.profile
        for key, (low, high) in profile.trial_bounds.items():
            value = gains[key]
            if type(value) not in (int, float) or not low <= value <= high:
                raise ReplayError(f"{key} must be a finite number within its recorded replay trial bounds.")
        gains = {key: float(gains[key]) for key in ("kp", "ki")}
        executed_backend, fallback, rows = PYTHON_BACKEND, None, None
        if backend == "matlab_offline":
            try:
                def replay_matlab(matlab, engine):
                    params = [profile.bias, gains["kp"], gains["ki"], profile.kaw, profile.low, profile.high, profile.rate]
                    matrix = _engine_call(engine.replay_recorded_pi, matlab.double(self.errors),
                                          matlab.double(self.intervals), matlab.double([float(x) for x in self.states]),
                                          matlab.double(params))
                    return [list(row) for row in matrix]

                rows = _call_fixed_matlab(matlab_directory, "replay_recorded_pi", replay_matlab)
                if len(rows) != 2 or any(len(row) != len(self.times) for row in rows):
                    raise RuntimeError("Invalid recorded PI replay shape.")
                if any(not isfinite(value) for row in rows for value in row):
                    raise RuntimeError("Invalid recorded PI replay result.")
                executed_backend = MATLAB_BACKEND
            except Exception as exc:
                rows, fallback = None, _engine_reason(exc)
        commands, clipping = rows or _replay(profile, gains, self.errors, self.intervals, self.states)
        residuals = [abs(calc - obs) for calc, obs in zip(commands, self.measured)]
        if gains == profile.gains and max(residuals) > BASELINE_TOLERANCE:
            raise ReplayError("Source gains on the selected backend did not reproduce the recorded commands.")
        changes = [abs(right - left) for left, right in zip([profile.bias, *commands[:-1]], commands)]
        # All controller updates above start at the source startup. Slice only after warm-up.
        evidence_id = self.recording["evidence_id"]
        first, last = 0, len(commands)
        if start is not None or end is not None:
            window = self.store.get_window(self.recording["run_id"], start, end, signal_ids=[])
            evidence_id = window["evidence_id"]
            first, last = bisect_left(self.times, window["start"]), bisect_right(self.times, window["end"])
        window_slice = slice(first, last)
        times, measured, intervals = self.times[window_slice], self.measured[window_slice], self.intervals[window_slice]
        commands, clipping = commands[window_slice], clipping[window_slice]
        residuals, changes = residuals[window_slice], changes[window_slice]
        updates = sum(dt > 0 for dt in intervals)
        within_limits = all(
            profile.low - 1e-10 <= command <= profile.high + 1e-10 and delta <= profile.rate * dt + 1e-10
            for command, delta, dt in zip(commands, changes, intervals)
        )
        stride = max(1, ceil(len(commands) / 900))
        selected = sorted({*range(0, len(commands), stride), len(commands) - 1})
        result = {
            "scenario": self.scenario, "evidence_id": evidence_id,
            "sample_count": len(times), "update_count": updates, "start": times[0], "end": times[-1],
            "gains": gains, "backend": executed_backend, "within_command_limits": within_limits,
            "command_signature": sha256(",".join(f"{x:.10f}" for x in commands).encode()).hexdigest(),
            "metrics": {
                "command_rmse": sqrt(fmean(d * d for d in residuals)), "peak_deviation": max(residuals),
                "saturation_pct": 100 * sum(clipping) / updates if updates else None, "command_travel": sum(changes),
            },
            "trace": {key: [series[i] for i in selected] for key, series in (
                ("time_s", times), ("command", commands), ("recorded_command", measured)
            )},
        }
        if fallback:
            result["fallback_reason"] = fallback
        if include_physical:
            result["physical_response"] = physical_response(self, self.physical_window, window_slice, commands)
            result["step_response"] = modelled_step_response(self.scenario, profile, gains)
        return result


def tuning_gate(baseline, candidate):
    reasons = []
    if baseline["evidence_id"] != candidate["evidence_id"] or baseline["backend"] != candidate["backend"]:
        reasons.append("Compare both gain pairs on the same recording and backend.")
    if not candidate["within_command_limits"]:
        reasons.append("The candidate exceeds the source controller command or slew limits.")
    if candidate["command_signature"] == baseline["command_signature"]:
        reasons.append("These gains produced no measurable change to the command on this recording.")
    if not improves_step(baseline["step_response"]["metrics"], candidate["step_response"]["metrics"]):
        reasons.append("Require faster modelled settling inside the ±2% band with no increase in overshoot.")
    return {"eligible": not reasons, "reasons": reasons}
