import subprocess

import pytest

from artorias_device.folder_picker import pick_folder
from artorias_shared.workspace import ConnectorUnavailable


def test_picker_selection_is_canonical_and_cancel_leaves_it_empty(tmp_path, monkeypatch):
    folder = tmp_path / 'workspace'
    folder.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(folder)
    results = iter([str(alias) + '/\n', '\n'])
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, next(results), ''))

    assert pick_folder() == str(folder.resolve())
    assert pick_folder() is None


def test_failed_picker_reports_manual_path_and_releases_lock(monkeypatch, caplog):
    def fail(cmd, **_):
        raise subprocess.CalledProcessError(1, cmd, stderr='chooser is unavailable')

    monkeypatch.setattr(subprocess, 'run', fail)
    with pytest.raises(ConnectorUnavailable, match='输入本机文件夹路径'):
        pick_folder()
    assert 'chooser is unavailable' in caplog.text

    monkeypatch.setattr(subprocess, 'run', lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, '\n', ''))
    assert pick_folder() is None
