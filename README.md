# Fleet

Fleet mines historical commits directly from Git history, builds date-pinned dependency environments, verifies that each commit fixes failing tests inside isolated containers, and generates leak-checked problem statements. Each accepted task exports with a reproducible Dockerfile, reference patch, hidden test suite, and ready-to-use adapters for [Harbor](https://github.com/harbor-framework/harbor) and [Prime Intellect verifiers](https://github.com/PrimeIntellect-ai/verifiers).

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

## Architecture

![Fleet Architecture](assets/architecture.svg)

`fleet run` executes five resumable stages under `.fleet/<OWNER>--<REPO>/`:

| Stage | Command | What happens |
|---|---|---|
| **01 · Filter** | `fleet filter` | Walks mainline Git history, classifies changed files, and drops doc-, comment-, and formatting-only commits without executing repository code. |
| **02 · Setup** | `fleet eras` | Groups commits with identical dependencies into eras, resolves the Python version (`3.7–3.15`), and builds one date-pinned container image per era. |
| **03 · Sandbox** | `fleet validate` | Runs paired `before` and `after` tests inside network-disabled containers (Docker / gVisor), handling cross-era changes and repeating survivors to filter out flaky tests. |
| **04 · Review** | `fleet review` | Drops non-detecting commits deterministically, then uses a budget-capped reviewer agent (or `$0` offline mode) to classify the change, draft a problem statement, and enforce leak checks. |
| **05 · Emit** | `fleet emit` | Packages accepted tasks into self-contained Harbor v1.4 folders and a Prime Intellect `verifiers` entrypoint ready for evaluation or RL training. |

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

## Scope

- **Python:** Complete end-to-end pipeline (Stages 1–5).
- **Other languages (Go, C/C++, Rust, JS/TS, Java):** Symbol graph (`fleet scan`), static path/comment screening, and Go/C/C++ dependency-era infrastructure are preserved under `src/fleet/` for future container-validator expansion.
