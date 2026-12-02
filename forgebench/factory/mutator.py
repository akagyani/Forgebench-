"""Stage 7 - mutation testing of the reference solution (does the test-suite actually bite?).

AST-guided, text-spliced mutants are generated ONLY on lines the solution patch added.
For each selected mutant the patch is regenerated with `git diff` (so the mutant is a real,
applyable solution) and run through the oracle path; a mutant is *killed* when the reward
drops below 1.0. Gate: killed / evaluated >= 2/3 over >= 3 evaluated mutants.
"""
from __future__ import annotations

import ast
import math
import random
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .packager import with_solution
from .schemas import Candidate, MutantResult, MutationReport, ProfileReport, compute_reward, dump_json, run
from .synthesizer import (
    _env_for, apply_patch, git_apply_check, make_patch, make_sandbox, run_suite,
)
from .validator import docker_available, harbor_trial

_CMP = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.Gt: ast.LtE,
        ast.LtE: ast.Gt, ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}
_ARITH = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.FloorDiv: ast.Mult, ast.Mod: ast.Mult}


@dataclass(frozen=True)
class Mutation:
    operator: str
    file: str
    line: int
    col: int
    end_col: int
    original: str
    replacement: str


def added_lines(patch: str) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    cur: str | None = None
    new = 0
    for line in patch.splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else None
            if cur:
                out.setdefault(cur, set())
        elif line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
            new = int(m.group(1)) if m else 0
        elif cur and line.startswith("+"):
            out[cur].add(new)
            new += 1
        elif cur and line.startswith(" "):
            new += 1
    return {f: ls for f, ls in out.items() if f.endswith(".py") and f.startswith("src/")}


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}


def _annotation_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for n in ast.walk(tree):
        anns = []
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            anns = [n.returns] + [a.annotation for a in n.args.args + n.args.kwonlyargs + n.args.posonlyargs]
        elif isinstance(n, ast.AnnAssign):
            anns = [n.annotation]
        for a in anns:
            if a is not None:
                ids |= {id(x) for x in ast.walk(a)}
    return ids


def generate_mutations(rel: str, source: str, lines: set[int]) -> list[Mutation]:
    tree = ast.parse(source)
    parents = _parents(tree)
    skip = _annotation_nodes(tree)
    src_lines = source.splitlines()
    muts: list[Mutation] = []

    def span(node: ast.AST) -> tuple[int, int, int] | None:
        if node.lineno != node.end_lineno or node.lineno not in lines:  # type: ignore[attr-defined]
            return None
        line = src_lines[node.lineno - 1].encode()  # type: ignore[attr-defined]
        return node.lineno, len(line[: node.col_offset].decode()), len(line[: node.end_col_offset].decode())  # type: ignore[attr-defined]

    def add(op: str, node: ast.AST, repl: str) -> None:
        s = span(node)
        if s is None:
            return
        ln, c0, c1 = s
        orig = src_lines[ln - 1][c0:c1]
        if repl != orig:
            muts.append(Mutation(op, rel, ln, c0, c1, orig, repl))

    for node in ast.walk(tree):
        if id(node) in skip or not hasattr(node, "lineno"):
            continue
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP:
            m = ast.Compare(left=node.left, ops=[_CMP[type(node.ops[0])]()], comparators=node.comparators)
            add("cmp_flip", node, ast.unparse(m))
        elif isinstance(node, ast.BoolOp):
            m2 = ast.BoolOp(op=ast.Or() if isinstance(node.op, ast.And) else ast.And(), values=node.values)
            add("bool_flip", node, ast.unparse(m2))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            add("not_remove", node, ast.unparse(node.operand))
        elif isinstance(node, ast.Constant) and not isinstance(parents.get(node), (ast.JoinedStr, ast.FormattedValue)):
            par = parents.get(node)
            if isinstance(par, ast.Expr):  # docstring / bare string
                continue
            v = node.value
            if v is True or v is False:
                add("const_flip", node, "False" if v else "True")
            elif isinstance(v, int) and not isinstance(v, bool):
                add("const_int", node, str(v + 1))
            elif isinstance(v, str) and v and not (isinstance(par, ast.Subscript)):
                add("const_str", node, repr(v + "~"))
        elif isinstance(node, ast.Return) and node.value is not None and not (
                isinstance(node.value, ast.Constant) and node.value.value is None):
            add("return_none", node, "return None")
        elif isinstance(node, ast.If):
            s = span(node.test)
            if s:
                ln, c0, c1 = s
                add("if_negate", node.test, f"not ({src_lines[ln - 1][c0:c1]})")
        elif isinstance(node, ast.BinOp) and type(node.op) in _ARITH:
            m3 = ast.BinOp(left=node.left, op=_ARITH[type(node.op)](), right=node.right)
            add("arith_swap", node, ast.unparse(m3))
        elif isinstance(node, ast.Raise) and node.exc is not None:
            add("raise_remove", node, "pass")
    return sorted(set(muts), key=lambda m: (m.file, m.line, m.col, m.operator))


def apply_mutation(tree_root: Path, m: Mutation) -> bool:
    p = tree_root / m.file
    lines = p.read_text(encoding="utf-8").split("\n")
    row = lines[m.line - 1]
    if row[m.col:m.end_col] != m.original:
        return False
    lines[m.line - 1] = row[: m.col] + m.replacement + row[m.end_col:]
    new = "\n".join(lines)
    try:
        compile(new, m.file, "exec")
    except SyntaxError:
        return False
    p.write_text(new, encoding="utf-8", newline="\n")
    return True


def select_mutants(muts: list[Mutation], n: int, seed: str) -> list[Mutation]:
    """Deterministic, operator-diverse sample."""
    rng = random.Random(seed)
    by_op: dict[str, list[Mutation]] = {}
    for m in muts:
        by_op.setdefault(m.operator, []).append(m)
    for v in by_op.values():
        rng.shuffle(v)
    ops = sorted(by_op)
    rng.shuffle(ops)
    chosen: list[Mutation] = []
    while len(chosen) < n and any(by_op.values()):
        for op in ops:
            if by_op[op] and len(chosen) < n:
                chosen.append(by_op[op].pop())
    return chosen


def _importable(py: Path, tree: Path) -> bool:
    return run([str(py), "-c", "import click, click.core, click.types, click.termui, click.formatting"],
               cwd=tree, env=_env_for(tree)).returncode == 0


def mutate(cand: Candidate, profile: ProfileReport, repo: Path, artifacts: Path, tasks_dir: Path,
           evidence: Path, py: Path, n: int = 3, runner: str = "auto", pool: int = 12) -> MutationReport:
    repo, artifacts = repo.resolve(), artifacts.resolve()
    if runner == "auto":
        runner = "harbor" if docker_available() else "local"
    tid = cand.task_id
    base = make_sandbox(repo, artifacts / "sandbox" / f"{tid}-mutbase")
    apply_patch(base, cand.patch)
    pool_muts: list[Mutation] = []
    for rel, lines in sorted(added_lines(cand.patch).items()):
        pool_muts += generate_mutations(rel, (base / rel).read_text(encoding="utf-8"), lines)
    shutil.rmtree(base, ignore_errors=True)

    results: list[MutantResult] = []
    candidates = select_mutants(pool_muts, pool, tid)  # over-sample so stillborn ones can be replaced
    for idx, m in enumerate(candidates):
        if len(results) >= n:
            break
        tree = make_sandbox(repo, artifacts / "sandbox" / f"{tid}-mut{idx}")
        try:
            apply_patch(tree, cand.patch)
            if not apply_mutation(tree, m) or not _importable(py, tree):
                continue  # not compilable / stillborn (breaks import of click): not a meaningful mutant
            mpatch = make_patch(tree)
            applies, detail = git_apply_check(repo, mpatch, artifacts / "sandbox" / f"{tid}-mutcheck")
            if not applies:
                continue
            mid = f"{tid}-m{len(results) + 1}"
            if runner == "harbor":
                tmp = with_solution(tasks_dir / tid, mpatch, artifacts / "sandbox" / f"{tid}-mtask")
                reward, _ = harbor_trial(tmp, "oracle", evidence / "jobs" / tid, mid)
                shutil.rmtree(tmp, ignore_errors=True)
                by = ""
            else:
                report = run_suite(py, tree, cand.test_module, cand.edit_set.test_content,
                                   evidence / tid / "mutants" / f"{mid}.json")
                reward = compute_reward(report, cand.f2p, cand.p2p)
                out = {t["nodeid"]: t["outcome"] for t in report["tests"]}
                by = "f2p" if any(out.get(i) != "passed" for i in cand.f2p) else \
                     ("p2p" if reward < 1.0 else "")
            killed = reward is not None and reward < 1.0
            results.append(MutantResult(mutant_id=mid, operator=m.operator, file=m.file, line=m.line,
                                        original=m.original, mutated=m.replacement, reward=reward,
                                        killed=killed, killed_by=by if killed else "", runner=runner))
        finally:
            shutil.rmtree(tree, ignore_errors=True)

    killed = sum(r.killed for r in results)
    rate = killed / len(results) if results else 0.0
    report = MutationReport(task_id=tid, results=results, killed=killed, evaluated=len(results),
                            kill_rate=round(rate, 4), runner=runner,
                            passed=len(results) >= 3 and killed >= math.ceil(2 * len(results) / 3))
    dump_json(report, evidence / tid / "mutation.json")
    return report
