"""Build or verify the immutable desktop templates from the published cases."""
import argparse
import json
from pathlib import Path
import sys

DESKTOP = Path(__file__).resolve().parents[1]
_SRC = str(DESKTOP.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from tm1.applications.worker.case_config import normalize_draft  # noqa: E402
from tm1.physical_models.grid import SHANGHAI_GRID_2D, SHANGHAI_GRID_3D  # noqa: E402

OUTPUT = DESKTOP / "fixtures/templates.json"


def templates():
    result = []
    for name, label in (("air", "空气"), ("shanghai", "上海")):
        for dim in (2, 3):
            path = DESKTOP.parent / f"examples/cases/air_{dim}d.json"
            if name == "shanghai":
                path = DESKTOP / "fixtures/shanghai.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            if name == "shanghai":
                counts = SHANGHAI_GRID_3D if dim == 3 else SHANGHAI_GRID_2D
                doc["solver"] = dict(zip(("Nx", "Ny", "Nz"), counts, strict=True))
                if dim == 3:
                    depth = doc["geometry"]["Lz_m"]
                    for key in ("bc_A", "bc_B"):
                        for end in ("in", "out"):
                            doc[key][end + "_z_ctr"] = depth / 2
                            doc[key][end + "_z_w"] = depth
            config = normalize_draft(doc)["config"]
            result.append(dict(id=f"{name}-{dim}d", label=f"{label} {dim}D", config=config))
    return result


def render():
    return json.dumps(templates(), indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def check(output: Path = OUTPUT) -> int:
    expected = render().encode("utf-8")
    if not output.is_file():
        print(f"Missing generated desktop templates: {output}", file=sys.stderr)
        return 1
    actual = output.read_bytes()
    if actual != expected:
        print(f"Desktop templates drift detected in {output}; run desktop/scripts/templates.py", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify fixtures/templates.json without writing.")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    OUTPUT.write_text(render(), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
