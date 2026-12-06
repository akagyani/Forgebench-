"""Stage 4 - synthesize solution + tests from a task spec.

The LLM never writes a diff. It returns an `EditSet` (exact search/replace edits or whole
files + the test module). Those edits are applied to a throw-away clone of Click 8.5.1,
`git diff` produces the patch that becomes `solution/solve.sh`, and a chain of machine
gates decides whether the candidate lives:

  edits_apply -> compiles -> test_file_rules -> patch_applies (git apply --check on a fresh
  clone) -> nop (every feature test FAILS on the untouched tree) -> solution (all feature
  tests pass, whole pinned suite still green) -> api_conformance -> leak_lint (patch-aware)
  -> spec_audit (deterministic literal audit + independent LLM solver audit)
"""
from __future__ import annotations

import ast
import json
import re
import shutil
from pathlib import Path

from pydantic import BaseModel, Field

from .llm import complete_json
from .profiler import pytest_cmd
from .schemas import (
    CLICK_SHA, Candidate, EditOp, EditSet, GateResult, ProfileReport, PublicApi, SpecAudit,
    SpecAuditItem, TaskSpec, dump_json, run, task_module_name, write_lf,
)
from .specifier import lint_instruction, revise_spec

ALLOWED_SOURCE_PREFIXES = ("src/click/", "docs/")
FORBIDDEN_TEST_IMPORTS = {"random", "time", "socket", "requests", "urllib", "subprocess", "secrets", "uuid"}


class EditError(Exception):
    pass


# ------------------------------------------------------------------ sandbox + edits
def make_sandbox(repo: Path, dest: Path) -> Path:
    """Fresh clone of the pinned commit (never touches the original checkout)."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", "-q", "--no-checkout", str(repo), str(dest)], check=True, timeout=300)
    run(["git", "checkout", "-q", CLICK_SHA], cwd=dest, check=True)
    run(["git", "config", "core.autocrlf", "false"], cwd=dest)
    return dest


def _safe_path(root: Path, rel: str) -> Path:
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise EditError(f"path escapes sandbox: {rel}")
    if not rel.startswith(ALLOWED_SOURCE_PREFIXES):
        raise EditError(f"source edits are limited to {ALLOWED_SOURCE_PREFIXES}; got {rel}")
    return root / rel


def apply_edits(sandbox: Path, edits: list[EditOp]) -> None:
    for i, e in enumerate(edits):
        target = _safe_path(sandbox, e.path)
        if e.op == "full_file":
            write_lf(target, e.content or "")
            continue
        if not target.exists():
            raise EditError(f"edit {i}: {e.path} does not exist (use full_file to create files)")
        text = target.read_text(encoding="utf-8")
        n = text.count(e.search or "")
        if n == 0:
            fz = _fuzzy_replace(text, e.search or "", e.replace or "")
            if fz is not None:
                write_lf(target, fz)
                continue
        if n == 0:
            raise EditError(f"edit {i}: `search` not found verbatim in {e.path}: {(e.search or '')[:120]!r}")
        if n > 1:
            raise EditError(f"edit {i}: `search` matches {n} places in {e.path}; include more context")
        write_lf(target, text.replace(e.search or "", e.replace or "", 1))


def make_patch(sandbox: Path) -> str:
    run(["git", "add", "-A", "--", "src", "docs"], cwd=sandbox, check=True)
    patch = run(["git", "diff", "--cached", "--no-color", "--no-ext-diff", "-U3"],
                cwd=sandbox, check=True).stdout
    run(["git", "reset", "-q"], cwd=sandbox)
    if "\r" in patch:
        raise EditError("patch contains CR characters")
    return patch


def git_apply_check(repo: Path, patch: str, scratch: Path) -> tuple[bool, str]:
    fresh = make_sandbox(repo, scratch)
    p = run(["git", "apply", "--check", "-"], cwd=fresh, input_text=patch)
    shutil.rmtree(fresh, ignore_errors=True)
    return p.returncode == 0, (p.stderr or p.stdout).strip()[:1500]


def apply_patch(tree: Path, patch: str) -> None:
    run(["git", "apply", "--whitespace=nowarn", "-"], cwd=tree, input_text=patch, check=True)


def compile_changed(sandbox: Path) -> list[str]:
    errs = []
    files = run(["git", "diff", "--name-only"], cwd=sandbox).stdout.split() + \
        run(["git", "ls-files", "--others", "--exclude-standard"], cwd=sandbox).stdout.split()
    for f in files:
        if f.endswith(".py"):
            try:
                compile((sandbox / f).read_text(encoding="utf-8"), f, "exec")
            except SyntaxError as exc:
                errs.append(f"{f}:{exc.lineno}: {exc.msg}")
    return errs


# ------------------------------------------------------------------ test-file static rules
def list_test_functions(tree: ast.Module) -> list[str]:
    return [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]


def check_test_file(content: str, profile: ProfileReport, api: list[PublicApi]) -> list[str]:
    try:
        tree = ast.parse(content)
    except SyntaxError as exc:
        return [f"test file does not parse: {exc}"]
    problems: list[str] = []
    existing = {s.qualname.split(".")[-1] for syms in profile.symbol_map.values() for s in syms} | set(profile.exports)
    new_names = {a.attr for a in api if a.change == "add"}
    for node in tree.body:  # module level only
        if isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            if mod in FORBIDDEN_TEST_IMPORTS:
                problems.append(f"forbidden module import `{mod}` (determinism)")
            if mod == "click":
                for a in node.names:
                    if a.name in new_names or a.name not in existing:
                        problems.append(f"module-level `from click... import {a.name}`: import new/unknown symbols "
                                        "INSIDE test functions so collection survives the nop baseline")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in FORBIDDEN_TEST_IMPORTS:
                    problems.append(f"forbidden module import `{a.name}` (determinism)")
    names = list_test_functions(tree)
    if len(names) < 4:
        problems.append(f"only {len(names)} test functions; need >= 4")
    for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")):
        has_check = any(isinstance(n, ast.Assert) for n in ast.walk(fn)) or any(
            isinstance(n, ast.Attribute) and n.attr == "raises" for n in ast.walk(fn))
        if not has_check:
            problems.append(f"{fn.name} has no assert / pytest.raises")
    if re.search(r"\bsleep\(|\brandom\b|os\.getenv|platform\.", content):
        problems.append("uses sleep/random/env/platform dependent code")
    return problems


# ------------------------------------------------------------------ running pytest on a tree
def _env_for(tree: Path) -> dict[str, str]:
    return {"PYTHONPATH": str(tree / "src"), "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1"}


def assert_click_from(py: Path, tree: Path) -> None:
    out = run([str(py), "-c", "import click;print(click.__file__)"], cwd=tree, env=_env_for(tree), check=True).stdout.strip()
    if not out.startswith(str((tree / "src").resolve())):
        raise RuntimeError(f"venv imports click from {out}, not from sandbox {tree}")


def run_suite(py: Path, tree: Path, test_module: str, test_content: str, report: Path,
              timeout: int = 1800) -> dict:
    """Copy the feature test into tests/ (so conftest fixtures apply) and run the WHOLE suite."""
    write_lf(tree / "tests" / f"{test_module}.py", test_content)
    assert_click_from(py, tree)
    report.parent.mkdir(parents=True, exist_ok=True)
    if report.exists():
        report.unlink()
    run(pytest_cmd(py, report, ["tests"]), cwd=tree, env=_env_for(tree), timeout=timeout)
    if not report.exists():
        raise RuntimeError("pytest produced no json report")
    return json.loads(report.read_text(encoding="utf-8"))


def _outcomes(report: dict) -> dict[str, str]:
    return {t["nodeid"]: t["outcome"] for t in report.get("tests", [])}


def _failure_text(report: dict, nodeid: str) -> str:
    for t in report.get("tests", []):
        if t["nodeid"] == nodeid:
            call = t.get("call") or t.get("setup") or {}
            crash = call.get("crash") or {}
            msg = crash.get("message") or (call.get("longrepr") or "")
            return str(msg)[:400]
    return ""


# ------------------------------------------------------------------ API conformance
_CONF = r"""
import importlib, inspect, json, sys
out = []
for mod, qual, names, change in json.loads(sys.argv[1]):
    try:
        o = importlib.import_module(mod)
        for part in qual.split("."):
            o = getattr(o, part)
    except Exception as exc:
        out.append(f"{mod}.{qual}: not importable ({type(exc).__name__}: {exc})"); continue
    try:
        actual = [p for p in inspect.signature(o).parameters if p not in ("self", "cls")]
    except (TypeError, ValueError):
        continue
    if names is None:
        continue
    if change == "add" and actual != names:
        out.append(f"{mod}.{qual}: parameters {actual} != declared {names}")
    if change == "modify" and not set(names) <= set(actual):
        out.append(f"{mod}.{qual}: declared parameters {sorted(set(names)-set(actual))} missing from {actual}")
print(json.dumps(out))
"""


def declared_params(signature: str) -> list[str] | None:
    sig = signature.strip().rstrip(":").strip()
    if sig.startswith("class "):
        sig = "def " + sig[len("class "):]
    sig = re.sub(r"(?<![\w.])\.\.\.\s*,?\s*", "", sig)
    try:
        fn = ast.parse(sig + ": ...").body[0]
    except SyntaxError:
        return None  # unparseable declaration: only check importability
    assert isinstance(fn, ast.FunctionDef)
    a = fn.args
    names = [x.arg for x in a.posonlyargs + a.args] + ([a.vararg.arg] if a.vararg else []) + \
        [x.arg for x in a.kwonlyargs] + ([a.kwarg.arg] if a.kwarg else [])
    return [n for n in names if n not in ("self", "cls")]


def api_conformance(py: Path, tree: Path, api: list[PublicApi]) -> list[str]:
    payload = json.dumps([[a.module, a.qualname, declared_params(a.signature), a.change] for a in api])
    p = run([str(py), "-c", _CONF, payload], cwd=tree, env=_env_for(tree))
    if p.returncode != 0:
        return [f"conformance probe crashed: {p.stderr[-500:]}"]
    return json.loads(p.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------------ spec audit
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def static_spec_audit(instruction: str, test_content: str) -> list[str]:
    """Literals a test asserts must be determinable from the statement."""
    text = _norm(instruction)
    tree = ast.parse(test_content)
    findings: list[str] = []

    def need(lit: str, where: str) -> None:
        # Message-like literals (multi-word text, usage/help lines, long strings) must be spelled out.
        # Short single-token values are usually computed from stated rules; the LLM audit covers those.
        messagey = len(lit.split()) >= 2 or len(lit.strip()) >= 16 or lit.lstrip().startswith(("Usage", "Error"))
        if messagey and _norm(lit) not in text:
            findings.append(f"{where}: asserted literal {lit!r} does not appear in the statement")

    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")):
        for node in ast.walk(fn):
            if isinstance(node, ast.Assert):
                for cmp_ in (n for n in ast.walk(node.test) if isinstance(n, ast.Compare)):
                    for side in [cmp_.left, *cmp_.comparators]:
                        if isinstance(side, ast.Constant) and isinstance(side.value, str):
                            need(side.value, fn.name)
                    if isinstance(cmp_.left, ast.Attribute) and cmp_.left.attr == "exit_code":
                        for c in cmp_.comparators:
                            if isinstance(c, ast.Constant) and isinstance(c.value, int) and c.value not in (0, 1, 2) \
                                    and str(c.value) not in text:
                                findings.append(f"{fn.name}: exit code {c.value} not stated")
                for call in (n for n in ast.walk(node.test) if isinstance(n, ast.Call)):
                    if isinstance(call.func, ast.Attribute) and call.func.attr in ("startswith", "endswith"):
                        for arg in call.args:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                need(arg.value, fn.name)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "raises":
                if node.args:
                    exc = node.args[0]
                    name = exc.attr if isinstance(exc, ast.Attribute) else getattr(exc, "id", "")
                    if name and name.lower() not in text and name != "SystemExit":
                        findings.append(f"{fn.name}: expected exception {name} not named in the statement")
                for kw in node.keywords:
                    if kw.arg == "match" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        need(re.sub(r"\\(.)", r"\1", kw.value.value), fn.name + " (match=)")
    return sorted(set(findings))


class _AuditOut(BaseModel):
    items: list[SpecAuditItem] = Field(min_length=1)


AUDIT_SYSTEM = """You are an independent, careful engineer who has ONLY a task statement and a \
pytest file. You have not seen any implementation. For EACH test function decide whether an \
arbitrary correct implementation that follows the statement alone is guaranteed to pass it.
derivable=false if the test asserts anything the statement does not determine: an exact message, \
type, default, ordering, whitespace, edge-case outcome, or interface detail that a reasonable \
implementer could legitimately choose differently. Quote the exact assertion and say what is missing."""


def llm_spec_audit(spec: TaskSpec, test_content: str) -> list[SpecAuditItem]:
    user = f"# Statement\n{spec.instruction_md}\n\n# Test file\n```python\n{test_content}\n```"
    return complete_json(AUDIT_SYSTEM, user, _AuditOut, stage="spec-audit", task_id=spec.task_id).items


# ------------------------------------------------------------------ edit-set generation
SYNTH_SYSTEM = "CRITICAL: For every search_replace edit, `search` MUST be a non-empty verbatim substring copied from the existing file. NEVER leave `search` empty.\n" + """You are an expert Python engineer producing a reference solution and a test \
module for a benchmark task on Click 8.5.1. You NEVER write diffs. You return JSON with:
- source_edits: list of edits to files under src/click/ (or docs/). Use `search_replace` with \
`search` copied EXACTLY (whitespace included) from the provided source and matching exactly ONE \
place, or `full_file` to create/replace a file. Keep every `search` SHORT: 1-3 lines, ideally ONE unique `def`/`class` line; never copy docstrings or long blocks; re-emit the original line inside `replace` along with your new code. Keep the change minimal, idiomatic, typed, in \
Click's existing style, backward compatible. Implement exactly the public interface in the statement.
- test_content: a complete pytest module. Rules: (1) Import every NEW or CHANGED symbol INSIDE the \
test functions, never at module level (collection must survive on the unmodified repo). Module-level \
imports may only use symbols that already exist in Click 8.5.1 and pytest. (2) Use the repo's \
`runner` fixture (tests/conftest.py provides it) / CliRunner and the public API only; no private \
names. (3) >= 5 test functions, each failing before the change and passing after; cover every \
numbered behaviour and every error/edge case in the statement. (4) Assert ONLY what the statement \
determines - every exact string / exception type / exit code you assert must be written in the \
statement. (5) Deterministic: no sleep, random, time, network, env or terminal-size dependence.
- f2p: the names of ALL test functions in the module (each is fail-to-pass).
- notes: one line."""


def _read_target_files(sandbox: Path, files: list[str], cap: int = 400_000) -> str:
    chunks, used = [], 0
    for f in files:
        txt = (sandbox / f).read_text(encoding="utf-8")
        if used + len(txt) > cap:
            txt = txt[: max(0, cap - used)] + "\n# ... truncated ..."
        used += len(txt)
        chunks.append(f"### {f}\n```python\n{txt}\n```")
    return "\n\n".join(chunks)


def target_files_for(spec: TaskSpec, profile: ProfileReport, repo: Path) -> list[str]:
    mods = {a.module for a in spec.public_api}
    files = []
    for m in sorted(mods):
        rel = Path("src") / (m.replace(".", "/") + ".py")
        if not (repo / rel).exists():
            rel = Path("src") / m.replace(".", "/") / "__init__.py"
        if (repo / rel).exists():
            files.append(str(rel))
    return files


def generate_edit_set(spec: TaskSpec, sandbox: Path, files: list[str], feedback: str,
                      previous: EditSet | None) -> EditSet:
    conftest = (sandbox / "tests" / "conftest.py").read_text(encoding="utf-8")
    sample = "\n".join((sandbox / "tests" / "test_testing.py").read_text(encoding="utf-8").splitlines()[:45])
    user = (
        f"# Task statement (what the solver will see)\n{spec.instruction_md}\n\n"
        f"# Public interface\n" + "\n".join(f"- {a.change} {a.path}: {a.signature}" for a in spec.public_api)
        + f"\n\n# Source files you may edit\n{_read_target_files(sandbox, files)}\n\n"
        f"# tests/conftest.py\n```python\n{conftest}\n```\n\n# Existing test style\n```python\n{sample}\n```\n"
    )
    if previous is not None:
        user += "\n# Your previous attempt (JSON) and why it was rejected\n" + previous.model_dump_json() + \
                "\n\n" + feedback + "\nReturn a complete corrected edit set."
    return complete_json(SYNTH_SYSTEM, user, EditSet, stage="synthesize", task_id=spec.task_id, max_tokens=24000)


# ------------------------------------------------------------------ the gate chain
class Rejected(Exception):
    def __init__(self, gates: list[GateResult]):
        self.gates = gates
        super().__init__("; ".join(f"{g.name}: {g.detail[:300]}" for g in gates if not g.passed))


def evaluate_edit_set(spec: TaskSpec, edit_set: EditSet, profile: ProfileReport, repo: Path,
                      artifacts: Path, py: Path) -> tuple[str, list[str], list[str], list[GateResult], dict[str, str]]:
    """Run gates 1-8. Returns (patch, f2p, p2p, gates, nop_failure_summaries) or raises Rejected."""
    tid = spec.task_id
    mod = task_module_name(tid)
    work = artifacts / "candidates" / tid
    sandbox_root = artifacts / "sandbox"
    gates: list[GateResult] = []

    def gate(name: str, ok: bool, detail: str = "") -> None:
        gates.append(GateResult(name=name, passed=ok, detail=detail))
        if not ok:
            raise Rejected(gates)

    sb = make_sandbox(repo, sandbox_root / f"{tid}-solution")
    try:
        apply_edits(sb, edit_set.source_edits)
        gate("edits_apply", True)
    except EditError as exc:
        gate("edits_apply", False, str(exc))
    errs = compile_changed(sb)
    gate("compiles", not errs, "; ".join(errs))
    problems = check_test_file(edit_set.test_content, profile, spec.public_api)
    gate("test_file_rules", not problems, "; ".join(problems))
    declared = set(edit_set.f2p)
    actual = set(list_test_functions(ast.parse(edit_set.test_content)))
    gate("f2p_declared", declared == actual,
         f"declared {sorted(declared ^ actual)} differ from test functions (all tests must be f2p)")

    patch = make_patch(sb)
    gate("patch_nonempty", bool(patch.strip()) and "src/click" in patch, "empty patch or no src/click change")
    ok, detail = git_apply_check(repo, patch, sandbox_root / f"{tid}-applycheck")
    gate("patch_applies", ok, detail)

    # nop: untouched tree + feature tests -> every feature test must fail (not error)
    nop = make_sandbox(repo, sandbox_root / f"{tid}-nop")
    nop_report = run_suite(py, nop, mod, edit_set.test_content, work / "runs" / "nop.json")
    nop_out = _outcomes(nop_report)
    feature_ids = sorted(i for i in nop_out if i.startswith(f"tests/{mod}.py::"))
    gate("collected", len(feature_ids) >= 4, f"collected {len(feature_ids)} feature tests on nop")
    not_failed = [i for i in feature_ids if nop_out[i] != "failed"]
    gate("nop_all_fail", not not_failed, f"on the unmodified repo these did not FAIL: {not_failed[:6]}")
    nop_fail_msgs = {i: _failure_text(nop_report, i) for i in feature_ids}
    shutil.rmtree(nop, ignore_errors=True)

    # solution: apply the *patch* (exactly what oracle will apply) to a fresh clone
    sol = make_sandbox(repo, sandbox_root / f"{tid}-verify")
    apply_patch(sol, patch)
    sol_report = run_suite(py, sol, mod, edit_set.test_content, work / "runs" / "solution.json")
    sol_out = _outcomes(sol_report)
    bad = [f"{i}: {_failure_text(sol_report, i)[:160]}" for i in feature_ids if sol_out.get(i) != "passed"]
    gate("solution_f2p_pass", not bad, "; ".join(bad[:5]))
    universe = set(profile.p2p_universe)
    regress = sorted(i for i in universe if sol_out.get(i) != "passed")
    gate("solution_no_regression", not regress, f"{len(regress)} pinned tests regressed: {regress[:8]}")
    p2p = sorted(universe)

    conf = api_conformance(py, sol, spec.public_api)
    gate("api_conformance", not conf, "; ".join(conf))
    known = {s.qualname.split(".")[-1] for syms in profile.symbol_map.values() for s in syms}
    leak = lint_instruction(spec.instruction_md, spec.public_api, known, solution_patch=patch)
    gate("leak_lint", leak.passed, "; ".join(leak.violations))
    shutil.rmtree(sol, ignore_errors=True)
    shutil.rmtree(sb, ignore_errors=True)
    return patch, feature_ids, p2p, gates, nop_fail_msgs


def audit_spec(spec: TaskSpec, test_content: str, known: set[str], artifacts: Path,
               rounds: int = 2) -> tuple[TaskSpec, SpecAudit]:
    """Deterministic literal audit + independent LLM audit; repairs the statement, not the tests."""
    for r in range(rounds + 1):
        det = static_spec_audit(spec.instruction_md, test_content)
        items = llm_spec_audit(spec, test_content)
        gaps = [f"{i.test}: {i.reason}" for i in items if not i.derivable]
        audit = SpecAudit(passed=not det and not gaps, items=items, deterministic_findings=det)
        if audit.passed or r == rounds:
            return spec, audit
        spec = revise_spec(spec, det + gaps, known, artifacts)
    return spec, audit  # pragma: no cover


# ------------------------------------------------------------------ public entry points
def synthesize(spec: TaskSpec, profile: ProfileReport, repo: Path, artifacts: Path, py: Path,
               max_attempts: int = 3, feedback: str = "", previous: EditSet | None = None) -> Candidate:
    repo = repo.resolve()
    artifacts = artifacts.resolve()
    tid = spec.task_id
    base = make_sandbox(repo, artifacts / "sandbox" / f"{tid}-base")
    files = target_files_for(spec, profile, repo)
    known = {s.qualname.split(".")[-1] for syms in profile.symbol_map.values() for s in syms}
    last: Rejected | None = None
    for attempt in range(1, max_attempts + 1):
        edit_set = generate_edit_set(spec, base, files, feedback, previous)
        try:
            patch, f2p, p2p, gates, nop_msgs = evaluate_edit_set(spec, edit_set, profile, repo, artifacts, py)
        except Rejected as rej:
            last, previous = rej, edit_set
            feedback = "Rejected by machine gates:\n" + "\n".join(
                f"- {g.name}: {g.detail}" for g in rej.gates if not g.passed)
            continue
        spec2, audit = audit_spec(spec, edit_set.test_content, known, artifacts)
        gates.append(GateResult(name="spec_audit", passed=audit.passed,
                                detail="; ".join(audit.deterministic_findings + [i.reason for i in audit.items if not i.derivable])[:800]))
        if not audit.passed:
            previous = edit_set
            feedback = ("The statement could not be made to determine every assertion. Remove or loosen "
                        "assertions that depend on unstated details:\n- " + "\n- ".join(
                            audit.deterministic_findings + [f"{i.test}: {i.reason}" for i in audit.items if not i.derivable]))
            last = Rejected(gates)
            continue
        # statement may have been revised -> re-run the patch-aware leak lint on the final text
        leak = lint_instruction(spec2.instruction_md, spec2.public_api, known, solution_patch=patch)
        gates.append(GateResult(name="leak_lint_final", passed=leak.passed, detail="; ".join(leak.violations)))
        if not leak.passed:
            previous, feedback, last = edit_set, "Final statement leaks the solution: " + "; ".join(leak.violations), Rejected(gates)
            continue
        cand = Candidate(task_id=tid, spec=spec2, edit_set=edit_set, patch=patch, f2p=f2p, p2p=p2p,
                         test_module=task_module_name(tid), gates=gates, spec_audit=audit,
                         attempts=attempt, nop_failure_summaries=nop_msgs)
        save_candidate(cand, artifacts)
        shutil.rmtree(base, ignore_errors=True)
        return cand
    shutil.rmtree(base, ignore_errors=True)
    raise SystemExit(f"synthesis of {tid} failed after {max_attempts} attempts: {last}")


def save_candidate(cand: Candidate, artifacts: Path) -> None:
    d = artifacts / "candidates" / cand.task_id
    dump_json(cand, d / "candidate.json")
    write_lf(d / "solution.patch", cand.patch)
    write_lf(d / f"{cand.test_module}.py", cand.edit_set.test_content)
    write_lf(d / "instruction.md", cand.spec.instruction_md)


def repair(cand: Candidate, digest: str, profile: ProfileReport, repo: Path, artifacts: Path, py: Path) -> Candidate:
    """Used by the validator's self-healing loop and the mutation-strengthening round."""
    return synthesize(cand.spec, profile, repo, artifacts, py, max_attempts=2,
                      feedback="Downstream validation failed:\n" + digest, previous=cand.edit_set)


def _fuzzy_replace(text: str, search: str, replace: str) -> str | None:
    clean = lambda s: re.sub("[\u200b-\u200f\ufe0e\ufe0f]", "", s).strip()  # noqa: E731
    s_raw = search.strip("\n").split("\n")
    s_lines = [clean(l) for l in s_raw]
    if not any(s_lines):
        return None
    lines = text.split("\n")
    hits = [i for i in range(len(lines) - len(s_lines) + 1)
            if all(clean(lines[i + k]) == s_lines[k] for k in range(len(s_lines)))]
    if len(hits) != 1:
        return None
    i = hits[0]
    delta = (len(lines[i]) - len(lines[i].lstrip())) - (len(s_raw[0]) - len(s_raw[0].lstrip()))
    rep = []
    for line in replace.strip("\n").split("\n"):
        if not line.strip():
            rep.append("")
        elif delta >= 0:
            rep.append(" " * delta + line)
        else:
            rep.append(line[min(-delta, len(line) - len(line.lstrip())):])
    return "\n".join(lines[:i] + rep + lines[i + len(s_lines):])
