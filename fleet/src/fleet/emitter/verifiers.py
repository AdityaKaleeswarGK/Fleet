"""Emit a Prime Intellect `verifiers` adapter + dataset manifest alongside Harbor tasks.

Emits:
- `verifiers_env.py`: compatible with BOTH `verifiers.v1.tasksets.harbor`
  (`HarborTaskset`) AND custom `load_environment(rubric=...)` entrypoints so
  downstream RL/eval users can load Fleet tasks in one step and supply any
  custom reward rubric they prefer.
- `manifest.json`: dataset index with funnel counts, task pointers, and full
  per-task evidence ledgers.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from fleet.workspace import write_json


def _render_verifiers_module(dataset_name: str) -> str:
    return f'''"""Prime Intellect `verifiers` entrypoint for Fleet Harbor tasks ({dataset_name}).

Usage with `verifiers` v1 Harbor adapter (`prime-rl` / `vf-eval`):
    from verifiers_env import FleetHarborTaskset, load_environment

Customize reward shaping by passing your own `rubric` to `load_environment()`.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATASET_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = DATASET_DIR / "manifest.json"


def load_manifest() -> dict[str, Any]:
    """Return the Fleet manifest with per-task metadata and evidence ledgers."""
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def list_task_dirs() -> list[Path]:
    """Return all emitted Harbor v1.4 task directories in this dataset."""
    manifest = load_manifest()
    return [DATASET_DIR / entry["task_id"] for entry in manifest.get("tasks", [])]


try:
    import verifiers.v1 as vf
    from verifiers.v1.tasksets.harbor import HarborConfig, HarborTask, HarborTaskset

    class FleetHarborConfig(HarborConfig):
        dataset: str = str(DATASET_DIR)

    class FleetHarborTaskset(HarborTaskset, vf.Taskset[HarborTask, FleetHarborConfig]):
        """1-step HarborTaskset adapter for Prime Intellect `verifiers` v1."""

        pass
except ImportError:
    FleetHarborConfig = None  # type: ignore[assignment]
    FleetHarborTaskset = None  # type: ignore[assignment]


def load_environment(
    *,
    dataset_dir: str | Path | None = None,
    rubric: Any = None,
    **kwargs: Any,
) -> Any:
    """Standard Prime Intellect Environments Hub entrypoint.

    Returns a `verifiers` Harbor taskset / sandbox environment when `verifiers`
    is installed. Consumers can override `rubric` to customize reward shaping
    without modifying Fleet's emitted tasks.
    """
    target = Path(dataset_dir).resolve() if dataset_dir else DATASET_DIR
    if FleetHarborTaskset is not None and rubric is None:
        return FleetHarborTaskset(FleetHarborConfig(dataset=str(target), **kwargs))
    import verifiers as vf_core  # raises ImportError with clear message if uninstalled

    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    rows = [
        {{
            "prompt": (target / t["task_id"] / "instruction.md").read_text(encoding="utf-8"),
            "task_id": t["task_id"],
            "task_dir": str(target / t["task_id"]),
            "info": t,
        }}
        for t in manifest.get("tasks", [])
    ]
    if rubric is None:
        raise ValueError(
            "Install `verifiers>=1` with Harbor support for default grading, or pass a custom `rubric=`."
        )
    return vf_core.SandboxEnv(dataset=rows, rubric=rubric, **kwargs)


__all__ = [
    "DATASET_DIR",
    "MANIFEST_PATH",
    "FleetHarborConfig",
    "FleetHarborTaskset",
    "load_manifest",
    "list_task_dirs",
    "load_environment",
]
'''


def write_dataset_bundle(
    out_dir: Path,
    *,
    repo: str,
    emitted_tasks: list[dict[str, Any]],
    funnel: dict[str, Any] | None = None,
    cost_usd: float = 0.0,
) -> dict[str, Path]:
    """Write `manifest.json` and `verifiers_env.py` at the dataset root."""
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "format": "harbor-v1.4+prime-verifiers",
        "repo": repo,
        "emitted_at": datetime.now(UTC).isoformat(),
        "task_count": len(emitted_tasks),
        "total_review_cost_usd": round(cost_usd, 6),
        "funnel": funnel or {},
        "tasks": emitted_tasks,
    }
    manifest_path = out_dir / "manifest.json"
    write_json(manifest_path, manifest)

    verifiers_path = out_dir / "verifiers_env.py"
    verifiers_path.write_text(_render_verifiers_module(repo or out_dir.name), encoding="utf-8")
    return {"manifest": manifest_path, "verifiers_env": verifiers_path}
