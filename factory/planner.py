"""Stage 2 - 5-axis feature planner with a deterministic novelty gate.

The LLM proposes additive features (>= 2 per axis). Every proposal then has to pass checks
against ground truth that no model can talk its way around:

  symbol_collision   new public names must not already exist in the pinned tree; `modify`
                     targets must exist
  git_history        `git log --all -S<name>` must find nothing for new names (they were
                     never in any ref, so they cannot be memorised from history)
  upstream_main      nothing named like the proposal may exist on origin/main after the pin
                     (HEAD..origin/main pickaxe + tree grep) - post-pin upstream features are
                     the likeliest to be in a model's training data
  changelog          CHANGES.md must not already describe it
  shape              additive, <=400 LOC, files under src/click, >=3 behaviours
"""
from __future__ import annotations

import re
from pathlib import Path

from .llm import complete_json
from .schemas import (
    AXES, AXIS_DESCRIPTIONS, CLICK_SHA, FeatureProposal, GateCheck, NoveltyVerdict, Plan,
    ProfileReport, dump_json, run,
)
from pydantic import BaseModel, Field


class _Proposals(BaseModel):
    proposals: list[FeatureProposal] = Field(min_length=1)


PLAN_SYSTEM = """You are a senior maintainer of the Python CLI library Click designing benchmark \
tasks for coding agents. Propose NEW, additive, backward-compatible features for Click 8.5.1.

Hard requirements for every proposal:
- Genuinely new: do NOT propose anything Click already has, has discussed upstream, or added \
after 8.5.1. Prefer small, original, coherent additions over famous feature requests.
- Behaviourally testable through the public API only (CliRunner, direct calls). Deterministic: no \
time, randomness, network, terminal size or platform dependence.
- Implementable in 20-150 lines in 1-3 files under src/click/. No new dependencies.
- Not trivially guessable: it must require reading how existing Click code works (parameter \
processing, context resolution, formatting, type conversion...).
- `public_api` lists EVERY name a test may import or call, with a def-style signature. \
`change: add` = brand-new symbol (it must not exist yet); `change: modify` = existing symbol that \
gains new optional/keyword-only behaviour (it must exist, old calls must keep working).
- `behaviors`: >= 3 concrete observable behaviours INCLUDING at least one error/edge case with \
exact observable outcome (exception type, exit code, or output). Exact message text is allowed \
only if you spell it out in the behaviour so the task statement can specify it.
- `novelty_keywords`: 2-5 distinctive lowercase words/phrases describing the feature.
- `id`: kebab-case slug, unique, <= 40 chars.
Axes (give at least 2 proposals for each so a selection is possible):
""" + "\n".join(f"- {a}: {d}" for a, d in AXIS_DESCRIPTIONS.items())


# ------------------------------------------------------------------ git helpers
def _git(repo: Path, *args: str) -> str:
    return run(["git", *args], cwd=repo).stdout


def main_ref(repo: Path) -> tuple[str | None, bool]:
    """Return (sha of origin/main, checked). Tries a fetch if the ref is absent."""
    for attempt in range(2):
        p = run(["git", "rev-parse", "--verify", "-q", "origin/main^{commit}"], cwd=repo)
        if p.returncode == 0:
            return p.stdout.strip(), True
        if attempt == 0:
            run(["git", "fetch", "-q", "origin", "main"], cwd=repo, timeout=300)
    return None, False


def _pickaxe(repo: Path, needle: str, rev_range: list[str]) -> list[str]:
    out = _git(repo, "log", "--format=%h %s", "-S" + needle, *rev_range, "--", "src", "docs", "CHANGES.md")
    return [l for l in out.splitlines() if l.strip()]


def _is_identifier(s: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s))


def novelty_gate(repo: Path, profile: ProfileReport, prop: FeatureProposal,
                 main_sha: str | None, main_checked: bool) -> NoveltyVerdict:
    checks: list[GateCheck] = []
    existing = {f"{m}.{s.qualname}" for m, syms in profile.symbol_map.items() for s in syms}

    # 1. symbol_collision
    bad = []
    for api in prop.public_api:
        exists = api.path in existing
        if api.change == "add" and exists:
            bad.append(f"{api.path} already exists")
        if api.change == "modify" and not exists:
            bad.append(f"{api.path} does not exist (cannot modify)")
    checks.append(GateCheck(name="symbol_collision", passed=not bad, detail="; ".join(bad)))

    new_names = sorted({a.attr for a in prop.public_api if a.change == "add"})

    # 2. git_history over every ref (includes origin/main, tags, branches)
    hits = {n: _pickaxe(repo, n, ["--all"]) for n in new_names if _is_identifier(n)}
    hist_bad = {n: h[:2] for n, h in hits.items() if h}
    checks.append(GateCheck(name="git_history", passed=not hist_bad,
                            detail="; ".join(f"{n}: {h}" for n, h in hist_bad.items())))

    # 3. upstream_main: commits after the pin, and the main tree itself
    if not main_checked or main_sha is None:
        checks.append(GateCheck(name="upstream_main", passed=False,
                                detail="origin/main unavailable; failing closed (fetch it or pass --allow-no-main)"))
    else:
        problems = []
        for n in new_names:
            if _is_identifier(n):
                post = _pickaxe(repo, n, [f"{CLICK_SHA}..{main_sha}"])
                if post:
                    problems.append(f"{n} touched after pin: {post[0]}")
                tree = run(["git", "grep", "-n", "-w", "-q", n, main_sha, "--", "src"], cwd=repo)
                if tree.returncode == 0:
                    problems.append(f"{n} present in origin/main tree")
        for kw in prop.novelty_keywords:
            msgs = _git(repo, "log", "-i", "-F", f"--grep={kw}", "--format=%h %s", f"{CLICK_SHA}..{main_sha}")
            if msgs.strip():
                problems.append(f"keyword '{kw}' matches post-pin commit: {msgs.splitlines()[0]}")
        checks.append(GateCheck(name="upstream_main", passed=not problems, detail="; ".join(problems)))

    # 4. changelog
    changes = (repo / "CHANGES.md").read_text(encoding="utf-8", errors="replace").lower()
    cl = [n for n in new_names if n.lower() in changes]
    cl += [k for k in prop.novelty_keywords if len(k.split()) >= 2 and k.lower() in changes]
    checks.append(GateCheck(name="changelog", passed=not cl, detail=", ".join(cl)))

    # 5. shape
    shape = []
    for f in prop.target_files:
        if not f.startswith("src/click/") or not f.endswith(".py") or not (repo / f).exists():
            shape.append(f"bad target file {f}")
    if len(prop.behaviors) < 3:
        shape.append("fewer than 3 behaviours")
    checks.append(GateCheck(name="shape", passed=not shape, detail="; ".join(shape)))

    return NoveltyVerdict(proposal_id=prop.id, passed=all(c.passed for c in checks), checks=checks)


# ------------------------------------------------------------------ orchestration
def _profile_digest(profile: ProfileReport, per_module: int = 40) -> str:
    lines = []
    for mod, syms in profile.symbol_map.items():
        pub = [s for s in syms if s.public and s.kind != "constant"]
        if not pub:
            continue
        lines.append(f"## {mod}")
        for s in pub[:per_module]:
            lines.append(f"- {s.kind} {s.qualname}{s.signature}")
    return "\n".join(lines)


def select(proposals: list[FeatureProposal], verdicts: list[NoveltyVerdict]) -> list[str]:
    ok = {v.proposal_id for v in verdicts if v.passed}
    chosen: list[str] = []
    used_names: set[str] = set()
    for axis in AXES:
        for p in proposals:
            names = {a.path for a in p.public_api}
            if p.axis == axis and p.id in ok and not (names & used_names):
                chosen.append(p.id)
                used_names |= names
                break
    return chosen


def plan(repo: Path, profile: ProfileReport, artifacts: Path, max_rounds: int = 3,
         allow_no_main: bool = False) -> Plan:
    repo = repo.resolve()
    main_sha, checked = main_ref(repo)
    if not checked and allow_no_main:
        checked, main_sha = True, None
    digest = _profile_digest(profile)
    proposals: list[FeatureProposal] = []
    verdicts: list[NoveltyVerdict] = []
    rejected: list[str] = []
    seen_ids: set[str] = set()
    rounds = 0
    while rounds < max_rounds:
        rounds += 1
        covered = {p.axis for p in proposals if any(v.passed and v.proposal_id == p.id for v in verdicts)}
        missing = [a for a in AXES if a not in covered]
        user = (
            f"Click 8.5.1 public API map:\n{digest}\n\n"
            f"Existing exports in `click`: {', '.join(profile.exports)}\n\n"
            f"Produce 2 proposals for each of these axes: {', '.join(missing)}.\n"
            + ("These were REJECTED by the novelty gate, avoid them and similar ideas:\n- " + "\n- ".join(rejected) + "\n"
               if rejected else "")
            + (f"Do not reuse ids: {', '.join(sorted(seen_ids))}\n" if seen_ids else "")
        )
        batch = complete_json(PLAN_SYSTEM, user, _Proposals, stage="plan").proposals
        for p in batch:
            if p.id in seen_ids:
                continue
            seen_ids.add(p.id)
            v = novelty_gate(repo, profile, p, main_sha, checked)
            proposals.append(p)
            verdicts.append(v)
            if not v.passed:
                rejected.append(f"{p.title}: " + "; ".join(f"{c.name}: {c.detail}" for c in v.checks if not c.passed))
        if len(select(proposals, verdicts)) == len(AXES):
            break
    selected = select(proposals, verdicts)
    result = Plan(base_sha=CLICK_SHA, main_head=main_sha, main_checked=checked, proposals=proposals,
                  verdicts=verdicts, selected=selected, rounds=rounds)
    dump_json(result, artifacts / "plan.json")
    if len(selected) < len(AXES):
        raise SystemExit(f"planner covered only {len(selected)}/{len(AXES)} axes after {rounds} rounds; see plan.json")
    return result
