# Stress Stack (`fleet`)

An evidence-first repository-to-task pipeline: point `fleet` at a real Git repository and get back container-verified coding tasks emitted for **Harbor v1.4** and **Prime Intellect `verifiers`** (`prime-rl` / `vf-eval`), with acceptance decided by measured container runs and deterministic audit checks rather than model opinion alone.

## Pipeline Overview

`fleet` runs five resumable sequential stages (or one unified command, `fleet run`) under `.fleet/<OWNER>--<REPO>/`:

1. **Stage 1 — Commit-First Static Filter (`fleet filter`)**
   - Walks mainline history (`--first-parent`), reconstructs true `base_sha` (`parents[0]`) and `fixed_sha`, classifies every changed file (`source`, `test`, `docs`, `config`), and screens Python source edits with `ast.parse` to drop comment/docstring/formatting/version-bump-only changes without executing repository code.
   - Retains source-only fixes alongside test-bearing commits; no hard 400-line cap.
2. **Stage 2 — Dependency Eras & Deterministic Runtime Setup (`fleet eras`, `setup.py`)**
   - Groups commits with identical dependency declarations into **dependency eras** (one Docker image per era, not per commit) with date-pinned package resolution (`UV_EXCLUDE_NEWER` / `PIP_UPLOADED_PRIOR_TO`).
   - Resolves Python versions (3.7–3.15) via a **4-tier deterministic ladder**: explicit pins (`.python-version`, `.tool-versions`, `runtime.txt`) → `tox` `envlist` → GitHub Actions CI workflows → PyPI classifiers / `requires-python` (including Poetry `^`/`~` bounds) constrained by commit date.
   - Auto-builds `uv`/`pip` era recipes, injects `SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0` when VCS versioning is declared, uninstalls the target package from `site-packages` to prevent future-commit leakage, and caches proven recipes in `RecipeMemory` (with optional bounded setup-agent repair).
3. **Stage 3 — Sandboxed Validation (`fleet validate`)**
   - Runs `before` (base code + fixed tests) and `after` (fixed code + fixed tests) inside network-disabled, read-only containers (preferring gVisor `runsc` when available).
   - Supports **cross-era PRs** (`before` in `base_era`, `after` in `fixed_era`, tagged `environment_changed: true`), customizable two-stage repeats (`--screen-repeats 1 --survivor-repeats 2`), `missing_interface_f2p` feature promotion (when tests fail at import time on base because a new symbol doesn't exist yet), deterministic `setuptools_scm` `write_to` stubs, and automatic sibling P2P guards for new-only test files.
   - Optional `--base-run` (pre-existing failure separation) and `--hunk-probes` (per-hunk revert adequacy checks).
4. **Stage 4 — Triage & Post-Sandbox Review (`fleet review`)**
   - Deterministic `triage()` drops zero-F2P and regression-breaking commits before any LLM call.
   - An OpenRouter reviewer agent (`BudgetTracker`-capped) classifies `kind`, `failure_cause`, `required_interface`, test coverage, `keep`/`drop`, and drafts a leak-free user-facing problem statement.
   - Every verdict passes Fleet's deterministic `check_verdict()` gate (blocking leaked test names, test/source filenames, quoted fix lines, edit/diff language, and unverified interface names), returning failures for bounded retry.
   - Supports `$0` offline review workflows via `--dump-review-packets` and `--import-verdicts`.
5. **Stage 5 — Dual Emission (`fleet emit`)**
   - **Harbor v1.4** task directories (`task.toml` validated via `tomllib`, `instruction.md`, `environment/Dockerfile` with offline editable `base_sha` install + `.git`-free `repo.tar.gz`, `solution/patch.diff` + `solve.sh`, `tests/overlay/` + `test.patch` + `test.sh` writing `/logs/verifier/reward.{txt,json}`).
   - **Prime Intellect `verifiers`** dataset root (`manifest.json` + `verifiers_env.py` exposing `FleetHarborTaskset` and customizable `load_environment(rubric=...)` so downstream RL consumers control reward shaping).

## Quickstart

```bash
# Install Fleet in editable mode
uv tool install --editable ./fleet

# End-to-end sequential run with a hard API spend cap
fleet run owner/repo \
  --repo-path /path/to/local/clone \
  --out ./emitted_tasks \
  --screen-repeats 1 \
  --survivor-repeats 2 \
  --max-spend-usd 1.00

# Offline ($0 API) packet export / external verdict import workflow
fleet run owner/repo --repo-path /path/to/clone --skip-validate --dump-review-packets
fleet run owner/repo --repo-path /path/to/clone --skip-validate --import-verdicts ./verdicts --out ./emitted_tasks
```

See [fleet/README.md](fleet/README.md) for detailed CLI options, graph scanning (`fleet scan` + `viewer.html`), and stage-by-stage usage.

## Scope & Language Support

- **Python:** Full end-to-end pipeline (filtering, eras, runtime resolution, container validation, review, Harbor v1.4 + `verifiers` emission).
- **Other languages (Go, C/C++, Rust, JS/TS, Java):** Existing symbol-graph (`fleet scan`), static path/comment filtering, and Go/C/C++ dependency-era infrastructure remain intact in `fleet/src/fleet/` for future container-validator expansion.
- **Prior prototype:** The earlier `stress_stack` v1 branch is preserved on [`alt_idea`](../../tree/alt_idea).

## Repository Layout

```text
stress_stack/
├── README.md                     # this file
├── fleet/                        # Fleet package + test suite
│   ├── README.md                 # CLI reference & stage documentation
│   ├── GRAPH.md                  # symbol graph overview
│   ├── viewer.html               # 3D force-graph viewer for `fleet scan`
│   ├── src/fleet/
│   │   ├── commands.py           # CLI entrypoints (`run`, `filter`, `eras`, `validate`, `review`, `emit`, `scan`, `mine`)
│   │   ├── pipeline_runner.py    # unified resumable sequential orchestrator
│   │   ├── setup.py              # deterministic Python recipe builder, RecipeMemory, optional repair
│   │   ├── validation.py         # Docker/gVisor sandbox runner, judge, cross-era & survivor repeats
│   │   ├── review.py             # triage, packet builder, review agent loop, check_verdict gate
│   │   ├── agent.py              # OpenRouter client + BudgetTracker ceiling
│   │   ├── history/              # filter, patch/content AST screening, eras, 4-tier python_runtime
│   │   ├── emitter/              # Harbor v1.4 (`harbor.py`) + Prime Intellect (`verifiers.py`)
│   │   └── graph/                # tree-sitter / AST symbol graph + import bindings
│   └── tests/                    # unit & integration tests
├── deep_research/                # prior-art study, papers, and architecture decisions
└── graph_audit/                  # recorded experiment reports & pipeline status
```
