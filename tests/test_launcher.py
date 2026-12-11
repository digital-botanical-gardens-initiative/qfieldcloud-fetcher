import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest


LAUNCHER = Path(__file__).resolve().parents[1] / 'qfieldcloud_fetcher' / 'launcher.sh'


@pytest.fixture
def launcher(tmp_path):
    target = tmp_path / 'qfieldcloud_fetcher' / 'launcher.sh'
    target.parent.mkdir()
    shutil.copy2(LAUNCHER, target)
    data = tmp_path / 'data'
    for stage in ('raw_csv', 'formatted_csv'):
        for project in ('A, North', 'B', 'Other'):
            folder = data / stage / project
            folder.mkdir(parents=True)
            (folder / 'old.csv').write_text(project)
    driver = tmp_path / 'fake-poetry'
    driver.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
arguments = sys.argv[1:]
script = next(index for index, item in enumerate(arguments) if item.endswith('.py'))
stage = Path(arguments[script]).stem
options = arguments[script + 1:]
with open('calls', 'a') as trace:
    print(json.dumps([stage, options]), file=trace)
if stage == 'fetcher':
    projects = json.loads(os.environ['SELECTION'])
    changed = bool(projects) and '--dry-run' not in options
    data = Path('data')
    if changed:
        (data / '.qfc_changed').touch()
    summary = {'projects_selected': projects, 'downloaded_files': int(changed), 'had_changes': changed}
    handoff = Path(options[options.index('--summary-file') + 1]) if '--summary-file' in options else data / 'last_fetch_summary.json'
    handoff.write_text(json.dumps(summary))
''')
    driver.chmod(0o755)
    (tmp_path / '.env').write_text(f'DATA_PATH="{data}"\nLOGS_PATH="{tmp_path}/logs"\nPOETRY_PATH="{driver}"\nPIPELINE_PROJECT=Other\nENABLE_REMOTE_DELETE=1\nFORCE_REMOTE_DELETE=1\nALLOW_EXISTING_SAMPLE_ID_OVERWRITE=1\n')
    return target


def invoke(launcher, projects, *arguments, terminal=True):
    command = [str(launcher), *arguments]
    if terminal:
        command = ['script', '-qec', shlex.join(command), '/dev/null']
    result = subprocess.run(command, input='', capture_output=True, text=True, timeout=10,
                            env={**os.environ, 'SELECTION': json.dumps(projects), 'TERM': 'xterm', 'NO_COLOR': ''})
    trace = launcher.parents[1] / 'calls'
    calls = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    return result, calls


def test_interactive_selection_controls_every_stage_and_cleanup(launcher):
    projects = ['A, North', 'B']
    result, calls = invoke(launcher, projects)
    assert result.returncode == 0, result.stdout + result.stderr
    assert all(any(f'--project={project}' in arguments for project in projects) for _, arguments in calls[1:])
    for project in projects:
        stages = {stage: options for stage, options in calls[1:] if f'--project={project}' in options}
        assert set(stages) == {'stage_to_nextcloud_raw', 'csv_generator', 'csv_formatter', 'fields_creator', 'db_updater', 'directus_link_maker', 'pictures_renamer', 'pictures_resizer', 'pictures_metadata_editor', 'pictures_finalizer'}
        assert '--interactive' in stages['db_updater'] and '--allow-existing-sample-id-overwrite' not in stages['db_updater']
        assert '--interactive' in stages['pictures_finalizer'] and '--keep-raw' in stages['pictures_finalizer']
        assert f'[1/11] {project} | Clear' in result.stdout
        assert f'[11/11] {project} | Review' in result.stdout
        for stage in ('raw_csv', 'formatted_csv'):
            root = launcher.parents[1] / 'data' / stage
            assert not (root / project / 'old.csv').exists()
            assert (root / 'Other' / 'old.csv').read_text() == 'Other'
    assert '\x1b[' in result.stdout
    assert '\x1b[' not in (launcher.parents[1] / 'logs' / 'pipeline_latest.log').read_text()


@pytest.mark.parametrize(('projects', 'arguments', 'success'), [([], [], True), (['B'], ['--dry-run'], True), (['../escape'], [], False)])
def test_no_downstream_writes_without_valid_live_selection(launcher, projects, arguments, success):
    result, calls = invoke(launcher, projects, *arguments, terminal=not arguments)
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    assert [stage for stage, _ in calls] == ['fetcher']
    assert (launcher.parents[1] / 'data/raw_csv/B/old.csv').exists()


def test_unattended_write_run_stops_before_fetch(launcher):
    result, calls = invoke(launcher, ['B'], terminal=False)
    assert result.returncode != 0
    assert not calls
