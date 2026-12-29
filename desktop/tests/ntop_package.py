"""Audit one published or staged nTop package without a solver."""

import argparse
from contextlib import ExitStack
import csv
import hashlib
import json
import math
from pathlib import Path

NAMES = (
    "Lfield.csv",
    "tfield.csv",
    "geometry.csv",
    "controls.csv",
    "ports.csv",
    "ntop_mapping.json",
    "provenance.json",
)

V2_NAMES = (*NAMES[:5], "phase_x.csv", "phase_y.csv", "phase_z.csv", "grad_phase_x.csv",
            "grad_phase_y.csv", "grad_phase_z.csv", "ntop_formula_zh.md", *NAMES[-2:])
IMPLICIT_NAMES = (*V2_NAMES[:-2], "tpms_implicit.csv", *V2_NAMES[-2:])


def digest(obj):
    text = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_phase(folder, mapping, proof, preview, names):
    assert mapping["ordered_names"] == list(names) and mapping["sampling"] == "boundaries"
    assert mapping["geometry_dimension"] == 3 and mapping["qc"]["export_allowed"]
    qc = mapping["qc"]
    if "continuous_topology" in qc:
        graph = qc["continuous_topology"]
        assert graph["scope"] == "full_box_continuous_v1" and graph["certified"] is True
        assert graph["unresolved_boxes"] == 0 and sum(graph["leaf_counts"].values()) > 0
        assert set(graph["components_continuous"]) == set("ABS")
        assert all(r["face_mask"] and r["face_radius_lower_mm"] > 0 for r in graph["regions"])
        assert qc["wall"]["certified"] is True
        assert qc["wall"]["tube"]["method"] in ("local_h2", "global_h2")
        assert qc["wall"]["tube"]["min_margin_lower_mm"] > 0
        for rec in qc["fragment_audit"]["records"]:
            assert rec["outcome"] in ("rejoined_main", "clipped", "split_clipped")
            assert rec["cover_digest"] == graph["cover_digest"] and rec["attempts"]
    assert mapping["wall"]["wall_rule"] == "normal_offset_v2"
    assert mapping["phase"]["phase_plan_sha256"] == proof["phase_plan_sha256"]
    assert mapping["warnings_zh"] == proof["warnings_zh"]
    assert mapping["content_sha256"] == digest(mapping["files"])
    body = {k: v for k, v in mapping.items() if k not in ("files", "plan_sha256")}
    stamp = {k: v for k, v in proof.items() if k not in ("files", "plan_sha256", "created_utc")}
    assert digest([body, stamp]) == proof["plan_sha256"]
    if preview:
        assert preview["export_allowed"] and preview["preview_token"]
        for key in ("ordered_names", "qc", "implicit", "warnings_zh"):
            assert preview[key] == mapping[key]
        assert preview["phase_plan_sha256"] == proof["phase_plan_sha256"]
        assert preview["sample"] == proof["configuration"]["sample"]
        warnings = preview["warnings_zh"]
        assert preview["warning_sha256"] == (digest([proof["plan_sha256"], warnings]) if warnings else None)
    assert bool((folder / names[11]).read_text(encoding="utf-8").strip())
    implicit = names == IMPLICIT_NAMES
    assert mapping["implicit"]["requested"] is implicit
    for name in (*names[5:11], *(("tpms_implicit.csv",) if implicit else ())):
        grid = mapping["counts"]
        if name == "tpms_implicit.csv":
            assert mapping["implicit"]["eligible"] and mapping["implicit"]["estimated_bytes"] == (folder / name).stat().st_size
            grid = proof["configuration"]["sample"]["implicit_counts"]
        nx, ny, nz = grid
        with (folder / name).open(encoding="utf-8", newline="") as stream:
            count = 0
            for i, row in enumerate(csv.reader(stream)):
                assert len(row) == (6 if name.startswith("grad_") else 4)
                xyz = list(map(float, row))
                assert all(map(math.isfinite, xyz))
                for j, u in enumerate((i % nx, i // nx % ny, i // (nx * ny))):
                    assert math.isclose(xyz[j], u * mapping["domain_mm"][j] / (grid[j] - 1), abs_tol=1e-10)
                count += 1
            assert count == math.prod(grid)


def member(p):
    with p.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return dict(name=p.name, bytes=p.stat().st_size, sha256=sha)


def verify(folder, preview=None, staged=None):
    members = set(p.name for p in folder.iterdir())
    names = next((n for n in (NAMES, V2_NAMES, IMPLICIT_NAMES) if set(n) == members), None)
    assert names and all((folder / n).is_file() and not (folder / n).is_symlink() for n in names)
    files = [member(folder / name) for name in names]
    mapping, proof = [json.loads((folder / name).read_text(encoding="utf-8")) for name in names[-2:]]
    v2 = names != NAMES
    version = 2 if v2 else 1
    assert mapping["format"] == f"tm1.ntop-reverse-mapping/{version}"
    assert proof["format"] == f"tm1.ntop-provenance/{version}"
    assert mapping["files"] == files[:-2] and proof["files"] == files[:-1]
    if v2:
        check_phase(folder, mapping, proof, preview, names)
        if staged:
            assert staged["include_implicit"] is (names == IMPLICIT_NAMES)
    assert (
        mapping["source"] == proof["source"]
        and mapping["plan_sha256"] == proof["plan_sha256"]
    )
    if preview:
        assert preview["plan_sha256"] == proof["plan_sha256"]
        assert (
            preview["stamp"] == mapping["source"]
            and preview["ports"] == mapping["ports"]
        )
    if staged:
        assert (
            files == staged["files"] and proof["plan_sha256"] == staged["plan_sha256"]
        )
    nx, ny, nz = mapping["counts"]
    assert math.prod((nx, ny, nz)) == mapping["point_count"] <= 1_000_000
    with ExitStack() as resources:
        readers = [
            csv.reader(
                resources.enter_context((folder / p).open(encoding="utf-8", newline=""))
            )
            for p in NAMES[:5]
        ]
        header = ["x_mm", "y_mm", "z_mm", "L_mm", "t_mm"]
        assert next(readers[2]) == next(readers[3]) == header
        count = 0
        for i, (length, wall, geo) in enumerate(zip(*readers[:3], strict=True)):
            assert length == geo[:4] and wall == geo[:3] + geo[4:] and len(geo) == 5
            x, y, z, l, t = map(float, geo)
            assert all(math.isfinite(v) for v in (l, t)) and l > 2 * t > 0
            for j, (v, index, n) in enumerate(
                zip(
                    (x, y, z),
                    (i % nx, i // nx % ny, i // (nx * ny)),
                    (nx, ny, nz),
                    strict=True,
                )
            ):
                if j == 2 and not v2 and mapping["dimension"] == 2:
                    assert n == 1 and v == 0
                    continue
                u = (
                    index / (n - 1)
                    if mapping["sampling"] == "boundaries"
                    else (index + 0.5) / n
                )
                assert math.isclose(v, u * mapping["domain_mm"][j], abs_tol=1e-10)
            count += 1
        assert count == mapping["point_count"]
        controls = list(readers[3])
        assert (
            len(controls)
            == mapping["control_count"]
            == math.prod(mapping["control_counts"])
        )
        assert all(
            len(row) == 5 and all(math.isfinite(float(v)) for v in row)
            for row in controls
        )
        ports = list(readers[4])
        assert len(ports) == 5 and all(len(row) == 16 for row in ports)
        for row, p in zip(ports[1:], mapping["ports"], strict=True):
            assert row[:3] == [p["side"], p["role"], p["face"]]
            assert list(map(float, row[3:])) == [
                *p["flow"],
                *p["center_mm"],
                *(v for r in p["ranges_mm"] for v in r),
                int(p["full_face"]),
            ]
    return files


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(json.dumps(verify(parser.parse_args().folder), indent=2))
