"""CLI entrypoint orchestrating stages 1-7 (`forgebench <command>`)."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import llm
from .schemas import (
    CLICK_REPO_URL, CLICK_SHA, Candidate, Plan, ProfileReport, TaskSpec, load_json, run,
)


def _paths(a: argparse.Namespace) -> dict[str, Path]:
    root = Path(a.root).resolve()
    llm.set_log_dir(root / "evidence")
    return {"root": root, "artifacts": root / "artifacts", "tasks": root / "tasks", "evidence": root / "evidence",
            "repo": Path(a.repo).resolve()}


def _py(p: dict[str, Path]) -> Path:
    from .profiler import ensure_venv
    return ensure_venv(p["repo"], p["artifacts"] / "venv")


def _profile(p: dict[str, Path]) -> ProfileReport:
    return load_json(ProfileReport, p["artifacts"] / "profile.json")


def _plan(p: dict[str, Path]) -> Plan:
    return load_json(Plan, p["artifacts"] / "plan.json")


def _cand(p: dict[str, Path], tid: str) -> Candidate:
    return load_json(Candidate, p["artifacts"] / "candidates" / tid / "candidate.json")


def _ids(a: argparse.Namespace, p: dict[str, Path]) -> list[str]:
    return [a.task] if getattr(a, "task", None) else _plan(p).selected


# ------------------------------------------------------------------ commands
def cmd_init_repo(a: argparse.Namespace) -> None:
    repo = Path(a.repo)
    if not repo.exists():
        run(["git", "clone", CLICK_REPO_URL, str(repo)], check=True, timeout=600)
    run(["git", "checkout", "-q", CLICK_SHA], cwd=repo, check=True)
    print(f"{repo} @ {CLICK_SHA}")


def cmd_profile(a: argparse.Namespace) -> None:
    from .profiler import profile
    from .reporter import timed
    p = _paths(a)
    with timed(p["evidence"], "1-profile"):
        r = profile(p["repo"], p["artifacts"], runs=a.runs)
    print(f"deterministic={r.deterministic} p2p={len(r.p2p_universe)} flaky={len(r.flaky_tests)}")


def cmd_plan(a: argparse.Namespace) -> None:
    from .planner import plan
    from .reporter import timed
    p = _paths(a)
    with timed(p["evidence"], "2-plan"):
        r = plan(p["repo"], _profile(p), p["artifacts"], allow_no_main=a.allow_no_main)
    print("selected:", ", ".join(r.selected))


def cmd_specify(a: argparse.Namespace) -> None:
    from .reporter import timed
    from .specifier import generate_spec
    p = _paths(a)
    plan, prof = _plan(p), _profile(p)
    by_id = {x.id: x for x in plan.proposals}
    for tid in _ids(a, p):
        with timed(p["evidence"], "3-specify", tid):
            generate_spec(by_id[tid], prof, p["artifacts"])
        print("spec ok:", tid)


def cmd_synthesize(a: argparse.Namespace) -> None:
    from .reporter import timed
    from .synthesizer import synthesize
    p = _paths(a)
    prof, py = _profile(p), _py(p)
    for tid in _ids(a, p):
        spec = load_json(TaskSpec, p["artifacts"] / "specs" / f"{tid}.json")
        with timed(p["evidence"], "4-synthesize", tid):
            c = synthesize(spec, prof, p["repo"], p["artifacts"], py, max_attempts=a.attempts)
        print(f"synthesized {tid}: attempts={c.attempts} f2p={len(c.f2p)}")


def cmd_package(a: argparse.Namespace) -> None:
    from .packager import build_task
    from .reporter import timed
    p = _paths(a)
    for tid in _ids(a, p):
        with timed(p["evidence"], "5-package", tid):
            print("packaged", build_task(_cand(p, tid), p["tasks"]))


def cmd_validate(a: argparse.Namespace) -> None:
    from .reporter import timed
    from .validator import validate
    p = _paths(a)
    prof, py = _profile(p), _py(p)
    for tid in _ids(a, p):
        with timed(p["evidence"], "6-validate", tid):
            _, rep = validate(_cand(p, tid), prof, p["repo"], p["artifacts"], p["tasks"], p["evidence"], py,
                              runner=a.runner)
        print(tid, "PASS" if rep.passed else "FAIL", f"({len(rep.attempts)} iteration(s), runner={rep.attempts[-1].runner})")


def cmd_mutate(a: argparse.Namespace) -> None:
    from .mutator import mutate
    from .reporter import timed
    p = _paths(a)
    prof, py = _profile(p), _py(p)
    for tid in _ids(a, p):
        with timed(p["evidence"], "7-mutate", tid):
            r = mutate(_cand(p, tid), prof, p["repo"], p["artifacts"], p["tasks"], p["evidence"], py,
                       n=a.mutants, runner=a.runner)
        print(tid, "PASS" if r.passed else "FAIL", f"killed {r.killed}/{r.evaluated} runner={r.runner}")


def cmd_report(a: argparse.Namespace) -> None:
    from .reporter import export
    s = export(_paths(a)["root"])
    print("certified:", s["certified"])


def cmd_run_all(a: argparse.Namespace) -> None:
    """Stages 1-7 end to end, with the mutation-strengthening round."""
    from .mutator import mutate
    from .packager import build_task
    from .planner import plan as do_plan
    from .profiler import profile as do_profile
    from .reporter import export, timed
    from .specifier import generate_spec
    from .synthesizer import repair, synthesize
    from .validator import validate

    p = _paths(a)
    ev, py = p["evidence"], None
    with timed(ev, "1-profile"):
        prof = do_profile(p["repo"], p["artifacts"], runs=3)
    if not prof.deterministic:
        print("warning: suite not deterministic; flaky tests are excluded from pass_to_pass", file=sys.stderr)
    py = _py(p)
    with timed(ev, "2-plan"):
        pl = do_plan(p["repo"], prof, p["artifacts"], allow_no_main=a.allow_no_main)
    by_id = {x.id: x for x in pl.proposals}
    for tid in pl.selected:
        print(f"== {tid}")
        try:
            with timed(ev, "3-specify", tid):
                spec = generate_spec(by_id[tid], prof, p["artifacts"])
            with timed(ev, "4-synthesize", tid):
                cand = synthesize(spec, prof, p["repo"], p["artifacts"], py)
            with timed(ev, "5-package", tid):
                build_task(cand, p["tasks"])
            with timed(ev, "6-validate", tid):
                cand, vrep = validate(cand, prof, p["repo"], p["artifacts"], p["tasks"], ev, py, runner=a.runner)
            for rnd in range(2):
                with timed(ev, "7-mutate", tid):
                    mrep = mutate(cand, prof, p["repo"], p["artifacts"], p["tasks"], ev, py, runner=a.runner)
                if mrep.passed or rnd == 1:
                    break
                survivors = [f"{r.file}:{r.line} `{r.original}` -> `{r.mutated}` ({r.operator}) survived" for r in mrep.results if not r.killed]
                cand = repair(cand, "Mutation gate failed (kill rate %.2f). Strengthen tests so these mutants of the "
                              "reference solution fail:\n- %s" % (mrep.kill_rate, "\n- ".join(survivors)), prof,
                              p["repo"], p["artifacts"], py)
                cand, vrep = validate(cand, prof, p["repo"], p["artifacts"], p["tasks"], ev, py, runner=a.runner)
            print(f"   validation={'PASS' if vrep.passed else 'FAIL'} mutation={'PASS' if mrep.passed else 'FAIL'}")
        except Exception as _task_err:
            print(f"   ERROR on {tid}: {_task_err}", file=sys.stderr)
            continue
    s = export(p["root"])
    print("certified:", s["certified"])


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="forgebench", description=__doc__)
    ap.add_argument("--root", default=".", help="project root containing artifacts/, tasks/, evidence/")
    ap.add_argument("--repo", default=os.environ.get("FORGEBENCH_CLICK_REPO", "click-base"),
                    help="local clone of pallets/click (checked out at the pinned SHA)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *, task=False, runner=False):
        sp = sub.add_parser(name)
        sp.set_defaults(fn=fn)
        if task:
            sp.add_argument("--task", help="one task id (default: all selected in plan.json)")
        if runner:
            sp.add_argument("--runner", choices=["auto", "harbor", "local"], default="auto")
        return sp

    add("init-repo", cmd_init_repo)
    add("profile", cmd_profile).add_argument("--runs", type=int, default=3)
    sp = add("plan", cmd_plan)
    sp.add_argument("--allow-no-main", action="store_true", help="do not fail closed if origin/main is unreachable")
    add("specify", cmd_specify, task=True)
    add("synthesize", cmd_synthesize, task=True).add_argument("--attempts", type=int, default=3)
    add("package", cmd_package, task=True)
    add("validate", cmd_validate, task=True, runner=True)
    add("mutate", cmd_mutate, task=True, runner=True).add_argument("--mutants", type=int, default=3)
    add("report", cmd_report)
    sp = add("run-all", cmd_run_all, runner=True)
    sp.add_argument("--allow-no-main", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> None:
    a = build_parser().parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
