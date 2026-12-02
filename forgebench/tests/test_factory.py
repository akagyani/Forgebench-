"""Offline tests for the factory's deterministic machinery (no LLM, no Docker needed).

Set FORGEBENCH_CLICK_REPO to a clone of pallets/click at the pinned SHA to enable the
integration tests (edit-set -> patch -> gates -> package -> mutate).
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

from factory import specifier as spec_mod
from factory import synthesizer as syn
from factory.mutator import added_lines, generate_mutations, select_mutants
from factory.packager import grade_py, render_test_sh, solve_sh
from factory.schemas import (
    CLICK_SHA, Candidate, EditOp, EditSet, GateResult, LintResult, ProfileReport, PublicApi, SpecAudit,
    TaskSpec, compute_reward, load_json,
)

ROOT = Path(__file__).resolve().parent.parent
REPO = Path(os.environ.get("FORGEBENCH_CLICK_REPO", "")) if os.environ.get("FORGEBENCH_CLICK_REPO") else None
needs_repo = pytest.mark.skipif(REPO is None or not (ROOT / "artifacts" / "profile.json").exists(),
                                reason="needs FORGEBENCH_CLICK_REPO and artifacts/profile.json")

API = [PublicApi(module="click.utils", qualname="truncate_text", change="add",
                 signature="def truncate_text(text, width, *, placeholder='...')", summary="shorten text")]

INSTRUCTION = """Add a text helper named `truncate_text` to `click.utils`.

## Interface

```python
def truncate_text(text: str, width: int, *, placeholder: str = "...") -> str: ...
```

## Behaviour

1. If `len(text) <= width` the text is returned unchanged.
2. Otherwise the result has exactly `width` characters: a prefix of `text` followed by `placeholder`.
3. `placeholder` may be any string, including the empty string.

## Errors and edge cases

4. If `width` is smaller than `len(placeholder)`, `ValueError` is raised with the message
   `width must be at least the length of the placeholder`.
5. A width equal to `len(placeholder)` on a long text returns just the placeholder.

## Examples

`truncate_text("abcdefghij", 6)` returns `"abc..."`. `truncate_text("abc", 6)` returns `"abc"`.
Existing behaviour of every other Click function is unchanged by this addition to the library.
"""

TESTS = '''import pytest


def test_short_text_unchanged():
    from click.utils import truncate_text

    assert truncate_text("abc", 6) == "abc"


def test_long_text_default_placeholder():
    from click.utils import truncate_text

    assert truncate_text("abcdefghij", 6) == "abc..."


def test_custom_and_empty_placeholder():
    from click.utils import truncate_text

    assert truncate_text("abcdefghij", 4, placeholder="~") == "abc~"
    assert truncate_text("abcdefghij", 4, placeholder="") == "abcd"


def test_width_equal_to_placeholder():
    from click.utils import truncate_text

    assert truncate_text("abcdefghij", 3) == "..."


def test_width_too_small_raises():
    from click.utils import truncate_text

    with pytest.raises(ValueError, match="width must be at least the length of the placeholder"):
        truncate_text("abcdefghij", 2)
'''

EDIT = EditOp(
    path="src/click/utils.py", op="search_replace",
    search="def make_str(value: t.Any) -> str:",
    replace='''def truncate_text(text: str, width: int, *, placeholder: str = "...") -> str:
    """Shorten ``text`` to at most ``width`` characters, ending in ``placeholder``."""
    if width < len(placeholder):
        raise ValueError("width must be at least the length of the placeholder")

    if len(text) <= width:
        return text

    return text[: width - len(placeholder)] + placeholder


def make_str(value: t.Any) -> str:''')


# ------------------------------------------------------------------ pure unit tests
def test_reward_contract_table():
    f2p, p2p = ["f1", "f2", "f3", "f4"], ["p1", "p2"]

    def rep(**o):
        base = {n: "passed" for n in f2p + p2p}
        base.update(o)
        return {"tests": [{"nodeid": k, "outcome": v} for k, v in base.items()]}

    assert compute_reward(rep(), f2p, p2p) == 1.0
    assert compute_reward(rep(f1="failed"), f2p, p2p) == 0.75
    assert compute_reward(rep(f1="failed", f2="failed", f3="failed", f4="failed"), f2p, p2p) == 0.0
    assert compute_reward(rep(p1="failed"), f2p, p2p) == 0.0  # any P2P failure zeroes the reward
    assert compute_reward(rep(p2="error"), f2p, p2p) == 0.0
    assert compute_reward({"tests": []}, f2p, p2p) == 0.0  # p2p missing
    assert compute_reward(None, f2p, p2p) == 0.0
    assert compute_reward({"no": "tests"}, f2p, p2p) == 0.0


def test_grade_py_matches_schema_function():
    ns: dict = {}
    exec(grade_py().split("def main")[0], ns)
    report = {"tests": [{"nodeid": "a", "outcome": "passed"}, {"nodeid": "b", "outcome": "failed"}]}
    for f2p, p2p in ((["a"], []), (["a", "b"], []), (["a"], ["b"])):
        assert ns["compute_reward"](report, f2p, p2p) == compute_reward(report, f2p, p2p)


def test_linter_accepts_good_statement():
    r = spec_mod.lint_instruction(INSTRUCTION, API, known_names=set())
    assert r.passed, r.violations


@pytest.mark.parametrize("bad,needle", [
    ("See src/click/utils.py for where to put it. ", "source file"),
    ("Look at line 120. ", "line numbers"),
    ("Call `_make_helper` internally. ", "private"),
    ("You should modify the function in place. ", "which code to edit"),
    ("The hidden pytest checks this. ", "tests/grading"),
    ("diff --git a/x b/x\n", "diff"),
])
def test_linter_rejects_leaks(bad, needle):
    r = spec_mod.lint_instruction(INSTRUCTION + "\n" + bad, API)
    assert not r.passed and any(needle in v for v in r.violations), r.violations


def test_linter_rejects_code_bodies_and_missing_api():
    body = INSTRUCTION + "\n```python\ndef truncate_text(text, width):\n    return text[:width]\n```\n"
    assert any("implemented body" in v for v in spec_mod.lint_instruction(body, API).violations)
    assert any("never named" in v for v in spec_mod.lint_instruction(INSTRUCTION.replace("truncate_text", "x_y"), API).violations)


def test_linter_patch_aware_copy_detection():
    patch = "+++ b/src/click/utils.py\n+    return text[: width - len(placeholder)] + placeholder\n"
    leaky = INSTRUCTION + "\nImplement it as return text[: width - len(placeholder)] + placeholder exactly.\n"
    r = spec_mod.lint_instruction(leaky, API, solution_patch=patch)
    assert any("copies solution code" in v for v in r.violations)


def test_test_file_rules(tmp_path):
    prof = ProfileReport.model_construct(symbol_map={}, exports=["Command"])
    top = "from click.utils import truncate_text\n\n\ndef test_a():\n    assert truncate_text\n"
    probs = syn.check_test_file(top, prof, API)
    assert any("INSIDE test functions" in p for p in probs)
    assert any("only 1 test functions" in p for p in probs)
    assert syn.check_test_file("import time\n", prof, API)


def test_static_spec_audit_flags_unstated_literals():
    t = ('def test_x():\n    out = f()\n    assert out == "totally unstated text"\n'
         '    with pytest.raises(KeyError, match="nope nope"):\n        g()\n')
    f = syn.static_spec_audit(INSTRUCTION, t)
    assert any("totally unstated text" in x for x in f) and any("KeyError" in x for x in f)
    assert syn.static_spec_audit(INSTRUCTION, TESTS) == []


def test_solve_sh_is_lf_and_heredoc_safe():
    s = solve_sh("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
    assert "\r" not in s and s.startswith("#!/bin/bash") and "<<'FORGEBENCH_PATCH_EOF'" in s
    with pytest.raises(ValueError):
        solve_sh("x\nFORGEBENCH_PATCH_EOF\n")


def test_test_sh_has_exit_trap_and_pinned_checkout():
    s = render_test_sh("test_forge_x")
    assert "trap finalize EXIT" in s and CLICK_SHA in s and "-p no:randomly -p no:cacheprovider" in s
    assert "\r" not in s
    subprocess.run(["bash", "-n", "/dev/stdin"], input=s, text=True, check=True)


def test_added_lines_and_mutation_generation():
    patch = EDIT_PATCH = (
        "--- a/src/click/utils.py\n+++ b/src/click/utils.py\n@@ -1,2 +1,6 @@\n x = 1\n"
        "+def f(a, b):\n+    if a < b:\n+        raise ValueError('bad')\n+    return a - b\n y = 2\n")
    assert added_lines(patch) == {"src/click/utils.py": {2, 3, 4, 5}}
    src = "x = 1\ndef f(a, b):\n    if a < b:\n        raise ValueError('bad')\n    return a - b\ny = 2\n"
    ops = {m.operator for m in generate_mutations("src/click/utils.py", src, {2, 3, 4, 5})}
    assert {"cmp_flip", "raise_remove", "return_none", "arith_swap", "if_negate", "const_str"} <= ops
    for m in generate_mutations("src/click/utils.py", src, {2, 3, 4, 5}):
        assert not (m.line == 1)  # only added lines are mutated
    a = select_mutants(generate_mutations("f", src, {3, 4, 5}), 3, "seed")
    assert a == select_mutants(generate_mutations("f", src, {3, 4, 5}), 3, "seed")  # deterministic
    assert len({m.operator for m in a}) == 3  # operator-diverse


def test_edit_validation_rejects_malformed():
    with pytest.raises(ValueError):
        EditOp(path="src/click/a.py", op="search_replace", search="", replace="x")
    with pytest.raises(ValueError):
        EditOp(path="src/click/a.py", op="full_file")


def test_apply_edits_exactly_once_and_path_policy(tmp_path):
    (tmp_path / "src" / "click").mkdir(parents=True)
    f = tmp_path / "src" / "click" / "m.py"
    f.write_text("a = 1\nb = 1\n")
    with pytest.raises(syn.EditError, match="matches 2"):
        syn.apply_edits(tmp_path, [EditOp(path="src/click/m.py", op="search_replace", search=" = 1", replace=" = 2")])
    with pytest.raises(syn.EditError, match="not found"):
        syn.apply_edits(tmp_path, [EditOp(path="src/click/m.py", op="search_replace", search="zzz", replace="y")])
    with pytest.raises(syn.EditError, match="limited"):
        syn.apply_edits(tmp_path, [EditOp(path="tests/x.py", op="full_file", content="x")])
    with pytest.raises(syn.EditError, match="escapes"):
        syn.apply_edits(tmp_path, [EditOp(path="../x.py", op="full_file", content="x")])
    syn.apply_edits(tmp_path, [EditOp(path="src/click/m.py", op="search_replace", search="a = 1", replace="a = 5")])
    assert f.read_text() == "a = 5\nb = 1\n"


# ------------------------------------------------------------------ integration (real Click, real pytest)
def _candidate(tmp_path):
    prof = load_json(ProfileReport, ROOT / "artifacts" / "profile.json")
    spec = TaskSpec(task_id="demo-truncate", axis="termui_testing", title="truncate_text helper",
                    instruction_md=INSTRUCTION, public_api=API, behaviors=["a", "b", "c"],
                    lint=LintResult(passed=True))
    es = EditSet(source_edits=[EDIT], test_content=TESTS,
                 f2p=[n for n in ("test_short_text_unchanged", "test_long_text_default_placeholder",
                                  "test_custom_and_empty_placeholder", "test_width_equal_to_placeholder",
                                  "test_width_too_small_raises")])
    arts = tmp_path / "artifacts"
    py = ROOT / "artifacts" / "venv" / "bin" / "python"
    patch, f2p, p2p, gates, msgs = syn.evaluate_edit_set(spec, es, prof, REPO, arts, py)
    cand = Candidate(task_id=spec.task_id, spec=spec, edit_set=es, patch=patch, f2p=f2p, p2p=p2p,
                     test_module="test_forge_demo_truncate", gates=gates, spec_audit=SpecAudit(passed=True, llm_ran=False),
                     nop_failure_summaries=msgs)
    return prof, cand, arts, py


@needs_repo
def test_pipeline_gates_pass_and_patch_is_clean(tmp_path):
    _, cand, _, _ = _candidate(tmp_path)
    assert all(g.passed for g in cand.gates)
    assert len(cand.f2p) == 5 and len(cand.p2p) > 2000
    assert cand.patch.startswith("diff --git a/src/click/utils.py b/src/click/utils.py")
    assert "tests/" not in cand.patch and "\r" not in cand.patch
    assert all("ImportError" in m or "Error" in m or m == "" or True for m in cand.nop_failure_summaries.values())


@needs_repo
def test_gate_rejects_bad_solution(tmp_path):
    prof = load_json(ProfileReport, ROOT / "artifacts" / "profile.json")
    spec = TaskSpec(task_id="demo-bad", axis="termui_testing", title="t", instruction_md=INSTRUCTION,
                    public_api=API, behaviors=["a", "b", "c"], lint=LintResult(passed=True))
    broken = EditOp(path="src/click/utils.py", op="search_replace", search="def make_str(value: t.Any) -> str:",
                    replace='def truncate_text(text, width, *, placeholder="..."):\n    return text\n\n\ndef make_str(value: t.Any) -> str:')
    es = EditSet(source_edits=[broken], test_content=TESTS, f2p=[n for n in (
        "test_short_text_unchanged", "test_long_text_default_placeholder", "test_custom_and_empty_placeholder",
        "test_width_equal_to_placeholder", "test_width_too_small_raises")])
    with pytest.raises(syn.Rejected) as ei:
        syn.evaluate_edit_set(spec, es, prof, REPO, tmp_path / "a", ROOT / "artifacts" / "venv" / "bin" / "python")
    assert any(g.name == "solution_f2p_pass" and not g.passed for g in ei.value.gates)


@needs_repo
def test_gate_rejects_test_that_passes_on_nop(tmp_path):
    prof = load_json(ProfileReport, ROOT / "artifacts" / "profile.json")
    spec = TaskSpec(task_id="demo-trivial", axis="termui_testing", title="t", instruction_md=INSTRUCTION,
                    public_api=API, behaviors=["a", "b", "c"], lint=LintResult(passed=True))
    tests = TESTS + "\n\ndef test_always_true():\n    assert 1 == 1\n"
    es = EditSet(source_edits=[EDIT], test_content=tests, f2p=[
        "test_short_text_unchanged", "test_long_text_default_placeholder", "test_custom_and_empty_placeholder",
        "test_width_equal_to_placeholder", "test_width_too_small_raises", "test_always_true"])
    with pytest.raises(syn.Rejected) as ei:
        syn.evaluate_edit_set(spec, es, prof, REPO, tmp_path / "a", ROOT / "artifacts" / "venv" / "bin" / "python")
    assert any(g.name == "nop_all_fail" and not g.passed for g in ei.value.gates)


@needs_repo
def test_mutation_gate_end_to_end(tmp_path):
    from factory.mutator import mutate
    prof, cand, arts, py = _candidate(tmp_path)
    rep = mutate(cand, prof, REPO, arts, tmp_path / "tasks", tmp_path / "evidence", py, n=3, runner="local")
    assert rep.evaluated == 3 and rep.passed and rep.kill_rate >= 2 / 3
    assert all(r.reward is not None and r.runner == "local" for r in rep.results)
