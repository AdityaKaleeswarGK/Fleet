"""Emit validated Fleet candidates as Harbor v1.4 task directories.

Each emitted task directory follows the Harbor v1.4 task specification:

    <task_id>/
    ├── task.toml              # schema_version = "1.4" + [metadata.fleet] evidence ledger
    ├── instruction.md         # leak-free problem statement for the solver
    ├── environment/
    │   ├── Dockerfile         # era dependencies (no target pkg in site-packages, no .git)
    │   └── repo.tar.gz        # clean base_sha archive (when repo_root is supplied)
    ├── solution/
    │   ├── patch.diff         # reference source patch
    │   └── solve.sh           # executable oracle script (`harbor run -a oracle`)
    └── tests/
        ├── test.patch         # hidden verification test patch
        └── test.sh            # runs pytest and writes /logs/verifier/reward.{txt,json}
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import shlex
import subprocess
import tomllib
from typing import Any


@dataclass(slots=True)
class HarborTask:
    task_id: str
    instruction: str
    patch: str
    reward_kinds: list[str] = field(default_factory=lambda: ["test_execution"])
    metadata: dict[str, Any] = field(default_factory=dict)
    repo: str = ""
    title: str = ""
    base_sha: str = ""
    fixed_sha: str = ""
    test_patch: str = ""
    test_overlay_files: dict[str, bytes] = field(default_factory=dict)
    test_deleted_files: list[str] = field(default_factory=list)
    dockerfile: str = ""
    test_paths: list[str] = field(default_factory=list)
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    env_vars: dict[str, str] = field(default_factory=dict)
    agent_timeout_sec: float = 600.0
    verifier_timeout_sec: float = 300.0
    cpus: int = 2
    memory_mb: int = 2048
    storage_mb: int = 10240


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value if v is not None) + "]"
    if isinstance(value, dict):
        items = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in sorted(value.items()) if v is not None)
        return "{" + items + "}"
    return json.dumps(str(value))


def _toml_key(key: str) -> str:
    if key and all(ch.isalnum() or ch in "_-" for ch in key):
        return key
    return json.dumps(key)


def _render_task_toml(task: HarborTask) -> str:
    kind = str(task.metadata.get("kind") or "bug_fix")
    tags = sorted({"python", "fleet", kind, *(task.metadata.get("labels") or [])})
    if "/" in task.repo:
        owner, repo_name = task.repo.lower().split("/", 1)
        name = f"{owner}/{repo_name}__{task.fixed_sha[:12] or task.task_id}"
    else:
        name = f"fleet/{task.task_id}"
    description = task.title or f"Resolve {task.task_id}"

    lines = [
        'schema_version = "1.4"',
        "",
        "[task]",
        f"name = {_toml_value(name)}",
        f"description = {_toml_value(description)}",
        f"keywords = {_toml_value(tags)}",
        "",
        "[metadata]",
        'category = "software-engineering"',
        f"tags = {_toml_value(tags)}",
        "",
        "[metadata.fleet]",
        f"repo = {_toml_value(task.repo)}",
        f"base_sha = {_toml_value(task.base_sha)}",
        f"fixed_sha = {_toml_value(task.fixed_sha)}",
        f"reward_kinds = {_toml_value(task.reward_kinds)}",
        f"fail_to_pass = {_toml_value(task.fail_to_pass)}",
        f"pass_to_pass_count = {_toml_value(len(task.pass_to_pass))}",
    ]
    for k, v in sorted(task.metadata.items()):
        if v is None or k in {"repo", "base_sha", "fixed_sha", "reward_kinds", "fail_to_pass", "pass_to_pass_count"}:
            continue
        lines.append(f"{_toml_key(k)} = {_toml_value(v)}")

    lines += [
        "",
        "[environment]",
        'os = "linux"',
        'network_mode = "no-network"',
        f"cpus = {int(task.cpus)}",
        f"memory_mb = {int(task.memory_mb)}",
        f"storage_mb = {int(task.storage_mb)}",
        'workdir = "/workspace"',
    ]
    if task.env_vars:
        lines.append("")
        lines.append("[environment.env]")
        for k, v in sorted(task.env_vars.items()):
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")

    lines += [
        "",
        "[agent]",
        f"timeout_sec = {float(task.agent_timeout_sec)}",
        "",
        "[verifier]",
        f"timeout_sec = {float(task.verifier_timeout_sec)}",
        'environment_mode = "separate"',
        "",
        "[solution]",
        "",
    ]
    rendered = "\n".join(lines)
    # Fail fast if our serializer ever emits invalid TOML.
    tomllib.loads(rendered)
    return rendered


def _render_solve_sh() -> str:
    return """#!/usr/bin/env bash
set -euo pipefail
cd /workspace
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if command -v git >/dev/null 2>&1; then
    GIT_CEILING_DIRECTORIES=/ git apply --binary "${SCRIPT_DIR}/patch.diff"
else
    patch -p1 < "${SCRIPT_DIR}/patch.diff"
fi
"""


def _render_test_sh(task: HarborTask) -> str:
    quoted_paths = " ".join(shlex.quote(p) for p in (task.test_paths or ["tests"]))
    f2p_json = json.dumps(task.fail_to_pass)
    p2p_json = json.dumps(task.pass_to_pass)
    rm_deleted = "\n".join(
        f"rm -f {shlex.quote('/workspace/' + p.lstrip('/'))}" for p in task.test_deleted_files
    )
    rm_block = f"{rm_deleted}\n" if rm_deleted else ""
    return f"""#!/usr/bin/env bash
set -uo pipefail
mkdir -p /logs/verifier
cd /workspace
SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"

if [ -d "${{SCRIPT_DIR}}/overlay" ] && [ -n "$(ls -A "${{SCRIPT_DIR}}/overlay" 2>/dev/null)" ]; then
    cp -a "${{SCRIPT_DIR}}/overlay/." /workspace/
{rm_block}elif [ -s "${{SCRIPT_DIR}}/test.patch" ]; then
    if command -v git >/dev/null 2>&1; then
        GIT_CEILING_DIRECTORIES=/ git apply --binary "${{SCRIPT_DIR}}/test.patch"
    else
        patch -p1 < "${{SCRIPT_DIR}}/test.patch"
    fi
fi

if [ -d /workspace/src ]; then
    export PYTHONPATH="/workspace/src:/workspace:${{PYTHONPATH:-}}"
else
    export PYTHONPATH="/workspace:${{PYTHONPATH:-}}"
fi

JUNIT="/tmp/fleet_verifier_junit.xml"
rm -f "${{JUNIT}}"
python -m pytest -q -p no:cacheprovider --continue-on-collection-errors --junitxml="${{JUNIT}}" {quoted_paths}
PYTEST_RC=$?

python - "${{JUNIT}}" "${{PYTEST_RC}}" <<'PY'
import json, sys, xml.etree.ElementTree as ET
from pathlib import Path

junit_path = Path(sys.argv[1])
rc = int(sys.argv[2])
expected_f2p = {f2p_json}
expected_p2p = {p2p_json}
out_dir = Path("/logs/verifier")

if rc not in (0, 1) or not junit_path.is_file():
    payload = {{"status": "ungraded", "reason": f"harness_exit_{{rc}}", "reward": 0.0, "resolved": False}}
    (out_dir / "reward.json").write_text(json.dumps(payload, indent=2) + "\\n")
    (out_dir / "reward.txt").write_text("0.0\\n")
    sys.exit(0)

tests = {{}}
for case in ET.parse(junit_path).iter("testcase"):
    key = f"{{case.get('classname', '')}}::{{case.get('name', '')}}"
    status = "pass"
    for tag, value in (("skipped", "skip"), ("failure", "fail"), ("error", "error")):
        if case.find(tag) is not None:
            status = value
    tests[key] = status

f2p_passed = sum(1 for k in expected_f2p if tests.get(k) == "pass")
p2p_passed = sum(1 for k in expected_p2p if tests.get(k) == "pass")
f2p_rate = (f2p_passed / len(expected_f2p)) if expected_f2p else 1.0
p2p_rate = (p2p_passed / len(expected_p2p)) if expected_p2p else 1.0
reward = round(f2p_rate * p2p_rate, 6)
resolved = (f2p_passed == len(expected_f2p)) and (p2p_passed == len(expected_p2p))

payload = {{
    "status": "graded",
    "reward": reward,
    "resolved": resolved,
    "f2p_passed": f2p_passed,
    "f2p_total": len(expected_f2p),
    "p2p_passed": p2p_passed,
    "p2p_total": len(expected_p2p),
    "f2p_rate": round(f2p_rate, 6),
    "p2p_rate": round(p2p_rate, 6),
}}
(out_dir / "reward.json").write_text(json.dumps(payload, indent=2) + "\\n")
(out_dir / "reward.txt").write_text(f"{{reward}}\\n")
PY
"""


def build_harbor_dockerfile(
    recipe: dict,
    *,
    cutoff: str | None = None,
    has_repo_archive: bool = True,
) -> str:
    """Build a Harbor-ready Dockerfile: era dependencies installed, base snapshot unpacked without .git."""
    image = recipe.get("image", "python:3.12-slim")
    install = recipe.get("install_command", "python -m pip install pytest")
    env_vars = dict(recipe.get("env_vars") or {})
    prefix_vars = []
    if cutoff and recipe.get("pin_index_date", True):
        prefix_vars += [f"UV_EXCLUDE_NEWER={cutoff}", f"PIP_UPLOADED_PRIOR_TO={cutoff}"]
    for k, v in sorted(env_vars.items()):
        prefix_vars.append(f"{k}={v}")
    install_prefix = ["/usr/bin/env", *prefix_vars] if prefix_vars else []

    lines = [
        f"FROM {image}",
        "WORKDIR /workspace",
    ]
    if has_repo_archive:
        lines += [
            "COPY repo.tar.gz /tmp/repo.tar.gz",
            "RUN tar -xzf /tmp/repo.tar.gz -C /workspace && rm -f /tmp/repo.tar.gz",
        ]
    lines += [
        "RUN " + json.dumps([*install_prefix, "/bin/sh", "-lc", install]),
        "ENV HOME=/tmp",
    ]
    for k, v in sorted(env_vars.items()):
        lines.append(f"ENV {k}={json.dumps(v)}")
    if has_repo_archive:
        # Editable install of base_sha (zero future-code leak) registers CLI console
        # entrypoints (e.g. `glom`) on PATH and generates setuptools_scm write_to
        # version modules (e.g. `pluggy/_version.py`) without requiring network access.
        lines.append(
            'RUN /bin/sh -lc \'if [ -f pyproject.toml ] || [ -f setup.py ] || [ -f setup.cfg ]; then '
            'python -m pip install --no-deps --no-build-isolation --no-cache-dir -e . || true; fi\''
        )
    return "\n".join(lines) + "\n"


def make_task_id(repo: str, sha: str) -> str:
    slug = repo.lower().replace("/", "__").replace(".", "_")
    return f"{slug}__{sha[:12]}"


def build_harbor_task(
    candidate: dict,
    validation: dict,
    review_record: dict,
    root: Path,
    evidence_dir: Path | None = None,
) -> HarborTask:
    """Assemble a HarborTask from validated + reviewed Fleet artifacts."""
    repo = candidate.get("repo") or ""
    base_sha = candidate["base_sha"]
    fixed_sha = candidate["fixed_sha"]
    verdict = review_record.get("verdict") or {}

    # Read patches from evidence_dir if present, else compute from git.
    from fleet.history.patch import PathKind, classify_path

    files = candidate.get("patch", {}).get("files") or []
    src_paths = [f["path"] for f in files if classify_path(f["path"]) is PathKind.SOURCE]
    tst_paths = [f["path"] for f in files if classify_path(f["path"]) is PathKind.TEST]

    source_patch = ""
    test_patch = ""
    if evidence_dir and (evidence_dir / "source.patch").is_file():
        source_patch = (evidence_dir / "source.patch").read_text(errors="replace")
    if evidence_dir and (evidence_dir / "test.patch").is_file():
        test_patch = (evidence_dir / "test.patch").read_text(errors="replace")
    if not source_patch and src_paths:
        source_patch = subprocess.check_output(
            ["git", "-C", str(root), "diff", "--binary", base_sha, fixed_sha, "--", *src_paths],
            text=True, errors="replace", timeout=60,
        )
    if not test_patch and tst_paths:
        test_patch = subprocess.check_output(
            ["git", "-C", str(root), "diff", "--binary", base_sha, fixed_sha, "--", *tst_paths],
            text=True, errors="replace", timeout=60,
        )

    # Extract fixed-state test files for conflict-free tests/overlay/ grading.
    test_overlay_files: dict[str, bytes] = {}
    test_deleted_files: list[str] = []
    for rel in tst_paths:
        shown = subprocess.run(
            ["git", "-C", str(root), "show", f"{fixed_sha}:{rel}"],
            capture_output=True,
            timeout=30,
        )
        if shown.returncode == 0:
            test_overlay_files[rel] = shown.stdout
        else:
            test_deleted_files.append(rel)

    # For cross-era PRs, ship fixed_recipe so the oracle passes offline,
    # and record environment_changed=True transparently in metadata.
    ship_recipe = validation.get("fixed_recipe") or validation.get("recipe") or {}
    cutoff = (
        (validation.get("fixed_era") or {}).get("cutoff")
        if validation.get("environment_changed")
        else (validation.get("era") or {}).get("cutoff")
    ) or validation.get("index_cutoff")

    effective_f2p = list(validation.get("fail_to_pass") or validation.get("missing_interface_f2p") or [])
    p2p = list(validation.get("pass_to_pass") or [])

    title = str(verdict.get("title") or candidate.get("subject") or f"Fix {fixed_sha[:12]}").strip()
    statement = str(verdict.get("statement") or "").strip()
    instruction = f"# {title}\n\n{statement}\n"

    metadata = {
        "kind": verdict.get("kind", "bug_fix"),
        "failure_cause": verdict.get("failure_cause", "wrong_behaviour"),
        "tests_check_whole_fix": verdict.get("tests_check_whole_fix", "yes"),
        "required_interface": [item.get("name", "") for item in (verdict.get("required_interface") or []) if item.get("name")],
        "environment_changed": bool(validation.get("environment_changed")),
        "changed_manifests": list(validation.get("changed_manifests") or []),
        "base_era": (validation.get("era") or {}).get("key", ""),
        "fixed_era": (validation.get("fixed_era") or validation.get("era") or {}).get("key", ""),
        "python": ship_recipe.get("python") or (validation.get("era") or {}).get("python") or "",
        "sandbox_runtime": validation.get("sandbox_runtime", "runc"),
        "labels": list(validation.get("labels") or []),
        "quarantined": list(validation.get("quarantined") or []),
        "checks": validation.get("checks") or {},
        "hygiene": validation.get("hygiene") or {},
        "adequacy_status": (validation.get("adequacy") or {}).get("status", "not_run"),
        "review_model": review_record.get("model", ""),
        "review_cost_usd": float((review_record.get("usage") or {}).get("cost") or 0.0),
    }

    return HarborTask(
        task_id=make_task_id(repo or root.name, fixed_sha),
        repo=repo,
        title=title,
        instruction=instruction,
        patch=source_patch,
        test_patch=test_patch,
        test_overlay_files=test_overlay_files,
        test_deleted_files=test_deleted_files,
        base_sha=base_sha,
        fixed_sha=fixed_sha,
        dockerfile=build_harbor_dockerfile(ship_recipe, cutoff=cutoff, has_repo_archive=True),
        test_paths=list(ship_recipe.get("test_paths") or ["tests"]),
        fail_to_pass=effective_f2p,
        pass_to_pass=p2p,
        env_vars=dict(ship_recipe.get("env_vars") or {}),
        metadata=metadata,
    )


def write_task(task: HarborTask, out_dir: Path, *, repo_root: Path | None = None) -> Path:
    """Write a complete Harbor v1.4 task folder under `out_dir / task.task_id`."""
    task_dir = out_dir / task.task_id
    env_dir = task_dir / "environment"
    sol_dir = task_dir / "solution"
    tst_dir = task_dir / "tests"
    for d in (env_dir, sol_dir, tst_dir):
        d.mkdir(parents=True, exist_ok=True)

    (task_dir / "task.toml").write_text(_render_task_toml(task), encoding="utf-8")
    (task_dir / "instruction.md").write_text(task.instruction, encoding="utf-8")
    (env_dir / "Dockerfile").write_text(task.dockerfile or "FROM python:3.12-slim\nWORKDIR /workspace\n", encoding="utf-8")

    if repo_root is not None and task.base_sha:
        archive = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar.gz", task.base_sha],
            capture_output=True,
            timeout=120,
        )
        if archive.returncode != 0:
            raise RuntimeError(f"git archive failed for {task.base_sha}: {archive.stderr.decode(errors='replace')[:200]}")
        (env_dir / "repo.tar.gz").write_bytes(archive.stdout)

    (sol_dir / "patch.diff").write_text(task.patch, encoding="utf-8")
    solve_sh = sol_dir / "solve.sh"
    solve_sh.write_text(_render_solve_sh(), encoding="utf-8")
    solve_sh.chmod(0o755)

    (tst_dir / "test.patch").write_text(task.test_patch, encoding="utf-8")
    if task.test_overlay_files:
        overlay_dir = tst_dir / "overlay"
        for rel, content in task.test_overlay_files.items():
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise ValueError(f"Unsafe overlay test path: {rel!r}")
            dst = overlay_dir / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
    test_sh = tst_dir / "test.sh"
    test_sh.write_text(_render_test_sh(task), encoding="utf-8")
    test_sh.chmod(0o755)

    return task_dir
