"""Evidence pack exporter: summary.json, EVIDENCE.md, timings, LLM usage, per-task logs."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path

from .schemas import (
    CLICK_SHA, MutationReport, Plan, ProfileReport, StageTiming, ValidationReport, load_json, write_lf,
)


@contextmanager
def timed(evidence: Path, stage: str, task_id: str | None = None):
    t0 = time.monotonic()
    try:
        yield
    finally:
        rec = StageTiming(stage=stage, task_id=task_id, seconds=round(time.monotonic() - t0, 2))
        evidence.mkdir(parents=True, exist_ok=True)
        with open(evidence / "timings.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(rec.model_dump_json() + "\n")


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def export(root: Path) -> dict:
    artifacts, evidence, tasks = root / "artifacts", root / "evidence", root / "tasks"
    profile = load_json(ProfileReport, artifacts / "profile.json") if (artifacts / "profile.json").exists() else None
    plan = load_json(Plan, artifacts / "plan.json") if (artifacts / "plan.json").exists() else None
    llm = _jsonl(evidence / "llm_calls.jsonl")
    timings = _jsonl(evidence / "timings.jsonl")

    rows = []
    for tdir in sorted(p for p in tasks.iterdir() if p.is_dir()) if tasks.exists() else []:
        tid = tdir.name
        val = evidence / tid / "validation.json"
        mut = evidence / tid / "mutation.json"
        v = load_json(ValidationReport, val) if val.exists() else None
        m = load_json(MutationReport, mut) if mut.exists() else None
        last = v.attempts[-1] if v else None
        cand = artifacts / "candidates" / tid / "candidate.json"
        axis = json.loads(cand.read_text())["spec"]["axis"] if cand.exists() else ""
        spec = json.loads((tdir / "tests" / "spec.json").read_text()) if (tdir / "tests" / "spec.json").exists() else {}
        rows.append({
            "task_id": tid, "axis": axis,
            "f2p": len(spec.get("fail_to_pass", [])), "p2p": len(spec.get("pass_to_pass", [])),
            "nop_reward": last.nop_reward if last else None, "oracle_reward": last.oracle_reward if last else None,
            "validation_passed": bool(v and v.passed), "validation_runner": last.runner if last else None,
            "repair_iterations": (len(v.attempts) - 1) if v else None,
            "mutants_killed": m.killed if m else None, "mutants_evaluated": m.evaluated if m else None,
            "kill_rate": m.kill_rate if m else None, "mutation_passed": bool(m and m.passed),
            "mutation_runner": m.runner if m else None,
        })

    stage_totals: dict[str, float] = {}
    for t in timings:
        stage_totals[t["stage"]] = round(stage_totals.get(t["stage"], 0.0) + t["seconds"], 2)
    summary = {
        "base_commit": CLICK_SHA,
        "profile": None if not profile else {
            "deterministic": profile.deterministic, "p2p_universe": len(profile.p2p_universe),
            "flaky": len(profile.flaky_tests), "commit_ok": profile.commit_ok,
            "tag_peels_to_sha": profile.tag_peels_to_sha},
        "plan": None if not plan else {"proposed": len(plan.proposals), "passed_novelty": sum(v.passed for v in plan.verdicts),
                                       "selected": plan.selected, "main_head": plan.main_head, "rounds": plan.rounds},
        "tasks": rows,
        "certified": [r["task_id"] for r in rows if r["validation_passed"] and r["mutation_passed"]
                      and r["validation_runner"] == "harbor" and r["mutation_runner"] == "harbor"],
        "llm": {"calls": len(llm), "prompt_tokens": sum(c.get("prompt_tokens") or 0 for c in llm),
                "completion_tokens": sum(c.get("completion_tokens") or 0 for c in llm),
                "latency_s": round(sum(c.get("latency_s") or 0 for c in llm), 1),
                "failed_calls": sum(1 for c in llm if not c.get("ok"))},
        "stage_seconds": stage_totals,
    }
    write_lf(evidence / "summary.json", json.dumps(summary, indent=2) + "\n")

    md = ["# ForgeBench evidence", "", f"Base: pallets/click `{CLICK_SHA}` (8.5.1).", ""]
    if profile:
        md += ["## Stage 1 - profile", f"- 3x pytest determinism: **{'identical' if profile.deterministic else 'FLAKY'}**, "
               f"{len(profile.p2p_universe)} deterministic passing tests, {len(profile.flaky_tests)} flaky excluded",
               f"- HEAD == pinned SHA: {profile.commit_ok}; tag 8.5.1 peels to SHA: {profile.tag_peels_to_sha}", ""]
    if plan:
        md += ["## Stage 2 - plan", f"- {len(plan.proposals)} proposals, {sum(v.passed for v in plan.verdicts)} passed the novelty gate "
               f"(origin/main @ `{plan.main_head}`), selected: {', '.join(plan.selected)}", ""]
    md += ["## Tasks", "", "| task | axis | f2p | p2p | nop | oracle | repairs | mutants killed | runner (val/mut) |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['task_id']} | {r['axis']} | {r['f2p']} | {r['p2p']} | {r['nop_reward']} | {r['oracle_reward']} | "
                  f"{r['repair_iterations']} | {r['mutants_killed']}/{r['mutants_evaluated']} | "
                  f"{r['validation_runner']}/{r['mutation_runner']} |")
    md += ["", f"Harbor-certified (docker nop=0.0, oracle=1.0, kill-rate >= 2/3): **{len(summary['certified'])}**", "",
           "## LLM usage", f"- calls: {summary['llm']['calls']} (failed/retried: {summary['llm']['failed_calls']}), "
           f"tokens in/out: {summary['llm']['prompt_tokens']}/{summary['llm']['completion_tokens']}, "
           f"latency: {summary['llm']['latency_s']}s", "", "## Stage wall-clock (s)"]
    md += [f"- {k}: {v}" for k, v in stage_totals.items()]
    write_lf(evidence / "EVIDENCE.md", "\n".join(md) + "\n")
    return summary
