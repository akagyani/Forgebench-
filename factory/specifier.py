"""Stage 3 - instruction.md generation + deterministic anti-leakage linter.

The instruction states WHAT (observable behaviour + exact public interface), never HOW.
`lint_instruction` is pure Python so a leaky statement cannot pass on an LLM's say-so.
It runs twice: before synthesis (patterns only) and after synthesis (`solution_patch` given,
adding private-identifier and code-overlap checks against the real solution).
"""
from __future__ import annotations

import ast
import builtins
import keyword
import re
from pathlib import Path

from pydantic import BaseModel

from .llm import complete_json
from .schemas import (
    FeatureProposal, LintResult, ProfileReport, PublicApi, TaskSpec, dump_json,
)

MIN_CHARS, MAX_CHARS = 300, 7000

_HINT_PATTERNS = [
    (r"\bsrc/click\b|\b\w+\.py\b", "mentions a source file path (location hint)"),
    (r"\.py:\d+|\bline\s+\d+\b|\blines\s+\d+", "mentions line numbers"),
    (r"^(diff --git|@@ |\+\+\+ |--- a/|index [0-9a-f]+\.\.)", "contains unified-diff markup"),
    (r"\b(search_replace|solve\.sh|git apply|oracle solution|reference solution)\b", "mentions solution machinery"),
    (r"\b(hidden tests?|pytest|fail_to_pass|pass_to_pass|test_[a-z0-9_]+)\b", "mentions tests/grading"),
    (r"\byou (should|must|need to|can) (add|modify|edit|change|update|patch|override|extend|refactor) "
     r"(the )?(existing )?(function|method|class|file|module|helper|code)\b", "tells the agent which code to edit"),
    (r"\b(call|use|reuse|delegate to|inside|within|hook into|override)\s+`?_[a-z]\w*", "references a private helper"),
]

_SAFE_PRIVATE = re.compile(r"__\w+__")


def _fences(text: str) -> list[str]:
    return re.findall(r"```[a-zA-Z]*\n(.*?)```", text, re.S)


def _code_has_body(block: str) -> bool:
    """True if a fenced python block contains an implemented function/class body or flow control."""
    try:
        tree = ast.parse(block)
    except SyntaxError:
        return bool(re.search(r"^\s*(return|raise|yield|assert)\b", block, re.M))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = [n for n in node.body
                    if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
                    and not isinstance(n, ast.Pass)]
            if body:
                return True
        if isinstance(node, (ast.Raise, ast.Assert)):
            return True
    return False


def lint_instruction(text: str, public_api: list[PublicApi], known_names: set[str] | None = None,
                     solution_patch: str | None = None) -> LintResult:
    v: list[str] = []
    if not (MIN_CHARS <= len(text) <= MAX_CHARS):
        v.append(f"length {len(text)} outside [{MIN_CHARS},{MAX_CHARS}]")
    for pat, msg in _HINT_PATTERNS:
        if re.search(pat, text, re.I | re.M):
            v.append(msg)
    for block in _fences(text):
        if _code_has_body(block):
            v.append("fenced code block contains an implemented body / raise / assert")
    allowed = {a.attr for a in public_api} | {a.qualname.split(".")[0] for a in public_api}
    for m in sorted(set(re.findall(r"(?<![\w.])_[A-Za-z]\w*", text))):
        if not _SAFE_PRIVATE.fullmatch(m) and m not in allowed:
            v.append(f"references private identifier {m}")
    for a in public_api:
        if a.attr not in text:
            v.append(f"public API `{a.attr}` never named in the statement")
    if "\r" in text:
        v.append("contains CR characters")

    if solution_patch is not None:
        added = [l[1:] for l in solution_patch.splitlines() if l.startswith("+") and not l.startswith("+++")]
        known = (known_names or set()) | allowed | set(dir(builtins)) | set(keyword.kwlist)
        # (a) identifiers coined in the solution (not public API, not pre-existing) echoed in backticks
        coined = set()
        for line in added:
            if line.lstrip().startswith("#"):
                continue
            coined |= set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", line))
        coined -= known
        ticked = set(re.findall(r"`([A-Za-z_][A-Za-z0-9_.]*)`", text))
        for tok in sorted(ticked):
            head = tok.split(".")[-1]
            if head in coined and head.startswith("_"):
                v.append(f"statement echoes solution-private identifier `{tok}`")
        # (b) copied implementation: a 12-token window of an added code line reappearing verbatim in the
        # statement. String literals are masked (mandated messages MUST be stated) and the window is long
        # enough that simple conditions like `len(text) <= width` (behaviour) do not count as copying.
        window = 12
        mask = lambda s: re.sub(r"\"[^\"]*\"|'[^']*'", "STR", s)  # noqa: E731
        norm = lambda s: re.findall(r"[A-Za-z_]\w*|\d+|[^\s\w]", mask(s))  # noqa: E731
        stmt_tokens = " ".join(norm(re.sub(r"```.*?```", "", text, flags=re.S)))
        in_sig = False
        for line in added:
            stripped = line.strip()
            if stripped.startswith(("def ", "async def ")):
                in_sig = True
            if in_sig:
                if stripped.endswith(":"):
                    in_sig = False
                continue
            toks = norm(line)
            if len(toks) >= window and not line.lstrip().startswith(("#", '"""', "'''")):
                for i in range(0, len(toks) - window + 1):
                    if " ".join(toks[i:i + window]) in stmt_tokens:
                        v.append(f"statement copies solution code: `{line.strip()[:70]}`")
                        break
    return LintResult(passed=not v, violations=sorted(set(v)))


class _Draft(BaseModel):
    instruction_md: str


SPEC_SYSTEM = """You write the task statement (instruction.md) for a feature-development \
benchmark task. A coding agent will receive ONLY this text plus the Click 8.5.1 repository at /app, \
implement the feature, and be graded by hidden pytest tests that are written from this text.

Rules (a deterministic linter enforces most of them):
- Describe observable behaviour and the exact public interface. A hidden test may check anything \
you state and NOTHING you do not state: every exact string, exception type, exit code, default \
value, ordering rule and edge case the tests could assert MUST be written down here, precisely.
- Name every public symbol in backticks with its exact import path and signature (a fenced \
python block containing only signatures with `...` bodies is fine).
- Do NOT say how to implement: no file names, no line numbers, no private/internal helper names, \
no algorithm outline, no "modify the X function", no diffs, no code bodies, no mention of tests, \
grading or pytest. Short usage examples (calls and expected results/output) are encouraged.
- Existing behaviour must keep working; say so in one sentence.
- Sections: a one-paragraph Summary, `## Interface`, `## Behaviour` (numbered, one rule each), \
`## Errors and edge cases`, `## Examples`. 400-5000 characters. Plain Markdown, LF only.
Return {"instruction_md": "..."}."""


def _api_block(api: list[PublicApi]) -> str:
    return "\n".join(f"- {a.change.upper()} `{a.path}`: `{a.signature}` - {a.summary}" for a in api)


def generate_spec(prop: FeatureProposal, profile: ProfileReport, artifacts: Path,
                  max_attempts: int = 3) -> TaskSpec:
    known = {s.qualname.split(".")[-1] for syms in profile.symbol_map.values() for s in syms}
    user = (
        f"Feature: {prop.title}\nSummary: {prop.summary}\nAxis: {prop.axis}\n"
        f"Public interface (fixed, do not rename):\n{_api_block(prop.public_api)}\n"
        "Behaviours that must be specified precisely:\n" + "\n".join(f"- {b}" for b in prop.behaviors)
    )
    feedback = ""
    result: LintResult | None = None
    text = ""
    for _ in range(max_attempts):
        draft = complete_json(SPEC_SYSTEM, user + feedback, _Draft, stage="specify", task_id=prop.id)
        text = draft.instruction_md.replace("\r\n", "\n").strip() + "\n"
        result = lint_instruction(text, prop.public_api, known)
        if result.passed:
            break
        feedback = "\n\nYour previous draft was rejected by the linter:\n- " + "\n- ".join(result.violations) + \
                   "\nFix every item and return the full corrected statement."
    assert result is not None
    spec = TaskSpec(task_id=prop.id, axis=prop.axis, title=prop.title, instruction_md=text,
                    public_api=prop.public_api, behaviors=prop.behaviors, lint=result)
    dump_json(spec, artifacts / "specs" / f"{prop.id}.json")
    if not result.passed:
        raise SystemExit(f"spec for {prop.id} still violates linter: {result.violations}")
    return spec


def revise_spec(spec: TaskSpec, findings: list[str], known: set[str], artifacts: Path) -> TaskSpec:
    """Spec-audit repair: add the missing precision to the statement, still lint-clean."""
    user = (
        "Current statement:\n" + spec.instruction_md
        + "\n\nAn independent reviewer found behaviours that hidden tests check but the statement does "
        "not determine. Add each missing rule precisely (exact strings / types / ordering / defaults), "
        "keeping every other rule intact and the statement implementation-agnostic:\n- "
        + "\n- ".join(findings)
    )
    for _ in range(3):
        text = complete_json(SPEC_SYSTEM, user, _Draft, stage="specify-revise", task_id=spec.task_id) \
            .instruction_md.replace("\r\n", "\n").strip() + "\n"
        lint = lint_instruction(text, spec.public_api, known)
        if lint.passed:
            new = spec.model_copy(update={"instruction_md": text, "lint": lint})
            dump_json(new, artifacts / "specs" / f"{spec.task_id}.json")
            return new
        user += "\n\nLinter rejected your revision:\n- " + "\n- ".join(lint.violations)
    return spec
