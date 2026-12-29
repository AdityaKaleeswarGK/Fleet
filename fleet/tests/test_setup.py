"""Tests for deterministic Python recipe building, verified memory, and bounded repair."""
from __future__ import annotations

import json
from pathlib import Path

from git_helpers import commit, init_repo

from fleet.history.eras import assign
from fleet.setup import RecipeMemory, build_python_recipe, repair_recipe_with_agent


def test_build_python_recipe_detects_uv_extras_vcs_and_uninstalls_target_package(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "pkg")
    pyproject = (
        '[build-system]\nrequires = ["setuptools", "setuptools-scm"]\n'
        '[project]\nname = "my_pkg"\nrequires-python = ">=3.10"\n'
        '[project.optional-dependencies]\ntest = ["pytest-mock"]\n'
        '[tool.tox]\nenv_list = ["py3.12", "py3.14", "py3.15"]\n'
    )
    commit(repo, "pyproject.toml", pyproject, "init", date="2026-01-01T00:00:00Z")
    sha = commit(repo, "testing/test_a.py", "def test_ok(): assert True\n", "tests", date="2026-01-02T00:00:00Z")

    era = assign(repo, [sha])[sha]
    recipe = build_python_recipe(repo, era)

    # Capped at DEFAULT_MAX_DOCKER_PYTHON (3.14) from eligible [3.12, 3.14, 3.15]
    assert recipe["image"] == "python:3.14-slim"
    assert recipe["uses_uv"] is True
    assert recipe["env_vars"]["SETUPTOOLS_SCM_PRETEND_VERSION"] == "0.0.0"
    assert recipe["target_package"] == "my-pkg"
    assert "uv pip install --system pytest '.[test]'" in recipe["install_command"]
    assert "uv pip uninstall --system my-pkg" in recipe["install_command"]
    assert recipe["test_paths"] == ["testing"]


def test_build_python_recipe_uses_pip_on_python_37_and_picks_test_requirements(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "old")
    commit(repo, "tox.ini", "[tox]\nenvlist = py37\n", "tox", date="2020-01-01T00:00:00Z")
    commit(repo, "requirements/tests.txt", "pytest==5.4.0\n", "reqs", date="2020-01-02T00:00:00Z")
    sha = commit(repo, "setup.py", "from setuptools import setup\nsetup(name='legacy_lib')\n", "setup", date="2020-01-03T00:00:00Z")

    era = assign(repo, [sha])[sha]
    recipe = build_python_recipe(repo, era)

    assert recipe["image"] == "python:3.7-slim"
    assert recipe["uses_uv"] is False
    assert "python -m pip install --no-cache-dir pytest -r requirements/tests.txt ." in recipe["install_command"]
    assert "python -m pip uninstall -y legacy-lib" in recipe["install_command"]


def test_recipe_memory_stores_verified_recipes_and_retrieves_notes(tmp_path: Path) -> None:
    mem = RecipeMemory(tmp_path / "recipe_memory.json")
    assert mem.get("o/r", "era1") is None
    mem.put_verified(
        "o/r",
        "era1",
        {"image": "python:3.12-slim", "install_command": "pip install ."},
        note={
            "signature": "setuptools-scm unable to detect version",
            "problem": "LookupError: setuptools-scm was unable to detect version for /workspace",
            "solution": "Set SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0",
            "action": "env SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0",
        },
    )
    reloaded = RecipeMemory(tmp_path / "recipe_memory.json")
    assert reloaded.get("o/r", "era1")["image"] == "python:3.12-slim"
    notes = reloaded.retrieve_notes("LookupError: setuptools-scm could not detect version")
    assert len(notes) == 1
    assert "SETUPTOOLS_SCM_PRETEND_VERSION" in notes[0]["solution"]


def test_repair_recipe_with_agent_caches_only_after_clean_verify(tmp_path: Path) -> None:
    class FakeClient:
        def __init__(self):
            self.calls = 0

        def complete(self, messages, tools, max_tokens=1500):
            self.calls += 1
            payload = {
                "image": "python:3.12-slim",
                "install_command": "pip install pytest .",
                "env_vars": {"SETUPTOOLS_SCM_PRETEND_VERSION": "1.0.0"},
                "test_paths": ["tests"],
                "reason": "Supply pretend version for setuptools-scm",
            }
            return {"choices": [{"message": {"content": json.dumps(payload)}}]}

    mem = RecipeMemory(tmp_path / "mem.json")
    base_recipe = {"image": "python:3.12-slim", "install_command": "pip install .", "test_paths": ["tests"], "env_vars": {}}
    outcome = repair_recipe_with_agent(
        base_recipe,
        "LookupError: setuptools-scm failed",
        {"pyproject.toml": "[build-system]\nrequires=['setuptools-scm']"},
        FakeClient(),
        lambda r: (r["env_vars"].get("SETUPTOOLS_SCM_PRETEND_VERSION") == "1.0.0", ""),
        memory=mem,
        repo="o/r",
        era_key="abc123",
        max_attempts=2,
    )
    assert outcome["status"] == "repaired"
    assert mem.get("o/r", "abc123")["env_vars"]["SETUPTOOLS_SCM_PRETEND_VERSION"] == "1.0.0"
