"""Stage 6 - validate packaged tasks with Harbor and self-heal (<= 3 iterations).

Per iteration:  `harbor lint`  ->  nop agent must score 0.0  ->  oracle agent must score 1.0.
If any step fails, the failure digest (lint findings / verifier stdout tail / exception text)
is handed to `synthesizer.repair`, the task is re-packaged and the loop repeats.

Runners: ``harbor`` (real Docker trials, the only mode counted as certification) and
``local`` (same patch + same reward function in a sandbox clone; used when no Docker daemon
is reachable and always labelled as such in the evidence).
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from .packager import build_task
from .schemas import (
    Candidate, ProfileReport, ValidationAttempt, ValidationReport, compute_reward, dump_json, run,
)
from .synthesizer import apply_patch, make_sandbox, repair, run_suite

# Shared verifier mode is deliberate (tests must run where the modified repo lives).
LINT_IGNORE = ["shared-verifier"]


def docker_available() -> bool:
    return run(["docker", "info"], timeout=20).returncode == 0


def lint_task(task_dir: Path) -> tuple[bool, list[str]]:
    cmd = ["harbor", "lint", "--json", str(task_dir)]
    for r in LINT_IGNORE:
        cmd += ["--ignore", r]
    p = run(cmd, timeout=120)
    findings: list[str] = []
    try:
        data = json.loads(p.stdout)
        for f in data if isinstance(data, list) else data.get("findings", []):
            findings.append(f"{f.get('rule', '?')}: {f.get('message', f)}")
    except json.JSONDecodeError:
        if p.returncode != 0:
            findings.append((p.stdout + p.stderr).strip()[-800:])
    return (p.returncode == 0 and not findings), findings


def _find_rewards(jobs_dir: Path) -> list[Path]:
    return sorted(jobs_dir.rglob("verifier/reward.txt"))


def harbor_trial(task_dir: Path, agent: str, jobs_root: Path, name: str, timeout: int = 3000) -> tuple[float | None, str]:
    """Run one Harbor trial; return (reward, digest-text)."""
    jobs = jobs_root / name
    if jobs.exists():
        shutil.rmtree(jobs)
    p = run(["harbor", "run", "-p", str(task_dir), "-a", agent, "-e", "docker", "-o", str(jobs_root),
             "--job-name", name, "-y", "-q"], timeout=timeout)
    rewards = _find_rewards(jobs)
    digest = (p.stdout[-1500:] + "\n" + p.stderr[-1500:]) if not rewards else ""
    if not rewards:
        return None, digest
    reward = float(rewards[0].read_text().strip())
    out = rewards[0].parent / "pytest-stdout.txt"
    if reward != (0.0 if agent == "nop" else 1.0) and out.exists():
        digest = out.read_text(errors="replace")[-3000:]
    return reward, digest


def local_trial(cand: Candidate, agent: str, profile: ProfileReport, repo: Path, artifacts: Path, py: Path) -> tuple[float, str]:
    tree = make_sandbox(repo, artifacts / "sandbox" / f"{cand.task_id}-local-{agent}")
    try:
        if agent == "oracle":
            apply_patch(tree, cand.patch)
        report = run_suite(py, tree, cand.test_module, cand.edit_set.test_content,
                           artifacts / "candidates" / cand.task_id / "runs" / f"local-{agent}.json")
        reward = compute_reward(report, cand.f2p, cand.p2p)
        bad = [t["nodeid"] for t in report["tests"] if t["outcome"] != "passed" and t["nodeid"] in set(cand.f2p + cand.p2p)]
        return reward, f"failing: {bad[:10]}" if (reward != (0.0 if agent == "nop" else 1.0)) else ""
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def validate(cand: Candidate, profile: ProfileReport, repo: Path, artifacts: Path, tasks_dir: Path,
             evidence: Path, py: Path, max_iter: int = 3, runner: str = "auto") -> tuple[Candidate, ValidationReport]:
    if runner == "auto":
        runner = "harbor" if docker_available() else "local"
    attempts: list[ValidationAttempt] = []
    jobs_root = evidence / "jobs" / cand.task_id
    for it in range(1, max_iter + 1):
        task_dir = build_task(cand, tasks_dir)
        lint_ok, findings = lint_task(task_dir)
        nop = oracle = None
        digest = ""
        if lint_ok:
            if runner == "harbor":
                nop, d1 = harbor_trial(task_dir, "nop", jobs_root, f"{cand.task_id}-nop-{it}")
                oracle, d2 = harbor_trial(task_dir, "oracle", jobs_root, f"{cand.task_id}-oracle-{it}")
            else:
                nop, d1 = local_trial(cand, "nop", profile, repo, artifacts, py)
                oracle, d2 = local_trial(cand, "oracle", profile, repo, artifacts, py)
            digest = "\n".join(x for x in (f"nop: {d1}" if d1 else "", f"oracle: {d2}" if d2 else "") if x)
        else:
            digest = "harbor lint findings:\n" + "\n".join(findings)
        ok = lint_ok and nop == 0.0 and oracle == 1.0
        att = ValidationAttempt(iteration=it, lint_passed=lint_ok, lint_findings=findings, nop_reward=nop,
                                oracle_reward=oracle, passed=ok, runner=runner, failure_digest=digest[:4000])
        attempts.append(att)
        if ok:
            break
        if it < max_iter:
            summary = f"nop_reward={nop} (want 0.0), oracle_reward={oracle} (want 1.0)\n{digest}"
            cand = repair(cand, summary, profile, repo, artifacts, py)
            att.repaired_with = f"synthesizer.repair -> attempt {cand.attempts}"
    report = ValidationReport(task_id=cand.task_id, passed=attempts[-1].passed, attempts=attempts)
    dump_json(report, evidence / cand.task_id / "validation.json")
    return cand, report
