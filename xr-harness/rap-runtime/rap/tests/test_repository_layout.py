"""Directory ownership and exhaustive documentation, including failing fixtures."""
import importlib.util
from pathlib import Path

from rap.tests import ROOT


spec = importlib.util.spec_from_file_location(
    'repository_layout', ROOT / 'tools/check_repository_layout.py')
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)


def write_index(root, rows):
    path = root / 'docs/repository-layout.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('<!-- file-index:start -->\n' + '\n'.join(
        f'| `{name}` | {purpose} |' for name, purpose in rows) +
        '\n<!-- file-index:end -->\n')


def test_checkout_has_complete_current_file_index():
    assert layout.inspect(ROOT) == []


def test_archive_index_accepts_complete_responsibilities_and_ignores_generated_files(tmp_path):
    write_index(tmp_path, [('docs/repository-layout.md', '完整源代码目录与各文件职责')])
    cache = tmp_path / '__pycache__'
    cache.mkdir()
    (cache / 'unused.pyc').write_bytes(b'cache')
    assert layout.inspect(tmp_path) == []


def test_missing_stale_and_duplicate_index_entries_are_detected(tmp_path):
    (tmp_path / 'actual.py').write_text('')
    write_index(tmp_path, [('missing.py', '不存在文件的职责说明'),
                           ('missing.py', '重复出现的文件职责说明')])
    errors = layout.inspect(tmp_path)
    assert 'undocumented file: actual.py' in errors
    assert 'indexed file is missing: missing.py' in errors
    assert 'duplicate file entry: missing.py' in errors


def test_backend_configuration_and_tools_cannot_return_to_shared_roots(tmp_path):
    names = ['docs/repository-layout.md', 'configs/roboverse/binding.json',
             'tools/desktop_probe.py', 'tests/test_unowned.py',
             'deploy/media/example.json', 'tools/experiments/cli_capture.py']
    for name in names[1:]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('')
    write_index(tmp_path, [(name, '明确的源文件职责与归属说明') for name in names])
    errors = layout.inspect(tmp_path)
    assert 'legacy root ownership: configs/roboverse/binding.json' in errors
    assert 'backend tool outside its adapter: tools/desktop_probe.py' in errors
    assert 'test outside its owner: tests/test_unowned.py' in errors
    assert 'legacy root ownership: deploy/media/example.json' in errors
    assert 'retired single-tool grouping: tools/experiments/cli_capture.py' in errors
