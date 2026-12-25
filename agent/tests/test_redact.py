import json
from pathlib import Path

from skynet_agent.redact import SecretDetector, redact_text


def test_secret_policy_matches_shared_cases() -> None:
    fixture = Path(__file__).resolve().parents[2] / "proto/fixtures/secret-policy.json"
    cases = json.loads(fixture.read_text())
    detector = SecretDetector()
    for text in cases["allow"]:
        assert detector.classify(text) == "allow", text
        assert redact_text(text) == text
    for text in cases["deny"]:
        assert detector.classify(text) == "deny", text
        assert "<redacted-secret>" in redact_text(text)
    for classification in ("allow", "handoff"):
        for target in cases[f"{classification}_targets"]:
            assert detector.classify("ordinary text", target=target) == classification, target
