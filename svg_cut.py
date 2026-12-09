#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
svg_cut.py — SVG 数模自动截取工具（真正裁剪几何版）

与"复制整图 + clipPath 隐藏"不同，本工具：
  * 只保留落在目标区域内的线段 / 文字；删除区域外的一切几何；
  * 删除背景、图框、其他部件、<a grobject> 标注壳、clipPath、defs；
  * 把坐标原点平移到区域左上角，输出干净的独立 SVG（无 transform 套壳）。

识别方式：
  源图中每个数模用 <a type="grobject" name="序号"> 标注，内部引线终点指向该数模。
  工具把几何按端点邻接做连通分组，用引线终点找到对应组并取其包围盒。

用法:
  python svg_cut.py [输入.svg] [-o 输出目录] [--pad 边距] [--debug]
"""

import argparse
import math
import os
import re
import sys
from collections import defaultdict

try:
    from lxml import etree
except ImportError:
    sys.exit("需要 lxml: pip install lxml")

SVG = "http://www.w3.org/2000/svg"
NS = "{%s}" % SVG
NUM = re.compile(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?")
TOK = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?")


# ---------------------------------------------------------------- 变换矩阵
def mat_mul(m1, m2):
    a, b, c, d, e, f = m1
    A, B, C, D, E, F = m2
    return (a * A + c * B, b * A + d * B,
            a * C + c * D, b * C + d * D,
            a * E + c * F + e, b * E + d * F + f)


def mat_apply(m, p):
    a, b, c, d, e, f = m
    x, y = p
    return (a * x + c * y + e, b * x + d * y + f)


def mat_parse(t):
    if not t:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    m = re.search(r"matrix\(([^)]*)\)", t)
    if not m:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    v = [float(x) for x in NUM.findall(m.group(1))]
    return tuple(v[:6]) if len(v) >= 6 else (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def mat_scale(m):
    return math.sqrt(abs(m[0] * m[3] - m[1] * m[2]))


def chain_transform(elem):
    """从根到 elem（含 elem）的累积变换。"""
    mats = []
    e = elem
    while e is not None:
        if e.tag == NS + "g" or e.tag == NS + "svg":
            mats.append(mat_parse(e.get("transform")))
        e = e.getparent()
    m = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    for x in reversed(mats):
        m = mat_mul(m, x)
    return m


def eff_attr(elem, name):
    e = elem
    while e is not None:
        v = e.get(name)
        if v is not None:
            return v
        e = e.getparent()
    return None


# ---------------------------------------------------------------- 路径解析
def parse_subpaths(d):
    """解析 d 中的 M/L/H/V/Z（含隐式续点），返回折线列表（点坐标未变换）。"""
    toks = TOK.findall(d)
    subs, cur, cmd, i = [], None, None, 0
    while i < len(toks):
        t = toks[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                if cur and len(cur) >= 2:
                    subs.append(cur + [cur[0]])
                cur = None
            continue
        if cmd is None:
            i += 1
            continue
        up = cmd.upper()
        rel = cmd.islower()
        try:
            if up == "M":
                x, y = float(toks[i]), float(toks[i + 1]); i += 2
                if rel and cur:
                    x += cur[-1][0]; y += cur[-1][1]
                if cur and len(cur) >= 2:
                    subs.append(cur)
                cur = [(x, y)]
                cmd = "l" if rel else "L"
            elif up == "L":
                x, y = float(toks[i]), float(toks[i + 1]); i += 2
                if rel and cur:
                    x += cur[-1][0]; y += cur[-1][1]
                cur.append((x, y))
            elif up == "H":
                x = float(toks[i]); i += 1
                if rel and cur:
                    x += cur[-1][0]
                cur.append((x, cur[-1][1] if cur else 0.0))
            elif up == "V":
                y = float(toks[i]); i += 1
                if rel and cur:
                    y += cur[-1][1]
                cur.append((cur[-1][0] if cur else 0.0, y))
            else:
                i += 1  # C/A 等：源工程图未使用，忽略控制点只取端点近似
                if cur is not None and i + 1 < len(toks):
                    try:
                        ex, ey = float(toks[i]), float(toks[i + 1])
                    except ValueError:
                        continue
                    cur.append((ex, ey))
        except (IndexError, ValueError):
            break
    if cur and len(cur) >= 2:
        subs.append(cur)
    return subs


# ---------------------------------------------------------------- 线段裁剪
def clip_seg(p, q, rect):
    """Liang-Barsky 线段裁剪，返回裁剪后的 (p',q') 或 None。"""
    x0, y0, x1, y1 = rect
    dx, dy = q[0] - p[0], q[1] - p[1]
    t0, t1 = 0.0, 1.0
    for pk, qk in ((-dx, p[0] - x0), (dx, x1 - p[0]),
                   (-dy, p[1] - y0), (dy, y1 - p[1])):
        if abs(pk) < 1e-12:
            if qk < 0:
                return None
        else:
            r = qk / pk
            if pk < 0:
                if r > t1:
                    return None
                t0 = max(t0, r)
            else:
                if r < t0:
                    return None
                t1 = min(t1, r)
    if t0 > t1:
        return None
    return ((p[0] + t0 * dx, p[1] + t0 * dy),
            (p[0] + t1 * dx, p[1] + t1 * dy))


def point_in(p, rect):
    return rect[0] <= p[0] <= rect[2] and rect[1] <= p[1] <= rect[3]


# ---------------------------------------------------------------- 连通分组
def components(segs, tol=8.0):
    parent = list(range(len(segs)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    grid = defaultdict(list)
    for i, (p, q) in enumerate(segs):
        for x, y in (p, q):
            gx, gy = int(x / tol), int(y / tol)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in grid[(gx + dx, gy + dy)]:
                        union(i, j)
            grid[(gx, gy)].append(i)
    comps = defaultdict(list)
    for i in range(len(segs)):
        comps[find(i)].append(i)
    return comps


def bbox(segs, ids):
    xs, ys = [], []
    for i in ids:
        for x, y in segs[i]:
            xs.append(x); ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


# ---------------------------------------------------------------- 锚点
def find_anchors(root):
    out = []
    for a in root.iter(NS + "a"):
        if "grobject" not in a.get("type", ""):
            continue
        g = a.find(NS + "g")
        if g is None:
            continue
        for p in g.findall(NS + "path"):
            nums = [float(x) for x in NUM.findall(p.get("d", ""))]
            if len(nums) >= 4:
                local_tip = (nums[-2], nums[-1])
                tip = mat_apply(chain_transform(g), local_tip)
                out.append({"name": a.get("name", "?"), "id": a.get("id", ""), "tip": tip})
                break
    return out


# ---------------------------------------------------------------- 内容收集
def collect(root, skip_anchor=True):
    """收集所有几何路径（线段，根坐标）与文字（根坐标 + 样式）。"""
    segs = []
    owners = []          # 每个线段对应的 path 元素索引
    paths = []           # [(elem, transform, scale, seg_indices)]
    texts = []

    anchor_elems = set()
    if skip_anchor:
        for a in root.iter(NS + "a"):
            if "grobject" in a.get("type", ""):
                anchor_elems.add(a)

    def inside_anchor(e):
        while e is not None:
            if e in anchor_elems:
                return True
            e = e.getparent()
        return False

    for p in root.iter(NS + "path"):
        if inside_anchor(p):
            continue
        # 跳过纯填充背景（fill 有值且无 stroke）
        stroke = eff_attr(p, "stroke")
        fill = eff_attr(p, "fill")
        if fill and not stroke:
            continue
        m = chain_transform(p)
        sc = mat_scale(m)
        subs = parse_subpaths(p.get("d", ""))
        ids = []
        for sub in subs:
            pts = [mat_apply(m, q) for q in sub]
            for a0, b0 in zip(pts, pts[1:]):
                ids.append(len(segs))
                segs.append((a0, b0))
        if ids:
            idx = len(paths)
            paths.append({"elem": p, "m": m, "scale": sc, "ids": ids,
                          "stroke": stroke, "fill": fill,
                          "sw": eff_attr(p, "stroke-width"),
                          "dash": eff_attr(p, "stroke-dasharray"),
                          "cap": eff_attr(p, "stroke-linecap"),
                          "join": eff_attr(p, "stroke-linejoin"),
                          "opacity": eff_attr(p, "opacity"),
                          "fill_opacity": eff_attr(p, "fill-opacity")})
            owners.extend([idx] * len(ids))

    for t in root.iter(NS + "text"):
        if inside_anchor(t):
            continue
        m = chain_transform(t)
        x, y = mat_apply(m, (float(t.get("x", 0)), float(t.get("y", 0))))
        texts.append({"x": x, "y": y, "text": t.text or "",
                      "size": float(eff_attr(t, "font-size") or 12) * mat_scale(m),
                      "family": eff_attr(t, "font-family") or "Arial",
                      "fill": eff_attr(t, "fill") or "#000"})
    return segs, paths, texts


# ---------------------------------------------------------------- 输出
def fmt(v):
    s = "%.3f" % v
    return s.rstrip("0").rstrip(".") if "." in s else s


def build_svg(region, paths, texts, label):
    x0, y0, x1, y1 = region
    w, h = x1 - x0, y1 - y0
    root = etree.Element(NS + "svg", nsmap={None: SVG})
    root.set("version", "1.1")
    root.set("width", fmt(w))
    root.set("height", fmt(h))
    root.set("viewBox", "0 0 %s %s" % (fmt(w), fmt(h)))
    if label is not None:
        root.set("data-model-no", str(label))

    # 先按 path 分组收集裁剪后的片段
    by_path = defaultdict(list)
    # 重建 seg -> path 的映射
    seg_owner = {}
    for pi, p in enumerate(paths):
        for si in p["ids"]:
            seg_owner[si] = pi

    # collect() 未返回 owners，这里补算：按 ids 顺序匹配
    # （paths[i]['ids'] 已是全局 seg 索引）
    for pi, p in enumerate(paths):
        for si in p["ids"]:
            # 用全局 segs 才能裁剪 —— 在 main() 中已把裁剪结果写入 p["clipped"]
            pass

    for pi, p in enumerate(paths):
        for seg in p.get("clipped", []):
            (ax, ay), (bx, by) = seg
            by_path[pi].append((ax - x0, ay - y0, bx - x0, by - y0))

    for pi, chunks in by_path.items():
        p = paths[pi]
        d = " ".join("M%s,%s L%s,%s" % (fmt(a), fmt(b), fmt(c), fmt(e))
                     for a, b, c, e in chunks)
        attrs = {"d": d}
        stroke = p["stroke"]
        if stroke and stroke.lower() != "none":
            attrs["stroke"] = stroke
            if p["sw"]:
                try:
                    sw = float(p["sw"]) * p["scale"]
                except ValueError:
                    sw = float(re.sub(r"[^0-9.]", "", p["sw"])) * p["scale"]
                attrs["stroke-width"] = fmt(sw)
            if p["cap"]: attrs["stroke-linecap"] = p["cap"]
            if p["join"]: attrs["stroke-linejoin"] = p["join"]
            if p["dash"]: attrs["stroke-dasharray"] = p["dash"]
        else:
            attrs["fill"] = "#000"
        if p["opacity"]: attrs["opacity"] = p["opacity"]
        etree.SubElement(root, NS + "path", attrs)

    for t in texts:
        if point_in((t["x"], t["y"]), region):
            etree.SubElement(root, NS + "text", {
                "x": fmt(t["x"] - x0), "y": fmt(t["y"] - y0),
                "font-family": t["family"], "font-size": fmt(t["size"]),
                "fill": t["fill"],
            }).text = t["text"]
    return root


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(description="SVG 数模自动截取工具（真正裁剪几何）")
    ap.add_argument("input", nargs="?", default="1.svg")
    ap.add_argument("-o", "--output", default="output")
    ap.add_argument("--pad", type=float, default=2.0, help="裁切外扩(根坐标单位)")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.input):
        sys.exit("找不到输入文件: %s" % args.input)
    os.makedirs(args.output, exist_ok=True)

    tree = etree.parse(args.input)
    root = tree.getroot()
    anchors = find_anchors(root)
    if not anchors:
        sys.exit("未检测到 <a type='grobject'> 数模标注。")
    if args.debug:
        print("检测到标注:", [(a["id"], a["name"], a["tip"]) for a in anchors])

    segs, paths, texts = collect(root)
    comps = components(segs)
    comp_boxes = {r: bbox(segs, ids) for r, ids in comps.items()}

    groups = defaultdict(list)
    for a in anchors:
        tx, ty = a["tip"]
        best = None
        for r, box in comp_boxes.items():
            x0, y0, x1, y1 = box
            dx, dy = max(x0 - tx, 0, tx - x1), max(y0 - ty, 0, ty - y1)
            score = ((dx * dx + dy * dy) ** 0.5, -len(comps[r]))
            if best is None or score < best[0]:
                best = (score, box)
        box = best[1]
        groups[a["name"]].append(box)
        if args.debug:
            print("  %s name=%s -> bbox=%s" % (a["id"], a["name"], box))

    for p in paths:
        p["clipped"] = []

    for name in sorted(groups, key=lambda s: (not s.isdigit(), int(s) if s.isdigit() else s)):
        boxes = groups[name]
        x0 = min(b[0] for b in boxes) - args.pad
        y0 = min(b[1] for b in boxes) - args.pad
        x1 = max(b[2] for b in boxes) + args.pad
        y1 = max(b[3] for b in boxes) + args.pad
        rect = (x0, y0, x1, y1)

        for p in paths:
            for si in p["ids"]:
                clipped = clip_seg(*segs[si], rect)
                if clipped:
                    p["clipped"].append(clipped)

        out_root = build_svg(rect, paths, texts, name)
        out = os.path.join(args.output, "model_%s.svg" % name)
        tree_out = etree.ElementTree(out_root)
        tree_out.write(out, encoding="utf-8", xml_declaration=True, pretty_print=True)
        nseg = sum(len(p["clipped"]) for p in paths)
        print("%s: viewBox=(%.1f,%.1f,%.1f,%.1f) 保留线段=%d" %
              (out, x0, y0, x1 - x0, y1 - y0, nseg))
        for p in paths:
            p["clipped"] = []


if __name__ == "__main__":
    main()
