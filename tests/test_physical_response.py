from types import SimpleNamespace

import pytest

from app.physical_response import physical_response
from app.tracking_metrics import regulation_interval, tracking_metrics


def run(scenario, values, *, measured, commands, errors, units, states=None):
    times = list(range(len(errors)))
    replay = SimpleNamespace(recording={"source_script": "PI9063.m"}, times=times, states=states or [True] * len(times),
                             measured=measured, scenario=scenario, errors=errors)
    signals = {key: {"unit": units[key], "unit_conflict": False, "column": key} for key in values}
    result = physical_response(replay, {"values": values, "signals": signals}, slice(None), commands)
    return {channel["id"]: channel for channel in result["channels"]}


def test_speed_trace_preserves_measurements_and_separates_changed_calibration():
    channels = run("frequency", {
        "frequency_feedback_hz": [50, 51, 49], "frequency_actual_hz": [50, 55, 47],
        "speed_estimated_rpm": [1500, 1650, 1410], "commanded_speed_rpm": [1400, 1500, 1600],
    }, measured=[3.90, 4.13, 4.40], commands=[3.90, 4.13 + .27 / 2, 4.40],
       errors=[0, -1, 1], units={"frequency_feedback_hz": "Hz", "frequency_actual_hz": "Hz",
                                 "speed_estimated_rpm": "rpm", "commanded_speed_rpm": "rpm"})
    speed = channels["speed_estimated_rpm"]
    assert speed["measured"] == [1500, 1650, 1410] and speed["projected"] is None
    assert speed["recorded_command_target"] == [1400, 1500, 1600]
    assert speed["command_target"] == pytest.approx([1400, 1550, 1600])
    assert speed["peak_command_change"] == pytest.approx(50)
    assert speed["metrics"]["peak_above_reference_pct"] == pytest.approx(10)
    assert channels["frequency_actual_hz"]["measured"] == [50, 55, 47]


def test_voltage_physical_and_drive_commands_use_separate_channels():
    values = {"v_positive_rms": [195, 150], "voltage_feedback_rms": [195, 214.5], "ao1_command_v": [8.5, 9.0]}
    channels = run("voltage", values, measured=[.85, .9], commands=[.85, .875], errors=[0, -.1],
                   units={key: "V" for key in values})
    stator, drive = channels["v_positive_rms"], channels["ao1_command_v"]
    assert stator["measured"] == [195, 150] and stator["reference"] == 195
    assert stator["command_target"] is None and stator["projected"] is None
    assert drive["measured"] is None and drive["recorded_command_target"] == [8.5, 9.0]
    assert drive["command_target"] == [8.5, 8.75] and drive["peak_command_change"] == .25


def test_unverified_calibration_or_reference_is_withheld():
    values = {"frequency_actual_hz": [60, 61], "frequency_feedback_hz": [60, 61],
              "commanded_frequency_hz": [60, 60]}
    channels = run("frequency", values, measured=[4.13, 4.13], commands=[4.13, 4.14],
                   errors=[0, -1], units={key: "Hz" for key in values})
    freq = channels["frequency_actual_hz"]
    assert freq["measured"] == [60, 61] and freq["reference"] is None
    assert freq["command_target"] is None and "calibration" in freq["reason"]


def test_three_phase_mean_is_labeled_and_keeps_missing_gaps_and_full_resolution_peak():
    n = 1800
    cols = {key: [190.] * n for key in ("va_rms", "vb_rms", "vc_rms")}
    cols["va_rms"][733], cols["va_rms"][800] = 250, None
    channels = run("voltage", cols, measured=[.85] * n, commands=[.85] * n, errors=[0.] * n,
                   units={key: "V" for key in cols})
    rms = channels["phase_mean_voltage_rms"]
    assert rms["metrics"]["maximum"] == 210 and 210 in rms["measured"] and None in rms["measured"]
    assert rms["reference"] is None and rms["metrics"]["valid_count"] == n - 1


def test_tracking_from_enable_ignores_startup_peak_and_resets_after_an_excursion():
    values = [70, 51.2, 50, 53, 50.15, 51.1, 50.4, 50.3]
    channels = run("frequency", {"frequency_actual_hz": values, "frequency_feedback_hz": [50] * 8},
                   measured=[4.13] * 8, commands=[4.13] * 8, errors=[0] * 8,
                   units={"frequency_actual_hz": "Hz", "frequency_feedback_hz": "Hz"},
                   states=[False] + [True] * 7)
    channel = channels["frequency_actual_hz"]
    metric = channel["response_metrics"]
    assert (metric["origin_label"], metric["origin_s"], metric["end_s"]) == ("PI enabled", 1, 7)
    assert (metric["peak_value"], metric["peak_time_s"], metric["peak_above_reference_pct"]) == (53, 3, 6)
    assert (metric["settling_time_s"], metric["settled_at_s"]) == (5, 6)
    assert metric["settling_5pct"]["settling_time_s"] == 3
    assert metric["step_overshoot_pct"] is None and metric["rise_time_s"] is None
    assert channel["command_response_metrics"]["settling_time_s"] == 0
    assert channel["recorded_command_response_metrics"]["peak_above_reference_pct"] == pytest.approx(0)


def test_tracking_uses_elapsed_time_and_censors_short_or_missing_tails():
    times = [8, 8.1, 9.1, 9.25]
    metric = tracking_metrics(times, [49, 49, 52, 50], 50, slice(None), "Window start")
    assert metric["settling_status"] == "insufficient_dwell" and metric["settling_time_s"] is None
    assert metric["tail_in_band_s"] == 0  # only the final sample re-enters the band
    assert metric["settling_5pct"]["settling_time_s"] == 0
    assert metric["iae"] == pytest.approx(.1 + 1.5 + .15)
    assert metric["rmse"] == pytest.approx(((.1 + 2.5 + .3) / 1.25) ** .5)
    assert tracking_metrics(times, [50, 49, 50, 52], 50, slice(None), "Window start")["settling_status"] == "not_settled"
    gaps = tracking_metrics(times, [50, None, 50, 50], 50, slice(None), "Window start")
    assert gaps["settling_status"] == "missing_data" and gaps["iae"] is None
    unknown = tracking_metrics(times, [51, 50, 49, 50], None, slice(None), "Window start")
    assert unknown["settling_status"] == "no_reference" and unknown["peak_value"] == 51


def test_regulation_interval_respects_disabled_periods_and_window_boundaries():
    states = [False, True, True, False, True, True, False]
    assert regulation_interval(states, 0, 7) == (slice(4, 6), "PI enabled")
    assert regulation_interval(states, 2, 4) == (slice(0, 1), "Window start")
    assert regulation_interval(states, 6, 7) == (slice(0, 0), "No enabled interval")
