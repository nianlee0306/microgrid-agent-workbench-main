import json
from dataclasses import replace
import pytest
from fastapi.testclient import TestClient

from app import recorded_pi, tuning
from app.data import RunStore, import_recordings, write_json
from app.main import create_app
from app.settings import Settings

BASE = {"session_id": "test-tuning-session", "scenario": "frequency", "run_id": "record-1"}
CSV = """ElapsedTime_s,FrequencyActual_Hz,FrequencyError_Hz,ControlDt_s,ControllerEnabled,AO2Command_V
0,50,0,0,0,4.13
0.1,49.9,0.1,0,1,4.13
0.2,49.8,0.2,0.1,1,4.133
0.3,49.8,0.2,0,1,4.133
0.4,50.1,-0.1,0.1,1,4.125
0.5,50.1,-0.1,0.1,1,4.1245
"""


@pytest.fixture
def replay(tmp_path):
    path = tmp_path / "source.csv"
    path.write_text(CSV)
    entries = [{"run_id": run, "file": path.name, "source": "Test summary", "category": "frequency"}
               for run in ("record-1", "record-2")]
    catalog, report = import_recordings(tmp_path, {"schema_version": 1, "runs": entries})
    assert report["input_error_count"] == 0
    catalog_path = tmp_path / "catalog.json"
    write_json(catalog_path, catalog)
    settings = Settings(tuning_backend="python", audit_file=tmp_path / "reviews.jsonl", catalog_path=catalog_path)
    state = tmp_path / "trials"
    store = RunStore(tmp_path, catalog_path=catalog_path)
    client = TestClient(create_app(settings, tuning_state_dir=state, run_store=store))
    return client, settings, state, store


def get(client, scope=BASE):
    return client.get("/api/controller-tuning", params=scope)


def post(client, action, revision, scope=BASE, **fields):
    return client.post(f"/api/controller-tuning/{action}", json={**scope, "revision": revision, **fields})


def test_review_quick_task_uses_source_gains_after_recorded_warmup(replay):
    client, _, _, _ = replay
    review = client.post("/api/agents/frequency/review", json={
        "run_id": BASE["run_id"], "task": "offline_pi", "start": 0.3, "end": 0.5,
    })
    assert review.status_code == 200
    call = review.json()["tool_calls"][-1]
    assert call["status"] == "completed" and call["sample_count"] == 3
    result = call["result"]
    assert result["source_script"] == "PI9063_PWM_Frequency_Controller_normal.m"
    assert result["sample_count"] == 3 and result["update_count"] == 2
    assert result["metrics"]["peak_deviation"] < 1e-12


def test_measured_baseline_and_revisioned_replay(replay, monkeypatch):
    client, settings, state, _ = replay
    initial = get(client).json()
    assert initial["source_gains"] == {"kp": .03, "ki": .05}
    assert initial["recording"]["source_script"] == "PI9063_PWM_Frequency_Controller_normal.m"
    assert initial["recording"]["sample_count"] == 6 and initial["recording"]["update_count"] == 3
    active = initial["active"]
    assert active["metrics"]["peak_deviation"] < 1e-12
    assert active["trace"]["command"] == pytest.approx([4.13, 4.13, 4.133, 4.133, 4.125, 4.1245])
    proposal = post(client, "propose", 0).json()["proposal"]
    assert proposal["status"] == "candidate_ready" and proposal["assessment"]["eligible"]
    trial = proposal["candidate"]
    assert trial["metrics"]["peak_deviation"] > active["metrics"]["peak_deviation"]
    assert trial["within_command_limits"] and trial["trace"]["recorded_command"] == active["trace"]["recorded_command"]
    calls = []
    simulate = recorded_pi.RecordedPI.simulate

    def track(self, gains, **kwargs):
        calls.append(gains)
        return simulate(self, gains, **kwargs)

    monkeypatch.setattr(recorded_pi.RecordedPI, "simulate", track)
    update = post(client, "apply", 0, proposal_id=proposal["id"]).json()
    assert calls == [trial["gains"]]
    assert update["revision"] == 1 and update["active"]["gains"] == trial["gains"]
    assert post(client, "apply", 0, proposal_id=proposal["id"]).status_code == 409

    restarted = TestClient(create_app(settings, tuning_state_dir=state))
    assert get(restarted).json()["revision"] == 1
    rollback = post(restarted, "rollback", 1).json()
    assert rollback["revision"] == 2 and rollback["active"]["gains"] == initial["source_gains"]
    assert not rollback["can_rollback"] and post(restarted, "rollback", 2).status_code == 409


def test_session_and_recording_scope(replay):
    client, _, _, _ = replay
    candidate = post(client, "propose", 0).json()["proposal"]
    for _ in range(20):
        snapshot = post(client, "propose", 0).json()
        assert snapshot["revision"] == 0 and snapshot["active"]["gains"] == snapshot["source_gains"]
        newer = snapshot["proposal"]
        if newer["id"] == candidate["id"]:
            assert "No further improvement" in newer["last_search_message"]
            break
        before = candidate["candidate"]["step_response"]["metrics"]
        after = newer["candidate"]["step_response"]["metrics"]
        assert newer["search_reference"]["settling_time_s"] == before["settling_time_s"]
        assert after["settling_time_s"] < before["settling_time_s"] and after["overshoot_pct"] <= before["overshoot_pct"]
        assert post(client, "apply", 0, proposal_id=candidate["id"]).status_code == 409
        candidate = newer
    else:
        pytest.fail("The bounded frequency search never retained its best pair.")
    other = {**BASE, "run_id": "record-2"}
    assert post(client, "apply", 0, other, proposal_id=newer["id"]).status_code == 409
    assert post(client, "propose", 0, apply_if_valid=True).json()["revision"] == 0
    assert post(client, "apply", 0, proposal_id=newer["id"]).json()["revision"] == 1
    held = post(client, "propose", 1, apply_if_valid=True).json()
    assert held["revision"] == 1 and held["active"]["gains"] == newer["candidate"]["gains"]
    assert held["proposal"]["status"] == "no_improvement" and held["proposal"]["candidate"] is None
    assert get(client, other).json()["revision"] == 0
    assert get(client, {**BASE, "session_id": "another-session"}).json()["revision"] == 0


@pytest.mark.parametrize("legacy_physical", [False, True])
def test_physical_graph_available_on_a_preexisting_gain_trial(replay, legacy_physical):
    client, settings, directory, _ = replay
    trial = post(client, "propose", 0, apply_if_valid=True).json()
    path = next(directory.glob("*.json"))
    saved = json.loads(path.read_text(encoding="utf-8"))
    for result in (saved["active"], saved["previous"], saved["proposal"]["baseline"], saved["proposal"]["candidate"]):
        if legacy_physical:
            result["physical_response"].pop("metrics_version")
        else:
            result.pop("physical_response")
        result.pop("step_response")
    path.write_text(json.dumps(saved), encoding="utf-8")
    restored = get(TestClient(create_app(settings, tuning_state_dir=directory))).json()
    assert restored["revision"] == trial["revision"] and restored["active"]["gains"] == trial["active"]["gains"]
    for result in (restored["active"], restored["proposal"]["baseline"], restored["proposal"]["candidate"]):
        assert result["physical_response"]["channels"] and result["physical_response"]["sample_count"] == 6
        assert result["physical_response"]["metrics_version"] == 1
        assert result["step_response"]["metrics"]["rise_time_s"] > 0


def test_ineligible_proposal_or_wrong_scope(replay, monkeypatch):
    client, _, _, _ = replay
    monkeypatch.setattr(tuning, "propose_gains", lambda *args, **kwargs: {
        "kp": .03, "ki": .05, "rationale": "Test unchanged output."})
    result = post(client, "propose", 0, apply_if_valid=True).json()
    assert result["revision"] == 0 and result["proposal"]["status"] == "unavailable"
    assert result["proposal"]["candidate"] is None and result["events"][-1]["gains"] is None
    assert post(client, "apply", 0, proposal_id=result["proposal"]["id"]).status_code == 409
    assert post(client, "propose", 0, kp=.03).status_code == 422
    assert get(client, {**BASE, "scenario": "voltage"}).status_code == 422
    assert get(client, {**BASE, "run_id": "absent"}).status_code == 404
    assert get(client, {"session_id": BASE["session_id"], "scenario": "frequency"}).status_code == 422


@pytest.mark.parametrize("draft, rewrite, source", [
    ("Faster verified settling.", None, "model"),
    ("The response settles 更快.", "The modelled response settles sooner with lower overshoot.", "model"),
    ("The modelled response is faster than the un", "仍有中文。", "verified_metrics"),
])
def test_slower_model_nomination_is_revised_privately(replay, draft, rewrite, source):
    _, settings, directory, store = replay

    class LocalModel:
        requests = []

        def inventory(self):
            return {"qwen3:4b": {"digest": "test"}}

        def propose_pi_gains(self, model, instructions, prompt, schema, trace):
            context = json.loads(prompt.split("\n\n")[-1])
            self.requests.append(context)
            trace.append({"event": "model_response", "model": model})
            if "verified_search_result" in context:
                rationale = rewrite if "previous_explanation" in context else draft
                return {**context["verified_search_result"]["gains"], "rationale": rationale}
            return {"kp": .027, "ki": .045, "rationale": "First, slower nomination."}

    model = LocalModel()
    service = tuning.Tuning(replace(settings, local_models=("qwen3:4b",)), model, directory, store=store)
    snapshot = service.propose(**BASE, revision=0, mode="local", model="qwen3:4b", apply_if_valid=True)
    p = snapshot["proposal"]
    assert len(model.requests) == (3 if rewrite else 2) and p["model_used"] == "qwen3:4b"
    assert p["rationale_source"] == source
    if source == "model":
        assert p["rationale"] == (rewrite or draft)
    else:
        assert "within the ±2% band" in p["rationale"] and draft not in p["rationale"]
    assert p["status"] == "applied" and snapshot["revision"] == 1
    assert p["candidate"]["gains"] == model.requests[-1]["verified_search_result"]["gains"]
    before, after = [p[key]["step_response"]["metrics"] for key in ("baseline", "candidate")]
    assert after["settling_time_s"] < before["settling_time_s"] and after["overshoot_pct"] <= before["overshoot_pct"]
    assert "slower nomination" not in json.dumps(snapshot)
    assert all(entry.get("gains") != {"kp": .027, "ki": .045} for entry in [*p["trace"], *snapshot["events"]])


def test_reading_saved_clipped_rationale_uses_its_verified_metrics(replay):
    client, _, directory, _ = replay
    trial = post(client, "propose", 0).json()["proposal"]
    path = next(directory.glob("*.json"))
    state = json.loads(path.read_text(encoding="utf-8"))
    state["proposal"].update(mode="local", rationale="The settling time improved compared to the un")
    original = json.dumps(state)
    path.write_text(original, encoding="utf-8")
    restored = get(client).json()["proposal"]
    assert path.read_text(encoding="utf-8") == original
    assert restored["id"] == trial["id"] and restored["rationale_source"] == "verified_metrics"
    for metrics in (trial["search_reference"], trial["candidate"]["step_response"]["metrics"]):
        assert f"{metrics['settling_time_s']:.5g} s" in restored["rationale"]
        assert f"{metrics['overshoot_pct']:.5g}%" in restored["rationale"]


def test_legacy_pending_proposal_cannot_be_displayed_or_applied(replay):
    client, _, directory, _ = replay
    applied = post(client, "propose", 0, apply_if_valid=True).json()
    path = next(directory.glob("*.json"))
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved.pop("search_policy")
    saved["proposal"].update(status="candidate_ready", base_revision=1)
    path.write_text(json.dumps(saved), encoding="utf-8")
    current = get(client).json()
    assert current["proposal"] is None and current["active"]["gains"] == applied["active"]["gains"]
    assert all(event["action"] != "proposed" for event in current["events"])
    assert post(client, "apply", 1, proposal_id=saved["proposal"]["id"]).status_code == 409
    assert post(client, "rollback", 1).json()["active"]["gains"] == current["source_gains"]


def test_failed_activation_recheck_withdraws_preview(replay, monkeypatch):
    client, _, _, _ = replay
    original = post(client, "propose", 0).json()["proposal"]
    simulate = recorded_pi.RecordedPI.simulate

    def exceed_limit(self, *args, **kwargs):
        result = simulate(self, *args, **kwargs)
        result["within_command_limits"] = False
        return result

    monkeypatch.setattr(recorded_pi.RecordedPI, "simulate", exceed_limit)
    snapshot = post(client, "apply", 0, proposal_id=original["id"]).json()
    assert snapshot["revision"] == 0 and snapshot["active"]["gains"] == original["baseline"]["gains"]
    assert snapshot["proposal"]["status"] == "unavailable" and snapshot["proposal"]["candidate"] is None
    assert not any(event.get("gains") == original["candidate"]["gains"]
                   for event in [*snapshot["proposal"]["trace"], *snapshot["events"]])
    assert get(client).json()["proposal"]["candidate"] is None


@pytest.mark.parametrize("channel,value,message", [
    ("ao2_command_v", 0, "cannot reproduce"), ("frequency_error_hz", None, "complete"),
    ("control_dt_s", -1, "clock"), ("controller_state", "Manual", "enable state"),
])
def test_source_mismatch_is_explicit(replay, channel, value, message):
    client, _, _, store = replay
    store.records["record-1"]["values"][channel][-1] = value
    response = get(client)
    assert response.status_code == 422 and message in response.json()["detail"]


def test_matlab_fallback_uses_the_same_recording(replay, monkeypatch):
    _, _, _, store = replay
    pi = recorded_pi.RecordedPI(store, "record-1", "frequency")
    def missing(*args):
        raise ImportError
    monkeypatch.setattr(recorded_pi, "_call_fixed_matlab", missing)
    result = pi.simulate(pi.profile.gains, backend="matlab_offline")
    assert result["backend"] == "Python Replay" and "MATLAB Engine" in result["fallback_reason"]
    assert result["metrics"]["peak_deviation"] < 1e-12


def test_source_recurrence_limits_slew_and_back_calculates():
    profile = recorded_pi.FREQUENCY
    # The first large error clips at 4.50 V; the rate limit yields 4.23 V.
    # Back-calculation then drives the raw command below the minimum on the next update.
    commands, clipped = recorded_pi._replay(profile, profile.gains,
        [0, 0, 100, 1, 1], [0, 0, 1, .2, 0], [False, True, True, True, True])
    assert commands == pytest.approx([4.13, 4.13, 4.23, 4.21, 4.21])
    assert clipped == [False, False, True, True, False]


def test_voltage_profile_ambiguity_requires_source_identity(tmp_path):
    path = tmp_path / "voltage.csv"
    path.write_text("time_s,Va_RMS,error_pu,controlDt_s,controllerEnabled,dutyCommand\n"
                    "0,195,0,0,0,.85\n.1,195,0,0,1,.85\n.2,195,0,.1,1,.85\n")
    source = {"run_id": "voltage", "file": path.name, "source": "Test voltage summary", "category": "voltage"}
    def import_pi(entry):
        catalog, _ = import_recordings(tmp_path, {"schema_version": 1, "runs": [entry]})
        target = tmp_path / "catalog.json"
        write_json(target, catalog)
        return recorded_pi.RecordedPI(RunStore(tmp_path, catalog_path=target), "voltage", "voltage")
    with pytest.raises(recorded_pi.ReplayError, match="ambiguous"):
        import_pi(source)
    name = "PI9063_StatorVoltage_Controller_FDIA_PhysicalDuty.m"
    pi = import_pi({**source, "controller_script": name})
    assert pi.profile.script == name and pi.simulate(pi.profile.gains)["metrics"]["peak_deviation"] == 0


def test_window_starts_with_the_recorded_controller_history(replay):
    _, _, _, store = replay
    pi = recorded_pi.RecordedPI(store, "record-1", "frequency")
    result = pi.simulate(pi.profile.gains, start=.3, end=.4)
    assert result["evidence_id"] == store.get_window("record-1", .3, .4)["evidence_id"]
    assert result["sample_count"] == 2 and result["update_count"] == 1
    assert result["trace"]["command"] == pytest.approx([4.133, 4.125])
    assert result["metrics"]["command_travel"] == pytest.approx(.008)
    hold = pi.simulate(pi.profile.gains, start=.3, end=.3)
    assert hold["update_count"] == 0 and hold["metrics"]["saturation_pct"] is None
