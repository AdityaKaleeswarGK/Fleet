"""CLI orchestration; evidence is written before optional downstream work."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import click
from rich.console import Console

from fleet.agent import OpenRouter, review
from fleet.history.catalog import build_catalog
from fleet.history.client import GitHubClient, resolve_token
from fleet.history.commits import CommitFilter, build_database
from fleet.history.eras import assign as assign_eras, summarise as summarise_eras
from fleet.history.filtering import filter_history
from fleet.history.window import GitRepo, parse_since
from fleet.pipeline_runner import DEFAULT_MODEL, emit_workspace, review_workspace, run_pipeline
from fleet.validation import validate
from fleet.workspace import prepare, repository_name, resolve_ref, write_json

console = Console()


def configuration() -> dict:
    path = Path.cwd() / ".fleet" / "config.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def model_name(explicit: str | None) -> str:
    return explicit or os.environ.get("OPENROUTER_MODEL") or configuration().get("model", "")


def load_catalog(directory: Path) -> dict:
    path = directory / "candidates.json"
    if not path.is_file():
        raise ValueError(f"No candidates.json in {directory}; run fleet mine first")
    return json.loads(path.read_text())


def progress(message: str) -> None:
    console.print(message, markup=False)


def run_review(directory: Path, model: str | None, steps: int, validation: bool, attempts: int) -> dict:
    client = OpenRouter(model_name(model))
    report = review(load_catalog(directory), directory, client, max_steps=steps,
                    allow_validation=validation, max_validations=attempts, progress=progress)
    console.print(f"Agent: {report['status']} — {directory / 'agent.json'}", markup=False)
    if report["status"] != "reviewed":
        raise ValueError(report.get("reason", "Review incomplete"))
    return report


@click.command("mine")
@click.argument("repo")
@click.option("--repo-path", type=click.Path(exists=True, file_okay=False, path_type=Path), help="Reuse a matching local clone.")
@click.option("--work-dir", type=click.Path(path_type=Path), help="Default: .fleet/OWNER--REPO in the current folder.")
@click.option("--out", "-o", type=click.Path(path_type=Path), help="Also copy the commit inventory to this JSON path.")
@click.option("--ref", default="HEAD", show_default=True)
@click.option("--refresh", is_flag=True, help="Fetch origin and refresh GitHub evidence; keeps the local checkout untouched.")
@click.option("--since", help="Optional history bound: 6mo, 90d or ISO date.")
@click.option("--until", help="Optional upper history bound.")
@click.option("--min-source-loc", type=click.IntRange(min=1), default=1, show_default=True)
@click.option("--max-source-loc", type=click.IntRange(min=1), default=None, help="Optional source-line cap; unlimited by default.")
@click.option("--max-source-files", type=click.IntRange(min=1), default=None, help="Optional source-file cap; unlimited by default.")
@click.option("--keep-direct-pushes", is_flag=True, help="Keep unknown single-parent changes in the main inventory.")
@click.option("--limit", type=click.IntRange(1, 100), default=5, show_default=True, help="Candidate enrichment budget; remaining inventory is retained.")
@click.option("--pr", type=click.IntRange(min=1), help="Focus enrichment on one PR.")
@click.option("--offline", is_flag=True, help="Skip GitHub API evidence (initial clone still needs network).")
@click.option("--health/--no-health", default=True, help="Collect recorded CI evidence at base, fixed and PR-head SHAs.")
@click.option("--agent", "with_agent", is_flag=True, help="Continue with OpenRouter review after mining.")
@click.option("--model", help="OpenRouter model ID; otherwise use OPENROUTER_MODEL or fleet configure.")
@click.option("--validate", "with_validation", is_flag=True, help="Allow the agent to run Docker validation; requires --agent.")
def mine(repo, repo_path, work_dir, out, ref, refresh, since, until, min_source_loc,
         max_source_loc, max_source_files, keep_direct_pushes, limit, pr, offline,
         health, with_agent, model, with_validation):
    """Mine a GitHub URL or owner/repo, writing evidence under the current folder."""
    try:
        repo = repository_name(repo)
        if max_source_loc is not None and min_source_loc > max_source_loc:
            raise ValueError("Minimum source size exceeds maximum")
        if with_validation and not with_agent:
            raise ValueError("--validate requires --agent; or use fleet validate with an explicit recipe")
        if with_agent:
            OpenRouter(model_name(model))  # fail early, before cloning, if setup is missing
        directory = (work_dir or Path.cwd() / ".fleet" / repo.replace("/", "--")).resolve()
        progress(f"Fleet · {repo}\nWorkspace: {directory}")
        root = prepare(repo, directory, repo_path, refresh=refresh)
        sha = resolve_ref(root, ref, refresh=refresh)
        progress(f"Repository: {root}\nPinned snapshot: {sha}")
        filters = CommitFilter(min_source_loc=min_source_loc, max_source_loc=max_source_loc,
                               max_source_files=max_source_files, require_integration_point=not keep_direct_pushes)
        def measured(index, total):
            if index % 100 == 0:
                progress(f"Measuring history {index}/{total}")
        database = build_database(repo, GitRepo.at(root), filters=filters,
                    since=parse_since(since) if since else None, until=parse_since(until) if until else None,
                    ref=sha, progress=measured).to_dict()
        write_json(directory / "commits.json", database)
        if out:
            write_json(out, database)
        client = None if offline else GitHubClient(token=resolve_token(), cache_dir=directory / "api_cache",
                                                   max_cache_age=0 if refresh else 3600)
        progress(f"Enriching up to {limit} candidates; recorded CI is not runtime validation")
        catalog = build_catalog(database, root, client, limit=limit, health=health, only_pr=pr)
        write_json(directory / "candidates.json", catalog)
        summary = database["summary"]
        progress(f"History: {summary['kept']} kept · {summary['needs_enrichment']} need enrichment · {summary['dropped']} filtered")
        progress(f"Catalog: {len(catalog['candidates'])} candidates · {catalog['deferred_by_budget']} deferred by budget")
        for c in catalog["candidates"]:
            states = ", ".join(f"{role}={value['state']}" for role, value in c["health"].items())
            progress(f"  {c['id'][:12]} {c['status']} {states}")
        progress(f"Evidence: {directory / 'candidates.json'}")
        if with_agent:
            run_review(directory, model, 8, with_validation, 2)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("agent")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--model")
@click.option("--max-steps", type=click.IntRange(1, 30), default=8, show_default=True)
@click.option("--validate", "validation", is_flag=True)
@click.option("--max-validations", type=click.IntRange(1, 10), default=2, show_default=True)
def agent_command(directory, model, max_steps, validation, max_validations):
    """Review mined candidates using OpenRouter tools and observations."""
    try:
        run_review(directory.resolve(), model, max_steps, validation, max_validations)
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("validate")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--candidate", required=True, help="Full SHA or unambiguous SHA prefix.")
@click.option("--recipe", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True,
              help="JSON with image, install_command and test_paths (Python/pytest); optional pin_index_date.")
@click.option("--repeats", type=click.IntRange(1, 10), default=1, show_default=True,
              help="Runs per state. 2 or more quarantines tests that disagree between runs.")
@click.option("--base-run", is_flag=True, help="Also run the base commit with its own tests.")
@click.option("--hunk-probes", is_flag=True, help="Revert each source hunk of a passing candidate.")
def validate_command(directory, candidate, recipe, repeats, base_run, hunk_probes):
    """Reproduce a candidate in Docker using an explicit recipe; no LLM needed."""
    try:
        catalog = load_catalog(directory)
        matches = [c for c in catalog["candidates"] if c["id"].startswith(candidate)]
        if len(matches) != 1:
            raise ValueError("Candidate prefix must identify exactly one catalog entry")
        chosen = matches[0]
        root = Path(catalog["clone"])
        # Eras over the whole catalog, so this candidate's image is the one
        # every other candidate in its era will reuse.
        era = assign_eras(root, [c["base_sha"] for c in catalog["candidates"]])[chosen["base_sha"]]
        progress(f"Era {era['key'][:12]}: {len(era['commits'])} candidate base(s), {era['resolution']}")
        result = validate(chosen, root, directory / "validation" / chosen["id"] / "manual",
                          json.loads(recipe.read_text()), repeats=repeats, base_run=base_run,
                          hunk_probes=hunk_probes, era=era, progress=progress)
        progress(f"Validation: {result['status']}; F2P={len(result.get('fail_to_pass', []))}, P2P={len(result.get('pass_to_pass', []))}")
        if result.get("labels"):
            progress(f"Labels: {', '.join(result['labels'])}")
        if result["errors"]:
            raise ValueError("; ".join(result["errors"]))
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("eras")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
def eras_command(directory):
    """Group a workspace's candidates by the environment their base commit needs. Offline."""
    try:
        for name in ("filtered_candidates.json", "candidates.json"):
            path = directory / name
            if path.is_file():
                break
        else:
            raise ValueError(f"No filtered_candidates.json or candidates.json in {directory}")
        report = json.loads(path.read_text())
        root = Path(report["clone"])
        bases = [c["base_sha"] for c in report["candidates"]]
        eras = assign_eras(root, bases)
        distinct = {era["key"]: era for era in eras.values()}
        write_json(directory / "eras.json", {"source": name, "summary": summarise_eras(eras),
                                             "eras": sorted(distinct.values(), key=lambda e: e["last_date"])})
        summary = summarise_eras(eras)
        progress(f"{summary['commits']} candidate bases -> {summary['eras']} environment images "
                 f"({summary['locked_eras']} locked, {summary['eras'] - summary['locked_eras']} date-pinned)")
        for era in sorted(distinct.values(), key=lambda e: e["last_date"]):
            progress(f"  {era['key'][:12]} {len(era['commits']):4d} bases  {era['first_date'][:10]}..{era['last_date'][:10]}"
                     f"  {era['resolution']}  python={era.get('python') or 'needs review'}")
        progress(f"Eras: {directory / 'eras.json'}")
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("configure")
@click.option("--model", required=True, help="Your chosen OpenRouter model ID.")
def configure(model):
    """Save a model preference for this working folder. Keys remain in the environment."""
    if not model.strip() or "/" not in model:
        raise click.ClickException("Use a provider/model ID from OpenRouter")
    write_json(Path.cwd() / ".fleet" / "config.json", {"model": model.strip()})
    progress("Model saved in .fleet/config.json. Set OPENROUTER_API_KEY in your shell.")


@click.command("doctor")
def doctor():
    """Show local readiness without exposing or transmitting credentials."""
    for executable in ("git", "docker"):
        progress(f"{executable}: {'installed' if shutil.which(executable) else 'missing'}")
    progress(f"OpenRouter key: {'set' if os.environ.get('OPENROUTER_API_KEY') else 'not set'}")
    progress(f"OpenRouter model: {model_name(None) or 'not configured'}")
    progress(f"GitHub token: {'set' if resolve_token() else 'not set (public REST only)'}")
    if shutil.which("docker"):
        try:
            result = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=15)
            progress(f"Docker daemon: {result.stdout.strip() if result.returncode == 0 else 'unavailable'}")
            if result.returncode == 0:
                from fleet.validation import sandbox_runtime

                runtime = sandbox_runtime()
                progress(f"Sandbox runtime: {runtime}" + ("" if runtime == "runsc" else
                         " (gVisor not available; test containers share the VM kernel)"))
                context = subprocess.run(["docker", "context", "show"], capture_output=True, text=True, timeout=15)
                if context.stdout.strip() == "colima":
                    progress("Docker context: colima (only the home folder is shared; keep workspaces under it)")
        except (OSError, subprocess.TimeoutExpired):
            progress("Docker daemon: unavailable")


@click.command("filter")
@click.argument("repo")
@click.option("--repo-path", type=click.Path(exists=True, file_okay=False, path_type=Path), help="Reuse a matching local clone.")
@click.option("--work-dir", type=click.Path(path_type=Path), help="Default: .fleet/OWNER--REPO in the current folder.")
@click.option("--out", "-o", type=click.Path(path_type=Path), help="Also copy the filter report to this JSON path.")
@click.option("--ref", default="HEAD", show_default=True)
@click.option("--since", help="Optional history bound: 6mo, 90d or ISO date.")
@click.option("--until", help="Optional upper history bound.")
@click.option("--max-commits", type=click.IntRange(min=1), default=200, show_default=True)
@click.option("--max-changes", type=click.IntRange(min=1), default=100, show_default=True)
@click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True, help="Candidates retained after initial filtering.")
@click.option("--max-source-files", type=click.IntRange(min=1), default=None, help="Optional source-file cap; unlimited by default.")
def filter_command(repo, repo_path, work_dir, out, ref, since, until,
                   max_commits, max_changes, limit, max_source_files):
    """Filter historical diffs into an unverified shortlist. No API, LLM or Docker."""
    try:
        repo = repository_name(repo)
        directory = (work_dir or Path.cwd() / ".fleet" / repo.replace("/", "--")).resolve()
        root = prepare(repo, directory, repo_path)
        sha = resolve_ref(root, ref)
        report = filter_history(repo, GitRepo.at(root), ref=sha,
                    since=parse_since(since) if since else None,
                    until=parse_since(until) if until else None,
                    max_commits=max_commits, max_changes=max_changes,
                    limit=limit, max_source_files=max_source_files)
        destination = directory / "filtered_candidates.json"
        write_json(destination, report)
        if out:
            write_json(out, report)
        summary = report["summary"]
        progress(f"Filter · {repo} @ {sha[:12]}")
        progress(f"History: {summary['commits_visited']} commits inspected · {summary['commits_measured']} changes measured")
        progress(f"Shortlist: {summary['selected']} candidates · {summary['dropped']} rejected · stopped: {summary['stop_reason']}")
        for reason, count in report["rejection_reasons"].items():
            progress(f"  {reason}: {count}")
        progress(f"Initial filtering only; runtime validation not run.\nReport: {destination}")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("review")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--repo-path", type=click.Path(exists=True, file_okay=False, path_type=Path), help="Override repository clone path.")
@click.option("--model", default=None, help=f"OpenRouter model ID (default: {DEFAULT_MODEL}).")
@click.option("--max-spend-usd", type=float, default=1.0, show_default=True, help="Hard OpenRouter dollar cap.")
@click.option("--dump-packets", is_flag=True, help="Write review packets to disk without calling any model ($0).")
@click.option("--import-verdicts", type=click.Path(exists=True, file_okay=False, path_type=Path),
              help="Validate externally authored verdict JSON files through check_verdict ($0).")
@click.option("--force", is_flag=True, help="Re-review candidates that already have review.json.")
def review_command(directory, repo_path, model, max_spend_usd, dump_packets, import_verdicts, force):
    """Run post-sandbox triage, leak-checked review, and problem statement authoring."""
    try:
        chosen_model = model_name(model) or DEFAULT_MODEL
        summary = review_workspace(
            directory.resolve(),
            root=repo_path.resolve() if repo_path else None,
            model=chosen_model,
            max_spend_usd=max_spend_usd,
            dump_packets_only=dump_packets,
            import_verdicts_dir=import_verdicts.resolve() if import_verdicts else None,
            force=force,
            progress=progress,
        )
        counts = summary["counts"]
        progress(
            f"Review ({summary['mode']}): packets={counts['packets_written']}, "
            f"reviewed={counts['reviewed']} (keep={counts['kept']}, drop={counts['dropped']}), "
            f"checks_failed={counts['checks_failed']}, cost=${summary['total_cost_usd']:.4f}"
        )
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("emit")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--out", "-o", type=click.Path(path_type=Path), required=True, help="Destination folder for Harbor v1.4 + verifiers tasks.")
@click.option("--repo-path", type=click.Path(exists=True, file_okay=False, path_type=Path), help="Override repository clone path.")
@click.option("--no-archive", is_flag=True, help="Skip writing environment/repo.tar.gz snapshots.")
def emit_command(directory, out, repo_path, no_archive):
    """Emit reviewed kept candidates as Harbor v1.4 + Prime Intellect verifiers tasks."""
    try:
        summary = emit_workspace(
            directory.resolve(),
            out.resolve(),
            root=repo_path.resolve() if repo_path else None,
            include_repo_archive=not no_archive,
            progress=progress,
        )
        progress(f"Emitted {summary['emitted_count']} task(s) -> {summary['out_dir']}")
        progress(f"Manifest: {summary['manifest']}")
        progress(f"Prime Intellect verifiers adapter: {summary['verifiers_env']}")
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("run")
@click.argument("repo")
@click.option("--repo-path", type=click.Path(exists=True, file_okay=False, path_type=Path), help="Reuse a matching local clone.")
@click.option("--work-dir", type=click.Path(path_type=Path), help="Default: .fleet/OWNER--REPO in the current folder.")
@click.option("--out", "-o", type=click.Path(path_type=Path), help="Output folder for Harbor v1.4 + verifiers tasks.")
@click.option("--ref", default="HEAD", show_default=True)
@click.option("--since", help="Optional history bound: 6mo, 90d or ISO date.")
@click.option("--until", help="Optional upper history bound.")
@click.option("--max-commits", type=click.IntRange(min=1), default=200, show_default=True)
@click.option("--max-changes", type=click.IntRange(min=1), default=100, show_default=True)
@click.option("--limit", type=click.IntRange(1, 200), default=25, show_default=True)
@click.option("--max-source-files", type=click.IntRange(min=1), default=None)
@click.option("--screen-repeats", type=click.IntRange(1, 10), default=1, show_default=True,
              help="Initial screening runs per state.")
@click.option("--survivor-repeats", type=click.IntRange(1, 10), default=2, show_default=True,
              help="Total paired runs for survivors (customizable; 1 disables extra survivor runs).")
@click.option("--base-run", is_flag=True, help="Also run base commit with its own tests.")
@click.option("--hunk-probes", is_flag=True, help="Revert each source hunk of passing candidates.")
@click.option("--recipe", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Optional manual recipe JSON override.")
@click.option("--no-uv", is_flag=True, help="Use pip instead of uv inside era images.")
@click.option("--skip-validate", is_flag=True, help="Skip Docker validation (reuse existing validation.json files).")
@click.option("--dump-review-packets", is_flag=True, help="Export review packets without calling OpenRouter ($0).")
@click.option("--import-verdicts", type=click.Path(exists=True, file_okay=False, path_type=Path),
              help="Import external verdict JSON files and emit tasks without calling OpenRouter ($0).")
@click.option("--model", default=None, help=f"OpenRouter model ID (default: {DEFAULT_MODEL}).")
@click.option("--max-spend-usd", type=float, default=1.0, show_default=True, help="Hard OpenRouter dollar cap.")
@click.option("--force", is_flag=True, help="Re-run cached validations/reviews.")
def run_command(repo, repo_path, work_dir, out, ref, since, until, max_commits, max_changes,
                limit, max_source_files, screen_repeats, survivor_repeats, base_run, hunk_probes,
                recipe, no_uv, skip_validate, dump_review_packets, import_verdicts, model,
                max_spend_usd, force):
    """Run Fleet end-to-end: filter -> eras -> setup -> validate -> review -> Harbor/verifiers emit."""
    try:
        repo = repository_name(repo)
        directory = (work_dir or Path.cwd() / ".fleet" / repo.replace("/", "--")).resolve()
        root = prepare(repo, directory, repo_path)
        sha = resolve_ref(root, ref)
        manual = json.loads(recipe.read_text(encoding="utf-8")) if recipe else None
        chosen_model = model_name(model) or DEFAULT_MODEL
        summary = run_pipeline(
            repo,
            root,
            directory,
            out_dir=out.resolve() if out else None,
            ref=sha,
            since=since,
            until=until,
            max_commits=max_commits,
            max_changes=max_changes,
            limit=limit,
            max_source_files=max_source_files,
            screen_repeats=screen_repeats,
            survivor_repeats=survivor_repeats,
            base_run=base_run,
            hunk_probes=hunk_probes,
            manual_recipe=manual,
            use_uv=not no_uv,
            skip_validate=skip_validate,
            dump_review_packets=dump_review_packets,
            import_verdicts_dir=import_verdicts.resolve() if import_verdicts else None,
            model=chosen_model,
            max_spend_usd=max_spend_usd,
            force=force,
            progress=progress,
        )
        emitted = (summary.get("emission") or {}).get("emitted_count", 0)
        progress(f"Done: {summary['eras_count']} era(s), {emitted} task(s) emitted. Summary: {directory / 'run_summary.json'}")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(str(exc)) from exc


def register_commands(app):
    for command in (run_command, mine, filter_command, eras_command, validate_command,
                    review_command, emit_command, agent_command, configure, doctor):
        app.add_command(command)
