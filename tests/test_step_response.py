import pytest

from app.recorded_pi import FREQUENCY, VOLTAGE
from app.step_response import _step_metrics, improves_step, modelled_step_response


@pytest.mark.parametrize("before,after,old_peak,new_peak,accepted", [
    (8, 7.95, 3, 3, True), (8, 8, 3, 2, False), (8, 8.05, 3, 0, False),
    (8, 7, 3, 3.01, False), (None, 10, 2, 1, True), (8, None, 2, 1, False),
    (None, None, 0, 0, False),
])
def test_improvement_requires_faster_confirmed_settling_with_no_more_overshoot(before, after, old_peak, new_peak, accepted):
    assert improves_step({"settling_time_s": before, "overshoot_pct": old_peak},
                         {"settling_time_s": after, "overshoot_pct": new_peak}) is accepted


def test_metrics_use_signed_step_height_and_clock_after_step():
    # A 2 V downward step. The initial operating point is away from zero.
    metrics, peak, settled = _step_metrics([12, 11, 9.8, 10.03, 10.08, 10.01, 10], 12, 10, .5)
    assert metrics["overshoot_pct"] == pytest.approx(10)
    assert metrics["rise_time_s"] == pytest.approx(.5 + .5 * .8 / 1.2 - .1)
    assert metrics["peak_time_s"] == 1.0 and peak == 2
    assert metrics["settling_time_s"] == 2.5 and settled == 5
    assert metrics["final_error"] == 0


def test_horizon_censors_unreached_metrics():
    metrics, _, _ = _step_metrics([10, 10.4, 11.0], 10, 12, .1)
    assert metrics["overshoot_pct"] == 0
    assert all(metrics[key] is None for key in ("peak_time_s", "rise_time_s", "settling_time_s"))


@pytest.mark.parametrize(("scenario", "profile", "unit"), [
    ("frequency", FREQUENCY, "Hz"), ("voltage", VOLTAGE[0], "pu"),
])
def test_standard_comparison_holds_experiment_conditions_fixed(scenario, profile, unit):
    baseline = modelled_step_response(scenario, profile, profile.gains)
    trial = modelled_step_response(scenario, profile, {"kp": .9 * profile.kp, "ki": .9 * profile.ki})
    assert baseline["unit"] == unit and baseline["backend"] == "Python model"
    for field in ("reference", "step_at_s", "band_low", "band_high", "controller_period_s",
                  "horizon_s", "initial_reference", "plant_time_constant_s"):
        assert baseline[field] == trial[field]
    assert baseline["metrics"]["settling_time_s"] != trial["metrics"]["settling_time_s"]
    for result in (baseline, trial):
        trace = result["trace"]
        assert trace["output"][0] == result["initial_reference"]
        assert trace["reference"][0] == result["initial_reference"]
        band = (result["reference"] - result["initial_reference"]) * .02
        assert result["band_low"] == pytest.approx(result["reference"] - band)
        assert result["band_high"] == pytest.approx(result["reference"] + band)
        assert trace["time_s"][-1] == result["step_at_s"] + result["horizon_s"]
        metrics = result["metrics"]
        assert any(abs(t - (result["step_at_s"] + metrics["settling_time_s"])) < 1e-8 for t in trace["time_s"])
        assert max(trace["output"]) == metrics["peak_value"]
