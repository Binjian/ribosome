"""Prepare notebook exports and the optional sibling parser for tests."""
import json
import re
import shutil
import subprocess
import sys
import sysconfig
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from nbdev.export import nb_export


def _prepare_sibling_parser(config, root):
    if find_spec('treesitter4robotcode') is not None:
        return
    sibling = root.with_name('treesitter4robotcode')
    binding = sibling / 'vendors/tree-sitter-siasun'
    if not (sibling / 'treesitter4robotcode/dialects.py').is_file() or not (binding / 'pyproject.toml').is_file():
        return

    overlay = TemporaryDirectory(prefix='ribosome-parser-')
    config.add_cleanup(overlay.cleanup)
    # Reuse compatible native builds from the sibling without exposing its other dependencies.
    sibling_venv = str(sibling / '.venv')
    site_packages = Path(sysconfig.get_path(
        'platlib', 'venv', vars={'base': sibling_venv, 'platbase': sibling_venv},
    ))
    packages = [site_packages / name for name in ('tree_sitter', 'tree_sitter_siasun')]
    if all(any((package / ('_binding' + suffix)).is_file() for suffix in EXTENSION_SUFFIXES)
           for package in packages):
        for package in packages:
            shutil.copytree(package, Path(overlay.name) / package.name, ignore=shutil.ignore_patterns('__pycache__'))
    else:
        try:
            subprocess.run(
                ['uv', 'pip', 'install', '--python', sys.executable, '--target', overlay.name, str(binding)],
                cwd=root, check=True, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError as error:
            raise pytest.UsageError(f'Cannot prepare parser from {binding}\n{error.stderr}') from error
        except OSError as error:
            raise pytest.UsageError(f'Cannot run uv to prepare parser from {binding}\n{error}') from error

    imports = pytest.MonkeyPatch()
    config.add_cleanup(imports.undo)
    imports.syspath_prepend(overlay.name)
    imports.syspath_prepend(str(sibling))


def pytest_sessionstart(session):
    root = Path(__file__).resolve().parent
    _prepare_sibling_parser(session.config, root)
    # Preserve checked-in modules and any local edits to them. Other modules are
    # intentionally gitignored and must be generated even on a fresh checkout.
    versioned = set(subprocess.run(
        ['git', 'ls-files', '--', 'ribosome'], cwd=root,
        check=True, capture_output=True, text=True,
    ).stdout.splitlines())
    for notebook in sorted((root / 'nbs').glob('*.ipynb')):
        data = json.loads(notebook.read_text())
        source = '\n'.join(''.join(cell.get('source', [])) for cell in data['cells']
                           if cell['cell_type'] == 'code')
        match = re.search(r'^#\s*\|\s*default_exp\s+(\S+)', source, re.MULTILINE)
        if match is None:
            continue
        relative = 'ribosome/' + match.group(1).replace('.', '/') + '.py'
        if relative not in versioned or not (root / relative).exists():
            nb_export(str(notebook), lib_path=str(root / 'ribosome'))
