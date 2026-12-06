"""Stage 1 - profile the pinned Click checkout.

* verifies HEAD == pinned SHA (and that the annotated tag 8.5.1 peels to it),
* builds a pinned venv and runs the suite 3x with pytest-json-report, intersecting outcomes
  to get the deterministic pass_to_pass universe,
* builds an AST symbol map of ``src/click``.
"""
from __future__ import annotations

import ast
import json
import sys
import time
from pathlib import Path

from .schemas import (
    CLICK_SHA,
    CLICK_TAG,
    PYTEST_FLAGS,
    PYTEST_JSON_REPORT_VERSION,
    PYTEST_VERSION,
    ProfileReport,
    PytestRun,
    SymbolInfo,
    dump_json,
    run,
)


# ------------------------------------------------------------------ commit verification
def verify_commit(repo: Path) -> dict:
    head = run(["git", "rev-parse", "HEAD"], cwd=repo, check=True).stdout.strip()
    # annotated tag: must peel with ^{commit}; the tag object SHA is NOT the commit SHA
    peeled = run(["git", "rev-parse", f"{CLICK_TAG}^{{commit}}"], cwd=repo).stdout.strip()
    status = run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo).stdout.strip()
    return {
        "head_sha": head,
        "commit_ok": head == CLICK_SHA,
        "tag_peels_to_sha": peeled == CLICK_SHA,
        "worktree_clean": status == "",
    }


# ------------------------------------------------------------------ environment
def ensure_venv(repo: Path, venv_dir: Path) -> Path:
    """Create (once) a venv with Click (editable) + the exact pytest pins used in the task image."""
    py = venv_dir / "bin" / "python"
    if not py.exists():
        run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        run(
            [
                str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                f"pytest=={PYTEST_VERSION}", f"pytest-json-report=={PYTEST_JSON_REPORT_VERSION}",
            ],
            check=True,
            timeout=600,
        )
        run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-e", str(repo)],
            check=True, timeout=600)
    return py


def pytest_cmd(py: Path, report: Path, targets: list[str]) -> list[str]:
    return [
        str(py), "-m", "pytest", *PYTEST_FLAGS, "-q", "--no-header",
        "--json-report", f"--json-report-file={report}", *targets,
    ]


def read_outcomes(report_path: Path) -> tuple[dict[str, str], dict[str, int]]:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    outcomes = {t["nodeid"]: t["outcome"] for t in data.get("tests", [])}
    return outcomes, dict(data.get("summary", {}))


def run_pytest_once(py: Path, repo: Path, index: int, out_dir: Path) -> PytestRun:
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / f"profile-run-{index}.json"
    t0 = time.monotonic()
    proc = run(pytest_cmd(py, report, ["tests"]), cwd=repo, timeout=1800)
    dur = time.monotonic() - t0
    if not report.exists():
        raise RuntimeError(f"pytest run {index} produced no report:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    outcomes, counts = read_outcomes(report)
    return PytestRun(index=index, exit_code=proc.returncode, duration_s=round(dur, 2),
                     counts=counts, outcomes=outcomes)


# ------------------------------------------------------------------ AST symbol map
def _sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"({ast.unparse(node.args)}){ret}"


def _doc(node: ast.AST) -> str:
    d = ast.get_docstring(node) or ""  # type: ignore[arg-type]
    return d.strip().splitlines()[0] if d.strip() else ""


def symbols_for_module(mod: str, tree: ast.Module) -> list[SymbolInfo]:
    out: list[SymbolInfo] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(SymbolInfo(qualname=node.name, kind="function", module=mod, lineno=node.lineno,
                                  end_lineno=node.end_lineno or node.lineno, signature=_sig(node),
                                  public=not node.name.startswith("_"), doc=_doc(node)))
        elif isinstance(node, ast.ClassDef):
            out.append(SymbolInfo(qualname=node.name, kind="class", module=mod, lineno=node.lineno,
                                  end_lineno=node.end_lineno or node.lineno,
                                  signature="(" + ", ".join(ast.unparse(b) for b in node.bases) + ")",
                                  public=not node.name.startswith("_"), doc=_doc(node)))
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append(SymbolInfo(
                        qualname=f"{node.name}.{sub.name}", kind="method", module=mod, lineno=sub.lineno,
                        end_lineno=sub.end_lineno or sub.lineno, signature=_sig(sub),
                        public=not (node.name.startswith("_") or (sub.name.startswith("_") and not sub.name.startswith("__"))),
                        doc=_doc(sub)))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    out.append(SymbolInfo(qualname=t.id, kind="constant", module=mod, lineno=node.lineno,
                                          end_lineno=node.end_lineno or node.lineno, public=not t.id.startswith("_")))
    return out


def build_symbol_map(repo: Path) -> tuple[dict[str, list[SymbolInfo]], list[str]]:
    src = repo / "src" / "click"
    sym: dict[str, list[SymbolInfo]] = {}
    exports: list[str] = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(repo / "src").with_suffix("")
        mod = ".".join(rel.parts)
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        sym[mod] = symbols_for_module(mod, tree)
        if mod == "click":
            for n in tree.body:
                if isinstance(n, ast.ImportFrom):
                    exports += [a.asname or a.name for a in n.names]
    return sym, sorted(set(exports))


# ------------------------------------------------------------------ orchestration
def profile(repo: Path, artifacts: Path, runs: int = 3) -> ProfileReport:
    repo = repo.resolve()
    artifacts = artifacts.resolve()
    info = verify_commit(repo)
    if not info["commit_ok"]:
        raise SystemExit(f"repo HEAD {info['head_sha']} != pinned {CLICK_SHA}")
    py = ensure_venv(repo, artifacts / "venv")
    ver = run([str(py), "-c", "import sys,pytest;print(sys.version.split()[0], pytest.__version__)"],
              check=True).stdout.split()
    results = [run_pytest_once(py, repo, i + 1, artifacts / "profile_runs") for i in range(runs)]

    all_ids = set().union(*(set(r.outcomes) for r in results))
    flaky = sorted(i for i in all_ids if len({r.outcomes.get(i, "<missing>") for r in results}) > 1)
    p2p = sorted(i for i in all_ids if all(r.outcomes.get(i) == "passed" for r in results))
    symbol_map, exports = build_symbol_map(repo)
    # Keep the JSON small: drop per-test outcomes after the intersection is computed.
    slim = [r.model_copy(update={"outcomes": {}}) for r in results]
    report = ProfileReport(
        expected_sha=CLICK_SHA, head_sha=info["head_sha"], commit_ok=info["commit_ok"],
        tag_peels_to_sha=info["tag_peels_to_sha"], worktree_clean=info["worktree_clean"],
        python_version=ver[0], pytest_version=ver[1], runs=slim,
        deterministic=not flaky and len({tuple(sorted(r.outcomes.items())) for r in results}) == 1,
        flaky_tests=flaky, p2p_universe=p2p, exports=exports, symbol_map=symbol_map,
    )
    dump_json(report, artifacts / "profile.json")
    return report
