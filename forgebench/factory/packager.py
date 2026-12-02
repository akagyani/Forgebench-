"""Stage 5 - build a Harbor 0.25 task folder from a certified candidate.

tasks/<id>/
  task.toml            validated with Harbor's own TaskConfig model before writing
  instruction.md
  environment/Dockerfile   self-contained: clones pallets/click and checks out the pinned SHA
  solution/solve.sh        `git apply` of the git-diff-generated patch (heredoc)
  tests/test.sh            trap-on-EXIT reward writer (the reward trap contract)
  tests/grade.py           stdlib-only reward computation (same source as schemas.compute_reward)
  tests/spec.json          fail_to_pass / pass_to_pass node ids
  tests/<test_module>.py   feature tests, copied into /app/tests at verify time

Verifier mode is `shared`: tests run in the agent's own container, where the modified repo
lives, so Click's conftest.py fixtures (`runner`, ...) resolve exactly as in the repo's CI.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import tomli_w

from .schemas import (
    APP_DIR, CLICK_REPO_URL, CLICK_SHA, CLICK_TAG, COMPUTE_REWARD_SOURCE, HARBOR_SCHEMA_VERSION,
    PYTEST_FLAGS, PYTEST_JSON_REPORT_VERSION, PYTEST_VERSION, PYTHON_IMAGE, Candidate, write_lf,
)

PATCH_DELIM = "FORGEBENCH_PATCH_EOF"


def dockerfile() -> str:
    return f"""FROM {PYTHON_IMAGE}

RUN apt-get update \\
 && apt-get install -y --no-install-recommends git ca-certificates \\
 && rm -rf /var/lib/apt/lists/*

# Self-contained build: no local-only base images. The checkout is pinned to the exact commit
# (tag {CLICK_TAG}) and verified, so a clean-room rebuild on any machine yields identical sources.
RUN git clone {CLICK_REPO_URL} {APP_DIR} \\
 && git -C {APP_DIR} checkout --quiet {CLICK_SHA} \\
 && test "$(git -C {APP_DIR} rev-parse HEAD)" = "{CLICK_SHA}"

RUN pip install --no-cache-dir pytest=={PYTEST_VERSION} pytest-json-report=={PYTEST_JSON_REPORT_VERSION} \\
 && pip install --no-cache-dir -e {APP_DIR}

WORKDIR {APP_DIR}
"""


def solve_sh(patch: str) -> str:
    if PATCH_DELIM in patch:
        raise ValueError("patch contains the heredoc delimiter")
    if not patch.endswith("\n"):
        patch += "\n"
    return f"""#!/bin/bash
# Reference solution: the git-diff patch produced from a verified edit set (never a raw LLM diff).
set -euo pipefail
cd {APP_DIR}
git apply --whitespace=nowarn - <<'{PATCH_DELIM}'
{patch}{PATCH_DELIM}
echo "solution applied"
"""


def render_test_sh(test_module: str) -> str:
    flags = " ".join(PYTEST_FLAGS)
    return f"""#!/bin/bash
# ForgeBench verifier (Harbor 0.25, shared mode).
# Reward contract - /logs/verifier/reward.txt ALWAYS receives exactly one float:
#   0.0  if any pass_to_pass test fails, or on any crash / missing report
#   1.0  if every pass_to_pass and fail_to_pass test passes
#   else passed_f2p / total_f2p
set -u
LOG_DIR=/logs/verifier
REWARD="0.0"
mkdir -p "$LOG_DIR"

finalize() {{
  if ! [[ "$REWARD" =~ ^(0|1)(\\.[0-9]+)?$ ]]; then REWARD="0.0"; fi
  printf '%s\\n' "$REWARD" > "$LOG_DIR/reward.txt"
}}
trap finalize EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

cd {APP_DIR} || exit 1

# Anti-tamper: restore the pinned test tree, then add the feature tests next to Click's
# conftest.py so the `runner` fixture resolves. Pinned SHA, not HEAD, so commits can't evade it.
git checkout --quiet {CLICK_SHA} -- tests || exit 1
git clean -fdq -- tests
cp /tests/{test_module}.py tests/{test_module}.py

python -m pytest {flags} -q --no-header \\
  --json-report --json-report-file="$LOG_DIR/report.json" tests \\
  > "$LOG_DIR/pytest-stdout.txt" 2>&1
echo "pytest exit code: $?" >> "$LOG_DIR/pytest-stdout.txt"

RESULT="$(python /tests/grade.py "$LOG_DIR/report.json" /tests/spec.json)" && REWARD="$RESULT"
exit 0
"""


def grade_py() -> str:
    return f'''"""Reward from a pytest-json-report file. Usage: grade.py REPORT SPEC -> prints one float."""
import json
import sys


{COMPUTE_REWARD_SOURCE}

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
'''


def task_toml(cand: Candidate, difficulty: str = "medium") -> str:
    spec = cand.spec
    cfg = {
        "schema_version": HARBOR_SCHEMA_VERSION,
        "task": {
            "name": f"forgebench/{cand.task_id}",
            "version": "1.0.0",
            "description": spec.title,
            "keywords": ["click", "feature-development", spec.axis],
        },
        "metadata": {
            "difficulty": difficulty,
            "category": "feature-development",
            "axis": spec.axis,
            "source_repo": CLICK_REPO_URL,
            "base_commit": CLICK_SHA,
            "base_tag": CLICK_TAG,
            "fail_to_pass_count": len(cand.f2p),
            "pass_to_pass_count": len(cand.p2p),
        },
        "verifier": {"timeout_sec": 900.0, "environment_mode": "shared"},
        "agent": {"timeout_sec": 1800.0},
        "environment": {"build_timeout_sec": 900.0, "os": "linux", "cpus": 2, "memory_mb": 4096},
    }
    try:  # validate with Harbor's own schema so a malformed task.toml never reaches disk
        from harbor.models.task.config import TaskConfig
        TaskConfig.model_validate(cfg)
    except ImportError:  # harbor not installed: skip validation, `harbor lint` still gates later
        pass
    return tomli_w.dumps(cfg)


def build_task(cand: Candidate, tasks_dir: Path) -> Path:
    root = tasks_dir / cand.task_id
    if root.exists():
        shutil.rmtree(root)
    write_lf(root / "task.toml", task_toml(cand))
    write_lf(root / "instruction.md", cand.spec.instruction_md)
    write_lf(root / "README.md", f"# {cand.spec.title}\n\nAxis: `{cand.spec.axis}`. Base: pallets/click `{CLICK_TAG}` (`{CLICK_SHA}`).\n"
                                  "Generated and certified by ForgeBench; see `evidence/` for validation and mutation reports.\n")
    write_lf(root / "environment" / "Dockerfile", dockerfile())
    write_lf(root / "solution" / "solve.sh", solve_sh(cand.patch), executable=True)
    write_lf(root / "tests" / "test.sh", render_test_sh(cand.test_module), executable=True)
    write_lf(root / "tests" / "grade.py", grade_py())
    write_lf(root / "tests" / "spec.json", json.dumps(
        {"fail_to_pass": cand.f2p, "pass_to_pass": cand.p2p}, indent=1) + "\n")
    write_lf(root / "tests" / f"{cand.test_module}.py", cand.edit_set.test_content)
    assert_lf_only(root)
    return root


def assert_lf_only(root: Path) -> None:
    for p in root.rglob("*"):
        if p.is_file() and b"\r" in p.read_bytes():
            raise ValueError(f"CR character found in {p}")


def with_solution(task_dir: Path, patch: str, dest: Path) -> Path:
    """Copy of a task whose solution/solve.sh applies a different patch (used by the mutator)."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(task_dir, dest)
    write_lf(dest / "solution" / "solve.sh", solve_sh(patch), executable=True)
    return dest
