import json

import httpx
import pytest

from app.model import ModelFailure
from app.ollama import Ollama
from app.pi_proposal import complete_english_rationale, propose_gains

REQUEST = {
    "scenario": "voltage",
    "gains": {"kp": .05, "ki": .10},
    "metrics": {"command_rmse": .001, "saturation_pct": 0.0, "raw_samples": [100.0]},
    "bounds": {"kp": [.025, .075], "ki": [.05, .15]},
}


def test_ollama_proposal_uses_only_recorded_replay_metrics_and_validates_model():
    explanation = ("The modelled step and the command replay evaluate the same gain pair. " * 7).strip()
    def request_handler(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.content)
        assert payload["model"] == "qwen3:4b"
        for schema in payload["format"]["anyOf"]:
            assert schema["required"] == ["kp", "ki", "rationale"]
            assert schema["additionalProperties"] is False
            assert "maxLength" not in schema["properties"]["rationale"]
        assert "entirely in English" in payload["messages"][0]["content"]
        assert '"command_rmse":0.001' in payload["messages"][1]["content"]
        assert "raw_samples" not in payload["messages"][1]["content"]
        return httpx.Response(200, json={
            "model": "qwen3:4b", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps({"kp": .045, "ki": .09, "rationale": explanation})},
        })

    trace = []
    adapter = Ollama(5, httpx.MockTransport(request_handler))
    proposal = propose_gains(adapter, mode="local", model="qwen3:4b", trace=trace, **REQUEST)
    assert len(explanation) > 400
    assert proposal == {"kp": .045, "ki": .09, "rationale": explanation}
    assert trace[-1]["model"] == "qwen3:4b"
    assert trace[-1]["protocol"] == "structured_pi_proposal"


@pytest.mark.parametrize("text,readable", [
    ("The response settles inside the ±2% band.\n\nThe change in Ki reduces Δt.", True),
    ("The settling time is shorter compared to the un", False),
    ("Overshoot improves but 稳定时间 also changes.", False),
    ("Settling is faster, indicating a more鲁", False),
    ("}", False),
    ("The step response...", False),
])
def test_complete_english_explanation(text, readable):
    assert complete_english_rationale(text) is readable


@pytest.mark.parametrize("result", [
    {"kp": 4.5, "ki": .09, "rationale": "Out of range"},
    {"kp": True, "ki": .09, "rationale": "Boolean"},
    {"kp": .045, "ki": .09, "rationale": "Unexpected field", "filename": "controller.m"},
    {"kp": .05, "ki": .10, "rationale": "Unchanged gains"},
])
def test_malformed_proposals_are_rejected(result):
    class Provider:
        def propose_pi_gains(self, *args):
            return result

    with pytest.raises(ModelFailure, match="invalid_gain_proposal"):
        propose_gains(Provider(), mode="local", model="qwen3:4b", trace=[], **REQUEST)


def test_demo_proposal_has_deterministic_parameters():
    proposal = propose_gains(None, mode="demo", model=None, trace=[], **REQUEST)
    assert proposal.keys() == {"kp", "ki", "rationale"}
    assert (proposal["kp"], proposal["ki"]) == (.045, .09)
