from fleet.history.python_runtime import resolve_files


def test_requirements_are_not_interpreter_evidence():
    r = resolve_files({'requirements.txt': 'pytest==7.4.4'})
    assert r['selected_python'] is None


def test_tox_braces_ignore_pypy_special_and_threaded():
    r = resolve_files({'tox.ini': '[tox]\nenvlist=py{37,39,310},pypy3,docs,py314t,stress-py314'})
    assert r['selected_python'] == '3.10'
    assert r['declared_test_versions'] == ['3.7', '3.9', '3.10']


def test_constraints_filter_declared_versions():
    r = resolve_files({'tox.ini': '[tox]\nenvlist=py37,py310,py311',
                       'pyproject.toml': '[project]\nrequires-python=">=3.8,<3.11"'})
    assert r['selected_python'] == '3.10'


def test_constraints_alone_do_not_invent_test_version():
    assert resolve_files({'pyproject.toml': '[project]\nrequires-python=">=3.7"'})['selected_python'] is None


def test_pin_conflict_is_not_silently_overridden():
    r = resolve_files({'.python-version': '3.11', 'tox.ini': '[tox]\nenvlist=py310'})
    assert r['selected_python'] is None


def test_setup_is_parsed_never_executed():
    r = resolve_files({'setup.py': 'raise RuntimeError("must not execute")\nsetup(python_requires=">=3.7,<3.11")',
                       'tox.ini': '[tox]\nenvlist=py310,py311'})
    assert r['selected_python'] == '3.10'


def test_dynamic_setup_requires_review():
    r = resolve_files({'setup.py': 'setup(python_requires=get_version())', '.python-version': '3.11'})
    assert r['selected_python'] is None


def test_native_tox_toml():
    r = resolve_files({'pyproject.toml': '[project]\nrequires-python=">=3.10"\n[tool.tox]\nenv_list=["py3.14", "py3.14t", "py3.10"]'})
    assert r['selected_python'] == '3.14'


def test_patch_constraint_requires_exact_version():
    f={'pyproject.toml':'[project]\nrequires-python=">=3.10.5"', 'tox.ini':'[tox]\nenvlist=py310'}
    assert resolve_files(f)['selected_python'] is None
    f['.python-version']='3.10.9'
    assert resolve_files(f)['selected_python']=='3.10.9'


def test_interpreter_override_requires_review():
    r=resolve_files({'tox.ini':'[tox]\nenvlist=py310\n[testenv]\nbasepython=python3.11'})
    assert r['selected_python'] is None


def test_native_tox_side_env_base_python_is_allowed():
    # Flask's real layout: main matrix in env_list, side envs pin base_python.
    pyproject = (
        '[project]\nrequires-python = ">=3.11"\n'
        '[tool.tox]\nenv_list = ["py3.15", "py3.14", "py3.14t", "py3.11"]\n'
        '[tool.tox.env.tests-min]\nbase_python = ["3.14"]\n'
        '[tool.tox.env.tests-dev]\nbase_python = ["3.11"]\n'
    )
    r = resolve_files({'pyproject.toml': pyproject})
    assert r['status'] == 'resolved_from_declarations'
    assert r['source'] == 'tox'
    assert r['selected_python'] == '3.15'


def test_native_tox_primary_env_base_python_still_requires_review():
    pyproject = (
        '[tool.tox]\nenv_list = ["py3.12"]\n'
        '[tool.tox.env.py312]\nbase_python = ["3.11"]\n'
    )
    r = resolve_files({'pyproject.toml': pyproject})
    assert r['selected_python'] is None


def test_github_actions_workflow_matrix_and_skips_non_test_workflows():
    files = {
        'pyproject.toml': '[project]\nrequires-python = ">=3.10,<3.14"\n',
        '.github/workflows/docs.yml': 'steps:\n  - with:\n      python-version: "3.15"\n',
        '.github/workflows/tests.yml': (
            'jobs:\n  test:\n    strategy:\n      matrix:\n'
            '        python-version: ["3.10", "3.12", "3.13", "3.14", "3.14t", "pypy-3.11", "3.14-dev"]\n'
        ),
    }
    r = resolve_files(files)
    assert r['status'] == 'resolved_from_declarations'
    assert r['source'] == 'ci_workflow'
    assert r['selected_python'] == '3.13'
    assert r['ci_versions'] == ['3.10', '3.12', '3.13', '3.14']


def test_github_actions_block_list_and_inline_object_matrix():
    files = {
        'pyproject.toml': '[project]\nrequires-python = ">=3.11"\n',
        '.github/workflows/ci.yaml': (
            'jobs:\n  test:\n    strategy:\n      matrix:\n        include:\n'
            '          - {python: "3.11"}\n'
            '          - {name: Mac, python: "3.13"}\n'
            '          - {python: "3.14t"}\n'
        ),
    }
    r = resolve_files(files)
    assert r['source'] == 'ci_workflow'
    assert r['selected_python'] == '3.13'

    block_files = {
        '.github/workflows/tests.yml': (
            'strategy:\n  matrix:\n    python-version:\n'
            '      - "3.12"\n      - \'3.14\'\n      - \'3.15t\'\n'
        ),
    }
    r2 = resolve_files(block_files)
    assert r2['source'] == 'ci_workflow'
    assert r2['selected_python'] == '3.14'


def test_classifiers_fallback_when_no_tox_or_ci():
    # Django's pyproject.toml pattern when CI only has dynamic expressions.
    files = {
        'pyproject.toml': (
            '[project]\nrequires-python = ">=3.12"\n'
            'classifiers = [\n'
            '  "Programming Language :: Python :: 3.12",\n'
            '  "Programming Language :: Python :: 3.13",\n'
            '  "Programming Language :: Python :: 3.14",\n'
            ']\n'
        ),
        '.github/workflows/python_matrix.yml': 'python-version: ${{ matrix.python-version }}\n',
    }
    r = resolve_files(files, commit_date='2025-05-01T00:00:00Z')
    assert r['status'] == 'resolved_from_classifiers'
    assert r['source'] == 'classifiers'
    # 3.14 wasn't released yet in May 2025, so date-bounding selects 3.13.
    assert r['selected_python'] == '3.13'


def test_constraints_and_commit_date_fallback_for_historical_repo():
    files = {'pyproject.toml': '[project]\nrequires-python = ">=3.7"\n'}
    # Without commit_date: still refuses to invent a version.
    assert resolve_files(files)['selected_python'] is None
    # With a 2021-06 commit date: picks 3.9 (3.10 released Oct 2021).
    r = resolve_files(files, commit_date='2021-06-15T12:00:00Z')
    assert r['status'] == 'inferred_from_constraints'
    assert r['source'] == 'constraints_and_date'
    assert r['selected_python'] == '3.9'


def test_poetry_caret_constraint_and_tool_versions_pin():
    files = {
        'pyproject.toml': '[tool.poetry.dependencies]\npython = "^3.10"\n',
        '.tool-versions': 'nodejs 20.11.0\npython 3.12.4\n',
    }
    r = resolve_files(files)
    assert r['status'] == 'resolved_from_declarations'
    assert r['source'] == 'pin'
    assert r['selected_python'] == '3.12.4'


def test_resolve_snapshot_reads_ci_and_commit_date_from_git(tmp_path):
    from git_helpers import commit, init_repo
    from fleet.history.python_runtime import resolve_snapshot

    repo = init_repo(tmp_path / 'ci_repo')
    commit(repo, 'pyproject.toml', '[project]\nrequires-python = ">=3.10"\n', 'init', date='2024-03-01T00:00:00Z')
    head = commit(
        repo,
        '.github/workflows/tests.yml',
        'strategy:\n  matrix:\n    python-version: ["3.10", "3.11", "3.12"]\n',
        'ci',
        date='2024-03-02T00:00:00Z',
    )
    r = resolve_snapshot(repo, head)
    assert r['status'] == 'resolved_from_declarations'
    assert r['source'] == 'ci_workflow'
    assert r['selected_python'] == '3.12'
