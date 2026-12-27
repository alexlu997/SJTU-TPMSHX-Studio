import multiprocessing
from pathlib import Path
import sys

_SRC = str(Path(__file__).resolve().parent / 'src')
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

STAGES = ('prepare', 'solve', 'postprocess', 'run', 'resume')
MODES = ('worker', *STAGES, 'summary', 'design', 'optimize')
USAGE = """Start TM1 in one command-line or worker mode.

The legacy PySide6 GUI has retired; launch the Tauri desktop studio (TM1.exe / desktop/)
for interactive modeling, visualization, AI reports, optimization, and nTop export.

Usage from the repository root:

    python main.py worker --job-store DIR [--native-library PATH] [--native-table-directory DIR]
    python main.py {prepare,solve,postprocess,run,resume} ...
    python main.py summary CONFIG [--dry-run] [--json]
    python main.py design ...
    python main.py optimize INPUT OUTPUT_DIR ...

Use MODE --help for the arguments of a mode."""

def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    if not args or args[:1] in (['-h'], ['--help']):
        print(USAGE)
        return 0
    mode = args.pop(0)
    if mode == 'gui':
        print(
            "main.py: the legacy PySide6 GUI was retired; launch the Tauri desktop studio "
            "(TM1.exe / desktop/) or run one CLI mode: " + ", ".join(MODES),
            file=sys.stderr,
        )
        return 2
    if mode == 'worker':
        from tm1.applications.worker.stdio import main as run_worker
        return run_worker(args)
    if mode in STAGES:
        from tm1.applications.cli.stages import main as run_stage
        return run_stage([mode, *args])
    if mode == 'summary':
        from tm1.applications.cli.main import main as run_summary
        return run_summary(args)
    if mode == 'design':
        from tm1.applications.cli.design import main as run_design
        return run_design(args)
    if mode == 'optimize':
        from tm1.applications.cli.optimize import run as run_optimization
        return run_optimization(args)
    print(f"main.py: unknown mode '{mode}'; use one of: {', '.join(MODES)}", file=sys.stderr)
    return 2

if __name__ == '__main__':
    multiprocessing.freeze_support()
    raise SystemExit(main())
