"""Moving persistence modules must preserve the deployment's data locations."""
from pathlib import Path
from unittest.mock import patch

from data_sources import data_root, json_store


def test_default_root_is_still_repository_var(monkeypatch, tmp_path):
    monkeypatch.delenv('CEREBELLUM_DATA_ROOT', raising=False)
    monkeypatch.chdir(tmp_path)
    with patch.object(data_root.os.path, 'isdir', return_value=False):
        assert Path(data_root.data_root()) == Path(__file__).resolve().parents[3] / 'var'


def test_existing_volume_keeps_priority(monkeypatch):
    monkeypatch.delenv('CEREBELLUM_DATA_ROOT', raising=False)
    with patch.object(data_root.os.path, 'isdir', return_value=True):
        assert data_root.data_path('task_cards') == '/data/cerebellum/task_cards'


def test_override_roundtrips_existing_json_format(monkeypatch, tmp_path):
    monkeypatch.setenv('CEREBELLUM_DATA_ROOT', str(tmp_path))
    value = {'name': '原任务', 'version': 1, 'nested': {'enabled': True}}
    path = data_root.data_path('cerebellum_settings.json')
    json_store.write_json(path, value)
    assert json_store.read_dict(path) == value
    assert not list(tmp_path.glob('*.tmp-*'))
