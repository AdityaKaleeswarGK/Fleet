# Pipeline status — 2026-12-29

## Implemented (End-to-End Sequential Pipeline)

1. **Stage 1 (`fleet filter`):** Historical mainline commit discovery with reconstructible `base_sha`/`fixed_sha` pairs, refined path classification (`source`/`test`/`docs`/`config`, including dotfiles, `requirements/*`, and nested test fixtures), and Python AST comment/docstring/version-bump screening. Source-only fixes remain eligible; no default 400-line ceiling.
2. **Stage 2 (`fleet eras` + `setup.py`):** Dependency-era grouping (one Docker image per era), **4-tier deterministic Python runtime resolver** (pins → `tox` → GitHub Actions CI → PyPI classifiers / `requires-python` / Poetry bounded by `commit_date`, covering Python 3.7–3.15), deterministic `uv`/`pip` recipe builder with `SETUPTOOLS_SCM_PRETEND_VERSION` and target-package uninstallation, verified `RecipeMemory`, and optional bounded setup-agent repair.
3. **Stage 3 (`fleet validate`):** Docker/gVisor (`runsc` when available) sandbox validation supporting cross-era PRs (`before` in `base_era`, `after` in `fixed_era`, tagged `environment_changed: true`), customizable two-stage repeats (`--screen-repeats` → `--survivor-repeats`), `missing_interface_f2p` feature promotion, `setuptools_scm`/`hatch-vcs` `write_to` stubs, and sibling P2P regression guards for new-only test files.
4. **Stage 4 (`fleet review`):** Deterministic triage + post-sandbox reviewer agent with hard `BudgetTracker` dollar cap, class-scoped AST `code_facts`, `collection_errors` packet context, tightened `check_verdict()` leak/interface gate, and `$0` offline `--dump-review-packets` / `--import-verdicts` workflow.
5. **Stage 5 (`fleet emit` & `fleet run`):** Unified resumable `fleet run` CLI and dual emitter producing **Harbor v1.4** task folders (`task.toml`, `instruction.md`, `environment/Dockerfile` with offline editable `base_sha` install + `.git`-free `repo.tar.gz`, `solution/`, `tests/overlay/` + `test.patch` + `test.sh`) alongside **Prime Intellect `verifiers`** (`manifest.json` + customizable `verifiers_env.py`).

## Recorded experiments

- **Offline cross-repo blind verification (2026-12-29, `$0.00` OpenRouter spend):**
  - 4-tier Python runtime resolver verified across all eras of 5 local clones (`glom`, `pluggy`, `pytest`, `django`, `flask`): **102 / 102 modern eras resolved**.
  - 15-candidate blind exploratory test on `mahmoud/glom` (mix of real Nov 23 gVisor runs and fresh diff-audited commits): 5/5 pre-review drops matched expected phases; blind `flash` reviewer passed `check_verdict()` 10/10 on first try with 10/10 `kind`, 10/10 `required_interface`, 0 leakage, and 6 emitted Harbor v1.4 + `verifiers` tasks.
  - 15-candidate blind exploratory test on `pytest-dev/pluggy` (100% real local `pytest` runs): caught and fixed missing `setuptools_scm` `_version.py` stub and new-only-test P2P sibling guard; blind `flash` reviewer passed `check_verdict()` 9/9 (8 first-try + 1 clean retry), 9/9 `kind`, 9/9 `required_interface`, 0 leakage, and 8 emitted Harbor v1.4 + `verifiers` tasks.
  - Full offline unit test suite: **285 / 285 passed**.
- **Earlier Nov 2026 pilots:**
  - Pluggy: 100 historical changes yielded nine initial candidates; settings-file fix reduced to eight. Paired review supported #646, #632 and #617; #616 showed a repeated regression. Runtime reviewer demonstrated a repeated discriminator for source-only #590.
  - Glom: 22 candidates validated under gVisor (`first_validation/`); 11 initial F2P survivors plus 4 `absent_before` feature candidates now promotable via `missing_interface_f2p`. Earlier runtime-v2 pilot ran 15 reviews ($0.23 reported cost).

## Deferred / Future Work

### Go and C/C++ container validation
Filtering, AST/token comment checks, and dependency-era detection already handle Go and C/C++ (audited offline on `gin` and `fmt` in `multilang_filter_eras/`). All non-Python code remains intact; container validation is Python-first today. To extend later:
- Add Go (`go test`) and C/C++ (`ctest`) execution adapters alongside pytest in `validation.py`.
- Share one Go module cache per toolchain version instead of one image per `go.sum`.
- Track nested `CMakeLists.txt` files (e.g. `test/CMakeLists.txt`).

### Optional deeper checks
- `--base-run` and `--hunk-probes` are built and tested in `validation.py`, off by default for speed/cost and toggleable per run.
- Live OpenRouter + Docker end-to-end sweep with `--max-spend-usd` remains ready to run on demand.

## Repository contents

`fleet/` contains the reusable implementation and tests. `graph_audit/` contains historical experiment scripts, prompts, compact summaries, and reports; raw logs, third-party repo clones, and `.fleet/` workspaces remain gitignored locally.
