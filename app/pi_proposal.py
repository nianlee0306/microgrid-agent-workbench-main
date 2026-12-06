"""Request a bounded gain pair for replay on the recorded PI error and control clock."""

import json
from math import isfinite
import re
from unicodedata import name as unicode_name

from .model import ModelFailure

_GAIN_KEYS = ("kp", "ki")
_METRIC_KEYS = ("command_rmse", "peak_deviation", "saturation_pct", "command_travel")
_ENGLISH_WORD = re.compile(
    r"\b(?:the|this|with|from|within|without|both|gains?|settles?|settling|overshoot|response|tracking)\b",
    re.IGNORECASE | re.ASCII,
)


def complete_english_rationale(text):
    """Detect clipped sentences, empty grammar output and mixed-script prose from local models."""
    if not isinstance(text, str):
        return False
    sentence = text.strip().rstrip("\"'”’)]")
    if not sentence.endswith((".", "!", "?")) or sentence.endswith("...") or not _ENGLISH_WORD.search(sentence):
        return False
    # Allow accented Latin words and Greek control symbols in otherwise English prose.
    return all(char.isascii() or not char.isalpha() or unicode_name(char, "").startswith(("LATIN ", "GREEK "))
               for char in sentence)


def display_rationale(proposal):
    candidate = proposal["candidate"]
    if not candidate:
        return "", None
    draft = proposal.get("rationale")
    if complete_english_rationale(draft):
        return draft.strip(), "model" if proposal["mode"] == "local" else "rules"

    before = proposal.get("search_reference") or proposal["baseline"]["step_response"]["metrics"]
    after = candidate["step_response"]["metrics"]
    gains = candidate["gains"]
    settling = (f"With Kp = {gains['kp']:g} and Ki = {gains['ki']:g}, the modelled response settles "
                f"within the ±2% band in {after['settling_time_s']:.5g} s")
    if before["settling_time_s"] is None:
        settling += ". The previous pair did not settle within the simulated interval."
    else:
        settling += f", down from {before['settling_time_s']:.5g} s for the previous pair."
    return (f"{settling} Overshoot is {after['overshoot_pct']:.5g}% "
            f"compared with {before['overshoot_pct']:.5g}% for the previous pair."), "verified_metrics"


def _finite_number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _check_candidate(candidate, bounds):
    if not isinstance(candidate, dict) or candidate.keys() != {"kp", "ki", "rationale"}:
        raise ModelFailure("invalid_gain_proposal")
    for key in _GAIN_KEYS:
        low, high = bounds[key]
        gain = candidate[key]
        if not _finite_number(gain) or not low <= gain <= high:
            raise ModelFailure("invalid_gain_proposal")
    rationale = candidate["rationale"]
    if not isinstance(rationale, str):
        raise ModelFailure("invalid_gain_proposal")
    return {key: float(candidate[key]) for key in _GAIN_KEYS} | {"rationale": rationale.strip()}


def _gain_trials(current, bounds):
    low, high = bounds
    values = (min(high, max(low, round(current + fraction * (high - low), 8)))
              for fraction in (-0.10, -0.20, 0.10, 0.20))
    return list(dict.fromkeys(value for value in values if abs(value - current) > 1e-8))


def gain_options(gains, bounds):
    return {key: [gains[key], *_gain_trials(gains[key], bounds[key])] for key in _GAIN_KEYS}


def search_pairs(bounds, incumbent, nomination):
    """Cover the full trial bounds and refine around both the incumbent and the model's seed."""
    def grid(options):
        return {(kp, ki) for kp in options["kp"] for ki in options["ki"]}

    pairs = grid({key: [min(high, max(low, round(low + i * (high - low) / 10, 8))) for i in range(11)]
                  for key, (low, high) in bounds.items()})
    for center in (incumbent, nomination):
        if center is None:
            continue
        options = {}
        for key, (low, high) in bounds.items():
            options[key] = [min(high, max(low, round(center[key] + step * (high - low), 8)))
                            for step in (-.02, -.01, 0, .01, .02)]
        pairs.update(grid(options))
    pairs.discard((incumbent["kp"], incumbent["ki"]))
    return pairs


def _trial_schema(kp, ki):
    return {
        "type": "object",
        "properties": {
            "kp": {"type": "number", "enum": kp},
            "ki": {"type": "number", "enum": ki},
            "rationale": {"type": "string", "minLength": 1},
        },
        "required": ["kp", "ki", "rationale"],
        "additionalProperties": False,
    }


def propose_gains(ollama, *, mode, model, scenario, gains, metrics, bounds, trace,
                  step_metrics=None, verified_trial=None, rationale_to_rewrite=None):
    """Return a gain trial. The server independently checks its full recorded command replay."""
    scenario_id = scenario.get("id") if isinstance(scenario, dict) else scenario
    if scenario_id not in ("voltage", "frequency"):
        raise ValueError("Unknown recorded PI controller.")

    options = gain_options(gains, bounds)
    kp_options, ki_options = options["kp"], options["ki"]
    if mode == "demo":
        if verified_trial:
            return {**verified_trial["gains"], "rationale":
                    "The search selected the fastest eligible modelled response among the tested gain pairs."}
        candidate = {
            "kp": kp_options[1], "ki": ki_options[1],
            "rationale": "Trial a small gain change and measure how the replayed actuator command differs on this recording.",
        }
        return _check_candidate(candidate, bounds)
    if mode != "local":
        raise ModelFailure("local_model_required")

    # Disjoint branches allow changing either gain or both while excluding the active pair.
    schema = {"anyOf": [
        _trial_schema(kp_options, ki_options[1:]),
        _trial_schema(kp_options[1:], [gains["ki"]]),
    ]}
    context = {
        "scenario": scenario_id,
        "source": "PI9063 command replay on recorded control errors, enable state and update intervals",
        "gains_to_improve": {key: gains[key] for key in _GAIN_KEYS},
        "baseline_metrics": {key: metrics[key] for key in _METRIC_KEYS if key in metrics},
        "gain_bounds": bounds,
        "gain_trials": options,
    }
    if step_metrics:
        context["modelled_response_to_improve"] = {key: step_metrics[key] for key in ("settling_time_s", "overshoot_pct")}
    instruction = ("Choose a listed trial to shorten modelled settling without increasing overshoot. "
                   "The recorded errors stay fixed during command replay. Explain your choice in one sentence.")
    if verified_trial:
        best = verified_trial["gains"]
        schema = _trial_schema([best["kp"]], [best["ki"]])
        del context["gain_trials"]
        context["verified_search_result"] = verified_trial
        instruction = ("Revise the proposal using the verified search result. Return that gain pair and "
                       "explain its modelled settling and overshoot compared with the starting pair.")
        if rationale_to_rewrite is not None:
            context["previous_explanation"] = rationale_to_rewrite
            instruction = ("Rewrite the explanation in one complete English sentence using the verified "
                           "settling time and overshoot. Return the exact verified gain pair.")
    response = ollama.propose_pi_gains(
        model,
        "You propose PI parameters for offline replay on recorded microgrid measurements. "
        "Answer with exactly one JSON object matching the supplied schema. "
        "Write the rationale entirely in English. Use one or two complete sentences ending in a period. "
        "Aim for 60 words or fewer.",
        instruction + "\n\n" + json.dumps(context, allow_nan=False, separators=(",", ":")),
        schema,
        trace,
    )
    candidate = _check_candidate(response, bounds)
    if verified_trial:
        if any(candidate[key] != best[key] for key in _GAIN_KEYS):
            raise ModelFailure("invalid_gain_proposal")
        return candidate
    if candidate["kp"] not in kp_options or candidate["ki"] not in ki_options or (
        candidate["kp"] == gains["kp"] and candidate["ki"] == gains["ki"]
    ):
        raise ModelFailure("invalid_gain_proposal")
    return candidate
