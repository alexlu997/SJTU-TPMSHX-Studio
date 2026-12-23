"""Build the immutable desktop templates from the published cases."""
import json
from pathlib import Path

from tm1.applications.worker.case_config import normalize_config
from tm1.physical_models.grid import SHANGHAI_GRID_2D, SHANGHAI_GRID_3D

DESKTOP = Path(__file__).resolve().parents[1]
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
            config = normalize_config(doc)["config"]
            result.append(dict(id=f"{name}-{dim}d", label=f"{label} {dim}D", config=config))
    return result


def render():
    return json.dumps(templates(), indent=2, ensure_ascii=False, allow_nan=False) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8", newline="\n")
