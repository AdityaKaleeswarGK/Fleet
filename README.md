# Fleet (`Stress_stack`)

An evidence-first repository-to-task pipeline: point `fleet` at a real Git repository and get back container-verified coding tasks emitted for **Harbor v1.4** and **Prime Intellect `verifiers`** (`prime-rl` / `vf-eval`), with acceptance decided by measured container runs and deterministic audit checks rather than model opinion alone.

## Architecture

![Fleet Architecture](assets/architecture.svg)

`fleet` runs five resumable sequential stages (or one unified command, `fleet run`) under `.fleet/<OWNER>--<REPO>/`:

1. **Stage 1 — Commit-First Static Filter (`fleet filter`):** Walks mainline history (`--first-parent`), reconstructs true `base_sha` (`parents[0]`) and `fixed_sha`, classifies every changed file (`SOURCE`, `TEST`, `DOCS`, `CONFIG`), and screens Python source edits via `ast.parse` to drop comment-, docstring-, formatting-, and version-bump-only changes without executing repository code. Retains both test-bearing and source-only fixes (no 400-line cap).
2. **Stage 2 — Dependency Eras & Deterministic Setup (`fleet eras`, `setup.py`):** Groups commits with identical dependency declarations into **dependency eras** (one Docker image per era) with date-pinned resolution (`UV_EXCLUDE_NEWER` / `PIP_UPLOADED_PRIOR_TO`). Resolves Python `3.7–3.15` via a **4-tier deterministic ladder** (explicit pins → `tox` → GitHub Actions CI → PyPI classifiers / `requires-python` / Poetry bounded by commit date), auto-builds `uv`/`pip` recipes with `SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0`, uninstalls the target package from `site-packages` to prevent leakage, and caches proven recipes in `RecipeMemory` (with optional bounded setup-agent repair).
3. **Stage 3 — Sandboxed Validation & Judge (`fleet validate`):** Runs paired `before` and `after` pytest containers (network-disabled, read-only, preferring gVisor `runsc` when available). Supports cross-era PRs (`before` in `base_era`, `after` in `fixed_era`, tagged `environment_changed: true`), customizable two-stage repeats (`--screen-repeats 1 --survivor-repeats 2`), `missing_interface_f2p` feature promotion, `setuptools_scm`/`hatch-vcs` `write_to` stubs, sibling P2P guards for new-only test files, and optional `--base-run` / `--hunk-probes`.
4. **Stage 4 — Triage, Reviewer Agent & `check_verdict()` Gate (`fleet review`):** Deterministic `triage()` drops zero-F2P and broken-regression commits before any LLM call. The OpenRouter reviewer agent (`BudgetTracker`-capped) inspects packets + read-only Git tools and submits structured verdicts checked by `check_verdict()` (blocking leaked test names, test/source filenames, quoted fix lines, edit/diff language, and unverified interface names; up to 2 automatic retries). Supports `$0` offline review via `--dump-review-packets` / `--import-verdicts`.
5. **Stage 5 — Dual Emission (`fleet emit`):** Emits **Harbor v1.4** task folders (`task.toml` validated via `tomllib`, `instruction.md`, `environment/Dockerfile` with offline editable `base_sha` install + `.git`-free `repo.tar.gz`, `solution/patch.diff` + `solve.sh`, `tests/overlay/` + `test.patch` + `test.sh` writing `/logs/verifier/reward.{txt,json}`) alongside dataset-root `manifest.json` and **Prime Intellect `verifiers`** (`verifiers_env.py` with `FleetHarborTaskset` and customizable `load_environment(rubric=...)`).

---

## Install

```bash
uv tool install --editable .
# or inside a virtualenv:
pip install -e .
```

To refresh after dependency changes or uninstall:

```bash
uv tool install --editable . --reinstall
uv tool uninstall fleet
```

## Quickstart

```bash
# End-to-end sequential run with a hard API spend ceiling
fleet run owner/repo \
  --repo-path /path/to/local/clone \
  --out ./emitted_tasks \
  --max-commits 200 --max-changes 100 --limit 25 \
  --screen-repeats 1 --survivor-repeats 2 \
  --max-spend-usd 1.00

# Offline ($0 API) packet export / external verdict import workflow
fleet review .fleet/OWNER--REPO --dump-packets
fleet review .fleet/OWNER--REPO --import-verdicts ./verdicts
fleet emit .fleet/OWNER--REPO --out ./emitted_tasks
```

### Individual Stage Commands

```bash
fleet filter owner/repo --repo-path /path/to/clone   # Stage 1: static filter -> filtered_candidates.json
fleet eras .fleet/OWNER--REPO                        # Stage 2: dependency eras + 4-tier Python resolution
fleet validate .fleet/OWNER--REPO                    # Stage 3: Docker/gVisor validation
fleet review .fleet/OWNER--REPO --max-spend-usd 1.0  # Stage 4: triage + review agent + check_verdict()
fleet emit .fleet/OWNER--REPO --out ./emitted_tasks  # Stage 5: Harbor v1.4 + Prime verifiers bundle
```

### Symbol Graph (`fleet scan` & `viewer.html`)

Fleet also includes a multi-language AST / Tree-sitter symbol graph engine (Python, Rust, JS/TS, Go, Java). See [GRAPH.md](GRAPH.md) for details.

```bash
fleet scan /path/to/repo --out repo_graph.json
```

Open [viewer.html](viewer.html) in a browser and drop `repo_graph.json` to inspect files, resolved imports/used-by edges, and an interactive 3D force-directed graph.

## Scope & Branches

- **Python:** Complete end-to-end pipeline (Stages 1–5).
- **Other languages (Go, C/C++, Rust, JS/TS, Java):** Symbol graph (`fleet scan`), static path/comment screening, and Go/C/C++ dependency-era infrastructure are preserved under `src/fleet/` for future container-validator expansion.
- **Prior prototype:** The earlier v1 branch is preserved on [`alt_idea`](../../tree/alt_idea).

## Tests

```bash
pytest tests
```

## Layout

```text
.
├── README.md
├── GRAPH.md                  # symbol graph overview
├── pyproject.toml
├── viewer.html               # 3D force-graph viewer for `fleet scan`
├── assets/architecture.svg   # pipeline diagram
├── examples/
├── src/fleet/
│   ├── commands.py           # CLI (`run`, `filter`, `eras`, `validate`, `review`, `emit`, `scan`, `mine`)
│   ├── pipeline_runner.py    # resumable sequential orchestrator
│   ├── setup.py              # deterministic Python recipe builder, RecipeMemory, optional repair
│   ├── validation.py         # Docker/gVisor runner, judge, cross-era & survivor repeats
│   ├── review.py             # triage, packet builder, review agent loop, check_verdict gate
│   ├── agent.py              # OpenRouter client + BudgetTracker ceiling
│   ├── runtime_review.py     # runtime-capable probe investigator (source-only commits)
│   ├── history/              # filter, patch/content AST screening, eras, 4-tier python_runtime
│   ├── emitter/              # Harbor v1.4 (`harbor.py`) + Prime Intellect (`verifiers.py`)
│   └── graph/                # Tree-sitter / AST symbol graph + import bindings
└── tests/                    # unit & integration tests
```
