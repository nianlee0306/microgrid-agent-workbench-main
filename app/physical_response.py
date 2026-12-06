"""Physical measurements and calibrated command targets from the PI9063 controller logs."""

from math import ceil, isfinite

from .tracking_metrics import regulation_interval, tracking_metrics


def commanded_speed_rpm(voltage):
    # The MATLAB frequency controller uses interp1(..., 'linear', 'extrap')
    # on [3.90, 4.13, 4.40] V and [1400, 1500, 1600] rpm.
    width = 4.13 - 3.90 if voltage < 4.13 else 4.40 - 4.13
    return 1500 + (voltage - 4.13) * 100 / width


def _metrics(values, reference=None):
    if not values:
        return None
    valid = [value for value in values if value is not None]
    if not valid:
        return None
    peak = max(0.0, max(valid) - reference) if reference is not None else None
    return {
        "minimum": min(valid), "maximum": max(valid), "final": values[-1], "valid_count": len(valid),
        "peak_above_reference": peak, "peak_above_reference_pct": 100 * peak / reference if reference else None,
    }


def _plot_indices(channels, count):
    if count <= 900:
        return range(count)
    indices = {0, count - 1}
    # Preserve recorded extrema and a gap marker in each time bucket.
    # Recorded traces supply the common sampling grid; event timestamps are
    # added after computing metrics on the full-resolution gain trial.
    size = ceil(count / 90)
    for start in range(0, count, size):
        stop = min(count, start + size)
        indices.add(start)
        for channel in channels:
            for key in ("measured", "recorded_command_target"):
                series = channel[key]
                if series is None:
                    continue
                valid = [i for i in range(start, stop) if series[i] is not None]
                if len(valid) < stop - start:
                    indices.add(next(i for i in range(start, stop) if series[i] is None))
                if valid:
                    indices.update((min(valid, key=series.__getitem__), max(valid, key=series.__getitem__)))
    return sorted(indices)


def physical_response(replay, window, window_slice, commands):
    values, meta = window["values"], window["signals"]
    command_source = replay.recording["source_script"]
    times = replay.times[window_slice]
    logged_actuator = replay.measured[window_slice]
    frequency_loop = replay.scenario == "frequency"
    channels = []

    def read(key, unit):
        if key not in meta or meta[key]["unit"] != unit or meta[key]["unit_conflict"]:
            return None
        return [x if type(x) in (float, int) and isfinite(x) else None for x in values[key][window_slice]]

    def add(key, label, unit, measured, provenance, reference=None):
        channel = {
            "id": key, "label": label, "unit": unit, "provenance": provenance, "measured": measured,
            "reference": reference, "metrics": _metrics(measured, reference), "projected": None,
            "recorded_command_target": None, "command_target": None, "command_target_label": None,
            "peak_command_change": None, "command_metrics": None, "projection_status": "unavailable",
            "reason": "The archive contains the response with the logged gains. A validated plant model or a matched changed-gain run is needed to estimate the new plant response.",
        }
        channels.append(channel)
        return channel

    def attach_target(channel, convert, recorded_id, label):
        expected = [convert(u) for u in logged_actuator]
        logged = read(recorded_id, channel["unit"])
        if logged and any(v is not None and abs(v - x) > 1e-6 for x, v in zip(expected, logged)):
            channel["reason"] = "The recorded command does not agree with the supplied controller calibration."
            channel["recorded_command_target"] = logged
            return False
        observed = logged if logged and any(v is not None for v in logged) else expected
        trial = [convert(u) for u in commands]
        channel.update(
            recorded_command_target=observed, command_target=trial, command_target_label=label,
            command_provenance=((f"Logged {meta[recorded_id]['column']} verified against {command_source}."
                                 if observed is logged else f"Calculated from the logged actuator using {command_source}.")
                                + (" The source interpolates its three calibration points and extrapolates outside 3.90–4.40 V."
                                   if frequency_loop else "")),
            command_metrics=_metrics(trial, channel["reference"]),
            peak_command_change=max(abs(v - t) for v, t in zip(observed, trial) if v is not None),
        )
        return True

    if frequency_loop:
        # The source reference is 50 Hz. Verify the experiment's actual setpoint
        # against its control error and feedback before calculating a peak excursion.
        feedback = read("frequency_feedback_hz", "Hz")
        errors = replay.errors[window_slice]
        known_reference = feedback is not None and any(v is not None for v in feedback) and all(
            v is None or abs(v + err - 50) <= 1e-6 for v, err in zip(feedback, errors))
        hz = read("frequency_actual_hz", "Hz")
        freq = add("frequency_actual_hz", "Electrical frequency", "Hz", hz,
                   "Electrical frequency estimate from the recorded phase measurements.",
                   50.0 if known_reference else None)
        frequency_matches = attach_target(freq, lambda voltage: commanded_speed_rpm(voltage) / 30, "commanded_frequency_hz", "Frequency command")
        speed = read("speed_estimated_rpm", "rpm")
        provenance = "Recorded electrical speed estimate calculated by the controller from frequency and two pole pairs."
        if speed is None and hz:
            speed = [None if v is None else v * 30 for v in hz]
            provenance = "Calculated from the recorded electrical frequency using the source controller's two pole pairs."
        rpm = add("speed_estimated_rpm", "Electrically estimated speed", "rpm", speed, provenance,
                  1500.0 if known_reference else None)
        speed_matches = attach_target(rpm, commanded_speed_rpm, "commanded_speed_rpm", "Speed command")
        if not (frequency_matches and speed_matches):
            # Both calibrated command quantities come from the same AO2→rpm mapping.
            for ch, logged_id in ((freq, "commanded_frequency_hz"), (rpm, "commanded_speed_rpm")):
                ch.update(command_target=None, command_metrics=None, peak_command_change=None,
                          recorded_command_target=read(logged_id, ch["unit"]),
                          reason="The logged speed or frequency command disagrees with the source calibration.")

    voltage = read("v_positive_rms", "V")
    if voltage is not None:
        reference = None
        if not frequency_loop:
            feedback = read("voltage_feedback_rms", "V")
            feedback = voltage if feedback is None else feedback
            if any(v is not None for v in feedback) and all(
                v is None or abs(v - 195 * (1 - err)) <= 1e-5 for v, err in zip(feedback, replay.errors[window_slice])
            ):
                reference = 195.0
        add("v_positive_rms", "Stator voltage · positive-sequence RMS", "V", voltage,
            f"Recorded {meta['v_positive_rms']['column']} from the electrical phase measurements.", reference)
    else:
        phases = [read(key, "V") for key in ("va_rms", "vb_rms", "vc_rms")]
        if all(series is not None for series in phases):
            averages = [sum(row) / 3 if all(v is not None for v in row) else None for row in zip(*phases)]
            add("phase_mean_voltage_rms", "Stator voltage · mean phase RMS", "V", averages,
                "Arithmetic mean of the three recorded phase RMS voltages. The positive-sequence voltage was not exported.")

    if not frequency_loop:
        drive = add("ao1_command_v", "AO1 excitation drive command", "V", None,
                    "Analog drive voltage requested by the PI controller, calculated as 10 V × duty.")
        drive["projection_status"] = "command_only"
        drive["reason"] = "AO1 is the requested drive signal. The measured stator voltage appears on its own channel."
        attach_target(drive, lambda duty: 10 * duty, "ao1_command_v", "AO1 drive command")

    first, stop, _ = window_slice.indices(len(replay.times))
    interval, origin_label = regulation_interval(replay.states, first, stop)
    indices = set(_plot_indices(channels, len(times)))
    position = {t: i for i, t in enumerate(times)}
    for channel in channels:
        for field, series in (("response_metrics", "measured"),
                              ("recorded_command_response_metrics", "recorded_command_target"),
                              ("command_response_metrics", "command_target")):
            metrics = tracking_metrics(times, channel[series], channel["reference"], interval, origin_label)
            channel[field] = metrics
            if metrics:
                for marker in (metrics["origin_s"], metrics["end_s"], metrics["peak_time_s"],
                               metrics["settled_at_s"], metrics["settling_5pct"]["settled_at_s"]):
                    if marker is not None:
                        indices.add(position[marker])
    indices = sorted(indices)
    for channel in channels:
        for key in ("measured", "recorded_command_target", "command_target"):
            if channel[key] is not None:
                channel[key] = [channel[key][i] for i in indices]
    return {
        "time_s": [times[i] for i in indices], "channels": channels, "sample_count": len(times), "metrics_version": 1,
        "method": "Recorded physical measurements and source-calibrated PI command targets",
        "assumptions": "Gain trials replay the archived error and control clock. Candidate targets use the original controller calibration. Plant measurements come from the archived run.",
    }
