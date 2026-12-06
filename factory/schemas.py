"""Shared constants, subprocess helper, reward function and Pydantic v2 contracts.

Every inter-stage JSON file in ``artifacts/`` is the ``model_dump_json`` of one of the
models below, so a stage can be re-run in isolation from the previous stage's output.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# --------------------------------------------------------------------------- constants
CLICK_REPO_URL = "https://github.com/pallets/click.git"
CLICK_SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"
CLICK_TAG = "8.5.1"

PYTHON_IMAGE = "python:3.12-slim"
PYTEST_VERSION = "8.4.1"
PYTEST_JSON_REPORT_VERSION = "1.5.0"
PYTEST_FLAGS = ["-p", "no:randomly", "-p", "no:cacheprovider"]

HARBOR_SCHEMA_VERSION = "1.4"
APP_DIR = "/app"  # where the Click checkout lives inside every task container

AXES = ["types", "options", "formatting", "context", "termui_testing"]
AXIS_DESCRIPTIONS = {
    "types": "ParamType system (click.types): new/extended parameter types, conversion, shell-completion of values",
    "options": "Option/Argument/Parameter behaviour (click.core, click.parser): new keyword args, validation, defaults",
    "formatting": "Help/usage/error rendering (click.formatting, click.exceptions): new formatting helpers or help behaviour",
    "context": "Context/Command/Group behaviour (click.core, click.globals): resolution, inheritance, invocation, chaining",
    "termui_testing": "Terminal UI utilities and the test runner (click.termui, click.utils, click.testing)",
}

# --------------------------------------------------------------------------- helpers


def run(
    cmd: list[str],
    cwd: str | Path | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    check: bool = False,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command, capture text output, never use a shell."""
    full_env = {**os.environ, **(env or {})}
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=full_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
        )
    except subprocess.TimeoutExpired as exc:  # surface as a failed process, not a crash
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        proc = subprocess.CompletedProcess(cmd, 124, out, err + f"\nTIMEOUT after {timeout}s")
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
        )
    return proc


def write_lf(path: str | Path, text: str, executable: bool = False) -> None:
    """Write text with LF endings only (CRLF is normalised away)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = text.replace("\r\n", "\n").replace("\r", "\n")
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(data)
    if executable:
        p.chmod(0o755)


def task_module_name(task_id: str) -> str:
    return "test_forge_" + re.sub(r"[^a-zA-Z0-9]+", "_", task_id).strip("_").lower()


# --------------------------------------------------------------------------- reward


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


COMPUTE_REWARD_SOURCE = inspect.getsource(compute_reward)

# --------------------------------------------------------------------------- models


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SymbolInfo(_M):
    qualname: str
    kind: Literal["class", "function", "method", "constant"]
    module: str
    lineno: int
    end_lineno: int
    signature: str = ""
    public: bool = True
    doc: str = ""


class PytestRun(_M):
    index: int
    exit_code: int
    duration_s: float
    counts: dict[str, int] = Field(default_factory=dict)
    outcomes: dict[str, str] = Field(default_factory=dict)


class ProfileReport(_M):
    expected_sha: str
    head_sha: str
    commit_ok: bool
    tag_peels_to_sha: bool
    worktree_clean: bool
    python_version: str
    pytest_version: str
    runs: list[PytestRun]
    deterministic: bool
    flaky_tests: list[str]
    p2p_universe: list[str]
    exports: list[str]
    symbol_map: dict[str, list[SymbolInfo]]


class PublicApi(_M):
    """A symbol hidden tests may import/call, e.g. module=``click.types``, qualname=``Foo`` or
    ``Context.bar``. `signature` is a ``def``-style signature, e.g.
    ``def bar(self, name, *, strict=False)`` (classes: the ``__init__`` call signature)."""

    module: str = Field(pattern=r"^click(\.[a-z_][a-z0-9_]*)*$")
    qualname: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
    change: Literal["add", "modify"]
    signature: str
    summary: str

    @property
    def path(self) -> str:
        return f"{self.module}.{self.qualname}"

    @property
    def attr(self) -> str:
        return self.qualname.split(".")[-1]


class FeatureProposal(_M):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,40}$")
    axis: Literal["types", "options", "formatting", "context", "termui_testing"]
    title: str
    summary: str
    behaviors: list[str] = Field(min_length=3)
    public_api: list[PublicApi] = Field(min_length=1)
    target_files: list[str] = Field(min_length=1)
    novelty_keywords: list[str] = Field(default_factory=list)
    est_loc: int = Field(ge=5, le=400)


class GateCheck(_M):
    name: str
    passed: bool
    detail: str = ""


class NoveltyVerdict(_M):
    proposal_id: str
    passed: bool
    checks: list[GateCheck]


class Plan(_M):
    base_sha: str
    main_head: str | None
    main_checked: bool
    proposals: list[FeatureProposal]
    verdicts: list[NoveltyVerdict]
    selected: list[str]
    rounds: int = 1


class LintResult(_M):
    passed: bool
    violations: list[str] = Field(default_factory=list)


class TaskSpec(_M):
    task_id: str
    axis: str
    title: str
    instruction_md: str
    public_api: list[PublicApi]
    behaviors: list[str]
    lint: LintResult


class EditOp(_M):
    path: str
    op: Literal["search_replace", "full_file"]
    search: str | None = None
    replace: str | None = None
    content: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> "EditOp":
        if self.op == "search_replace":
            if not self.search or self.replace is None:
                self.op = "full_file"; self.content = self.content or self.replace or ""; return self
        elif self.content is None:
            raise ValueError("full_file needs `content`")
        return self


class EditSet(_M):
    source_edits: list[EditOp] = Field(min_length=1)
    test_content: str
    f2p: list[str] = Field(min_length=1, description="test function names (not node ids) that must fail->pass")
    notes: str = ""


class SpecAuditItem(_M):
    test: str
    derivable: bool
    reason: str = ""


class SpecAudit(_M):
    passed: bool
    items: list[SpecAuditItem] = Field(default_factory=list)
    deterministic_findings: list[str] = Field(default_factory=list)
    llm_ran: bool = True


class GateResult(_M):
    name: str
    passed: bool
    detail: str = ""


class Candidate(_M):
    task_id: str
    spec: TaskSpec
    edit_set: EditSet
    patch: str
    f2p: list[str]  # node ids relative to repo root
    p2p: list[str]
    test_module: str
    gates: list[GateResult]
    spec_audit: SpecAudit
    attempts: int = 1
    nop_failure_summaries: dict[str, str] = Field(default_factory=dict)


class ValidationAttempt(_M):
    iteration: int
    lint_passed: bool
    lint_findings: list[str] = Field(default_factory=list)
    nop_reward: float | None = None
    oracle_reward: float | None = None
    passed: bool
    runner: str
    failure_digest: str = ""
    repaired_with: str = ""


class ValidationReport(_M):
    task_id: str
    passed: bool
    attempts: list[ValidationAttempt]


class MutantResult(_M):
    mutant_id: str
    operator: str
    file: str
    line: int
    original: str
    mutated: str
    reward: float | None
    killed: bool
    killed_by: str = ""
    runner: str


class MutationReport(_M):
    task_id: str
    results: list[MutantResult]
    killed: int
    evaluated: int
    kill_rate: float
    passed: bool
    runner: str


class StageTiming(_M):
    stage: str
    task_id: str | None = None
    seconds: float


def dump_json(model: BaseModel, path: str | Path) -> None:
    write_lf(path, model.model_dump_json(indent=2) + "\n")


def load_json(model_cls: type[BaseModel], path: str | Path):
    return model_cls.model_validate_json(Path(path).read_text(encoding="utf-8"))


def pretty(obj) -> str:
    return json.dumps(obj, indent=2, sort_keys=True)
