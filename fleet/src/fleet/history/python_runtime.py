"""Conservative, read-only Python runtime selection from committed declarations.

Reads committed repository configuration without executing repository code, in a
4-tier priority order modeled after RepoLaunch / SWE-rebench CI-first setup:

  1. Explicit runtime pin (`.python-version`, `.tool-versions`, `runtime.txt`)
  2. Test-runner declarations (`tox.ini`, `setup.cfg`, `[tool.tox].env_list`)
  3. GitHub Actions CI workflows (`.github/workflows/*.yml|*.yaml`)
  4. Packaging metadata: PyPI `3.X` classifiers, or `requires-python` bounded
     by the commit's date (so a 2021 commit with `>=3.8` never picks 3.14).

Every decision records its `source` and `status` (`resolved_from_declarations`,
`resolved_from_classifiers`, `inferred_from_constraints`, or
`needs_environment_review`) and always remains `execution_verified=False` until
Docker proves the selected interpreter builds and collects tests.
"""
from __future__ import annotations

import ast
import configparser
from datetime import datetime
import re
import subprocess
import tomllib
from pathlib import Path

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

CATALOG = tuple(f'3.{n}' for n in range(7, 16))
RELEASE_DATES = {
    '3.7': '2018-06-27',
    '3.8': '2019-10-14',
    '3.9': '2020-10-05',
    '3.10': '2021-10-04',
    '3.11': '2022-10-24',
    '3.12': '2023-10-02',
    '3.13': '2024-10-07',
    '3.14': '2025-10-07',
    '3.15': '2026-10-05',
}

_CPYTHON_RE = re.compile(r'^3\.(\d+)(?:\.(\d+))?$')
_CLASSIFIER_RE = re.compile(r'^Programming Language :: Python :: (3\.\d+)$')
_SKIP_WORKFLOW_RE = re.compile(
    r'(?i)(?:^|[-_/])(docs?|deploy|release|publish|codeql|label|stale|benchmark|screenshot|funding|sponsor)(?:[-_./]|$)'
)
_PREFER_WORKFLOW_RE = re.compile(r'(?i)(?:^|[-_/])(tests?|ci|check|pytest|tox|unit|matrix|python)(?:[-_./]|$)')


def expand_tox(value: str) -> list[str]:
    match = re.search(r'\{([^{}]+)\}', value)
    if match:
        return [item for choice in match[1].split(',')
                for item in expand_tox(value[:match.start()] + choice + value[match.end():])]
    return re.split(r'[,\s]+', value.strip())


def _poetry_to_pep440(raw: str) -> str:
    """Convert common Poetry caret/tilde Python constraints to PEP 440."""
    parts = []
    for token in raw.split(','):
        token = token.strip()
        if not token:
            continue
        if token.startswith('^'):
            ver = token[1:].strip()
            nums = [int(x) for x in ver.split('.')]
            if len(nums) == 1:
                parts.append(f'>={nums[0]},<{nums[0] + 1}')
            elif nums[0] > 0:
                parts.append(f'>={ver},<{nums[0] + 1}.0')
            elif len(nums) >= 2:
                parts.append(f'>={ver},<0.{nums[1] + 1}')
        elif token.startswith('~') and not token.startswith('~='):
            ver = token[1:].strip()
            nums = [int(x) for x in ver.split('.')]
            if len(nums) == 1:
                parts.append(f'>={nums[0]},<{nums[0] + 1}')
            else:
                parts.append(f'>={ver},<{nums[0]}.{nums[1] + 1}')
        else:
            parts.append(token)
    return ','.join(parts)


def _clean_cpython(token: str) -> str | None:
    """Return a clean CPython version ('3.12' or '3.12.4') or None."""
    cleaned = token.strip().strip('"\'').strip()
    if not cleaned or '${{' in cleaned:
        return None
    if not _CPYTHON_RE.fullmatch(cleaned):
        return None
    return cleaned


def extract_workflow_pythons(text: str) -> list[str]:
    """Extract literal CPython versions declared in a GitHub Actions workflow."""
    found: set[str] = set()
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        # Strip YAML line comments outside simple quotes
        line = re.sub(r'\s+#.*$', '', raw_line)
        # 1. Inline mapping entries like `- {python: '3.14'}` or `{python-version: "3.12"}`
        for match in re.finditer(r'\bpython(?:-version)?\s*:\s*["\']?([0-9][0-9.\w-]*)["\']?', line):
            ver = _clean_cpython(match.group(1))
            if ver:
                found.add(ver)
        # 2. Inline list like `python-version: ["3.11", "3.12", "3.13"]`
        inline_list = re.search(r'\bpython(?:-version)?\s*:\s*\[([^\]]+)\]', line)
        if inline_list:
            for item in inline_list.group(1).split(','):
                ver = _clean_cpython(item)
                if ver:
                    found.add(ver)
            i += 1
            continue
        # 3. Block list under `python-version:` or `python:`
        block_head = re.match(r'^(\s*)(?:-\s*)?python(?:-version)?\s*:\s*$', line)
        if block_head:
            base_indent = len(block_head.group(1))
            j = i + 1
            while j < len(lines):
                sub = re.sub(r'\s+#.*$', '', lines[j])
                if not sub.strip():
                    j += 1
                    continue
                sub_indent = len(sub) - len(sub.lstrip(' '))
                if sub_indent <= base_indent and not sub.lstrip().startswith('-'):
                    break
                if sub_indent < base_indent:
                    break
                item_match = re.match(r'^\s*-\s*["\']?([^"\'#,\[\]{}]+?)["\']?\s*$', sub)
                if item_match:
                    ver = _clean_cpython(item_match.group(1))
                    if ver:
                        found.add(ver)
                elif not sub.lstrip().startswith('-'):
                    break
                j += 1
            i = j
            continue
        i += 1
    return sorted(found, key=Version)


def _extract_classifiers(values) -> set[str]:
    found: set[str] = set()
    if isinstance(values, str):
        items = values.splitlines()
    elif isinstance(values, (list, tuple)):
        items = [v for v in values if isinstance(v, str)]
    else:
        return found
    for item in items:
        match = _CLASSIFIER_RE.match(item.strip())
        if match:
            found.add(match.group(1))
    return found


def _released_on_or_before(commit_date: str | None, catalog: tuple[str, ...]) -> list[str]:
    """Catalog versions released on or before `commit_date` (ISO date/timestamp)."""
    if not commit_date:
        return []
    try:
        target = datetime.fromisoformat(commit_date.replace('Z', '+00:00')).date().isoformat()
    except ValueError:
        return []
    return [v for v in catalog if RELEASE_DATES.get(v, '9999-99-99') <= target]


def resolve_files(
    files: dict[str, str],
    catalog: tuple[str, ...] = CATALOG,
    *,
    commit_date: str | None = None,
) -> dict:
    result = {
        'status': 'needs_environment_review',
        'selected_python': None,
        'source': None,
        'declared_test_versions': [],
        'ci_versions': [],
        'classifier_versions': [],
        'eligible_versions': [],
        'evidence': [],
        'reasons': [],
        'policy': 'pin_else_tox_else_ci_else_classifiers_or_date_v2',
        'execution_verified': False,
    }
    constraints: list[SpecifierSet] = []
    tox_versions: set[str] = set()
    ci_preferred: set[str] = set()
    ci_other: set[str] = set()
    classifier_versions: set[str] = set()
    pin: str | None = None

    def evidence(path: str, field: str, value) -> None:
        result['evidence'].append({'path': path, 'field': field, 'value': value})

    def constraint(path: str, field: str, value) -> None:
        if not isinstance(value, str):
            raise ValueError(f'{path}: dynamic or invalid {field}')
        try:
            constraints.append(SpecifierSet(value))
        except InvalidSpecifier as exc:
            raise ValueError(f'{path}: invalid {field} specifier: {value}') from exc
        evidence(path, field, value)

    def tox(path: str, raw) -> None:
        if isinstance(raw, list):
            if not all(isinstance(x, str) for x in raw):
                raise ValueError('nonliteral tox environment list')
            raw = ','.join(raw)
        if not isinstance(raw, str):
            raise ValueError('nonliteral tox environment list')
        evidence(path, 'tox environment list', raw)
        for env in expand_tox(raw):
            # Exclude PyPy, free-threaded, lint, docs and specialized env factors.
            m = re.fullmatch(r'py3\.?([0-9]{1,2})', env)
            if m:
                tox_versions.add('3.' + str(int(m[1])))

    try:
        if 'pyproject.toml' in files:
            data = tomllib.loads(files['pyproject.toml'])
            project = data.get('project', {})
            if 'requires-python' in project:
                constraint('pyproject.toml', 'requires-python', project['requires-python'])
            if 'requires-python' in project.get('dynamic', []):
                raise ValueError('dynamic requires-python requires investigation')
            if 'classifiers' in project:
                found = _extract_classifiers(project['classifiers'])
                if found:
                    classifier_versions |= found
                    evidence('pyproject.toml', 'classifiers', sorted(found, key=Version))
            tool = data.get('tool', {})
            tox_config = tool.get('tox', {})
            if 'base_python' in tox_config.get('env_run_base', {}):
                raise ValueError('Native tox base_python override requires review')
            for env_name, env in tox_config.get('env', {}).items():
                # Only reject base_python overrides on primary CPython test envs;
                # side envs (tests-min, tests-dev, typing, docs) legitimately pin one.
                if (
                    isinstance(env, dict)
                    and 'base_python' in env
                    and re.fullmatch(r'py3\.?\d+', str(env_name))
                ):
                    raise ValueError('Native tox interpreter override requires review')
            if 'env_list' in tox_config:
                tox('pyproject.toml', tox_config['env_list'])
            poetry_py = tool.get('poetry', {}).get('dependencies', {}).get('python')
            if poetry_py:
                if not isinstance(poetry_py, str):
                    raise ValueError('pyproject.toml: dynamic or invalid poetry python constraint')
                constraint('pyproject.toml', 'tool.poetry.dependencies.python', _poetry_to_pep440(poetry_py))

        for path in ('setup.cfg', 'tox.ini'):
            if path not in files:
                continue
            cfg = configparser.ConfigParser(interpolation=None)
            cfg.read_string(files[path])
            if cfg.has_option('options', 'python_requires'):
                constraint(path, 'python_requires', cfg.get('options', 'python_requires'))
            if cfg.has_option('metadata', 'classifiers'):
                found = _extract_classifiers(cfg.get('metadata', 'classifiers'))
                if found:
                    classifier_versions |= found
                    evidence(path, 'classifiers', sorted(found, key=Version))
            for key in ('envlist', 'env_list'):
                if cfg.has_option('tox', key):
                    tox(path, cfg.get('tox', key))
            for section in cfg.sections():
                if (
                    (section == 'testenv' or re.fullmatch(r'testenv:py3\.?\d+', section))
                    and cfg.has_option(section, 'basepython')
                ):
                    raise ValueError(f'{path}: basepython override requires review')

        if 'setup.py' in files:
            tree = ast.parse(files['setup.py'])
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for keyword in node.keywords:
                        if keyword.arg == 'python_requires':
                            constraint('setup.py', 'python_requires', ast.literal_eval(keyword.value))
                        elif keyword.arg == 'classifiers':
                            try:
                                literal = ast.literal_eval(keyword.value)
                            except (ValueError, SyntaxError):
                                literal = None
                            found = _extract_classifiers(literal)
                            if found:
                                classifier_versions |= found
                                evidence('setup.py', 'classifiers', sorted(found, key=Version))

        # Tier 1: Explicit pins (.python-version, .tool-versions, runtime.txt)
        if '.python-version' in files:
            raw = files['.python-version'].strip()
            if not re.fullmatch(r'3\.\d+(?:\.\d+)?', raw):
                raise ValueError('ambiguous or unsupported .python-version')
            pin = raw
            evidence('.python-version', 'runtime pin', pin)
        elif '.tool-versions' in files:
            for line in files['.tool-versions'].splitlines():
                m = re.match(r'^\s*python\s+(3\.\d+(?:\.\d+)?)\b', line)
                if m:
                    pin = m.group(1)
                    evidence('.tool-versions', 'runtime pin', pin)
                    break
        elif 'runtime.txt' in files:
            m = re.fullmatch(r'python-(3\.\d+(?:\.\d+)?)', files['runtime.txt'].strip())
            if m:
                pin = m.group(1)
                evidence('runtime.txt', 'runtime pin', pin)

        # Tier 3: GitHub Actions CI workflows
        for path, text in sorted(files.items()):
            lower = path.lower()
            if not (lower.startswith('.github/workflows/') and lower.endswith(('.yml', '.yaml'))):
                continue
            name = Path(path).name
            if _SKIP_WORKFLOW_RE.search(name):
                continue
            vers = extract_workflow_pythons(text)
            if not vers:
                continue
            evidence(path, 'ci python-version', vers)
            if _PREFER_WORKFLOW_RE.search(name):
                ci_preferred.update(vers)
            else:
                ci_other.update(vers)

        ci_versions = ci_preferred or ci_other
        declared = sorted(tox_versions, key=Version)
        result['declared_test_versions'] = declared
        result['ci_versions'] = sorted(ci_versions, key=Version)
        result['classifier_versions'] = sorted(classifier_versions, key=Version)

        # Pick candidate pool by priority tier
        if pin:
            candidates, source, ok_status = [pin], 'pin', 'resolved_from_declarations'
        elif declared:
            candidates, source, ok_status = declared, 'tox', 'resolved_from_declarations'
        elif ci_versions:
            candidates, source, ok_status = sorted(ci_versions, key=Version), 'ci_workflow', 'resolved_from_declarations'
        elif classifier_versions:
            dated = set(_released_on_or_before(commit_date, catalog))
            pool = sorted(classifier_versions & dated, key=Version) if dated else sorted(classifier_versions, key=Version)
            candidates = pool or sorted(classifier_versions, key=Version)
            source, ok_status = 'classifiers', 'resolved_from_classifiers'
        elif constraints and commit_date:
            candidates = _released_on_or_before(commit_date, catalog)
            source, ok_status = 'constraints_and_date', 'inferred_from_constraints'
            if candidates:
                evidence('commit', 'commit_date', commit_date)
        else:
            raise ValueError(
                'No explicit runtime pin, tox matrix, CI workflow, or classifiers; requirements alone are insufficient'
            )

        for version in candidates:
            minor = '.'.join(version.split('.')[:2])
            if minor not in catalog:
                continue
            if pin and tox_versions and minor not in tox_versions:
                raise ValueError('Runtime pin conflicts with tox test versions')
            # Never pretend a minor image tag fixes a required patch release on that exact minor.
            if len(version.split('.')) == 2 and any(
                len(s.version.rstrip('.*').split('.')) > 2
                and '.'.join(s.version.rstrip('.*').split('.')[:2]) == minor
                for c in constraints
                for s in c
            ):
                if len(candidates) == 1:
                    raise ValueError('Patch-level Python constraints require an exact runtime pin')
                continue
            if all(c.contains(version) for c in constraints):
                result['eligible_versions'].append(version)

        if not result['eligible_versions']:
            raise ValueError('No declared runtime satisfies package constraints and supported runtime catalog')
        result['selected_python'] = max(result['eligible_versions'], key=Version)
        result['source'] = source
        result['status'] = ok_status
    except (ValueError, TypeError, SyntaxError, configparser.Error, tomllib.TOMLDecodeError) as exc:
        result['reasons'].append(str(exc))
    return result


def resolve_snapshot(repo: Path, ref: str) -> dict:
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args], timeout=30)

    sha = git('rev-parse', '--verify', ref + '^{commit}').decode().strip()
    commit_date = git('show', '-s', '--format=%cI', sha).decode().strip()
    files: dict[str, str] = {}
    root_paths = [
        '.python-version', '.tool-versions', 'runtime.txt',
        'pyproject.toml', 'setup.cfg', 'setup.py', 'tox.ini',
    ]
    wf_check = subprocess.run(
        ['git', '-C', str(repo), 'ls-tree', '--name-only', sha, '.github/workflows/'],
        capture_output=True, text=True, timeout=30,
    )
    wf_paths = [
        p.strip() for p in wf_check.stdout.splitlines()
        if p.strip().lower().endswith(('.yml', '.yaml'))
    ] if wf_check.returncode == 0 else []

    for path in [*root_paths, *sorted(wf_paths)]:
        spec = f'{sha}:{path}'
        check = subprocess.run(['git', '-C', str(repo), 'cat-file', '-e', spec], capture_output=True, timeout=30)
        if check.returncode:
            continue
        if int(git('cat-file', '-s', spec)) > 1_000_000:
            return {
                'status': 'needs_environment_review',
                'sha': sha,
                'selected_python': None,
                'reasons': [f'{path} exceeds analysis budget'],
            }
        files[path] = git('show', spec).decode(errors='replace')
    return {'sha': sha, **resolve_files(files, commit_date=commit_date)}


def resolve_pair(repo: Path, base: str, fixed: str) -> dict:
    before, after = resolve_snapshot(repo, base), resolve_snapshot(repo, fixed)
    common = sorted(set(before.get('eligible_versions', [])) & set(after.get('eligible_versions', [])), key=Version)
    before_decl = set(before.get('declared_test_versions') or before.get('ci_versions') or before.get('classifier_versions') or [])
    after_decl = set(after.get('declared_test_versions') or after.get('ci_versions') or after.get('classifier_versions') or [])
    added = sorted(after_decl - before_decl, key=Version)
    return {
        'base': before,
        'fixed': after,
        'common_python': common[-1] if common else None,
        'newly_declared_versions': added,
        'runtime_change_needs_review': before.get('eligible_versions') != after.get('eligible_versions') or not common,
        'meaning': 'Declarations select a candidate environment; installation and execution must still verify it.',
    }
