"""Generate the expanded Chinese node recipe for one immutable phase plan."""

from itertools import product
import json

import numpy as np

VERSION = "tm1.ntop-formula/2"
AXES = "xyz"


def parameters(plan, qc, implicit):
    pts = (
        np.array([[0.0, 0.0, 0.0], [0.5, 0.5, 0.5], [1.0, 1.0, 1.0], [0.125, 0.35, 0.65], [0.9, 0.1, 0.3]])
        * plan.domain_mm
    )
    for field in (plan.L, plan.t):
        for extreme in (np.argmin, np.argmax):
            index = np.unravel_index(extreme(field), field.shape)
            pts = np.vstack([pts, [v[i] for v, i in zip(plan.axes, index)]])
    for check in qc.get("distortion", {}).get("checks", {}).values():
        pts = np.vstack([pts, check["worst_xyz_mm"]])
    if "wall" in qc:
        pts = np.vstack([pts, qc["wall"]["min_normal_xyz_mm"], qc["wall"]["clearance_pair_mm"]])
    pts = np.unique(pts, axis=0)
    data = plan.sample(pts)
    probes = [
        dict(xyz_mm=p.tolist(), **{k: data[k][i].tolist() for k in ("P", "J", "q", "g", "T", "F")})
        for i, p in enumerate(pts)
    ]
    return dict(
        version=VERSION,
        topology=plan.topology,
        domain_mm=list(plan.domain_mm),
        counts=list(plan.L.shape),
        h_mm=list(plan.steps),
        delta=plan.delta,
        K=plan.iterations,
        epsG=plan.eps_g,
        Gmax=plan.g_max,
        R=plan.radius,
        t_min=plan.t_min,
        implicit_counts=implicit["requested_counts"] if implicit["eligible"] else None,
        probes=probes,
    )


def _axis(a, n, h, D):
    return [
        f"M{a} = {n - 1}",
        f"h{a} = {h:.17g}",
        f"D{a} = {D:.17g}",
        f"z{a} = Min(D{a}, Max(0, v{a}))",
        f"e{a} = v{a}-z{a}",
        f"i{a} = Min(M{a}-1, Max(0, Floor(z{a}/h{a})))",
        f"r{a} = z{a}/h{a}-i{a}",
        f"{a}0 = i{a}*h{a}*1 mm",
        f"{a}1 = (i{a}+1)*h{a}*1 mm",
        f"w{a}0 = 1-r{a}",
        f"w{a}1 = r{a}",
        f"H{a}0 = 1-3*r{a}^2+2*r{a}^3",
        f"H{a}1 = 1-H{a}0",
        f"B{a}0 = r{a}*(1-r{a})^2",
        f"B{a}1 = r{a}^2*(r{a}-1)",
        f"dH{a}0 = (-6*r{a}+6*r{a}^2)/h{a}",
        f"dH{a}1 = -dH{a}0",
        f"dB{a}0 = (1-4*r{a}+3*r{a}^2)/h{a}",
        f"dB{a}1 = (-2*r{a}+3*r{a}^2)/h{a}",
    ]


def _terms(a, corner, derivatives):
    terms = []
    for slope in ("", *AXES):
        factors = [
            ("d" if b in derivatives else "") + ("B" if slope == b else "H") + b + c
            for b, c in zip(AXES, corner)
        ]
        value = "P" + a if not slope else "h" + slope + "*J" + a + slope
        terms.append("*".join([*factors, value + "_" + corner]))
    return " + ".join(terms)


def _interpolation():
    corners = ["".join(c) for c in product("01", repeat=3)]
    for c in corners:
        yield "r_" + c + " = (" + ", ".join(a + b for a, b in zip(AXES, c)) + ")"
        yield f"t_{c} = Remap(tfield,r_{c})"
        for a in AXES:
            yield f"P{a}_{c} = Remap(phase_{a},r_{c})"
            yield "(" + ",".join(f"J{a}{b}_{c}" for b in AXES) + f") = Remap(grad_phase_{a},r_{c})"
    yield "T = " + " + ".join("*".join([*("w" + a + b for a, b in zip(AXES, c)), "t_" + c]) for c in corners)
    for a in AXES:
        for derivative in ("", "x", "y", "z", "xy", "xz", "yz"):
            name = "U" + a + derivative
            for c in corners:
                yield name + "_" + c + " = " + _terms(a, c, derivative)
            yield name + " = " + " + ".join(name + "_" + c for c in corners)
        yield f"P{a} = U{a} + " + " + ".join(f"U{a}{b}*e{b}" for b in AXES)
        for b in AXES:
            terms = " + ".join("U" + a + "".join(sorted(b + c)) + "*e" + c for c in AXES if c != b)
            yield f"J{a}{b} = U{a}{b} + If(e{b}==0,{terms},0)"


def render(params):
    lines = [
        "# nTop 芯体重建公式卡",
        "",
        "**待目标版本实测。** 本卡只覆盖加壳前的芯体。以下是分块赋值表，请按等号右端逐项连接数学节点。",
        "标定几何 tm1_threshold_v1 的 C 是无量纲半带宽。此包用 normal_offset_v2 和物理总厚度 t。",
        "成形前请核对应用版本、尺度、浮点精度、最薄处、两侧贯通和泄漏。",
        "",
        "## 1　导入并检查单位",
        "",
        "在右手系中将 Lfield、tfield、phase_x、phase_y、phase_z 分别接 Import Scalar Point Map。",
        "将 grad_phase_x、grad_phase_y、grad_phase_z 接 Import Vector Point Map。标量图和向量图无表头，x 变化最快。",
        "位置用 mm，比例为 1。分别将长度、相位、相位导数除以 1 mm、1 rad、1 rad/mm 得到数值。",
        "每个图接 Field from Point Map，Nearest 只用于查角点。下文 Remap 表示用 Remap Field 在指定物理位置取数。",
        "定义 u=(X/1 mm,Y/1 mm,Z/1 mm)。相位不取模，正弦和余弦用弧度。先核对 Sin(π/2)=1 与相邻点相位差。",
        "",
        "## 2　建立查询子块 Sample(v)",
        "",
        "先把查询位置 v 限制在盒内，再用八角值和一阶导数插值。U 的第一个下标为相位，其余下标表示对坐标求导。",
        "单元未给的混合导数自由度为零。盒外用边界切平面延拓相位，壁厚保持边值。",
        "",
        "~~~text",
        f"topology = {params['topology']}",
        *(f"{k} = {params[k]:.17g}" for k in ("delta", "epsG", "Gmax", "R", "K")),
    ]
    for row in zip(AXES, params["counts"], params["h_mm"], params["domain_mm"]):
        lines.extend(_axis(*row))
    lines.extend(_interpolation())
    for a in AXES:
        lines.extend([f"s{a} = Sin(P{a})", f"c{a} = Cos(P{a})"])
    if params["topology"] == "Gyroid":
        lines.extend(
            [
                "q = sx*cy + sy*cz + sz*cx - delta",
                "px = cx*cy - sz*sx",
                "py = cy*cz - sx*sy",
                "pz = cz*cx - sy*sz",
            ]
        )
    else:
        lines.extend(
            [
                "q = sx*sy*sz + sx*cy*cz + cx*sy*cz + cx*cy*sz - delta",
                "px = cx*sy*sz + cx*cy*cz - sx*sy*cz - sx*cy*sz",
                "py = sx*cy*sz - sx*sy*cz + cx*cy*cz - cx*sy*sz",
                "pz = sx*sy*cz - sx*cy*sz - cx*sy*sz + cx*cy*cz",
            ]
        )
    lines.extend([f"g{b} = px*Jx{b} + py*Jy{b} + pz*Jz{b}" for b in AXES])
    lines.extend(
        [
            "G = Sqrt(gx^2+gy^2+gz^2)",
            "F1 = (Abs(q)/Max(G,epsG)-T/2)*1 mm",
            "Sample(v) = (q,gx,gy,gz,G,T)",
            "~~~",
            "",
            "## 3　固定步数校正",
            "",
            "F1 只用于初值检查。以下各步使用同一查询子块。T 在最后的中面足点取值。远场距离已经截断，不能再用于任意偏移。",
            "",
            "~~~text",
            "vx0 = ux",
            "vy0 = uy",
            "vz0 = uz",
        ]
    )
    K = params["K"]
    for i in range(K + 1):
        lines.append(f"(q{i},gx{i},gy{i},gz{i},G{i},T{i}) = Sample((vx{i},vy{i},vz{i}))")
        if i == K:
            break
        lines.append(f"den{i} = Max(G{i},epsG)")
        dot = "+".join(f"g{a}{i}*(u{a}-v{a}{i})" for a in AXES)
        lines.append(f"a{i} = Min(R,Max(-R,(q{i}+{dot})/den{i}))")
        lines.extend(f"v{a}{i + 1} = u{a}-a{i}*g{a}{i}/den{i}" for a in AXES)
    lines.extend(
        [
            "Dfoot = Sqrt(" + "+".join(f"(u{a}-v{a}{K})^2" for a in AXES) + ")",
            "D = If(Abs(q0)>Gmax*R,R,Max(Dfoot,Min(R,Abs(q0)/Gmax)))",
            f"Tfoot = If(Abs(q0)>Gmax*R,T0,T{K})",
            "S = If(q0<0,-D,If(q0>0,D,0))",
            "Fsolid = (Abs(S)-Tfoot/2)*1 mm",
            "FA = (S+Tfoot/2)*1 mm",
            "FB = (-S+Tfoot/2)*1 mm",
            "~~~",
            "",
            "负值为内部。用 Box 从原点到 (Dx,Dy,Dz) mm，经 Boolean Intersect 裁切 Fsolid，禁止再次 Thicken。",
            "按 ports.csv 选择性封堵对侧暴露区，再建壳体与集流腔。FA 和 FB 分别检查 A、B，壳体密封尚未建模。",
            f"近壁足点残差应不超过 {params['t_min'] * 1e-4:.17g} mm，切向残差不超过 {params['t_min'] * 1e-3:.17g} mm。",
        ]
    )
    if params["implicit_counts"]:
        lines.extend(
            [
                "",
                "## 4　可选隐式图",
                "",
                "tpms_implicit.csv 独立使用。按以下网格替换第 2 节的 M 和 h，再用 T 的八角线性权重插值第四列。",
                "将结果乘 1 mm 后直接裁切。禁止再求正弦、除以梯度或加厚。",
                "~~~text",
            ]
        )
        for a, n, d in zip(AXES, params["implicit_counts"], params["domain_mm"]):
            lines.extend([f"M{a} = {n - 1}", f"h{a} = {d / (n - 1):.17g}"])
        lines.append("~~~")
    lines.extend(
        [
            "",
            "## 本包参数和探针真值",
            "",
            "按 xyz_mm 验证相位 P、梯度行 J、偏置值 q、物理梯度 g、总厚度 T 和实体场 F。",
            "目标版本相位差不超过 0.01 rad，梯度相对误差不超过 1%，零面偏差不超过厚度的 2%。",
            "",
            "~~~json",
            json.dumps(params, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
            "~~~",
        ]
    )
    return ("\n".join(lines) + "\n").encode("utf-8")
