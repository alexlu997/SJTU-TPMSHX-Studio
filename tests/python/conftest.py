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
