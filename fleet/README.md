# Fleet

Evidence-first repository-to-task pipeline emitting **Harbor v1.4** and **Prime Intellect `verifiers`** task datasets. See [`../README.md`](../README.md) for the high-level overview and [`../deep_research/notes/decisions.md`](../deep_research/notes/decisions.md) for design notes.

## Install

```bash
uv tool install --editable ./fleet
```

With `~/.local/bin` on `PATH`, `fleet` runs from any directory:

```bash
fleet --help
fleet scan /path/to/any/repo
```

To refresh after dependency changes or uninstall:

```bash
uv tool install --editable ./fleet --reinstall
uv tool uninstall fleet
```

## Unified End-to-End Pipeline (`fleet run`)

```bash
fleet run owner/repo \
  --repo-path /path/to/clone \
  --out ./tasks_out \
  --max-commits 200 --max-changes 100 --limit 25 \
  --screen-repeats 1 --survivor-repeats 2 \
  --max-spend-usd 1.00
```

`fleet run` executes all five resumable stages under `.fleet/OWNER--REPO/`:

1. **Stage 1 (`filter`):** Static diff filtering + Python AST comment/docstring screening (`filtered_candidates.json`).
2. **Stage 2 (`eras` + `setup`):** Dependency-era grouping (`eras.json`), 4-tier Python runtime resolution (3.7–3.15), and deterministic `uv`/`pip` recipe generation (`recipes.json`, cached in `recipe_memory.json`).
3. **Stage 3 (`validate`):** Sandboxed before/after pytest execution (`validation/<sha>/`), cross-era support (`environment_changed: true`), customizable screen → survivor repeats, `missing_interface_f2p` feature promotion, `setuptools_scm` `write_to` stubs, and sibling P2P guards for new-only test files.
4. **Stage 4 (`review`):** Deterministic triage followed by the OpenRouter post-sandbox reviewer (`reviews/<sha>/`) with `BudgetTracker` ceiling and `check_verdict()` leak/interface verification.
5. **Stage 5 (`emit`):** Emits Harbor v1.4 task folders plus dataset-root `manifest.json` and `verifiers_env.py`.

### Offline (`$0` API) Review Mode

```bash
# Export deterministic Stage-4 packets without calling OpenRouter
fleet review .fleet/OWNER--REPO --dump-packets

# Validate externally produced verdicts through check_verdict() and emit tasks
fleet review .fleet/OWNER--REPO --import-verdicts ./verdicts
fleet emit .fleet/OWNER--REPO --out ./tasks_out
```

---

## Individual Stages

### 1. Initial History Filtering (`fleet filter`)

```bash
fleet filter owner/repo --repo-path /path/to/existing/clone
fleet filter owner/repo --max-commits 200 --max-changes 100 --limit 25
```

- Writes `.fleet/OWNER--REPO/filtered_candidates.json` without GitHub API calls, LLM calls, or container runs.
- Classifies paths into `source`, `test`, `docs`, and `config` (handling dotfiles, `requirements/*.in`/`.txt`, CI configs, and nested test fixtures while preserving test framework source files such as `django/test/client.py`).
- Uses `ast.parse` (with `SyntaxWarning` muted on legacy files) to drop comment-, docstring-, formatting-, and version-bump-only Python edits while keeping source-only fixes eligible.
- No default 400-line cap (`--max-source-files` is optional).

### 2. Dependency Eras & 4-Tier Python Runtime Selection (`fleet eras`)

```bash
fleet eras .fleet/OWNER--REPO
```

Groups commits by committed dependency declarations (Python lockfiles/`pyproject.toml`/`setup.cfg`/`setup.py`/`requirements/`/`tox.ini`/`.python-version`, plus Go `go.mod`/`go.sum` and C/C++ CMake/Meson/Conan/vcpkg/submodules) so commits in the same era share one Docker image.

`fleet.history.python_runtime.resolve_snapshot(repo, ref)` selects a CPython minor from `3.7–3.15` via a **4-tier deterministic ladder** (without executing repo code):
1. Explicit pins (`.python-version`, `.tool-versions`, `runtime.txt`)
2. `tox` `envlist` / `env_list` (ignoring side-env `base_python` overrides)
3. GitHub Actions CI workflow matrices (`.github/workflows/*.yml`, skipping docs/deploy/release workflows)
4. PyPI classifiers and `requires-python` / Poetry `^`/`~` constraints bounded by `commit_date`

`fleet.setup.build_python_recipe()` turns each resolved era into a runnable `uv` (Python ≥ 3.8, honoring `UV_EXCLUDE_NEWER`) or `pip` (Python 3.7) recipe, injects `SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0` when VCS versioning is declared, and uninstalls the target package from `site-packages` so shared era images never leak future commits.

### 3. Container Validation (`fleet validate`)

- Prefers gVisor (`runsc`) when Docker offers it (`FLEET_SANDBOX_RUNTIME=auto|runsc|runc`), disables networking, mounts checkouts read-only, and excludes `.git`.
- **Cross-era PRs:** runs `before` in `base_era` and `after` in `fixed_era`, transparently recording `environment_changed: true` and `changed_manifests`.
- **Customizable repeats:** screens once by default (`--screen-repeats 1`), then runs extra paired repeats only for survivors (`--survivor-repeats 2`) to quarantine flaky tests without wasting runs on drops.
- **`missing_interface_f2p`:** promotes clean `ImportError`/`AttributeError` collection-time failures on new features to Stage 4 review instead of dropping them blindly.
- **VCS version stubs:** automatically writes a minimal `0.0.0` stub when `pyproject.toml` declares a gitignored `setuptools_scm` / `hatch-vcs` version file absent from the `git archive` snapshot.

### 4. Post-Sandbox Review (`fleet review`)

- Deterministic `triage()` drops 0-F2P and broken-regression commits before spending tokens.
- `build_packet()` supplies commit message, source/test diffs, F2P errors, module-level `collection_errors`, and AST `code_facts` (including class-qualified definitions).
- `check_verdict()` rejects verdicts that leak test names, test/source filenames, fix code lines, or edit/diff phrasing, or omit required interface names — retrying automatically up to `VERDICT_RETRIES = 2`.

### 5. Dual Emitter: Harbor v1.4 + Prime Intellect `verifiers` (`fleet emit`)

Each kept task is written to `<out_dir>/<org>__<repo>__<sha12>/`:
- `task.toml` (`schema_version = "1.4"`, `network_mode = "no-network"`, `[metadata.fleet]` evidence ledger, validated with `tomllib`)
- `instruction.md` (leak-free problem statement)
- `environment/Dockerfile` (era dependencies + `.git`-free `repo.tar.gz` + offline editable `base_sha` install for CLI entrypoints and `setuptools_scm` `_version.py`)
- `solution/patch.diff` and `solution/solve.sh`
- `tests/overlay/` (conflict-free fixed test files), `tests/test.patch`, and `tests/test.sh` (writing `/logs/verifier/reward.{txt,json}`)

At `<out_dir>/` root:
- `manifest.json` (dataset index, funnel counts, per-task metadata)
- `verifiers_env.py` (`FleetHarborTaskset` + customizable `load_environment(rubric=...)`)

---

## Symbol Graph (`fleet scan` & `viewer.html`)

Start with [GRAPH.md](GRAPH.md) for architecture and runnable examples.

```bash
fleet scan <path> [--out repo_graph.json] [--languages python,rust,javascript,typescript]
```

Open `viewer.html` locally in a browser and load `repo_graph.json` to inspect files, extracted symbols, resolved imports/imported-by edges, and the interactive 3D force-directed graph.

## Tests

```bash
pytest fleet/tests
```
