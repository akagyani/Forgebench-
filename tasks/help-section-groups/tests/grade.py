"""Reward from a pytest-json-report file. Usage: grade.py REPORT SPEC -> prints one float."""
import json
import sys


def compute_reward(report: dict | None, f2p: list[str], p2p: list[str]) -> float:
    """Reward contract (single source of truth; copied verbatim into tests/grade.py).

    0.0 if the report is unusable or ANY pass_to_pass test is not 'passed';
    1.0 if every fail_to_pass test passed; else passed_f2p / total_f2p.
    """
    if not report or not isinstance(report.get("tests"), list) or not f2p:
        return 0.0
    outcome = {t.get("nodeid"): t.get("outcome") for t in report["tests"]}
    for nodeid in p2p:
        if outcome.get(nodeid) != "passed":
            return 0.0
    passed = sum(1 for nodeid in f2p if outcome.get(nodeid) == "passed")
    if passed == len(f2p):
        return 1.0
    return passed / len(f2p)


def main() -> None:
    try:
        report = json.load(open(sys.argv[1], encoding="utf-8"))
        spec = json.load(open(sys.argv[2], encoding="utf-8"))
        reward = compute_reward(report, spec["fail_to_pass"], spec["pass_to_pass"])
    except Exception:
        reward = 0.0
    print(repr(float(reward)))


if __name__ == "__main__":
    main()
