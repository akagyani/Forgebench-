# ForgeBench

Deterministic task factory for the Innodata AI Hackathon (Track 1). It takes `pallets/click` pinned to
`cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` (tag `8.5.1`) and produces five feature-development tasks in
**Harbor 0.25** format, each backed by machine-checked validation and mutation evidence.

## Run it

```bash
pip install -e .                                   # Python 3.12, WSL2/Linux filesystem
export ANTHROPIC_API_KEY=...                       # or GEMINI_API_KEY; FORGEBENCH_MODEL overrides the model
forgebench --repo click-base init-repo             # clone Click and checkout the pinned SHA
forgebench --repo click-base run-all               # stages 1-7 + evidence pack
```

Each stage also runs alone and reads the previous stage's JSON from `artifacts/`:
`profile`, `plan`, `specify`, `synthesize`, `package`, `validate`, `mutate`, `report`
(`--task <id>` limits to one task; `--runner harbor|local|auto` on validate/mutate).

## Pipeline

| # | Module | What it does | Gate |
|---|---|---|---|
| 1 | `profiler` | Verifies `HEAD == SHA` (the tag is annotated, so it is peeled with `^{commit}`), runs the suite 3x in a pinned venv (`-p no:randomly -p no:cacheprovider`), builds an AST symbol map | outcome sets identical across runs; flaky tests excluded from P2P |
| 2 | `planner` | LLM proposes additive features over 5 axes (`types, options, formatting, context, termui_testing`) | novelty gate: symbol collision, `git log --all -S`, post-pin `origin/main` pickaxe + tree grep, `CHANGES.md`, shape. Fails closed if `origin/main` is unreachable |
| 3 | `specifier` | LLM writes `instruction.md` (behaviour + exact interface, never how) | deterministic anti-leakage linter (file paths, line numbers, private names, diff markup, code bodies, test/grading words, missing API names) |
| 4 | `synthesizer` | LLM returns an **edit set** (JSON `search_replace`/`full_file`) + test module; edits are applied to a throw-away clone, `git diff` produces the patch | edits apply exactly once -> compiles -> test-file rules -> `git apply --check` on a fresh clone -> **nop: every feature test fails** -> solution: all pass and **0 of 2434 pinned tests regress** -> API signature conformance -> patch-aware leak lint -> spec audit |
| 5 | `packager` | Harbor task folder; `task.toml` validated with Harbor's own `TaskConfig` | LF-only check on every file |
| 6 | `validator` | `harbor lint`, `nop` must score 0.0, `oracle` 1.0; up to 3 self-healing iterations that feed the failure digest back to the synthesizer | |
| 7 | `mutator` | AST-guided text-spliced mutants on lines the solution added; patch regenerated with `git diff`; oracle run per mutant | killed/evaluated >= 2/3 over >= 3 mutants; one strengthening round on failure |
| - | `reporter` | `evidence/summary.json`, `EVIDENCE.md`, timings, LLM token/latency log, repair traces | `certified` lists only tasks validated **and** mutated through real Harbor/Docker |

### Spec audit (stage 4)
A static pass requires every message-like literal, exception name and unusual exit code asserted by a test to
appear in the statement. A second, independent LLM call sees only the statement and the tests (no solution) and must
say, per test, whether a correct implementation following the statement alone is guaranteed to pass. Gaps cause the
statement to be revised (and re-linted), not the tests silently loosened.

## Verifier contract (`tests/test.sh`)

* Runs in the agent's container (`verifier.environment_mode = "shared"`): the feature tests are copied into the
  repo's `tests/` so Click's `conftest.py` fixtures (`runner`) resolve. New symbols are imported *inside* test
  functions, so collection survives the `nop` baseline.
* Restores the pinned `tests/` tree from the fixed SHA first (agents cannot weaken P2P tests or `conftest.py`).
* `trap finalize EXIT` always writes one float to `/logs/verifier/reward.txt`: `0.0` if any P2P test fails or on any
  crash/missing report, `1.0` if all P2P and F2P pass, else `passed_f2p / total_f2p`. The arithmetic lives in
  `schemas.compute_reward` and is copied verbatim into `tests/grade.py`.
* `pytest -p no:randomly -p no:cacheprovider`, pinned `pytest==8.4.1`, `pytest-json-report==1.5.0`.

`harbor lint` reports one finding, `shared-verifier`, by design (see above); the validator ignores that single rule.
Harbor's separate-verifier mode moves agent output only through declared `artifacts`, and the tests must run against the
agent's modified checkout, so shared mode is the faithful choice.

## Self-containment, secrets, line endings

* Every `environment/Dockerfile` is `FROM python:3.12-slim`, clones `https://github.com/pallets/click.git`, checks out the
  40-character SHA and asserts `git rev-parse HEAD` equals it. No local-only images.
* API keys come only from `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` via litellm; `.env` is git-ignored; LLM traces store
  prompts and replies, never credentials.
* `.gitattributes` forces `eol=lf`; all generated files go through `write_lf`, and packaging asserts no CR byte exists.

## Tests

`pytest tests/` runs 22 offline tests (reward table, linter, audit, edit policy, mutation operators). With
`FORGEBENCH_CLICK_REPO=<clone>` and `artifacts/profile.json` present, it also runs integration tests against real Click:
the full gate chain accepts a good edit set, rejects a wrong solution (`solution_f2p_pass`) and a test that passes on the
unmodified repo (`nop_all_fail`), and the mutation gate kills >= 2/3 of mutants.
