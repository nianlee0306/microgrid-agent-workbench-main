"""Revisioned offline PI trials scoped to the recorded experiment and browser session."""

from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4

from .model import ModelFailure
from .pi_proposal import complete_english_rationale, display_rationale, propose_gains, search_pairs
from .recorded_pi import RecordedPI, ReplayError, tuning_gate
from .settings import PROVIDERS
from .step_response import improves_step, modelled_step_response

MODEL_FAILURES = {
    "invalid_gain_proposal": "The model did not return a distinct gain pair in the allowed trial range.",
    "local_api_unavailable": "The local Ollama service is unavailable.",
    "local_model_not_installed": "The selected Ollama model is unavailable locally.",
    "local_model_mismatch": "Ollama returned a different or unverifiable model identity.",
    "timeout": "The local model exceeded the proposal time limit.",
}


class TuningError(ValueError):
    def __init__(self, detail, status=422):
        super().__init__(detail)
        self.status = status


class Tuning:
    def __init__(self, settings, ollama, state_directory=None, *, store):
        self.settings = settings
        self.ollama = ollama
        self.state_directory = Path(state_directory or settings.root / "var" / "tuning")
        self.store = store
        self.lock = Lock()

    @lru_cache(maxsize=16)
    def _replay(self, run_id, scenario):
        try:
            return RecordedPI(self.store, run_id, scenario)
        except ReplayError as exc:
            raise TuningError(str(exc)) from exc

    def _path(self, session_id, replay):
        key = sha256(f"recorded-pi-v1:{session_id}:{replay.recording['evidence_id']}:{replay.profile.script}".encode()).hexdigest()
        return self.state_directory / f"{key}.json"

    def _read(self, path):
        if path.is_file():
            state = json.loads(path.read_text(encoding="utf-8"))
            if "search_policy" not in state:
                # Keep actual gain revisions, retire previews created by the earlier command-only gate.
                state["proposal"] = None
                state["events"] = [event for event in state["events"] if event["action"] in ("applied", "rolled_back")]
                state["search_policy"] = 1
            return state
        return {"revision": 0, "active": None, "previous": None, "proposal": None, "events": [], "search_policy": 1}

    def _write(self, path, state):
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as target:
                scratch = Path(target.name)
                json.dump(state, target, ensure_ascii=False, allow_nan=False)
            os.replace(scratch, path)
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)

    @staticmethod
    def _check_revision(state, revision):
        if state["revision"] != revision:
            raise TuningError("The active controller revision changed. Refresh the replay before retrying.", 409)

    def _simulate(self, replay, gains):
        try:
            return replay.simulate(gains, backend=self.settings.tuning_backend,
                                   matlab_directory=self.settings.root / "matlab", include_physical=True)
        except ReplayError as exc:
            raise TuningError(str(exc)) from exc

    def _response(self, replay, state, active=None):
        active = active or state["active"] or self._simulate(replay, replay.profile.gains)
        proposal = state["proposal"]
        results = (active, proposal["baseline"], proposal["candidate"]) if proposal else (active,)
        restored = {}
        for result in results:
            if result is not None and (result.get("physical_response", {}).get("metrics_version") != 1
                                       or "step_response" not in result):
                gains = result["gains"]
                key = (gains["kp"], gains["ki"])
                if key not in restored:
                    trial = self._simulate(replay, gains)
                    restored[key] = {field: trial[field] for field in ("physical_response", "step_response")}
                result.update(restored[key])
        if proposal:
            # Saved trials may contain an explanation clipped by the old decoder.
            rationale, source = display_rationale(proposal)
            proposal = {**proposal, "rationale": rationale, "rationale_source": source}
        return {
            "scenario": replay.scenario, "recording": replay.recording,
            "gain_bounds": replay.profile.trial_bounds, "source_gains": replay.profile.gains,
            "controller_function": "replay_recorded_pi.m",
            "revision": state["revision"], "active": active, "can_rollback": state["previous"] is not None,
            "proposal": proposal, "events": state["events"],
        }

    @staticmethod
    def _record(state, action, proposal, result=None, initiator="agent"):
        proposal = proposal or {}
        event = {
            "action": action, "revision": state["revision"], "initiator": initiator,
            "model": proposal["model_used"] if action != "rolled_back" else None,
            "proposal_id": proposal.get("id"), "proposal_status": proposal.get("status"),
            "provider": proposal.get("provider"), "model_digest": proposal.get("model_digest"),
            "gains": result["gains"] if result else None, "backend": result["backend"] if result else None,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        state["events"] = [*state["events"][-15:], event]

    @staticmethod
    def _check_candidate(state, proposal, proposal_id):
        if not proposal or proposal["id"] != proposal_id:
            raise TuningError("This candidate has been superseded. Run a new tuning trial.", 409)
        if proposal["status"] != "candidate_ready" or not proposal["assessment"]["eligible"]:
            raise TuningError("Select a validated candidate from the current revision.", 409)
        if proposal["base_revision"] != state["revision"]:
            raise TuningError("This candidate was simulated against an earlier controller revision.", 409)

    def _activation_trial(self, replay, proposal):
        result = self._simulate(replay, proposal["candidate"]["gains"])
        assessment = tuning_gate(proposal["baseline"], result)
        if assessment["eligible"] and not improves_step(proposal["search_reference"], result["step_response"]["metrics"]):
            assessment = {"eligible": False, "reasons": ["The gain pair did not improve on the previous best."]}
        return result, assessment

    def _best_trial(self, replay, baseline, incumbent, pairs):
        """Replay candidates in benchmark order until the fastest eligible pair is found."""
        ranked = []
        for kp, ki in pairs:
            metrics = modelled_step_response(replay.scenario, replay.profile, {"kp": kp, "ki": ki})["metrics"]
            if improves_step(incumbent["step_response"]["metrics"], metrics):
                ranked.append((metrics["settling_time_s"], metrics["overshoot_pct"], metrics["iae"], kp, ki))
        for _, _, _, kp, ki in sorted(ranked):
            trial = self._simulate(replay, {"kp": kp, "ki": ki})
            if tuning_gate(baseline, trial)["eligible"] and tuning_gate(incumbent, trial)["eligible"]:
                return trial
        return None

    def _search(self, replay, proposal, incumbent):
        baseline, trace = proposal["baseline"], proposal["trace"]
        context = dict(mode=proposal["mode"], model=proposal["model"], scenario=replay.scenario,
                       gains=incumbent["gains"], metrics=incumbent["metrics"], bounds=replay.profile.trial_bounds,
                       step_metrics=incumbent["step_response"]["metrics"], trace=trace)
        try:
            nomination = propose_gains(self.ollama, **context)
        except ModelFailure as exc:
            if str(exc) not in {"invalid_gain_proposal", "invalid_model_output", "incomplete_response"}:
                raise
            nomination = None
        pairs = search_pairs(context["bounds"], incumbent["gains"], nomination)
        trial = self._best_trial(replay, baseline, incumbent, pairs)
        trace.append({"event": "controller_search_gains", "pairs_tested": len(pairs)})
        if trial is None:
            proposal.update(status="no_improvement", assessment={"eligible": False, "reasons": []})
            return
        best = trial["gains"]
        metrics = trial["step_response"]["metrics"]
        feedback = {"gains": best, "settling_time_s": metrics["settling_time_s"],
                    "overshoot_pct": metrics["overshoot_pct"]}
        if not nomination or any(nomination[k] != best[k] for k in best):
            nomination = propose_gains(self.ollama, **context, verified_trial=feedback)
        if any(nomination[k] != best[k] for k in best):
            raise ModelFailure("invalid_gain_proposal")
        rationale = nomination["rationale"]
        if proposal["mode"] == "local" and not complete_english_rationale(rationale):
            # Only the explanation can change. The verified gains and their attribution are already fixed.
            try:
                rewrite = propose_gains(self.ollama, **(context | {"trace": []}), verified_trial=feedback,
                                        rationale_to_rewrite=rationale)
                rationale = rewrite["rationale"]
            except ModelFailure:
                pass  # display_rationale can still explain the recorded trial using its verified metrics.
            trace.append({"event": "model_rewrite_rationale", "model": proposal["model"],
                          "status": "completed" if complete_english_rationale(rationale) else "unavailable"})
        assessment = tuning_gate(baseline, trial)
        proposal.update(status="candidate_ready", candidate=trial, assessment=assessment, rationale=rationale)
        trace.extend([{"event": "controller_simulate_candidate", "backend": trial["backend"], "gains": best,
                       "metrics": trial["metrics"]}, {"event": "controller_validate_candidate", **assessment}])

    @staticmethod
    def _withdraw(proposal):
        proposal.update(status="unavailable", candidate=None, rationale="",
                        assessment={"eligible": False, "reasons": ["The improvement could not be confirmed on replay."]})
        proposal["trace"] = [event for event in proposal["trace"]
                             if event["event"] not in ("controller_simulate_candidate", "controller_validate_candidate")]

    def _activate(self, state, proposal, active, initiator):
        state["previous"] = state["active"] or proposal["baseline"]
        state["active"] = active
        state["revision"] += 1
        proposal["status"] = "applied"
        proposal["trace"].append({"event": "controller_activate_gains", "revision": state["revision"],
                                  "backend": active["backend"], "gains": active["gains"],
                                  "metrics": active["metrics"]})
        self._record(state, "applied", proposal, active, initiator)

    def get(self, session_id, scenario, run_id):
        replay = self._replay(run_id, scenario)
        path = self._path(session_id, replay)
        with self.lock:
            state = self._read(path)
        return self._response(replay, state)

    def propose(self, session_id, scenario, revision, mode, model, apply_if_valid, run_id):
        replay = self._replay(run_id, scenario)
        path = self._path(session_id, replay)
        if mode == "local" and self.settings.local_models:
            model = model or self.settings.local_models[0]
        if mode == "local" and model not in self.settings.local_models:
            raise TuningError("Select a configured local Ollama model for the PI replay.")
        if mode == "demo" and model is not None:
            raise TuningError("The rules-based proposal uses no model tag.")
        with self.lock:
            state = self._read(path)
            self._check_revision(state, revision)
        active_gains = state["active"]["gains"] if state["active"] else replay.profile.gains
        baseline = self._simulate(replay, active_gains)
        previous = state["proposal"]
        previous_id = previous["id"] if previous else None
        incumbent = baseline
        if previous and previous["status"] == "candidate_ready" and previous["base_revision"] == revision:
            pending = self._simulate(replay, previous["candidate"]["gains"])
            if tuning_gate(baseline, pending)["eligible"]:
                incumbent = pending
        trace = [{
            "event": "controller_read_active", "revision": revision, "backend": baseline["backend"],
            "gains": baseline["gains"],
        }]
        proposal = {
            "id": uuid4().hex, "base_revision": revision, "mode": mode, "model": model, "model_used": None,
            "provider": PROVIDERS[mode], "model_digest": None, "status": "unavailable",
            "baseline": baseline, "candidate": None, "rationale": "", "assessment": None, "trace": trace,
            "search_reference": {key: incumbent["step_response"]["metrics"][key]
                                 for key in ("settling_time_s", "overshoot_pct")},
        }
        try:
            if mode == "local":
                inventory = self.ollama.inventory()
                if inventory is None:
                    raise ModelFailure("local_api_unavailable")
                if model not in inventory:
                    raise ModelFailure("local_model_not_installed")
                proposal["model_digest"] = inventory[model].get("digest")
            self._search(replay, proposal, incumbent)
        except ModelFailure as exc:
            proposal["model_status"] = str(exc)
            reason = MODEL_FAILURES.get(str(exc), "The local model did not return a verified gain proposal.")
            proposal["assessment"] = {"eligible": False, "reasons": [reason]}
        proposal["model_used"] = next(
            (item["model"] for item in reversed(trace) if item.get("event") == "model_response" and item.get("model")),
            None,
        )
        activation = None
        if apply_if_valid and proposal["status"] == "candidate_ready":
            activation, confirmation = self._activation_trial(replay, proposal)
            if not confirmation["eligible"]:
                self._withdraw(proposal)
                activation = None
        with self.lock:
            state = self._read(path)
            self._check_revision(state, revision)
            latest = state["proposal"]
            if (latest["id"] if latest else None) != previous_id:
                raise TuningError("Another search updated the best proposal. Refresh before searching again.", 409)
            if incumbent is not baseline and proposal["status"] in ("no_improvement", "unavailable"):
                latest["last_search_message"] = (
                    "No further improvement found. The previous verified proposal is still available to apply."
                    if proposal["status"] == "no_improvement" else
                    " ".join(proposal["assessment"]["reasons"]) + " The previous verified proposal is still available.")
                self._write(path, state)
                return self._response(replay, state, state["active"] or baseline)
            state["proposal"] = proposal
            self._record(state, "proposed", proposal, proposal["candidate"])
            if activation is not None:
                self._activate(state, proposal, activation, "agent")
            self._write(path, state)
        return self._response(replay, state, state["active"] or baseline)

    def apply(self, session_id, scenario, revision, proposal_id, run_id):
        replay = self._replay(run_id, scenario)
        path = self._path(session_id, replay)
        with self.lock:
            state = self._read(path)
            self._check_revision(state, revision)
            proposal = state["proposal"]
            self._check_candidate(state, proposal, proposal_id)
        active, confirmation = self._activation_trial(replay, proposal)
        with self.lock:
            state = self._read(path)
            self._check_revision(state, revision)
            proposal = state["proposal"]
            self._check_candidate(state, proposal, proposal_id)
            if confirmation["eligible"]:
                self._activate(state, proposal, active, "operator")
            else:
                self._withdraw(proposal)
                state["events"] = [event for event in state["events"] if event["proposal_id"] != proposal_id]
            self._write(path, state)
        return self._response(replay, state)

    def rollback(self, session_id, scenario, revision, run_id):
        replay = self._replay(run_id, scenario)
        path = self._path(session_id, replay)
        with self.lock:
            state = self._read(path)
            self._check_revision(state, revision)
            if state["previous"] is None:
                raise TuningError("There is no previous controller revision to restore.", 409)
            gains = state["previous"]["gains"]
        restored = self._simulate(replay, gains)
        with self.lock:
            state = self._read(path)
            self._check_revision(state, revision)
            state["active"], state["previous"] = restored, None
            state["revision"] += 1
            proposal = state["proposal"]
            if proposal and proposal["status"] == "applied":
                proposal["status"] = "rolled_back"
                proposal["trace"].append({"event": "controller_restore_gains", "revision": state["revision"],
                                          "backend": restored["backend"], "gains": restored["gains"]})
            else:
                state["proposal"] = None
            self._record(state, "rolled_back", proposal, restored, "operator")
            self._write(path, state)
        return self._response(replay, state)
