"""Classify changed repository paths for fast CI routing and verify JUnit XML reports."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

_DOC_EXACT = frozenset({
    'README.md',
    'AGENTS.md',
    'CLAUDE.md',
    'LICENSE',
    'desktop/README.md',
})

_BACKEND_PREFIXES = (
    'src/',
    'tests/python/',
    'tests/cpp/',
    'native/',
    'engineering/',
    'examples/',
    'desktop/fixtures/',
)
_BACKEND_EXACT = frozenset({
    'desktop/scripts/templates.py',
    'desktop/tests/test_engine.py',
    'main.py',
    'pyproject.toml',
    'requirements.txt',
    'MANIFEST.in',
    'data-revision.txt',
    '.github/workflows/ci.yml',
})

_WORKER_EXTRA_PREFIXES = (
    'src/tm1/applications/worker/',
    'tests/python/worker/',
)

_FRONTEND_PREFIXES = (
    'desktop/frontend/',
)
_FRONTEND_EXACT = frozenset({
    'desktop/index.html',
    'desktop/tsconfig.json',
    'desktop/package.json',
    'desktop/pnpm-lock.yaml',
    'src/tm1/model_configs/model_parameters_v1.json',
    '.github/workflows/desktop.yml',
    '.github/workflows/ci.yml',
})

_RUST_PREFIXES = (
    'desktop/src-tauri/',
    'desktop/packaging/',
    'desktop/fixtures/',
    'examples/cases/',
    'src/tm1/applications/protocol/',
    'src/tm1/applications/worker/',
    'tests/python/worker/fixtures/',
)
_RUST_EXACT = frozenset({
    'desktop/scripts/make_icons.py',
    'desktop/scripts/templates.py',
    'desktop/tests/test_engine.py',
    'desktop/package.json',
    'desktop/pnpm-lock.yaml',
    '.github/workflows/desktop.yml',
    '.github/workflows/ci.yml',
})

_NON_DOC_KNOWN_PREFIXES = (
    'desktop/tests/',
    '.github/',
)
_NON_DOC_KNOWN_EXACT = frozenset({
    '.gitignore',
    '.gitattributes',
    '.worktreeinclude',
})


def _is_doc(path: str) -> bool:
    return path.startswith('docs/') or path in _DOC_EXACT or path.endswith('.md')


def _is_frontend_test(path: str) -> bool:
    return path.startswith('desktop/tests/') and path.endswith('.mjs')


def classify_paths(paths: list[str] | None) -> dict[str, bool]:
    """Return CI lane flags for a list of changed repo-relative paths.

    Pass None when the base diff is unavailable to run all core lanes safely.
    """
    if paths is None:
        return {
            'backend': True,
            'worker_extra': True,
            'frontend': True,
            'rust': True,
            'linux_postprocess': True,
        }

    flags = {
        'backend': False,
        'worker_extra': False,
        'frontend': False,
        'rust': False,
        'linux_postprocess': False,
    }
    for raw in paths:
        path = raw.strip().replace('\\', '/')
        if not path or _is_doc(path):
            continue
        matched = False
        if path in _BACKEND_EXACT or path.startswith(_BACKEND_PREFIXES):
            flags['backend'] = True
            flags['linux_postprocess'] = True
            matched = True
        if path.startswith(_WORKER_EXTRA_PREFIXES):
            flags['worker_extra'] = True
            matched = True
        if path in _FRONTEND_EXACT or path.startswith(_FRONTEND_PREFIXES) or _is_frontend_test(path):
            flags['frontend'] = True
            matched = True
        if path in _RUST_EXACT or path.startswith(_RUST_PREFIXES):
            flags['rust'] = True
            matched = True
        if not matched:
            if path in _NON_DOC_KNOWN_EXACT or path.startswith(_NON_DOC_KNOWN_PREFIXES):
                if path.startswith('.github/workflows/'):
                    flags['backend'] = True
                    flags['linux_postprocess'] = True
                    flags['frontend'] = True
                    flags['rust'] = True
                elif path.startswith('desktop/tests/'):
                    flags['backend'] = True
                    flags['linux_postprocess'] = True
                    flags['rust'] = True
            else:
                # Fail closed on unrecognized paths so new directories are never silently skipped.
                flags['backend'] = True
                flags['linux_postprocess'] = True
                flags['frontend'] = True
                flags['rust'] = True
    return flags


def changed_paths_from_git(base: str, head: str) -> list[str] | None:
    """Return changed file paths between base and head, or None if unavailable."""
    if not base or set(base) == {'0'}:
        return None
    check = subprocess.run(
        ['git', 'cat-file', '-e', f'{base}^{{commit}}'],
        capture_output=True,
        check=False,
    )
    if check.returncode != 0:
        return None
    diff = subprocess.run(
        ['git', 'diff', '--name-only', '--no-renames', '-z', base, head],
        capture_output=True,
        check=False,
    )
    if diff.returncode != 0:
        return None
    raw = diff.stdout.decode('utf-8', errors='strict')
    return [entry for entry in raw.split('\0') if entry]


def verify_junit(xml_path: Path, *, min_tests: int = 1, allow_skipped: int = 0) -> tuple[int, int, int, int]:
    """Validate a pytest JUnit XML report and raise SystemExit on policy violation."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    suites = [root] if root.tag == 'testsuite' else list(root.findall('testsuite'))
    if not suites:
        raise SystemExit(f'JUnit report {xml_path} contains no testsuite elements')
    tests = sum(int(s.attrib.get('tests', '0')) for s in suites)
    failures = sum(int(s.attrib.get('failures', '0')) for s in suites)
    errors = sum(int(s.attrib.get('errors', '0')) for s in suites)
    skipped = sum(int(s.attrib.get('skipped', '0')) for s in suites)
    if tests < min_tests:
        raise SystemExit(f'Expected at least {min_tests} tests in {xml_path}, found {tests}')
    if failures > 0 or errors > 0:
        raise SystemExit(f'JUnit report {xml_path} has {failures} failures and {errors} errors')
    if skipped > allow_skipped:
        raise SystemExit(
            f'Unexpected skipped tests in {xml_path}: {skipped} (allowed {allow_skipped})'
        )
    return tests, failures, errors, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_cls = sub.add_parser('classify', help='Classify changed files between git commits')
    p_cls.add_argument('--base', default='', help='Base commit SHA')
    p_cls.add_argument('--head', default='HEAD', help='Head commit SHA')
    p_cls.add_argument('--github-output', default='', help='Path to GITHUB_OUTPUT file')

    p_xml = sub.add_parser('check-junit', help='Verify JUnit XML counts and zero unexpected skips')
    p_xml.add_argument('xml_path', type=Path)
    p_xml.add_argument('--min-tests', type=int, default=1)
    p_xml.add_argument('--allow-skipped', type=int, default=0)

    args = parser.parse_args(argv)
    if args.cmd == 'classify':
        paths = changed_paths_from_git(args.base, args.head)
        flags = classify_paths(paths)
        lines = [f'{key}={"true" if value else "false"}' for key, value in flags.items()]
        if args.github_output:
            with Path(args.github_output).open('a', encoding='utf-8') as stream:
                stream.write('\n'.join(lines) + '\n')
        print('\n'.join(lines))
        return 0

    tests, failures, errors, skipped = verify_junit(
        args.xml_path,
        min_tests=args.min_tests,
        allow_skipped=args.allow_skipped,
    )
    print(f'JUnit OK: {tests} passed, {failures} failed, {errors} errors, {skipped} skipped')
    return 0


if __name__ == '__main__':
    sys.exit(main())
