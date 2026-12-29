"""Unified sequential Fleet pipeline: filter -> eras -> setup -> validate -> review -> emit.

Everything is resumable on disk under `.fleet/<OWNER>--<REPO>/`.
Zero LLM calls happen before sandbox screening; review supports three modes:
  1. Live OpenRouter with a hard `max_spend_usd` budget cap (`BudgetTracker`)
  2. `--dump-review-packets`: export deterministic packets only ($0 API cost)
  3. `--import-verdicts`: validate externally authored verdicts (e.g. from a
     subagent) through Fleet's real `check_verdict()` gate and emit Harbor v1.4
     + Prime Intellect `verifiers` task bundles ($0 API cost).
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
from typing import Any

from fleet.agent import BudgetExceeded, BudgetTracker, OpenRouter
from fleet.emitter.harbor import build_harbor_task, write_task
from fleet.emitter.verifiers import write_dataset_bundle
from fleet.history.eras import assign as assign_eras, summarise as summarise_eras
from fleet.history.filtering import filter_history
from fleet.history.patch import PathKind, classify_path
from fleet.history.signals import classify as classify_signal, history_links
from fleet.history.window import GitRepo, parse_since
from fleet.review import (
    Knowledge,
    apply_external_verdict,
    export_review_packet,
    review_candidate,
    triage,
)
from fleet.setup import RecipeMemory, build_python_recipe
from fleet.validation import validate
from fleet.workspace import write_json

DEFAULT_MODEL = "openai/gpt-6-luna"


def _exists_at_commit(root: Path, sha: str, path: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{sha}:{path}"],
        capture_output=True,
        timeout=15,
    )
    return proc.returncode == 0


def _find_sibling_test_file(root: Path, sha: str, new_test_path: str, exclude: set[str]) -> str | None:
    """Return one existing sibling `test_*.py` / `*_test.py` at `sha` for a P2P guard."""
    parent = str(Path(new_test_path).parent)
    tree_ref = f"{sha}:{parent}" if parent not in {"", "."} else sha
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", tree_ref],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return None
    for name in sorted(proc.stdout.splitlines()):
        if not name.endswith(".py") or name == "conftest.py" or "bench" in name.lower():
            continue
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        rel = f"{parent}/{name}" if parent not in {"", "."} else name
        if rel not in exclude:
            return rel
    return None


def _candidate_test_paths(candidate: dict, fallback: list[str], *, root: Path | None = None) -> list[str]:
    files = candidate.get("patch", {}).get("files") or candidate.get("files") or []
    py_tests = [
        f["path"] for f in files
        if classify_path(f["path"]) is PathKind.TEST and f["path"].endswith(".py")
    ]
    if not py_tests:
        return list(fallback)
    base_sha = candidate.get("base_sha")
    if root is not None and base_sha and all(not _exists_at_commit(root, base_sha, p) for p in py_tests):
        # All touched test files are newly added; include one existing sibling
        # test file from base_sha so validation has a real P2P regression guard.
        sibling = _find_sibling_test_file(root, base_sha, py_tests[0], set(py_tests))
        if sibling:
            return [*py_tests, sibling]
    return py_tests


def _normalise_candidate(raw: dict, repo: str) -> dict:
    """Adapt either `filtered_candidates.json` or `candidates.json` into validator shape."""
    if "patch" in raw and isinstance(raw["patch"], dict) and "files" in raw["patch"]:
        return raw
    return {
        **raw,
        "id": raw.get("id") or raw["sha"],
        "repo": raw.get("repo") or repo,
        "fixed_sha": raw.get("fixed_sha") or raw["sha"],
        "patch": {"files": raw.get("files", [])},
    }


def _find_external_verdict(verdicts_dir: Path, sha: str) -> dict | None:
    for name in (f"{sha}.json", f"{sha[:12]}.json"):
        path = verdicts_dir / name
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data["verdict"] if isinstance(data, dict) and "verdict" in data else data
    return None


def review_workspace(
    directory: Path,
    *,
    root: Path | None = None,
    model: str = DEFAULT_MODEL,
    max_spend_usd: float = 1.0,
    dump_packets_only: bool = False,
    import_verdicts_dir: Path | None = None,
    max_steps: int = 12,
    force: bool = False,
    progress=None,
) -> dict[str, Any]:
    """Run post-sandbox triage + review over all validated candidates in `directory`."""
    filtered_path = directory / "filtered_candidates.json"
    candidates_path = directory / "candidates.json"
    if filtered_path.is_file():
        report = json.loads(filtered_path.read_text(encoding="utf-8"))
    elif candidates_path.is_file():
        report = json.loads(candidates_path.read_text(encoding="utf-8"))
    else:
        raise ValueError(f"No filtered_candidates.json or candidates.json in {directory}")

    repo = report["repo"]
    repo_root = (root or Path(report["clone"])).resolve()
    val_root = directory / "validation"
    rev_root = directory / "reviews"
    rev_root.mkdir(parents=True, exist_ok=True)
    knowledge = Knowledge(repo_root, directory / "knowledge_cache")

    client = None
    budget = BudgetTracker(max_spend_usd=max_spend_usd)
    if not dump_packets_only and import_verdicts_dir is None:
        client = OpenRouter(model, budget=budget)

    head_sha = report.get("ref") or report.get("head_sha") or "HEAD"
    summary = knowledge.summary(head_sha, client=client if not dump_packets_only else None)

    counts = {"triaged_review": 0, "triaged_drop": 0, "triaged_environment": 0,
              "packets_written": 0, "reviewed": 0, "kept": 0, "dropped": 0,
              "checks_failed": 0, "skipped_budget": 0, "missing_verdict": 0}
    records: list[dict] = []

    for raw in report.get("candidates", []):
        candidate = _normalise_candidate(raw, repo)
        cid = candidate["id"]
        short = cid[:12]
        ev_dir = val_root / short
        if not (ev_dir / "validation.json").is_file():
            ev_dir = val_root / cid
        val_file = ev_dir / "validation.json"
        if not val_file.is_file():
            continue
        val = json.loads(val_file.read_text(encoding="utf-8"))
        routed = triage(val)
        route = routed["route"]
        counts[f"triaged_{route}"] = counts.get(f"triaged_{route}", 0) + 1
        if route != "review":
            continue

        c_rev_dir = rev_root / short
        c_rev_dir.mkdir(parents=True, exist_ok=True)
        packet_file = c_rev_dir / "packet.json"
        export_review_packet(candidate, val, repo_root, ev_dir, knowledge, summary, packet_file)
        counts["packets_written"] += 1

        review_file = c_rev_dir / "review.json"
        if review_file.is_file() and not force:
            rec = json.loads(review_file.read_text(encoding="utf-8"))
        elif dump_packets_only:
            continue
        elif import_verdicts_dir is not None:
            verdict = _find_external_verdict(import_verdicts_dir, cid)
            if verdict is None:
                counts["missing_verdict"] += 1
                continue
            rec = apply_external_verdict(candidate, val, repo_root, ev_dir, verdict)
            write_json(review_file, rec)
        else:
            try:
                if progress:
                    progress(f"Reviewing {short} ({candidate.get('subject', '')[:60]})")
                rec = review_candidate(
                    candidate, val, repo_root, ev_dir, client, knowledge, summary,
                    max_steps=max_steps, progress=progress,
                )
                write_json(review_file, rec)
            except BudgetExceeded as exc:
                counts["skipped_budget"] += 1
                if progress:
                    progress(f"Stopped review at budget ceiling: {exc}")
                break

        records.append(rec)
        if rec.get("status") == "reviewed":
            counts["reviewed"] += 1
            decision = (rec.get("verdict") or {}).get("decision")
            if decision == "keep":
                counts["kept"] += 1
            elif decision == "drop":
                counts["dropped"] += 1
        elif rec.get("status") == "checks_failed":
            counts["checks_failed"] += 1

    total_cost = round(sum(float((r.get("usage") or {}).get("cost") or 0.0) for r in records), 6)
    summary_payload = {
        "repo": repo,
        "reviewed_at": datetime.now(UTC).isoformat(),
        "mode": "dump_packets" if dump_packets_only else ("import_verdicts" if import_verdicts_dir else "openrouter"),
        "model": model if client else ("external_subagent" if import_verdicts_dir else "none"),
        "max_spend_usd": max_spend_usd,
        "total_cost_usd": total_cost,
        "counts": counts,
    }
    write_json(rev_root / "summary.json", summary_payload)
    return summary_payload


def emit_workspace(
    directory: Path,
    out_dir: Path,
    *,
    root: Path | None = None,
    include_repo_archive: bool = True,
    progress=None,
) -> dict[str, Any]:
    """Emit Harbor v1.4 task folders + Prime Intellect `verifiers` bundle for kept reviewed tasks."""
    filtered_path = directory / "filtered_candidates.json"
    candidates_path = directory / "candidates.json"
    if filtered_path.is_file():
        report = json.loads(filtered_path.read_text(encoding="utf-8"))
    elif candidates_path.is_file():
        report = json.loads(candidates_path.read_text(encoding="utf-8"))
    else:
        raise ValueError(f"No filtered_candidates.json or candidates.json in {directory}")

    repo = report["repo"]
    repo_root = (root or Path(report["clone"])).resolve()
    val_root = directory / "validation"
    rev_root = directory / "reviews"

    emitted_entries: list[dict[str, Any]] = []
    total_cost = 0.0

    for raw in report.get("candidates", []):
        candidate = _normalise_candidate(raw, repo)
        cid = candidate["id"]
        short = cid[:12]
        ev_dir = val_root / short if (val_root / short / "validation.json").is_file() else val_root / cid
        val_file = ev_dir / "validation.json"
        rev_file = rev_root / short / "review.json"
        if not val_file.is_file() or not rev_file.is_file():
            continue
        val = json.loads(val_file.read_text(encoding="utf-8"))
        rev = json.loads(rev_file.read_text(encoding="utf-8"))
        if rev.get("status") != "reviewed" or (rev.get("verdict") or {}).get("decision") != "keep":
            continue

        task = build_harbor_task(candidate, val, rev, repo_root, evidence_dir=ev_dir)
        task_dir = write_task(task, out_dir, repo_root=repo_root if include_repo_archive else None)
        cost = float((rev.get("usage") or {}).get("cost") or 0.0)
        total_cost += cost
        emitted_entries.append({
            "task_id": task.task_id,
            "path": str(task_dir.name),
            "title": task.title,
            "base_sha": task.base_sha,
            "fixed_sha": task.fixed_sha,
            "kind": task.metadata.get("kind"),
            "failure_cause": task.metadata.get("failure_cause"),
            "environment_changed": task.metadata.get("environment_changed"),
            "fail_to_pass": task.fail_to_pass,
            "pass_to_pass_count": len(task.pass_to_pass),
            "required_interface": task.metadata.get("required_interface", []),
            "labels": task.metadata.get("labels", []),
            "review_model": task.metadata.get("review_model"),
            "review_cost_usd": cost,
        })
        if progress:
            progress(f"Emitted {task.task_id}")

    rev_summary_path = rev_root / "summary.json"
    funnel = {
        "filtered_candidates": len(report.get("candidates", [])),
        "emitted_tasks": len(emitted_entries),
    }
    if rev_summary_path.is_file():
        funnel["review"] = json.loads(rev_summary_path.read_text(encoding="utf-8")).get("counts", {})

    bundle = write_dataset_bundle(
        out_dir, repo=repo, emitted_tasks=emitted_entries, funnel=funnel, cost_usd=total_cost
    )
    return {
        "repo": repo,
        "out_dir": str(out_dir.resolve()),
        "emitted_count": len(emitted_entries),
        "tasks": emitted_entries,
        "manifest": str(bundle["manifest"]),
        "verifiers_env": str(bundle["verifiers_env"]),
    }


def run_pipeline(
    repo: str,
    root: Path,
    directory: Path,
    *,
    out_dir: Path | None = None,
    ref: str = "HEAD",
    since: str | None = None,
    until: str | None = None,
    max_commits: int = 200,
    max_changes: int = 100,
    limit: int = 25,
    max_source_files: int | None = None,
    screen_repeats: int = 1,
    survivor_repeats: int = 2,
    base_run: bool = False,
    hunk_probes: bool = False,
    allow_missing_interface: bool = True,
    manual_recipe: dict | None = None,
    use_uv: bool = True,
    skip_validate: bool = False,
    dump_review_packets: bool = False,
    import_verdicts_dir: Path | None = None,
    model: str = DEFAULT_MODEL,
    max_spend_usd: float = 1.0,
    force: bool = False,
    progress=None,
) -> dict[str, Any]:
    """Execute Fleet sequentially end-to-end: filter -> eras -> setup -> validate -> review -> emit."""
    directory.mkdir(parents=True, exist_ok=True)
    clone = GitRepo.at(root)

    # Stage 1: Static filter + cheap non-rejecting signals
    if progress:
        progress(f"[1/5] Filtering committed history for {repo} @ {ref[:12]}")
    report = filter_history(
        repo,
        clone,
        ref=ref,
        since=parse_since(since) if since else None,
        until=parse_since(until) if until else None,
        max_commits=max_commits,
        max_changes=max_changes,
        limit=limit,
        max_source_files=max_source_files,
    )
    links = history_links(root, ref=ref)
    for c in report["candidates"]:
        c["signals"] = classify_signal(c, c.get("message", ""), root, links)
    write_json(directory / "filtered_candidates.json", report)

    # Stage 2a: Dependency eras (over BOTH base_sha and fixed_sha for cross-era support)
    if progress:
        progress(f"[2/5] Grouping {len(report['candidates'])} candidate(s) into dependency eras")
    all_shas = sorted({sha for c in report["candidates"] for sha in (c["base_sha"], c["fixed_sha"])})
    eras = assign_eras(root, all_shas, resolve_python=True) if all_shas else {}
    distinct_eras = {e["key"]: e for e in eras.values()}
    write_json(
        directory / "eras.json",
        {
            "source": "filtered_candidates.json",
            "summary": summarise_eras(eras) if eras else {"commits": 0, "eras": 0},
            "eras": sorted(distinct_eras.values(), key=lambda e: e["last_date"]),
        },
    )

    # Stage 2b: Deterministic Python recipes per era (with verified RecipeMemory reuse)
    memory = RecipeMemory(directory.parent / "recipe_memory.json")
    recipes: dict[str, dict] = {}
    for key, era in distinct_eras.items():
        if manual_recipe is not None:
            recipes[key] = dict(manual_recipe)
        else:
            cached = memory.get(repo, key)
            recipes[key] = cached if cached is not None else build_python_recipe(root, era, use_uv=use_uv)
    write_json(directory / "recipes.json", {"repo": repo, "recipes": recipes})

    # Stage 3: Container validation (screen 1x -> survivors N x)
    validation_summary: list[dict[str, Any]] = []
    if not skip_validate:
        if progress:
            progress(f"[3/5] Validating candidates in Docker (screen={screen_repeats}x, survivors={survivor_repeats}x)")
        val_root = directory / "validation"
        for raw in report["candidates"]:
            candidate = _normalise_candidate(raw, repo)
            cid = candidate["id"]
            short = cid[:12]
            c_out = val_root / short
            val_file = c_out / "validation.json"
            if val_file.is_file() and not force:
                val = json.loads(val_file.read_text(encoding="utf-8"))
            else:
                base_era = eras[candidate["base_sha"]]
                fixed_era = eras[candidate["fixed_sha"]]
                base_recipe = dict(recipes[base_era["key"]])
                fixed_recipe = dict(recipes[fixed_era["key"]])
                test_paths = _candidate_test_paths(candidate, base_recipe.get("test_paths") or ["tests"], root=root)
                base_recipe["test_paths"] = test_paths
                fixed_recipe["test_paths"] = test_paths
                val = validate(
                    candidate,
                    root,
                    c_out,
                    base_recipe,
                    repeats=screen_repeats,
                    survivor_repeats=survivor_repeats,
                    base_run=base_run,
                    hunk_probes=hunk_probes,
                    era=base_era,
                    fixed_era=fixed_era,
                    fixed_recipe=fixed_recipe,
                    allow_missing_interface=allow_missing_interface,
                    require_issue=False,
                    progress=progress,
                )
            routed = triage(val)
            validation_summary.append({
                "candidate_id": cid,
                "status": val.get("status"),
                "route": routed["route"],
                "route_reason": routed["reason"],
                "environment_changed": val.get("environment_changed", False),
                "fail_to_pass": len(val.get("fail_to_pass") or []),
                "missing_interface_f2p": len(val.get("missing_interface_f2p") or []),
                "pass_to_pass": len(val.get("pass_to_pass") or []),
                "errors": val.get("errors", []),
            })

    # Stage 4: Post-sandbox review (or packet export / external verdict import)
    if progress:
        progress("[4/5] Running post-sandbox triage & review")
    rev_summary = review_workspace(
        directory,
        root=root,
        model=model,
        max_spend_usd=max_spend_usd,
        dump_packets_only=dump_review_packets,
        import_verdicts_dir=import_verdicts_dir,
        force=force,
        progress=progress,
    )

    # Stage 5: Emit Harbor v1.4 + Prime Intellect verifiers bundle
    emit_dir = out_dir or (directory / "tasks")
    emit_summary = None
    if not dump_review_packets:
        if progress:
            progress(f"[5/5] Emitting Harbor v1.4 + Prime Intellect verifiers bundle to {emit_dir}")
        emit_summary = emit_workspace(directory, emit_dir, root=root, progress=progress)

    run_summary = {
        "repo": repo,
        "ref": ref,
        "completed_at": datetime.now(UTC).isoformat(),
        "filter_summary": report["summary"],
        "eras_count": len(distinct_eras),
        "validations": validation_summary,
        "review": rev_summary,
        "emission": emit_summary,
    }
    write_json(directory / "run_summary.json", run_summary)
    return run_summary
