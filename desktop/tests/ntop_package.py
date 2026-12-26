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


def member(p):
    with p.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return dict(name=p.name, bytes=p.stat().st_size, sha256=sha)


def verify(folder, preview=None, staged=None):
    assert sorted(p.name for p in folder.iterdir()) == sorted(NAMES)
    files = [member(folder / name) for name in NAMES]
    mapping, proof = [
        json.loads((folder / name).read_text(encoding="utf-8")) for name in NAMES[5:]
    ]
    assert (
        mapping["format"] == "tm1.ntop-reverse-mapping/1"
        and proof["format"] == "tm1.ntop-provenance/1"
    )
    assert mapping["files"] == files[:5] and proof["files"] == files[:6]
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
                if j == 2 and mapping["dimension"] == 2:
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
