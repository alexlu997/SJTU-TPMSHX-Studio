import os
from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
_SRC_ROOT = str(Path(__file__).resolve().parents[2] / 'src')
for _entry in (_SRC_ROOT, _REPO_ROOT):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
_INHERITED_PYTHONPATH = os.environ.get('PYTHONPATH')
os.environ['PYTHONPATH'] = os.pathsep.join(
    part for part in (_SRC_ROOT, _REPO_ROOT, _INHERITED_PYTHONPATH) if part)

import tm1  # noqa: F401 — verify the current checkout is importable

_FAST_TIER_MANIFEST = Path(__file__).with_name('_fast_tier_manifest.txt')

def _heavy_norm(nodeid: str) -> str:
    file_part, sep, rest = nodeid.replace('\\', '/').partition('::')
    return file_part.rsplit('/', 1)[-1] + sep + rest

def pytest_collection_modifyitems(config, items):
    try:
        raw = _FAST_TIER_MANIFEST.read_text(encoding='utf-8').splitlines()
    except OSError:
        return
    heavy = {_heavy_norm(ln.strip()) for ln in raw
             if ln.strip() and not ln.lstrip().startswith('#')}
    if not heavy:
        return
    import pytest as _pytest
    for item in items:
        if _heavy_norm(item.nodeid) in heavy:
            item.add_marker(_pytest.mark.heavy)
