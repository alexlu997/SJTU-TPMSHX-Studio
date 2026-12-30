"""Hold one real mesh producer until the Rust client releases it."""

from pathlib import Path
import sys
from time import monotonic, sleep

from tm1.applications.worker import control, stdio


def main():
    folder = Path(sys.argv[sys.argv.index('--job-store') + 1]).parent
    hold = folder / 'hold.mesh'
    start = control.Reads._start

    def probe(self, pool, read):
        if read.method == 'geometry.export_lattice_mesh' and hold.exists():
            produce = read.work

            def blocked():
                (folder / 'entered.mesh').touch()
                deadline = monotonic() + 45
                while hold.exists():
                    if monotonic() >= deadline:
                        raise TimeoutError('The client did not release the mesh producer.')
                    sleep(0.01)
                return produce()

            read.work = blocked
        start(self, pool, read)

    control.Reads._start = probe
    return stdio.main(sys.argv[2:])


if __name__ == '__main__':
    raise SystemExit(main())
