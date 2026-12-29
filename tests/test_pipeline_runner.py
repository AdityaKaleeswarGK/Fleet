"""End-to-end offline test of `fleet.pipeline_runner.run_pipeline` ($0 API, faked Docker)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tomllib
from types import SimpleNamespace

from git_helpers import commit, git, init_repo

from fleet import validation
from fleet.pipeline_runner import run_pipeline


class PipelineFakeDocker:
    def __init__(self) -> None:
        self.builds = 0
        self.runs = 0

    def __call__(self, args, *, timeout=600, **kwargs):
        if args[0] != "docker":
            return subprocess.run(args, capture_output=True, timeout=timeout, **kwargs)
        if args[1:3] == ["info", "--format"]:
            return SimpleNamespace(returncode=0, stdout=b"27.0", stderr=b"")
        if args[1:3] == ["image", "inspect"]:
            if args[3].startswith("fleet-validation:"):
                if "--format" in args:
                    return SimpleNamespace(returncode=0, stdout=b"sha256:" + b"b" * 64, stderr=b"")
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
            data = [{"Id": "sha256:" + "a" * 64, "RepoDigests": ["python@sha256:" + "c" * 64]}]
            return SimpleNamespace(returncode=0, stdout=json.dumps(data).encode(), stderr=b"")
        if args[1] == "build":
            self.builds += 1
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if args[1] == "run":
            self.runs += 1
            mounts = dict(
                m.split(",dst=")[::-1]
                for m in (a.removeprefix("type=bind,src=") for a in args if a.startswith("type=bind"))
            )
            checkout, results = Path(mounts["/workspace"]), Path(mounts["/results"])
            code = (checkout / "src/demo/mathlib.py").read_text()
            fixed = "return a - b" in code
            sub_body = "" if fixed else '<failure message="AssertionError: assert 7 == 3">E   assert 7 == 3</failure>'
            xml = (
                "<testsuite>"
                '<testcase classname="tests.test_math" name="test_add" />'
                f'<testcase classname="tests.test_math" name="test_sub">{sub_body}</testcase>'
                "</testsuite>"
            )
            (results / "junit.xml").write_text(xml)
            return SimpleNamespace(returncode=0 if fixed else 1, stdout=b"", stderr=b"")
        raise AssertionError(args)


def test_run_pipeline_end_to_end_dump_packets_then_import_verdicts_and_emit(tmp_path: Path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo")
    commit(
        repo,
        "pyproject.toml",
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n[tool.tox]\nenv_list = ["py3.12"]\n',
        "init",
        date="2025-01-01T00:00:00Z",
    )
    commit(
        repo,
        "tests/test_math.py",
        "from demo.mathlib import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        "base test",
        date="2025-01-02T00:00:00Z",
    )
    commit(
        repo,
        "src/demo/mathlib.py",
        "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a + b\n",
        "base code",
        date="2025-01-03T00:00:00Z",
    )
    (repo / "tests/test_math.py").write_text(
        "from demo.mathlib import add, sub\n"
        "def test_add():\n    assert add(2, 3) == 5\n"
        "def test_sub():\n    assert sub(5, 2) == 3\n"
    )
    git(repo, "add", "tests/test_math.py")
    fixed_sha = commit(
        repo,
        "src/demo/mathlib.py",
        "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
        "Fix sub returning sum instead of difference (#42)",
        date="2025-01-04T00:00:00Z",
    )

    docker = PipelineFakeDocker()
    monkeypatch.setattr(validation, "run", docker)

    work_dir = tmp_path / "work"
    out_dir = tmp_path / "emitted"

    # Pass 1: filter -> eras -> setup -> validate (1x screen -> 2x survivor) -> dump review packets ($0)
    summary1 = run_pipeline(
        "acme/demo",
        repo,
        work_dir,
        out_dir=out_dir,
        limit=10,
        screen_repeats=1,
        survivor_repeats=2,
        dump_review_packets=True,
    )
    assert summary1["eras_count"] == 1
    assert summary1["review"]["counts"]["packets_written"] == 1
    packet_path = work_dir / "reviews" / fixed_sha[:12] / "packet.json"
    assert packet_path.is_file()
    # 1 screen pair + 1 extra survivor pair = 4 container runs
    assert docker.runs == 4

    # Pass 2: external reviewer (e.g. subagent) produces a clean verdict; import & emit Harbor + verifiers ($0)
    verdicts_dir = tmp_path / "verdicts"
    verdicts_dir.mkdir()
    (verdicts_dir / f"{fixed_sha[:12]}.json").write_text(
        json.dumps({
            "decision": "keep",
            "reason": "Subtraction mistakenly added operands and the regression test catches it.",
            "kind": "bug_fix",
            "failure_cause": "wrong_behaviour",
            "required_interface": [],
            "tests_check_whole_fix": "yes",
            "unchecked_changes": "",
            "title": "Fix sub() returning sum instead of difference",
            "statement": (
                "Calling demo.mathlib.sub(5, 2) currently returns 7 because it adds its arguments "
                "instead of subtracting them. Update sub(a, b) so it returns a - b."
            ),
        })
    )
    summary2 = run_pipeline(
        "acme/demo",
        repo,
        work_dir,
        out_dir=out_dir,
        limit=10,
        skip_validate=True,
        import_verdicts_dir=verdicts_dir,
    )
    assert summary2["review"]["counts"]["kept"] == 1
    assert summary2["emission"]["emitted_count"] == 1
    task_dir = out_dir / f"acme__demo__{fixed_sha[:12]}"
    assert (task_dir / "task.toml").is_file()
    assert (task_dir / "instruction.md").is_file()
    assert (task_dir / "solution/solve.sh").is_file()
    assert (task_dir / "tests/test.sh").is_file()
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "verifiers_env.py").is_file()

    parsed = tomllib.loads((task_dir / "task.toml").read_text())
    assert parsed["schema_version"] == "1.4"
    assert parsed["metadata"]["fleet"]["fail_to_pass"] == ["tests.test_math::test_sub"]
    assert parsed["metadata"]["fleet"]["checks"]["survivor_repeats"] == 2


def test_candidate_test_paths_adds_sibling_guard_for_new_only_test_file(tmp_path):
    from fleet.pipeline_runner import _candidate_test_paths

    repo = init_repo(tmp_path / "repo")
    base = commit(repo, "tests/test_math.py", "def test_ok(): assert True\n", "base", date="2025-01-01T00:00:00Z")
    cand = {
        "base_sha": base,
        "patch": {"files": [{"path": "tests/test_brand_new.py"}]},
    }
    paths = _candidate_test_paths(cand, ["tests"], root=repo)
    assert paths == ["tests/test_brand_new.py", "tests/test_math.py"]
