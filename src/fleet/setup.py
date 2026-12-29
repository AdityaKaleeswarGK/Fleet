"""Deterministic Python environment recipe builder, verified recipe memory, and bounded repair.

Turns a dependency era (`history.eras`) into a runnable Docker recipe
(`image`, `install_command`, `test_paths`, `env_vars`, `target_package`)
without executing repository code.

Design:
1. Deterministic first: inspect committed manifests (`pyproject.toml`,
   `setup.cfg`, `setup.py`, `requirements/*.txt`, `uv.lock`, `tox.ini`) to
   build an install command that installs dependencies (via `uv` when Python
   >= 3.8 so `UV_EXCLUDE_NEWER` date-pinning actually takes effect, else `pip`),
   injects `SETUPTOOLS_SCM_PRETEND_VERSION` when VCS versioning is declared,
   and removes the target package itself from `site-packages` so a shared era
   image never leaks future commits to a solver container.
2. Verified recipe memory: stores recipes that have already been proven in a
   fresh container, keyed by `(repo, era_key)`, plus compact verified
   error-to-fix notes (EnvPilot-style, bounded to at most 8 retrieved notes).
3. Optional bounded setup-agent repair: only runs when deterministic setup
   fails and the caller explicitly enables it with a dollar budget cap.
"""
from __future__ import annotations

import ast
import configparser
import json
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

from packaging.version import Version

from fleet.history.python_runtime import resolve_snapshot
from fleet.workspace import write_json

DEFAULT_MAX_DOCKER_PYTHON = "3.14"
_VCS_BUILD_BACKENDS = ("setuptools-scm", "setuptools_scm", "hatch-vcs", "hatch_vcs", "versioningit", "dunamai")
_TEST_EXTRA_NAMES = ("test", "tests", "testing", "dev")
_TEST_REQ_RE = re.compile(r"(?i)(^|[-_./])tests?([-_.]|$)")
_DEV_REQ_RE = re.compile(r"(?i)(^|[-_./])dev([-_.]|$)")
_MAX_MEMORY_NOTES = 8


def _git_show(root: Path, sha: str, path: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{sha}:{path}"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
    )
    return result.stdout if result.returncode == 0 else None


def _git_ls_tree(root: Path, sha: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", sha],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()] if result.returncode == 0 else []


def _normalise_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _detect_package_metadata(files: dict[str, str]) -> dict:
    """Extract distribution name, test extras/groups, and VCS versioning flags statically."""
    dist_name: str | None = None
    extras: list[str] = []
    dep_groups: list[str] = []
    uses_vcs_version = False

    if "pyproject.toml" in files:
        raw = files["pyproject.toml"]
        lower = raw.lower()
        if any(marker in lower for marker in _VCS_BUILD_BACKENDS):
            uses_vcs_version = True
        try:
            data = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            data = {}
        project = data.get("project", {})
        if isinstance(project.get("name"), str) and project["name"].strip():
            dist_name = project["name"].strip()
        opt = project.get("optional-dependencies", {})
        if isinstance(opt, dict):
            for key in _TEST_EXTRA_NAMES:
                if key in opt:
                    extras.append(key)
                    break
        groups = data.get("dependency-groups", {})
        if isinstance(groups, dict):
            for key in _TEST_EXTRA_NAMES:
                if key in groups:
                    dep_groups.append(key)
                    break
        if not dist_name:
            poetry_name = data.get("tool", {}).get("poetry", {}).get("name")
            if isinstance(poetry_name, str) and poetry_name.strip():
                dist_name = poetry_name.strip()

    if "setup.cfg" in files:
        raw = files["setup.cfg"]
        if any(marker in raw.lower() for marker in _VCS_BUILD_BACKENDS):
            uses_vcs_version = True
        cfg = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cfg.read_string(raw)
        except configparser.Error:
            cfg = None
        if cfg is not None:
            if not dist_name and cfg.has_option("metadata", "name"):
                val = cfg.get("metadata", "name").strip()
                if val and not val.startswith("attr:"):
                    dist_name = val
            if not extras and cfg.has_section("options.extras_require"):
                for key in _TEST_EXTRA_NAMES:
                    if cfg.has_option("options.extras_require", key):
                        extras.append(key)
                        break

    if "setup.py" in files:
        raw = files["setup.py"]
        if any(marker in raw.lower() for marker in _VCS_BUILD_BACKENDS):
            uses_vcs_version = True
        try:
            tree = ast.parse(raw)
        except SyntaxError:
            tree = None
        if tree is not None:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                for kw in node.keywords:
                    if kw.arg == "name" and not dist_name:
                        try:
                            val = ast.literal_eval(kw.value)
                            if isinstance(val, str) and val.strip():
                                dist_name = val.strip()
                        except (ValueError, SyntaxError):
                            pass
                    elif kw.arg == "extras_require" and not extras:
                        try:
                            val = ast.literal_eval(kw.value)
                            if isinstance(val, dict):
                                for key in _TEST_EXTRA_NAMES:
                                    if key in val:
                                        extras.append(key)
                                        break
                        except (ValueError, SyntaxError):
                            pass

    return {
        "dist_name": dist_name,
        "extras": extras,
        "dep_groups": dep_groups,
        "uses_vcs_version": uses_vcs_version,
    }


def choose_python_version(
    resolved: dict,
    *,
    default_python: str = "3.12",
    max_docker_python: str | None = DEFAULT_MAX_DOCKER_PYTHON,
) -> tuple[str, str]:
    """Select a Docker-runnable Python version from `python_runtime.resolve_snapshot`."""
    eligible = [v for v in resolved.get("eligible_versions", []) if isinstance(v, str)]
    if max_docker_python:
        cap = Version(max_docker_python)
        capped = [v for v in eligible if Version(v) <= cap]
        if capped:
            return max(capped, key=Version), resolved.get("source") or "declarations"
    selected = resolved.get("selected_python")
    if isinstance(selected, str) and selected:
        if max_docker_python and Version(selected) > Version(max_docker_python):
            return max_docker_python, f"{resolved.get('source') or 'declarations'}_capped"
        return selected, resolved.get("source") or "declarations"
    return default_python, "default_fallback"


def _detect_test_root(top_level: list[str], fallback: str = "tests") -> list[str]:
    names = {name.lower(): name for name in top_level}
    for candidate in ("tests", "testing", "test"):
        if candidate in names:
            return [names[candidate]]
    return [fallback]


def build_python_recipe(
    root: Path,
    era: dict,
    *,
    test_paths: list[str] | None = None,
    default_python: str = "3.12",
    max_docker_python: str | None = DEFAULT_MAX_DOCKER_PYTHON,
    use_uv: bool = True,
) -> dict:
    """Construct a deterministic Python/pytest container recipe for an era.

    Reads only committed files at `era["representative"]`. Never executes
    repository code on the host.
    """
    rep = era["representative"]
    resolved = resolve_snapshot(root, rep)
    py_ver, py_source = choose_python_version(
        resolved, default_python=default_python, max_docker_python=max_docker_python
    )

    files: dict[str, str] = {}
    for name in ("pyproject.toml", "setup.cfg", "setup.py", "tox.ini"):
        text = _git_show(root, rep, name)
        if text is not None:
            files[name] = text
    meta = _detect_package_metadata(files)

    manifests = list(era.get("manifests", []))
    req_files = [
        p for p in manifests
        if p.endswith(".txt") and not p.endswith(".in") and (
            "/" not in p or p.split("/", 1)[0].lower() in ("requirements", "reqs")
        )
    ]
    test_reqs = [p for p in req_files if _TEST_REQ_RE.search(Path(p).name)]
    dev_reqs = [p for p in req_files if _DEV_REQ_RE.search(Path(p).name)]
    plain_reqs = [p for p in req_files if Path(p).name.lower() == "requirements.txt"]
    chosen_reqs = test_reqs or dev_reqs or plain_reqs

    # uv supports Python >= 3.8 and honors UV_EXCLUDE_NEWER natively.
    can_use_uv = use_uv and Version(py_ver) >= Version("3.8")
    env_vars: dict[str, str] = {}
    if meta["uses_vcs_version"]:
        env_vars["SETUPTOOLS_SCM_PRETEND_VERSION"] = "0.0.0"

    install_steps: list[str] = []
    if can_use_uv:
        install_steps.append("python -m pip install -q --no-cache-dir uv")
        installer = "uv pip install --system"
        uninstaller = "uv pip uninstall --system"
    else:
        installer = "python -m pip install --no-cache-dir"
        uninstaller = "python -m pip uninstall -y"

    # Build package install target
    has_package = any(k in files for k in ("pyproject.toml", "setup.cfg", "setup.py"))
    pkg_target = f".[{meta['extras'][0]}]" if meta["extras"] else "."

    req_flags = " ".join(f"-r {shlex.quote(p)}" for p in chosen_reqs)
    group_flags = ""
    if can_use_uv and meta["dep_groups"]:
        # uv pip install --group is supported for PEP 735 dependency-groups
        group_flags = " ".join(f"--group {shlex.quote(g)}" for g in meta["dep_groups"])

    parts = [installer, "pytest"]
    if req_flags:
        parts.append(req_flags)
    if group_flags:
        parts.append(group_flags)
    if has_package:
        parts.append(shlex.quote(pkg_target))
    install_steps.append(" ".join(parts))

    # Critical anti-leak step: remove the target distribution from site-packages
    # after its dependencies are installed so future commits in this era are
    # never baked into site-packages. Candidate checkouts are mounted at /workspace.
    if meta["dist_name"]:
        dist = _normalise_dist_name(meta["dist_name"])
        install_steps.append(f"({uninstaller} {shlex.quote(dist)} || true)")

    top_level = _git_ls_tree(root, rep)
    selected_tests = list(test_paths) if test_paths else _detect_test_root(top_level)

    return {
        "image": f"python:{py_ver}-slim",
        "python": py_ver,
        "python_source": py_source,
        "install_command": " && ".join(install_steps),
        "test_paths": selected_tests,
        "pin_index_date": era.get("resolution") != "locked",
        "env_vars": env_vars,
        "target_package": _normalise_dist_name(meta["dist_name"]) if meta["dist_name"] else None,
        "uses_uv": can_use_uv,
        "recipe_source": "deterministic_v1",
        "era_key": era["key"],
    }


class RecipeMemory:
    """Verified setup recipe store + compact EnvPilot-style troubleshooting notes."""

    def __init__(self, path: Path):
        self.path = path
        self.data = self._load()

    def _load(self) -> dict:
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text())
                if isinstance(loaded, dict):
                    loaded.setdefault("recipes", {})
                    loaded.setdefault("notes", [])
                    return loaded
            except (OSError, ValueError):
                pass
        return {"schema_version": "1.0", "recipes": {}, "notes": []}

    def save(self) -> None:
        write_json(self.path, self.data)

    def get(self, repo: str, era_key: str) -> dict | None:
        entry = self.data["recipes"].get(f"{repo}::{era_key}")
        return dict(entry) if isinstance(entry, dict) else None

    def put_verified(self, repo: str, era_key: str, recipe: dict, *, note: dict | None = None) -> None:
        """Persist only recipes verified by a clean container build/collect."""
        self.data["recipes"][f"{repo}::{era_key}"] = dict(recipe)
        if note:
            existing = self.data["notes"]
            if not any(n.get("signature") == note.get("signature") for n in existing):
                existing.append(note)
        self.save()

    def retrieve_notes(self, error_text: str, *, limit: int = _MAX_MEMORY_NOTES) -> list[dict]:
        """Return up to `limit` verified past fixes matching tokens in `error_text`."""
        tokens = set(re.findall(r"[a-z0-9_.-]{3,}", error_text.lower()))
        scored = []
        for note in self.data["notes"]:
            hay = f"{note.get('signature', '')} {note.get('problem', '')}".lower()
            note_tokens = set(re.findall(r"[a-z0-9_.-]{3,}", hay))
            overlap = len(tokens & note_tokens)
            if overlap > 0:
                scored.append((overlap, note))
        scored.sort(key=lambda pair: -pair[0])
        return [note for _, note in scored[:limit]]


SETUP_REPAIR_SYSTEM = """You repair a Docker Python test environment recipe for an open-source repository.
You NEVER modify the repository's source code or tests. You ONLY propose changes to:
- `image` (e.g. `python:3.12-slim`)
- `install_command` (shell command installing dependencies & pytest inside the build container;
  must leave the target package uninstalled from site-packages if possible so /workspace takes precedence)
- `env_vars` (dictionary of build/run env vars such as SETUPTOOLS_SCM_PRETEND_VERSION)
- `test_paths` (list of pytest paths)

Return a single JSON object with keys: `image`, `install_command`, `env_vars`, `test_paths`, `reason`.
"""


def repair_recipe_with_agent(
    recipe: dict,
    build_error: str,
    manifest_snippets: dict[str, str],
    client,
    verify_fn,
    *,
    memory: RecipeMemory | None = None,
    repo: str = "",
    era_key: str = "",
    max_attempts: int = 3,
) -> dict:
    """Bounded interactive repair loop: propose recipe -> verify in clean container -> cache if clean."""
    current = dict(recipe)
    error = build_error
    history = []
    past_notes = memory.retrieve_notes(build_error) if memory else []

    for attempt in range(1, max_attempts + 1):
        prompt = {
            "attempt": attempt,
            "current_recipe": current,
            "error_log_tail": error[-4000:],
            "manifests": {k: v[:2000] for k, v in manifest_snippets.items()},
            "verified_past_fixes": past_notes,
        }
        response = client.complete(
            [
                {"role": "system", "content": SETUP_REPAIR_SYSTEM},
                {"role": "user", "content": json.dumps(prompt, indent=1)},
            ],
            [],
            max_tokens=1500,
        )
        content = (response["choices"][0]["message"].get("content") or "").strip()
        # Strip markdown fences if wrapped
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.S)
        raw_json = fence.group(1) if fence else content
        try:
            proposal = json.loads(raw_json)
        except ValueError as exc:
            history.append({"attempt": attempt, "error": f"invalid JSON from agent: {exc}"})
            error = f"Your previous reply was not valid JSON ({exc}). Return ONLY a JSON object."
            continue

        candidate_recipe = {
            **current,
            "image": str(proposal.get("image") or current["image"]),
            "install_command": str(proposal.get("install_command") or current["install_command"]),
            "env_vars": dict(proposal.get("env_vars") or current.get("env_vars") or {}),
            "test_paths": list(proposal.get("test_paths") or current["test_paths"]),
            "recipe_source": f"agent_repaired_attempt_{attempt}",
        }
        ok, new_error = verify_fn(candidate_recipe)
        history.append({"attempt": attempt, "ok": ok, "reason": proposal.get("reason", ""), "error": new_error[:400]})
        if ok:
            if memory and repo and era_key:
                note = {
                    "signature": build_error.splitlines()[-1][:160] if build_error.strip() else "setup_error",
                    "problem": build_error[-400:],
                    "solution": str(proposal.get("reason", ""))[:300],
                    "action": candidate_recipe["install_command"][:400],
                }
                memory.put_verified(repo, era_key, candidate_recipe, note=note)
            return {"status": "repaired", "recipe": candidate_recipe, "attempts": history}
        current = candidate_recipe
        error = new_error

    return {"status": "failed", "recipe": current, "attempts": history}
