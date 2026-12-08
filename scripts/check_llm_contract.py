"""Run synthetic v2 contracts with fake responses and deny Python socket networking."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import socket
from unittest.mock import patch

from llm_contract import State, request_from_dict, run

ROOT = Path(__file__).resolve().parents[1]


class FakeProvider:
    def __init__(self, response, before_return=None):
        self.response = response
        self.before_return = before_return
        self.calls = 0
        self.payload = None

    def __call__(self, payload):
        self.calls += 1
        self.payload = payload
        if self.before_return:
            self.before_return()
        return self.response if isinstance(self.response, str) else json.dumps(self.response, ensure_ascii=False)


def exercise(case):
    request = request_from_dict(case["request"])
    state = [State(request.session_id, request.config_revision, request.context_revision)]

    def change():
        state[0] = replace(state[0], **case.get("state_after_call", {}))

    fake = FakeProvider(case["response"], change)
    outcome = run(request, fake, lambda: state[0])
    return outcome, fake


def check_cases(cases):
    results = []
    network_attempts = []

    def deny(*args, **kwargs):
        network_attempts.append("blocked")
        raise AssertionError("Network disabled for contract evaluation")

    with patch.object(socket.socket, "connect", deny), patch.object(socket.socket, "connect_ex", deny), patch.object(socket, "create_connection", deny):
        for case in cases:
            outcome, fake = exercise(case)
            ok = (outcome.status == case["expected_status"] and fake.calls == case["expected_calls"]
                  and (not case.get("expected_reason") or case["expected_reason"] in outcome.reasons)
                  and (outcome.card is None if outcome.status != "draft" else outcome.card["review_required"] is True))
            results.append({"id": case["id"], "status": "PASS" if ok else "FAIL",
                            "outcome": asdict(outcome), "provider_calls": fake.calls,
                            "description": case["description"]})
    return {"status": "PASS" if all(r["status"] == "PASS" for r in results) and not network_attempts else "FAIL",
            "case_count": len(cases), "network_attempts": len(network_attempts),
            "provider_calls": sum(r["provider_calls"] for r in results),
            "outcome_counts": dict(Counter(r["outcome"]["status"] for r in results)), "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    path = ROOT / "tests/fixtures/synthetic/llm-contract-v2-cases.json"
    fixture = json.loads(path.read_text(encoding="utf-8"))
    if fixture["synthetic"] is not True or fixture["contains_user_data"] is not False:
        raise ValueError("Synthetic data only")
    cases = fixture["cases"]
    if len(cases) != 40 or len({c["id"] for c in cases}) != 40:
        raise ValueError("Expected 40 unique contract scenarios")
    report = check_cases(cases)
    report.update({"contract_version": 2, "fixture_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                   "implementation_sha256": hashlib.sha256((ROOT / "scripts/llm_contract.py").read_bytes()).hexdigest(),
                   "provider": "fake", "model_inference": "NOT_RUN", "cloud_calls": 0,
                   "semantic_difficulty_verified": False, "product_integration": "NOT_IMPLEMENTED"})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, ensure_ascii=False, indent=2))
    for item in report["cases"]:
        if item["status"] != "PASS":
            print(item)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
