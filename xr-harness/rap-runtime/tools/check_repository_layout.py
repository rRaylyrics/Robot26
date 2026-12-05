"""Check that the complete file index matches the checkout and ownership rules.

This is a source-maintenance check. It opens no device, SDK or network service.
"""
import argparse
from collections import Counter
import os
from pathlib import Path
import re
import subprocess


IGNORED_DIRS = {'.git', '.venv', '.rap', '.rap-preparatory', '.pytest_cache',
                '__pycache__', 'build', 'dist'}


def repository_files(root):
    """Use Git's ignore rules in checkouts; support clean source archives too."""
    root = Path(root)
    if (root / '.git').exists():
        result = subprocess.run(
            ['git', '-C', str(root), 'ls-files', '--cached', '--others',
             '--exclude-standard', '-z'], check=True, capture_output=True)
        return {path for path in result.stdout.decode().split('\0')
                if path and (root / path).is_file()}
    files = set()
    for directory, children, names in os.walk(root):
        children[:] = [name for name in children
                       if name not in IGNORED_DIRS and not name.endswith('.egg-info')]
        for name in names:
            if name == '.DS_Store' or name.endswith(('.pyc', '.pyo')):
                continue
            files.add((Path(directory) / name).relative_to(root).as_posix())
    return files


def inspect(root):
    root = Path(root)
    document = root / 'docs/repository-layout.md'
    if not document.is_file():
        return ['missing docs/repository-layout.md']
    text = document.read_text()
    match = re.search(r'<!-- file-index:start -->(.*?)<!-- file-index:end -->',
                      text, re.DOTALL)
    if match is None:
        return ['missing complete file index markers']
    rows = re.findall(r'^\| `([^`]+)` \| ([^\n]+) \|$', match[1], re.MULTILINE)
    listed = {path for path, _ in rows}
    actual = repository_files(root)
    errors = [f'undocumented file: {path}' for path in sorted(actual - listed)]
    errors += [f'indexed file is missing: {path}' for path in sorted(listed - actual)]
    errors += [f'duplicate file entry: {path}'
               for path, count in Counter(path for path, _ in rows).items() if count > 1]
    errors += [f'empty responsibility: {path}' for path, body in rows
               if len(body.strip()) < 8]
    for path in sorted(actual):
        if path.startswith(('configs/', 'models/', 'scripts/', 'src/rap/', 'deploy/')):
            errors.append(f'legacy root ownership: {path}')
        if re.match(r'tools/(?:desktop_|x2real_|roboverse_|robodojo_|ex002_)', path):
            errors.append(f'backend tool outside its adapter: {path}')
        if path.startswith('tests/'):
            errors.append(f'test outside its owner: {path}')
        if path.startswith('tools/experiments/'):
            errors.append(f'retired single-tool grouping: {path}')
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    errors = inspect(args.root)
    if errors:
        print('\n'.join(errors))
        return 1
    print(f'Repository layout: {len(repository_files(args.root))} files documented; ownership checks passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
