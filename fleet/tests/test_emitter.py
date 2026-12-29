"""Tests for Harbor v1.4 and Prime Intellect `verifiers` emission."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tarfile
import tomllib

from git_helpers import commit, git, init_repo

from fleet.emitter.harbor import build_harbor_task, write_task
from fleet.emitter.verifiers import write_dataset_bundle


def test_harbor_v14_and_verifiers_bundle_emission(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    commit(repo, "pyproject.toml", '[project]\nname = "demo"\n', "meta", date="2025-01-01T00:00:00Z")
    commit(repo, "tests/test_app.py", "from app import add\ndef test_guard(): assert add(1, 1) == 2\n", "t", date="2025-01-02T00:00:00Z")
    base = commit(repo, "app.py", "def add(a, b):\n    return a + b\ndef sub(a, b):\n    return a + b\n", "base", date="2025-01-03T00:00:00Z")
    (repo / "tests/test_app.py").write_text(
        "from app import add, sub\ndef test_guard(): assert add(1, 1) == 2\ndef test_sub(): assert sub(5, 2) == 3\n"
    )
    git(repo, "add", "tests/test_app.py")
    fixed = commit(repo, "app.py", "def add(a, b):\n    return a + b\ndef sub(a, b):\n    return a - b\n", "fix sub", date="2025-01-04T00:00:00Z")

    candidate = {
        "id": fixed,
        "repo": "acme/demo",
        "base_sha": base,
        "fixed_sha": fixed,
        "subject": "fix sub",
        "patch": {"files": [{"path": "app.py"}, {"path": "tests/test_app.py"}]},
    }
    validation = {
        "status": "verified_checks",
        "fail_to_pass": ["tests.test_app::test_sub"],
        "pass_to_pass": ["tests.test_app::test_guard"],
        "environment_changed": False,
        "sandbox_runtime": "runsc",
        "era": {"key": "era123", "cutoff": "2025-01-03T00:00:00Z", "python": "3.12"},
        "recipe": {
            "image": "python:3.12-slim",
            "python": "3.12",
            "install_command": "python -m pip install pytest . && (python -m pip uninstall -y demo || true)",
            "test_paths": ["tests/test_app.py"],
            "pin_index_date": True,
            "env_vars": {"SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0"},
        },
        "checks": {"repeats": 1, "survivor_repeats": 2, "base_run": False, "hunk_probes": False},
        "hygiene": {"git_excluded": True, "network_disabled": True, "target_package_uninstalled": True},
    }
    review_record = {
        "status": "reviewed",
        "model": "external_subagent",
        "usage": {"cost": 0.0},
        "verdict": {
            "decision": "keep",
            "kind": "bug_fix",
            "failure_cause": "wrong_behaviour",
            "tests_check_whole_fix": "yes",
            "required_interface": [],
            "title": "Fix subtraction returning sum",
            "statement": "Calling sub(5, 2) currently adds its operands and returns 7 instead of 3. Return the difference a - b.",
        },
    }

    task = build_harbor_task(candidate, validation, review_record, repo)
    out_dir = tmp_path / "tasks"
    task_dir = write_task(task, out_dir, repo_root=repo)

    # Validate Harbor v1.4 structure and TOML validity
    parsed = tomllib.loads((task_dir / "task.toml").read_text())
    assert parsed["schema_version"] == "1.4"
    assert parsed["environment"]["network_mode"] == "no-network"
    assert parsed["verifier"]["environment_mode"] == "separate"
    assert parsed["metadata"]["fleet"]["fail_to_pass"] == ["tests.test_app::test_sub"]
    assert parsed["metadata"]["fleet"]["pass_to_pass_count"] == 1
    assert parsed["metadata"]["fleet"]["environment_changed"] is False
    assert parsed["environment"]["env"]["SETUPTOOLS_SCM_PRETEND_VERSION"] == "0.0.0"

    assert (task_dir / "instruction.md").read_text().startswith("# Fix subtraction returning sum")
    assert "return a - b" in (task_dir / "solution/patch.diff").read_text()
    assert (task_dir / "solution/solve.sh").stat().st_mode & 0o111
    assert (task_dir / "tests/test.sh").stat().st_mode & 0o111
    assert "reward.txt" in (task_dir / "tests/test.sh").read_text()

    # Verify repo.tar.gz contains base_sha and NO .git directory
    with tarfile.open(task_dir / "environment/repo.tar.gz", "r:gz") as tf:
        names = tf.getnames()
        assert "app.py" in names
        assert not any(n == ".git" or n.startswith(".git/") for n in names)

    # Validate Prime Intellect verifiers bundle + manifest
    bundle = write_dataset_bundle(
        out_dir,
        repo="acme/demo",
        emitted_tasks=[{"task_id": task.task_id, "title": task.title, "kind": "bug_fix"}],
        funnel={"filtered": 1, "validated": 1, "emitted": 1},
    )
    assert json.loads(bundle["manifest"].read_text())["task_count"] == 1
    spec = importlib.util.spec_from_file_location("verifiers_env", bundle["verifiers_env"])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.list_task_dirs() == [task_dir]
    # Overlay test files are written alongside test.patch and referenced by test.sh.
    assert (task_dir / "tests/overlay/tests/test_app.py").is_file()
    test_sh = (task_dir / "tests/test.sh").read_text()
    assert 'cp -a "${SCRIPT_DIR}/overlay/." /workspace/' in test_sh
    # Dockerfile installs base_sha editably (after ENV vars) for CLI entrypoints & setuptools_scm.
    dockerfile = (task_dir / "environment/Dockerfile").read_text()
    assert "pip install --no-deps --no-build-isolation --no-cache-dir -e ." in dockerfile
    assert dockerfile.index("ENV HOME=/tmp") < dockerfile.index("pip install --no-deps")
