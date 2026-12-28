import json
from pathlib import Path
import pytest

from web.workspace_config import resolve_task_root


def test_default_keeps_legacy_download_root(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    assert resolve_task_root(project, '') == project / 'download'


def test_custom_root_is_marked_and_reusable(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    custom = tmp_path / 'dedicated-tasks'
    assert resolve_task_root(project, str(custom)) == custom
    marker = json.loads((custom / '.subtitle-task-root.json').read_text())
    assert marker['version'] == 1
    (custom/'job123').mkdir()
    assert resolve_task_root(project, str(custom)) == custom


@pytest.mark.parametrize('value', ['relative-path', '.'])
def test_relative_root_is_refused(tmp_path, value):
    with pytest.raises(ValueError):
        resolve_task_root(tmp_path, value)


def test_project_and_drive_root_are_refused(tmp_path):
    with pytest.raises(ValueError):
        resolve_task_root(tmp_path, str(tmp_path))
    with pytest.raises(ValueError):
        resolve_task_root(tmp_path, Path(tmp_path.anchor))


def test_nonempty_unowned_folder_and_foreign_marker_are_refused(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    unrelated = tmp_path / 'documents'
    unrelated.mkdir()
    (unrelated/'keep.txt').write_text('user data')
    with pytest.raises(ValueError):resolve_task_root(project, str(unrelated))
    assert (unrelated/'keep.txt').read_text() == 'user data'
    (unrelated/'.subtitle-task-root.json').write_text(json.dumps({'version':1,'project_root':'another-project'}))
    with pytest.raises(ValueError):resolve_task_root(project, str(unrelated))
