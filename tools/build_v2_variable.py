#!/usr/bin/env python3
"""Build Open Runde 2.000 variable fonts (Upright and Italic) from static v2 masters."""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import hashlib
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pathops
from fontTools.otlLib.builder import buildStatTable
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont
from fontTools.ttLib.tables import ttProgram
from fontTools.ttLib.tables._f_v_a_r import NamedInstance
from fontTools.ttLib.tables._g_l_y_f import Glyph, GlyphCoordinates
from fontTools.ttLib.tables._g_v_a_r import TupleVariation
from fontTools.varLib.instancer import instantiateVariableFont
from fontTools.varLib.iup import iup_delta_optimize
from fontTools.varLib.models import VariationModel, normalizeValue, piecewiseLinearMap
from PIL import Image, ImageDraw, ImageFont


VERSION = "2.000"
RELEASE_DATE = datetime(2026, 12, 17, tzinfo=timezone.utc)
MAC_EPOCH_OFFSET = 2082844800
ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "src" / "desktop"
WEB = ROOT / "src" / "web"
PROOFS = ROOT / "proofs" / "v2"

WEIGHTS: Tuple[Tuple[int, str], ...] = (
    (100, "Thin"),
    (200, "ExtraLight"),
    (300, "Light"),
    (400, "Regular"),
    (500, "Medium"),
    (600, "SemiBold"),
    (700, "Bold"),
    (800, "ExtraBold"),
    (900, "Black"),
)
DEFAULT_MASTERS: Tuple[int, ...] = (100, 300, 400, 700, 900)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def static_ps_name(weight: int, weight_name: str, italic: bool) -> str:
    if weight == 400:
        return "OpenRunde-Italic" if italic else "OpenRunde-Regular"
    return f"OpenRunde-{weight_name}Italic" if italic else f"OpenRunde-{weight_name}"


# ---------- Quadratic contour geometry helpers ----------


def glyf_to_quad_contours(glyf_table, glyph_name: str) -> List[List[Tuple]]:
    glyph = glyf_table[glyph_name]
    coords, ends, flags = glyph.getCoordinates(glyf_table)
    contours: List[List[Tuple]] = []
    start = 0
    for end in ends:
        pts = [(float(coords[i][0]), float(coords[i][1])) for i in range(start, end + 1)]
        ons = [bool(flags[i] & 1) for i in range(start, end + 1)]
        n = len(pts)
        if not any(ons):
            mid = ((pts[0][0] + pts[-1][0]) * 0.5, (pts[0][1] + pts[-1][1]) * 0.5)
            seq = [(mid, True)] + [(p, False) for p in pts]
        else:
            k = ons.index(True)
            seq = [(pts[(k + i) % n], ons[(k + i) % n]) for i in range(n)]
        segs: List[Tuple] = []
        cur = seq[0][0]
        i = 1
        m = len(seq)
        while i < m:
            p, on = seq[i]
            if on:
                if math.hypot(p[0] - cur[0], p[1] - cur[1]) > 1e-6:
                    segs.append(("L", cur, p))
                cur = p
                i += 1
            else:
                if i + 1 < m:
                    nxt, nxt_on = seq[i + 1]
                    if nxt_on:
                        segs.append(("Q", cur, p, nxt))
                        cur = nxt
                        i += 2
                    else:
                        mid = ((p[0] + nxt[0]) * 0.5, (p[1] + nxt[1]) * 0.5)
                        segs.append(("Q", cur, p, mid))
                        cur = mid
                        i += 1
                else:
                    nxt = seq[0][0]
                    segs.append(("Q", cur, p, nxt))
                    cur = nxt
                    i += 1
        if math.hypot(seq[0][0][0] - cur[0], seq[0][0][1] - cur[1]) > 1e-6:
            segs.append(("L", cur, seq[0][0]))
        if segs:
            contours.append(segs)
        start = end + 1
    return contours


def seg_eval(seg: Tuple, t: float) -> Tuple[float, float]:
    if seg[0] == "L":
        p0, p1 = seg[1], seg[2]
        return (p0[0] + t * (p1[0] - p0[0]), p0[1] + t * (p1[1] - p0[1]))
    p0, p1, p2 = seg[1], seg[2], seg[3]
    u = 1.0 - t
    return (
        u * u * p0[0] + 2.0 * u * t * p1[0] + t * t * p2[0],
        u * u * p0[1] + 2.0 * u * t * p1[1] + t * t * p2[1],
    )


def seg_tangent(seg: Tuple, t: float) -> Tuple[float, float]:
    if seg[0] == "L":
        dx, dy = seg[2][0] - seg[1][0], seg[2][1] - seg[1][1]
    else:
        p0, p1, p2 = seg[1], seg[2], seg[3]
        dx = 2.0 * (1.0 - t) * (p1[0] - p0[0]) + 2.0 * t * (p2[0] - p1[0])
        dy = 2.0 * (1.0 - t) * (p1[1] - p0[1]) + 2.0 * t * (p2[1] - p1[1])
        if dx * dx + dy * dy < 1e-12:
            dx, dy = p2[0] - p0[0], p2[1] - p0[1]
    length = math.hypot(dx, dy)
    return (dx / length, dy / length) if length > 1e-9 else (1.0, 0.0)


def seg_split(seg: Tuple, t: float) -> Tuple[Tuple, Tuple]:
    if t <= 1e-9:
        p = seg[1]
        return (("L", p, p) if seg[0] == "L" else ("Q", p, p, p)), seg
    if t >= 1.0 - 1e-9:
        p = seg[-1]
        return seg, (("L", p, p) if seg[0] == "L" else ("Q", p, p, p))
    if seg[0] == "L":
        mid = seg_eval(seg, t)
        return ("L", seg[1], mid), ("L", mid, seg[2])
    p0, p1, p2 = seg[1], seg[2], seg[3]
    q0 = (p0[0] + t * (p1[0] - p0[0]), p0[1] + t * (p1[1] - p0[1]))
    q1 = (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))
    mid = (q0[0] + t * (q1[0] - q0[0]), q0[1] + t * (q1[1] - q0[1]))
    return ("Q", p0, q0, mid), ("Q", mid, q1, p2)


def seg_len(seg: Tuple) -> float:
    if seg[0] == "L":
        return math.hypot(seg[2][0] - seg[1][0], seg[2][1] - seg[1][1])
    prev = seg[1]
    total = 0.0
    for k in (0.25, 0.5, 0.75, 1.0):
        pt = seg_eval(seg, k)
        total += math.hypot(pt[0] - prev[0], pt[1] - prev[1])
        prev = pt
    return total


def to_quad(seg: Tuple) -> Tuple:
    if seg[0] == "Q":
        return seg
    p0, p1 = seg[1], seg[2]
    return ("Q", p0, ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5), p1)


def contour_bbox_area(segs: Sequence[Tuple]) -> Tuple[Tuple[float, float, float, float], float, Tuple[float, float]]:
    pts = [seg_eval(s, k) for s in segs for k in (0.0, 0.5)]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    n = len(pts)
    area = (
        sum(
            pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1]
            for i in range(n)
        )
        * 0.5
    )
    return (min(xs), min(ys), max(xs), max(ys)), area, (
        (min(xs) + max(xs)) * 0.5,
        (min(ys) + max(ys)) * 0.5,
    )


def split_at_extrema(segs: Sequence[Tuple]) -> List[Tuple]:
    out: List[Tuple] = []
    for seg in segs:
        if seg[0] == "L":
            out.append(seg)
            continue
        p0, p1, p2 = seg[1], seg[2], seg[3]
        ts = []
        for dim in (0, 1):
            denom = p0[dim] - 2.0 * p1[dim] + p2[dim]
            if abs(denom) > 1e-6:
                t = (p0[dim] - p1[dim]) / denom
                if 0.05 < t < 0.95:
                    ts.append(t)
        ts.sort()
        cur = seg
        prev_t = 0.0
        for t in ts:
            local_t = (t - prev_t) / (1.0 - prev_t)
            if 0.02 < local_t < 0.98:
                left, cur = seg_split(cur, local_t)
                out.append(left)
                prev_t = t
        out.append(cur)
    return out


class ArcContour:
    def __init__(self, segs: Sequence[Tuple]):
        self.segs = list(segs)
        self.lens = [seg_len(s) for s in self.segs]
        self.total = sum(self.lens)
        self.cum = [0.0]
        for length in self.lens:
            self.cum.append(self.cum[-1] + length)
        bb, area, centroid = contour_bbox_area(self.segs)
        self.bb = bb
        self.area = area
        self.centroid = centroid
        self.w = max(bb[2] - bb[0], 1.0)
        self.h = max(bb[3] - bb[1], 1.0)
        self.scale = max(self.w, self.h, 1.0)
        self.inv_total = 1.0 / self.total if self.total > 1e-9 else 0.0
        n = len(self.segs)
        self.t_in = [seg_tangent(self.segs[(i - 1) % n], 1.0) for i in range(n)]
        self.t_out = [seg_tangent(self.segs[i], 0.0) for i in range(n)]
        self.turns = [
            math.degrees(
                math.atan2(
                    self.t_in[i][0] * self.t_out[i][1] - self.t_in[i][1] * self.t_out[i][0],
                    self.t_in[i][0] * self.t_out[i][0] + self.t_in[i][1] * self.t_out[i][1],
                )
            )
            for i in range(n)
        ]

    def norm_pt(self, pt: Tuple[float, float]) -> Tuple[float, float]:
        return ((pt[0] - self.bb[0]) / self.w, (pt[1] - self.bb[1]) / self.h)

    def eval_u(self, u: float):
        u = u % 1.0
        target = u * self.total
        lo, hi = 0, len(self.segs) - 1
        while lo < hi:
            mid = (lo + hi) >> 1
            if self.cum[mid + 1] < target:
                lo = mid + 1
            else:
                hi = mid
        i = lo
        length = self.lens[i]
        t = (target - self.cum[i]) / length if length > 1e-9 else 0.0
        t = max(0.0, min(1.0, t))
        return i, t, seg_eval(self.segs[i], t), seg_tangent(self.segs[i], t)

    def extract_subpath(self, u0: float, u1: float) -> List[Tuple]:
        du = (u1 - u0) % 1.0
        if du < 1e-6 or du > 0.999999:
            _, _, pt, _ = self.eval_u(u0)
            return [("L", pt, pt)]
        i0, t0, _, _ = self.eval_u(u0)
        i1, t1, _, _ = self.eval_u(u1)
        n = len(self.segs)
        if i0 == i1:
            if t1 > t0 + 1e-7 and du < 0.5:
                _, rest = seg_split(self.segs[i0], t0)
                lt = (t1 - t0) / (1.0 - t0) if t0 < 1.0 - 1e-9 else 0.0
                piece, _ = seg_split(rest, lt)
                return [piece]
            if abs(t1 - t0) <= 1e-7 and du < 0.5:
                _, _, pt, _ = self.eval_u(u0)
                return [("L", pt, pt)]
        out: List[Tuple] = []
        _, tail = seg_split(self.segs[i0], t0)
        if seg_len(tail) > 1e-6:
            out.append(tail)
        idx = (i0 + 1) % n
        steps = 0
        while idx != i1 and steps < n:
            out.append(self.segs[idx])
            idx = (idx + 1) % n
            steps += 1
        head, _ = seg_split(self.segs[i1], t1)
        if seg_len(head) > 1e-6:
            out.append(head)
        if not out:
            _, _, pt, _ = self.eval_u(u0)
            out = [("L", pt, pt)]
        return out


def resample_subpath_to_k(segs: Sequence[Tuple], k: int) -> List[Tuple]:
    out = list(segs)
    while len(out) < k:
        best_i = max(range(len(out)), key=lambda i: seg_len(out[i]))
        left, right = seg_split(out[best_i], 0.5)
        out[best_i : best_i + 1] = [left, right]
    return out


def align_contour_pair(ac_ref: ArcContour, ac_tgt: ArcContour) -> float:
    """Align cyclic start parameter using both normalized and raw centroid-relative coordinates."""
    samples = 64
    scale = max(ac_ref.scale, ac_tgt.scale, 1.0)
    rcx, rcy = ac_ref.centroid
    tcx, tcy = ac_tgt.centroid
    ref_s = []
    tgt_s = []
    for k in range(samples):
        u = k / samples
        _, _, pr, tr = ac_ref.eval_u(u)
        _, _, pt, tt = ac_tgt.eval_u(u)
        ref_s.append((ac_ref.norm_pt(pr), ((pr[0] - rcx) / scale, (pr[1] - rcy) / scale), tr))
        tgt_s.append((ac_tgt.norm_pt(pt), ((pt[0] - tcx) / scale, (pt[1] - tcy) / scale), tt))
    best_shift = 0
    best_cost = 1e18
    for shift in range(samples):
        cost = 0.0
        for k in range(samples):
            (rx, ry), (rrx, rry), (rtx, rty) = ref_s[k]
            (tx, ty), (trx, try_), (ttx, tty) = tgt_s[(k + shift) % samples]
            cost += (
                (rx - tx) ** 2
                + (ry - ty) ** 2
                + 2.0 * ((rrx - trx) ** 2 + (rry - try_) ** 2)
                + 0.4 * ((rtx - ttx) ** 2 + (rty - tty) ** 2)
            )
        if cost < best_cost:
            best_cost = cost
            best_shift = shift
    return best_shift / samples


def find_landmarks(ac: ArcContour) -> List[float]:
    lms: List[float] = []
    n = len(ac.segs)
    for i in range(n):
        u = ac.cum[i] * ac.inv_total
        s_prev = ac.segs[(i - 1) % n]
        s_next = ac.segs[i]
        turn = ac.turns[i]
        is_sharp = abs(turn) > 15.0
        is_line_trans = (
            (s_prev[0] == "L" and ac.lens[(i - 1) % n] > 12.0)
            or (s_next[0] == "L" and ac.lens[i] > 12.0)
        )
        t_in = ac.t_in[i]
        t_out = ac.t_out[i]
        is_cardinal = min(abs(t_out[0]), abs(t_out[1])) < 0.04 or min(abs(t_in[0]), abs(t_in[1])) < 0.04
        if is_sharp or is_line_trans or is_cardinal:
            if lms and not is_sharp and abs(u - lms[-1]) < 0.008:
                continue
            lms.append(u)
    return lms if lms else [0.0]


def match_landmarks_safe(ac_src: ArcContour, src_us: Sequence[float], ac_tgt: ArcContour) -> List[float]:
    shift = align_contour_pair(ac_src, ac_tgt)
    n_tgt = len(ac_tgt.segs)
    scale = max(ac_src.scale, ac_tgt.scale, 1.0)
    scx, scy = ac_src.centroid
    tcx, tcy = ac_tgt.centroid

    cands = []
    for i in range(n_tgt):
        u = ac_tgt.cum[i] * ac_tgt.inv_total
        pt = ac_tgt.segs[i][1]
        cands.append(
            (
                u,
                ac_tgt.norm_pt(pt),
                ((pt[0] - tcx) / scale, (pt[1] - tcy) / scale),
                ac_tgt.t_in[i],
                ac_tgt.t_out[i],
                ac_tgt.turns[i],
                True,
            )
        )
    for k in range(128):
        u = k / 128.0
        _, _, pt, tang = ac_tgt.eval_u(u)
        cands.append(
            (
                u,
                ac_tgt.norm_pt(pt),
                ((pt[0] - tcx) / scale, (pt[1] - tcy) / scale),
                tang,
                tang,
                0.0,
                False,
            )
        )

    n_src = len(ac_src.segs)
    src_v_us = [ac_src.cum[i] * ac_src.inv_total for i in range(n_src)]
    src_feats = []
    for u in src_us:
        best_v = min(range(n_src), key=lambda i: min(abs(src_v_us[i] - u), 1.0 - abs(src_v_us[i] - u)))
        dv = min(abs(src_v_us[best_v] - u), 1.0 - abs(src_v_us[best_v] - u))
        if dv < 0.002:
            pt = ac_src.segs[best_v][1]
            src_feats.append(
                (
                    u,
                    ac_src.norm_pt(pt),
                    ((pt[0] - scx) / scale, (pt[1] - scy) / scale),
                    ac_src.t_in[best_v],
                    ac_src.t_out[best_v],
                    ac_src.turns[best_v],
                )
            )
        else:
            _, _, pt, tang = ac_src.eval_u(u)
            src_feats.append(
                (
                    u,
                    ac_src.norm_pt(pt),
                    ((pt[0] - scx) / scale, (pt[1] - scy) / scale),
                    tang,
                    tang,
                    0.0,
                )
            )

    base = (src_us[0] + shift - 0.12) % 1.0
    cands.sort(key=lambda c: (c[0] - base) % 1.0)
    unw1 = [(c[0] - base) % 1.0 for c in cands]
    cands2 = cands + cands
    unw2 = unw1 + [x + 1.0 for x in unw1]

    m = len(src_feats)
    exp_u = [((sf[0] + shift) % 1.0 - base) % 1.0 for sf in src_feats]
    for j in range(1, m):
        while exp_u[j] < exp_u[j - 1]:
            exp_u[j] += 1.0

    k_len = len(cands2)
    cand_lists = []
    for j in range(m):
        eu = exp_u[j]
        lst = [idx for idx, uw in enumerate(unw2) if abs(uw - eu) <= 0.12]
        if not lst:
            lst = [min(range(k_len), key=lambda idx: abs(unw2[idx] - eu))]
        cand_lists.append(lst)

    def node_cost(sf, ct, eu):
        _, (sx, sy), (srx, sry), (sitx, sity), (sotx, soty), sturn = sf
        cu, (cx, cy), (crx, cry), (citx, city), (cotx, coty), cturn, is_v = ct
        pos_d = (sx - cx) ** 2 + (sy - cy) ** 2
        rel_d = (srx - crx) ** 2 + (sry - cry) ** 2
        tin_d = (sitx - citx) ** 2 + (sity - city) ** 2
        tout_d = (sotx - cotx) ** 2 + (soty - coty) ** 2
        turn_d = ((sturn - cturn) / 90.0) ** 2
        sp = (
            2.0
            if (abs(sturn) > 15.0 and abs(cturn) < 10.0)
            else (1.0 if (abs(sturn) < 10.0 and abs(cturn) > 20.0) else 0.0)
        )
        du = abs(((cu - base) % 1.0) - (eu % 1.0))
        if du > 0.5:
            du = 1.0 - du
        return pos_d * 3.0 + rel_d * 4.0 + (tin_d + tout_d) * 0.5 + turn_d * 1.5 + sp + du * 0.4 + (0.0 if is_v else 0.005)

    dp_prev = [node_cost(src_feats[0], cands2[idx], exp_u[0]) for idx in cand_lists[0]]
    parents = []
    for j in range(1, m):
        prev_lst = cand_lists[j - 1]
        cur_lst = cand_lists[j]
        pmin_v = []
        pmin_i = []
        bv = 1e18
        bi = -1
        for pi, v in enumerate(dp_prev):
            if v < bv:
                bv = v
                bi = pi
            pmin_v.append(bv)
            pmin_i.append(bi)
        dp_cur = []
        par_cur = []
        ptr = -1
        n_prev = len(prev_lst)
        sf = src_feats[j]
        eu = exp_u[j]
        for idx in cur_lst:
            uw = unw2[idx]
            while ptr + 1 < n_prev and unw2[prev_lst[ptr + 1]] <= uw + 1e-9:
                ptr += 1
            if ptr >= 0:
                dp_cur.append(pmin_v[ptr] + node_cost(sf, cands2[idx], eu))
                par_cur.append(pmin_i[ptr])
            else:
                dp_cur.append(1e18)
                par_cur.append(0)
        dp_prev = dp_cur
        parents.append(par_cur)

    for best_last in sorted(range(len(dp_prev)), key=lambda ci: dp_prev[ci]):
        chosen = [0] * m
        cur = best_last
        for j in range(m - 1, 0, -1):
            chosen[j] = cand_lists[j][cur]
            cur = parents[j - 1][cur]
        chosen[0] = cand_lists[0][cur]
        if unw2[chosen[-1]] < unw2[chosen[0]] + 0.995:
            return [cands2[idx][0] for idx in chosen]
    return [(u + shift) % 1.0 for u in src_us]


def union_overlapping_glyph(font: TTFont, glyph_name: str) -> List[List[Tuple]]:
    """Union overlapping contours using pathops (used e.g. for reverted Thin pi)."""
    glyph = font["glyf"][glyph_name]
    coords, ends, flags = glyph.getCoordinates(font["glyf"])
    # Draw each contour separately with winding normalized, then union
    parts: List[pathops.Path] = []
    full = pathops.Path()
    font.getGlyphSet()[glyph_name].draw(full.getPen())
    for contour in full.contours:
        sub = pathops.Path()
        sub.addPath(contour)
        parts.append(sub)
    if not parts:
        return []
    acc = pathops.Path()
    pathops.union(parts, acc.getPen())
    # Convert back to TrueType CW outer contours
    t = TTGlyphPen(None)
    pen = Cu2QuPen(t, max_err=0.75, reverse_direction=False)
    acc.draw(pen)
    g = t.glyph()
    cs = glyf_to_quad_contours({glyph_name: g}, glyph_name)
    # Ensure outer contours have negative signed area (TrueType CW)
    fixed = []
    for c in cs:
        _, area, _ = contour_bbox_area(c)
        if area > 0:
            # reverse contour
            rev = []
            for s in reversed(c):
                if s[0] == "L":
                    rev.append(("L", s[2], s[1]))
                else:
                    rev.append(("Q", s[3], s[2], s[1]))
            fixed.append(rev)
        else:
            fixed.append(c)
    return fixed


def solve_tridiagonal(a: Sequence[float], b: Sequence[float], c: Sequence[float], d: Sequence[float]) -> List[float]:
    """Solve tridiagonal system a[i]*x[i-1] + b[i]*x[i] + c[i]*x[i+1] = d[i]."""
    n = len(d)
    if n == 1:
        return [d[0] / b[0]]
    cp = [0.0] * n
    dp = [0.0] * n
    cp[0] = c[0] / b[0]
    dp[0] = d[0] / b[0]
    for i in range(1, n):
        denom = b[i] - a[i] * cp[i - 1]
        cp[i] = c[i] / denom if i < n - 1 else 0.0
        dp[i] = (d[i] - a[i] * dp[i - 1]) / denom
    x = [0.0] * n
    x[-1] = dp[-1]
    for i in range(n - 2, -1, -1):
        x[i] = dp[i] - cp[i] * x[i + 1]
    return x


def eval_subpath_at_fracs(segs: Sequence[Tuple], fracs: Sequence[float]) -> List[Tuple[float, float]]:
    """Evaluate a subpath (list of L/Q segments) at normalized arc-length fractions in [0, 1]."""
    lens = [seg_len(s) for s in segs]
    total = sum(lens)
    if total < 1e-6:
        pt = segs[0][1]
        return [pt for _ in fracs]
    cum = [0.0]
    for length in lens:
        cum.append(cum[-1] + length)
    pts: List[Tuple[float, float]] = []
    for f in fracs:
        target = max(0.0, min(1.0, f)) * total
        lo, hi = 0, len(segs) - 1
        while lo < hi:
            mid = (lo + hi) >> 1
            if cum[mid + 1] < target:
                lo = mid + 1
            else:
                hi = mid
        length = lens[lo]
        t = (target - cum[lo]) / length if length > 1e-9 else 0.0
        pts.append(seg_eval(segs[lo], max(0.0, min(1.0, t))))
    return pts


def fit_bspline_quad_controls(segs: Sequence[Tuple], k: int) -> Tuple[List[Tuple[float, float]], float]:
    """Fit a k-segment C1 quadratic B-spline (implied interior on-curve midpoints) to segs.

    Returns (off_curve_controls[0..k-1], max_fitting_error_units).
    Because interior on-curve points are implied midpoints of consecutive off-curve
    controls, every interior join is mathematically C1-smooth (0 deg kink) at every
    interpolated variable-font weight.
    """
    p0 = segs[0][1]
    pk = segs[-1][-1]
    mid_fracs = [(j + 0.5) / k for j in range(k)]
    ys = eval_subpath_at_fracs(segs, mid_fracs)
    if k == 1:
        q0 = (2.0 * ys[0][0] - 0.5 * (p0[0] + pk[0]), 2.0 * ys[0][1] - 0.5 * (p0[1] + pk[1]))
        qs = [q0]
    else:
        a = [0.0] + [0.125] * (k - 1)
        b = [0.625] + [0.75] * (k - 2) + [0.625]
        c = [0.125] * (k - 1) + [0.0]
        dx = [y[0] for y in ys]
        dy = [y[1] for y in ys]
        dx[0] -= 0.25 * p0[0]
        dy[0] -= 0.25 * p0[1]
        dx[-1] -= 0.25 * pk[0]
        dy[-1] -= 0.25 * pk[1]
        qx = solve_tridiagonal(a, b, c, dx)
        qy = solve_tridiagonal(a, b, c, dy)
        qs = list(zip(qx, qy))

    # Measure max error against original subpath at 3 samples per segment
    check_fracs = [(j + s) / k for j in range(k) for s in (0.25, 0.5, 0.75)]
    ref_pts = eval_subpath_at_fracs(segs, check_fracs)
    max_err = 0.0
    for j in range(k):
        m_prev = p0 if j == 0 else ((qs[j - 1][0] + qs[j][0]) * 0.5, (qs[j - 1][1] + qs[j][1]) * 0.5)
        m_next = pk if j == k - 1 else ((qs[j][0] + qs[j + 1][0]) * 0.5, (qs[j][1] + qs[j + 1][1]) * 0.5)
        q_seg = ("Q", m_prev, qs[j], m_next)
        for si, s in enumerate((0.25, 0.5, 0.75)):
            fp = seg_eval(q_seg, s)
            rp = ref_pts[j * 3 + si]
            err = math.hypot(fp[0] - rp[0], fp[1] - rp[1])
            if err > max_err:
                max_err = err
    return qs, max_err


def subpath_is_straight(segs: Sequence[Tuple], tol: float = 0.5) -> bool:
    p0 = segs[0][1]
    p1 = segs[-1][-1]
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    length = math.hypot(dx, dy)
    if length < 1e-6:
        return True
    for s in segs:
        for t in (0.25, 0.5, 0.75, 1.0):
            pt = seg_eval(s, t)
            dist = abs((pt[0] - p0[0]) * dy - (pt[1] - p0[1]) * dx) / length
            if dist > tol:
                return False
    return True


def fit_harmonized_spans(
    spans_by_w: Dict[int, List[Tuple]], present_ws: Sequence[int]
) -> Dict[int, List[Tuple]]:
    """Represent a landmark-to-landmark span compatibly across present_ws.

    Returns either a single ("L", p0, p1) if straight in all weights, or a
    ("BSPLINE", p0, [q0..q_{k-1}], pk) whose interior on-curve points are implied
    midpoints (guaranteed C1 smooth at every interpolated weight).
    """
    if all(subpath_is_straight(spans_by_w[w]) for w in present_ws):
        return {w: [("L", spans_by_w[w][0][1], spans_by_w[w][-1][-1])] for w in present_ws}
    k = max(1, min(4, max(len(spans_by_w[w]) for w in present_ws)))
    best_qs: Dict[int, List[Tuple[float, float]]] = {}
    while True:
        worst_err = 0.0
        cur_qs: Dict[int, List[Tuple[float, float]]] = {}
        for w in present_ws:
            qs, err = fit_bspline_quad_controls(spans_by_w[w], k)
            cur_qs[w] = qs
            if err > worst_err:
                worst_err = err
        best_qs = cur_qs
        if worst_err <= 0.65 or k >= 12:
            break
        k += 1
    return {
        w: [("BSPLINE", spans_by_w[w][0][1], best_qs[w], spans_by_w[w][-1][-1])]
        for w in present_ws
    }


def bspline_area(items: Sequence[Tuple]) -> float:
    """Approximate signed area of a contour made of L and BSPLINE items."""
    pts: List[Tuple[float, float]] = []
    for item in items:
        if item[0] == "L":
            pts.append(item[1])
        else:
            p0, qs, pk = item[1], item[2], item[3]
            k = len(qs)
            for j in range(k):
                m_prev = p0 if j == 0 else ((qs[j - 1][0] + qs[j][0]) * 0.5, (qs[j - 1][1] + qs[j][1]) * 0.5)
                m_next = pk if j == k - 1 else ((qs[j][0] + qs[j + 1][0]) * 0.5, (qs[j][1] + qs[j + 1][1]) * 0.5)
                q_seg = ("Q", m_prev, qs[j], m_next)
                pts.append(m_prev)
                pts.append(seg_eval(q_seg, 0.5))
    n = len(pts)
    if n < 3:
        return 0.0
    return sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)) * 0.5


def harmonize_contour_across_weights(
    ordered_by_w: Dict[int, Optional[List[Tuple]]], ws: Sequence[int]
) -> Dict[int, List[Tuple]]:
    """Harmonize a single contour across ws. None entries collapse to a degenerate point."""
    present_ws = [w for w in ws if ordered_by_w[w] is not None]
    ref_w = 400 if 400 in present_ws else present_ws[len(present_ws) // 2]
    up_chain = [w for w in present_ws if w >= ref_w]
    dn_chain = [w for w in reversed(present_ws) if w <= ref_w]

    acs = {w: ArcContour(ordered_by_w[w]) for w in present_ws}
    lms = find_landmarks(acs[ref_w])

    def build_for_us(us_map: Dict[int, List[float]]) -> Dict[int, List[Tuple]]:
        m = len(lms)
        csegs: Dict[int, List[Tuple]] = {w: [] for w in present_ws}
        for j in range(m):
            jn = (j + 1) % m
            spans = {w: acs[w].extract_subpath(us_map[w][j], us_map[w][jn]) for w in present_ws}
            fitted = fit_harmonized_spans(spans, present_ws)
            for w in present_ws:
                csegs[w].extend(fitted[w])
        return csegs

    us = {ref_w: lms}
    for a, b in zip(up_chain, up_chain[1:]):
        us[b] = match_landmarks_safe(acs[a], us[a], acs[b])
    for a, b in zip(dn_chain, dn_chain[1:]):
        us[b] = match_landmarks_safe(acs[a], us[a], acs[b])
    csegs = build_for_us(us)

    # Guard: verify harmonized area matches original contour area within 3% at every present weight
    bad = False
    for w in present_ws:
        orig_a = acs[w].area
        new_a = bspline_area(csegs[w])
        if abs(orig_a) > 100.0 and abs(new_a - orig_a) / abs(orig_a) > 0.03:
            bad = True
            break
    if bad:
        us = {ref_w: lms}
        for a, b in zip(up_chain, up_chain[1:]):
            sh = align_contour_pair(acs[a], acs[b])
            us[b] = [(u + sh) % 1.0 for u in us[a]]
        for a, b in zip(dn_chain, dn_chain[1:]):
            sh = align_contour_pair(acs[a], acs[b])
            us[b] = [(u + sh) % 1.0 for u in us[a]]
        csegs = build_for_us(us)

    # For weights where this contour vanished (e.g. a hole pinched shut), collapse all points to nearest-weight centroid
    template = csegs[ref_w]
    for w in ws:
        if w in csegs:
            continue
        nearest_w = min(present_ws, key=lambda pw: abs(pw - w))
        cx, cy = acs[nearest_w].centroid
        pt = (cx, cy)
        csegs[w] = [
            ("BSPLINE", pt, [pt] * len(s[2]), pt) if s[0] == "BSPLINE" else ("L", pt, pt)
            for s in template
        ]
    return csegs


def harmonize_glyph_task(args):
    glyph_name, raw_by_w, master_ws = args
    ws = sorted(master_ws)
    # Filter out tiny speck contours (< 50 sq units)
    cleaned: Dict[int, List[List[Tuple]]] = {}
    for w in ws:
        cs = []
        for c in raw_by_w[w]:
            _, area, _ = contour_bbox_area(c)
            if abs(area) >= 50.0:
                cs.append(c)
        cleaned[w] = cs if cs else raw_by_w[w]

    # Split contours into OUT (area < 0) and HOLE (area > 0)
    outs = {w: [c for c in cleaned[w] if contour_bbox_area(c)[1] < 0] for w in ws}
    holes = {w: [c for c in cleaned[w] if contour_bbox_area(c)[1] >= 0] for w in ws}

    # Require identical OUT contour count across masters (HOLE count may vary and collapse smoothly!)
    out_counts = {len(outs[w]) for w in ws}
    if len(out_counts) != 1 or 0 in out_counts:
        return glyph_name, None, f"out_counts={[len(outs[w]) for w in ws]}"

    n_out = len(outs[400])
    # Match OUT contours to Regular (400) by centroid + size/area so concentric
    # contours (like theta/Theta/zero.slash/registered) never swap with each other.
    ordered_outs: Dict[int, List[List[Tuple]]] = {400: outs[400]}
    ref_out_info = [contour_bbox_area(c) for c in outs[400]]
    for w in ws:
        if w == 400:
            continue
        t_info = [contour_bbox_area(c) for c in outs[w]]
        used = set()
        perm = []
        for (rx0, ry0, rx1, ry1), ra, (rx, ry) in ref_out_info:
            rw, rh = rx1 - rx0, ry1 - ry0
            rs = math.sqrt(abs(ra))
            bj = min(
                (j for j in range(len(t_info)) if j not in used),
                key=lambda j: (
                    math.hypot(rx - t_info[j][2][0], ry - t_info[j][2][1])
                    + 1.5 * abs(rs - math.sqrt(abs(t_info[j][1])))
                    + 0.75 * abs(rw - (t_info[j][0][2] - t_info[j][0][0]))
                    + 0.75 * abs(rh - (t_info[j][0][3] - t_info[j][0][1]))
                ),
            )
            used.add(bj)
            perm.append(bj)
        ordered_outs[w] = [outs[w][j] for j in perm]

    # Match HOLE contours across weights using centroid tracking (allows holes to pinch shut / appear)
    # Build superset tracks starting from the weight with the maximum number of holes
    max_hole_w = max(ws, key=lambda w: (len(holes[w]), -abs(w - 400)))
    hole_tracks: List[Dict[int, Optional[List[Tuple]]]] = []
    if holes[max_hole_w]:
        for hc in holes[max_hole_w]:
            hole_tracks.append({max_hole_w: hc})
        # Chain outward from max_hole_w
        up_ws = [w for w in ws if w > max_hole_w]
        dn_ws = [w for w in reversed(ws) if w < max_hole_w]
        for chain in (up_ws, dn_ws):
            prev_w = max_hole_w
            for w in chain:
                w_holes = holes[w]
                w_infos = [contour_bbox_area(c) for c in w_holes]
                used_h = set()
                # Match existing tracks that were present at prev_w (or most recent present)
                active = []
                for ti, tr in enumerate(hole_tracks):
                    last_w = min(tr.keys(), key=lambda kw: abs(kw - w))
                    if tr[last_w] is not None:
                        _, a_ref, c_ref = contour_bbox_area(tr[last_w])
                        active.append((a_ref, ti, c_ref))
                # Match larger holes first for stability
                active.sort(reverse=True)
                for _, ti, (rx, ry) in active:
                    best_j = None
                    best_d = 350.0  # max reasonable centroid shift between adjacent masters
                    for j, (_, _, (tx, ty)) in enumerate(w_infos):
                        if j in used_h:
                            continue
                        d = math.hypot(rx - tx, ry - ty)
                        if d < best_d:
                            best_d = d
                            best_j = j
                    if best_j is not None:
                        hole_tracks[ti][w] = w_holes[best_j]
                        used_h.add(best_j)
                    else:
                        hole_tracks[ti][w] = None
                # Any unmatched new hole in w starts a new track
                for j, hc in enumerate(w_holes):
                    if j not in used_h:
                        new_tr: Dict[int, Optional[List[Tuple]]] = {pw: None for pw in ws if pw != w}
                        new_tr[w] = hc
                        hole_tracks.append(new_tr)
                prev_w = w
        for tr in hole_tracks:
            for w in ws:
                tr.setdefault(w, None)

    harm_by_w: Dict[int, List[List[Tuple]]] = {w: [] for w in ws}
    for ci in range(n_out):
        c_map = {w: ordered_outs[w][ci] for w in ws}
        h_c = harmonize_contour_across_weights(c_map, ws)
        for w in ws:
            harm_by_w[w].append(h_c[w])
    for tr in hole_tracks:
        h_c = harmonize_contour_across_weights(tr, ws)
        for w in ws:
            harm_by_w[w].append(h_c[w])
    return glyph_name, harm_by_w, "ok"


def contours_to_compact_glyfs(
    harm_by_w: Dict[int, List[List[Tuple]]], master_ws: Sequence[int]
) -> Dict[int, Glyph]:
    """Build compatible TrueType Glyphs from L + C1-BSPLINE items with implied midpoints."""
    ws = list(master_ws)
    n_contours = len(harm_by_w[ws[0]])
    coords_by_w: Dict[int, List[Tuple[int, int]]] = {w: [] for w in ws}
    flags_shared: List[int] = []
    ends_shared: List[int] = []

    for ci in range(n_contours):
        raw_pts: Dict[int, List[Tuple[int, int]]] = {w: [] for w in ws}
        raw_flags: List[int] = []
        items0 = harm_by_w[ws[0]][ci]
        for idx, item0 in enumerate(items0):
            if item0[0] == "L":
                raw_flags.append(1)
                for w in ws:
                    pt = harm_by_w[w][ci][idx][1]
                    raw_pts[w].append((round(pt[0]), round(pt[1])))
            else:
                raw_flags.append(1)
                for _ in item0[2]:
                    raw_flags.append(0)
                for w in ws:
                    item = harm_by_w[w][ci][idx]
                    raw_pts[w].append((round(item[1][0]), round(item[1][1])))
                    for q in item[2]:
                        raw_pts[w].append((round(q[0]), round(q[1])))

        # Also omit any landmark on-curve point that happens to be an exact midpoint across all masters
        n = len(raw_flags)
        keep = [True] * n
        for i in range(n):
            if raw_flags[i] == 1 and raw_flags[(i - 1) % n] == 0 and raw_flags[(i + 1) % n] == 0:
                can_omit = True
                for w in ws:
                    p_prev = raw_pts[w][(i - 1) % n]
                    p_cur = raw_pts[w][i]
                    p_next = raw_pts[w][(i + 1) % n]
                    if (
                        abs(p_cur[0] - (p_prev[0] + p_next[0]) * 0.5) > 0.51
                        or abs(p_cur[1] - (p_prev[1] + p_next[1]) * 0.5) > 0.51
                    ):
                        can_omit = False
                        break
                if can_omit:
                    keep[i] = False
        if sum(keep) < 3:
            keep = [True] * n
        for i in range(n):
            if keep[i]:
                flags_shared.append(raw_flags[i])
                for w in ws:
                    coords_by_w[w].append(raw_pts[w][i])
        ends_shared.append(len(flags_shared) - 1)

    out: Dict[int, Glyph] = {}
    for w in ws:
        g = Glyph()
        g.numberOfContours = n_contours
        g.coordinates = GlyphCoordinates(coords_by_w[w])
        g.endPtsOfContours = list(ends_shared)
        g.flags = bytearray(flags_shared)
        g.program = ttProgram.Program()
        out[w] = g
    return out


def set_name(font: TTFont, name_id: int, value: str) -> None:
    table = font["name"]
    table.setName(value, name_id, 3, 1, 0x409)
    table.setName(value, name_id, 1, 0, 0)


def update_variable_metadata(font: TTFont, italic: bool) -> Dict[str, str]:
    family = "Open Runde Variable"
    subfamily = "Italic" if italic else "Regular"
    full_name = f"{family} Italic" if italic else family
    ps_name = "OpenRundeVariable-Italic" if italic else "OpenRundeVariable"
    ps_prefix = "OpenRundeVariableItalic" if italic else "OpenRundeVariable"

    # Keep feature/axis/instance nameIDs > 25 intact, then rebuild standard + fvar/STAT names
    name_table = font["name"]
    # Preserve OpenType stylistic set names (typically 276..297)
    kept_ss = [r for r in name_table.names if 270 <= r.nameID <= 297]
    name_table.names = kept_ss

    values = {
        0: (
            "Copyright 2016 The Inter Project Authors "
            "(https://github.com/rsms/inter). "
            "Modifications copyright 2023-2026 Laurids Kern."
        ),
        1: family,
        2: subfamily,
        3: f"{VERSION};LauridsKern;{ps_name}",
        4: full_name,
        5: f"Version {VERSION}",
        6: ps_name,
        8: "Laurids Kern",
        9: "Rasmus Andersson; rounded adaptation by Laurids Kern",
        10: "Open Runde is a rounded derivative of Inter.",
        11: "https://lau.ke",
        12: "https://rsms.me",
        13: "This Font Software is licensed under the SIL Open Font License, Version 1.1.",
        14: "https://openfontlicense.org",
        16: family,
        17: subfamily,
        19: "Open Runde Aa Bb Cc 0123",
        25: ps_prefix,
    }
    for name_id, value in values.items():
        set_name(font, name_id, value)

    # Rebuild fvar axis name + 9 named instances cleanly
    fvar = font["fvar"]
    assert len(fvar.axes) == 1 and fvar.axes[0].axisTag == "wght"
    wght_name_id = name_table.addName("Weight", platforms=((3, 1, 0x409), (1, 0, 0)))
    fvar.axes[0].axisNameID = wght_name_id

    instances: List[NamedInstance] = []
    for weight, weight_name in WEIGHTS:
        inst = NamedInstance()
        inst.coordinates = {"wght": float(weight)}
        if weight == 400:
            sub_label = "Italic" if italic else "Regular"
            inst_ps = ps_prefix
        else:
            sub_label = f"{weight_name} Italic" if italic else weight_name
            inst_ps = f"{ps_prefix}-{weight_name}"
        inst.subfamilyNameID = name_table.addName(sub_label, platforms=((3, 1, 0x409), (1, 0, 0)))
        inst.postscriptNameID = name_table.addName(inst_ps, platforms=((3, 1, 0x409), (1, 0, 0)))
        instances.append(inst)
    fvar.instances = instances

    # Build clean STAT table (wght + ital, no opsz)
    stat_axes = [
        {
            "tag": "wght",
            "name": "Weight",
            "ordering": 0,
            "values": [
                {
                    "value": weight,
                    "name": weight_name,
                    **({"flags": 0x2, "linkedValue": 700} if weight == 400 else {}),
                }
                for weight, weight_name in WEIGHTS
            ],
        },
        {
            "tag": "ital",
            "name": "Italic",
            "ordering": 1,
            "values": [
                (
                    {"value": 1, "name": "Italic"}
                    if italic
                    else {"value": 0, "name": "Roman", "flags": 0x2, "linkedValue": 1}
                )
            ],
        },
    ]
    buildStatTable(font, stat_axes, elidedFallbackName="Regular")

    os2 = font["OS/2"]
    os2.usWeightClass = 400
    os2.usWidthClass = 5
    os2.fsType = 0
    os2.fsSelection = 0x0081 if italic else 0x00C0
    os2.achVendID = "    "
    os2.panose.bWeight = 5

    head = font["head"]
    head.fontRevision = 2.0
    head.macStyle = 2 if italic else 0
    timestamp = calendar.timegm(RELEASE_DATE.utctimetuple()) + MAC_EPOCH_OFFSET
    head.created = timestamp
    head.modified = timestamp

    os2.recalcAvgCharWidth(font)
    os2.recalcUnicodeRanges(font)
    os2.recalcCodePageRanges(font)
    font["name"].names.sort()
    return {
        "family": family,
        "subfamily": subfamily,
        "full_name": full_name,
        "postscript": ps_name,
        "ps_prefix": ps_prefix,
    }


def build_variable_face(
    source_path: Path,
    italic: bool,
    master_ws: Sequence[int],
    workers: int,
) -> Dict[str, object]:
    t0 = time.time()
    style_label = "Italic" if italic else "Upright"
    print(f"Building Open Runde Variable ({style_label}) with masters={list(master_ws)}...", flush=True)

    fonts_by_w: Dict[int, TTFont] = {}
    for w, wn in WEIGHTS:
        if w in master_ws:
            ps = static_ps_name(w, wn, italic)
            fonts_by_w[w] = TTFont(DESKTOP / f"{ps}.ttf")

    base_font = fonts_by_w[400]
    order = base_font.getGlyphOrder()
    simple_gns = [
        gn
        for gn in order
        if not base_font["glyf"][gn].isComposite() and base_font["glyf"][gn].numberOfContours > 0
    ]

    # Prepare contours per weight (fixing overlapping Thin pi via pathops.union)
    tasks = []
    for gn in simple_gns:
        raw_by_w: Dict[int, List[List[Tuple]]] = {}
        for w in master_ws:
            raw_by_w[w] = [split_at_extrema(c) for c in glyf_to_quad_contours(fonts_by_w[w]["glyf"], gn)]
        # If any master has more OUT contours than Regular (e.g. Thin pi), try pathops.union
        reg_outs = sum(1 for c in raw_by_w[400] if contour_bbox_area(c)[1] < 0)
        for w in master_ws:
            w_outs = sum(1 for c in raw_by_w[w] if contour_bbox_area(c)[1] < 0)
            if w_outs > reg_outs:
                unioned = [split_at_extrema(c) for c in union_overlapping_glyph(fonts_by_w[w], gn)]
                if sum(1 for c in unioned if contour_bbox_area(c)[1] < 0) == reg_outs:
                    raw_by_w[w] = unioned
        tasks.append((gn, raw_by_w, master_ws))

    if workers > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(harmonize_glyph_task, tasks, chunksize=16))
    else:
        results = [harmonize_glyph_task(t) for t in tasks]

    # Pin opsz=14 on InterVariable base to preserve GPOS/GDEF/GSUB/HVAR/MVAR/avar/composites
    iv = TTFont(source_path)
    iv.flavor = None
    vf = instantiateVariableFont(iv, {"opsz": 14.0}, inplace=False)
    vf.recalcBBoxes = True
    vf.recalcTimestamp = False

    ax = vf["fvar"].axes[0]
    avar_map = vf["avar"].segments["wght"]
    norm_w = {
        w: piecewiseLinearMap(normalizeValue(w, (ax.minValue, ax.defaultValue, ax.maxValue)), avar_map)
        for w in master_ws
    }
    model = VariationModel([{"wght": norm_w[w]} for w in master_ws])

    harmonized_count = 0
    inter_fallback_glyphs: List[str] = []
    for gn, harm_by_w, reason in results:
        if harm_by_w is None:
            inter_fallback_glyphs.append(gn)
            continue
        harmonized_count += 1
        glyphs_w = contours_to_compact_glyfs(harm_by_w, master_ws)
        for w in master_ws:
            glyphs_w[w].recalcBounds(vf["glyf"])
        base_g = glyphs_w[400]
        vf["glyf"][gn] = base_g

        # Match exact horizontal placement (lsb == xMin + static shift) across every master.
        # In TrueType gvar, phantom0 = (xMin - lsb, 0) and phantom1 = (phantom0.x + adv, 0).
        st400_adv, st400_lsb = fonts_by_w[400]["hmtx"][gn]
        st400_xmin = fonts_by_w[400]["glyf"][gn].xMin
        base_lsb = base_g.xMin + (st400_lsb - st400_xmin)
        vf["hmtx"][gn] = (st400_adv, base_lsb)
        base_p0x = base_g.xMin - base_lsb
        base_pts = list(base_g.coordinates) + [
            (base_p0x, 0),
            (base_p0x + st400_adv, 0),
            (0, 0),
            (0, 0),
        ]
        end_pts = list(base_g.endPtsOfContours)
        master_coords = []
        for w in master_ws:
            st_adv, st_lsb = fonts_by_w[w]["hmtx"][gn]
            st_xmin = fonts_by_w[w]["glyf"][gn].xMin
            m_lsb = glyphs_w[w].xMin + (st_lsb - st_xmin)
            m_p0x = glyphs_w[w].xMin - m_lsb
            pts = list(glyphs_w[w].coordinates) + [
                (m_p0x, 0),
                (m_p0x + st_adv, 0),
                (0, 0),
                (0, 0),
            ]
            master_coords.append(GlyphCoordinates(pts))
        tvs = []
        for delta, support in zip(*model.getDeltasAndSupports(master_coords)):
            if not support:
                continue
            delta.toInt()
            opt = iup_delta_optimize(list(delta), base_pts, end_pts, tolerance=0.5)
            tvs.append(TupleVariation(support, opt))
        vf["gvar"].variations[gn] = tvs

    names = update_variable_metadata(vf, italic)
    for gn in vf.getGlyphOrder():
        vf["glyf"][gn].recalcBounds(vf["glyf"])
    vf["maxp"].recalc(vf)
    vf["hhea"].recalc(vf)

    ttf_path = DESKTOP / f"{names['postscript']}.ttf"
    woff2_path = WEB / f"{names['postscript']}.woff2"
    vf.save(ttf_path, reorderTables=True)

    web_vf = TTFont(ttf_path, recalcTimestamp=False)
    web_vf.flavor = "woff2"
    web_vf.save(woff2_path, reorderTables=True)

    elapsed = time.time() - t0
    print(
        f"Finished {names['postscript']}: {harmonized_count}/{len(simple_gns)} harmonized, "
        f"{len(inter_fallback_glyphs)} inter-fallback ({inter_fallback_glyphs}), "
        f"TTF={ttf_path.stat().st_size/1024:.0f} KB, WOFF2={woff2_path.stat().st_size/1024:.0f} KB ({elapsed:.1f}s)",
        flush=True,
    )
    return {
        "style": names["subfamily"],
        "family": names["family"],
        "postscript": names["postscript"],
        "source": source_path.name,
        "source_sha256": sha256(source_path),
        "masters": list(master_ws),
        "glyphs": len(vf.getGlyphOrder()),
        "simple_glyphs": len(simple_gns),
        "harmonized_glyphs": harmonized_count,
        "inter_fallback_glyphs": sorted(inter_fallback_glyphs),
        "ttf": f"src/desktop/{ttf_path.name}",
        "ttf_sha256": sha256(ttf_path),
        "woff2": f"src/web/{woff2_path.name}",
        "woff2_sha256": sha256(woff2_path),
    }


def write_variable_css() -> Path:
    css = """/* Open Runde 2.000 variable web family (wght 100-900) */
@font-face {
  font-family: "Open Runde Variable";
  font-style: normal;
  font-weight: 100 900;
  font-display: swap;
  src: url("OpenRundeVariable.woff2") format("woff2-variations"),
       url("OpenRundeVariable.woff2") format("woff2");
}

@font-face {
  font-family: "Open Runde Variable";
  font-style: italic;
  font-weight: 100 900;
  font-display: swap;
  src: url("OpenRundeVariable-Italic.woff2") format("woff2-variations"),
       url("OpenRundeVariable-Italic.woff2") format("woff2");
}
"""
    css_path = WEB / "open-runde-variable.css"
    css_path.write_text(css, encoding="utf-8")
    return css_path


def render_variable_proof(roman_ttf: Path, italic_ttf: Path, output_path: Path) -> None:
    """Render upright and italic variable fonts across master and interpolated weights."""
    import tempfile

    width, height, ss = 2600, 2100, 2
    canvas = Image.new("RGB", (width * ss, height * ss), "white")
    draw = ImageDraw.Draw(canvas)
    title_font = ImageFont.truetype(str(DESKTOP / "OpenRunde-SemiBold.ttf"), 34 * ss)
    sub_font = ImageFont.truetype(str(DESKTOP / "OpenRunde-Regular.ttf"), 18 * ss)
    label_font = ImageFont.truetype(str(DESKTOP / "OpenRunde-Medium.ttf"), 17 * ss)

    draw.text((72 * ss, 48 * ss), "Open Runde Variable — weight interpolation proof", fill="#0f172a", font=title_font)
    draw.text(
        (72 * ss, 94 * ss),
        "Version 2.000 · wght 100–900 · Upright (left) and Italic (right) · master and intermediate weights",
        fill="#64748b",
        font=sub_font,
    )
    draw.line([(72 * ss, 132 * ss), ((width - 72) * ss, 132 * ss)], fill="#e2e8f0", width=2)

    proof_weights = [100, 150, 250, 350, 400, 450, 550, 650, 700, 750, 850, 900]
    sample_text = "Hamburgefonstiv & 0123456789 !?{} šâ"
    row_h = 156

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        for idx, w in enumerate(proof_weights):
            ry = 152 + idx * row_h
            if idx > 0:
                draw.line([(72 * ss, ry * ss), ((width - 72) * ss, ry * ss)], fill="#f1f5f9", width=2)
            tag = "master" if w in DEFAULT_MASTERS else "interp"
            draw.text((72 * ss, (ry + 16) * ss), f"wght {w} ({tag})", fill="#64748b", font=label_font)
            for col_idx, vf_path in enumerate((roman_ttf, italic_ttf)):
                inst = instantiateVariableFont(TTFont(vf_path), {"wght": float(w)}, inplace=False)
                inst_file = tmp / f"inst_{col_idx}_{w}.ttf"
                inst.save(inst_file)
                f = ImageFont.truetype(str(inst_file), 54 * ss)
                x = (72 if col_idx == 0 else 1330) * ss
                draw.text((x, (ry + 48) * ss), sample_text, fill="#0f172a", font=f)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.resize((width, height), Image.Resampling.LANCZOS).save(output_path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roman-font", type=Path, required=True)
    parser.add_argument("--italic-font", type=Path, required=True)
    parser.add_argument(
        "--masters",
        type=str,
        default=",".join(str(w) for w in DEFAULT_MASTERS),
        help="Comma-separated master weights (must include 100, 400, 900).",
    )
    parser.add_argument("--jobs", type=int, default=14)
    args = parser.parse_args()

    master_ws = tuple(sorted(int(part.strip()) for part in args.masters.split(",") if part.strip()))
    assert 100 in master_ws and 400 in master_ws and 900 in master_ws, "Masters must include 100, 400, 900"

    roman_rec = build_variable_face(args.roman_font, False, master_ws, args.jobs)
    italic_rec = build_variable_face(args.italic_font, True, master_ws, args.jobs)
    css_path = write_variable_css()
    proof_path = PROOFS / "diagnostics" / "variable-interpolation.png"
    render_variable_proof(DESKTOP / "OpenRundeVariable.ttf", DESKTOP / "OpenRundeVariable-Italic.ttf", proof_path)

    manifest = {
        "family": "Open Runde Variable",
        "version": VERSION,
        "axis": {"tag": "wght", "min": 100, "default": 400, "max": 900},
        "optical_size": 14,
        "masters": list(master_ws),
        "builder_sha256": sha256(Path(__file__).resolve()),
        "css": f"src/web/{css_path.name}",
        "css_sha256": sha256(css_path),
        "proof": "proofs/v2/diagnostics/variable-interpolation.png",
        "proof_sha256": sha256(proof_path),
        "faces": [roman_rec, italic_rec],
    }
    manifest_path = ROOT / "src" / "variable-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {manifest_path}, {css_path}, and {proof_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
