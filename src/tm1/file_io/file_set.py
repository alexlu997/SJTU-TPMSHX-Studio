from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile

@contextmanager
def staged_files(paths, *, remove=()):
    paths = [Path(p) for p in paths]
    targets = paths + [Path(p) for p in remove]
    if len(set(targets)) != len(targets) or any(p.parent != paths[0].parent for p in targets):
        raise ValueError('export files must be distinct siblings')
    stage = Path(tempfile.mkdtemp(prefix='.tm1-publish-', dir=paths[0].parent))
    keep = False
    try:
        yield stage
        for path in paths:
            if not (stage / path.name).is_file():
                raise FileNotFoundError(f'incomplete export: {path.name}')
        previous = stage / 'previous'
        previous.mkdir()
        originals = {path: previous / path.name for path in targets if path.exists()}
        for path in originals:
            if not path.is_file():
                raise IsADirectoryError(path)
        # A replace can complete before Python receives an interrupt.
        keep = True
        try:
            for path, backup in originals.items():
                os.replace(path, backup)
            for path in paths:
                os.replace(stage / path.name, path)
        except BaseException:
            try:
                for path in reversed(paths):
                    if path not in originals and not (stage / path.name).exists():
                        path.unlink(missing_ok=True)
                for path, backup in reversed(originals.items()):
                    if backup.exists():
                        os.replace(backup, path)
                    elif not path.is_file():
                        raise FileNotFoundError(path)
                # Require an empty backup directory before recursive cleanup.
                previous.rmdir()
            except BaseException as exc:
                raise OSError(f'export recovery incomplete; retained files: {stage}') from exc
            keep = False
            raise
        keep = False
    finally:
        if not keep:
            shutil.rmtree(stage)
