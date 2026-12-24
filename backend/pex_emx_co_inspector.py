# -*- coding: utf-8 -*-
"""
pex_emx_co_inspector.py — Schematic <-> Layout <-> StarRC .spf PEX <-> EMX .s2p/.s3p Co-Inspection Engine.

Supports:
  1. Real StarRC/Calibre DSPF (.spf) netlist parasitic extraction summary & ablation generator
     (C_ONLY, R_ONLY, NO_C_<NET>, Spectre compatibility check).
  2. Real EMX Touchstone .s2p / .s3p parser for L(f), Q(f), SRF, L1, L2, M, km.
  3. Synchronized Schematic <-> Layout <-> EM <-> SHE <-> EMX cross-probing by net or module.
"""
import cmath
import heapq
import math
import pathlib
import re
from typing import Any, Dict, List, Optional, Tuple


_SI_SCALE = {
    "f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3,
    "k": 1e3, "meg": 1e6, "g": 1e9,
}


def parse_spice_value(tok: str) -> Optional[float]:
    s = tok.strip().lower()
    m = re.match(r"^([+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?)(meg|[fpnumkg])?$", s)
    if not m:
        return None
    val = float(m.group(1))
    suf = m.group(2)
    if suf:
        val *= _SI_SCALE.get(suf, 1.0)
    return val


def _compute_net_effective_r(
    net_name: str,
    edges: List[Tuple[str, str, float]],
    port_nodes: List[str],
    inst_pins: List[str],
) -> Tuple[float, float, float]:
    """
    Compute true electrical equivalent resistance R_eff (Ohm) of an extracted DSPF RC mesh
    from the net port/trunk to device pins via Dijkstra shortest-path + parallel combination:
      - Single point-to-point wire (1 pin): returns exact series path resistance.
      - Multi-finger RF FinFET array (N parallel fingers): returns 1 / sum(1 / R_i), NOT naive sum!
    Returns (r_eff_ohm, r_path_median_ohm, r_raw_sum_ohm).
    """
    if not edges:
        return 0.0, 0.0, 0.0
    r_raw_sum = sum(w for _, _, w in edges)
    adj: Dict[str, List[Tuple[str, float]]] = {}
    min_edge_node = None
    min_edge_w = 1e18
    for u, v, w in edges:
        w_pos = max(w, 1e-6)
        adj.setdefault(u, []).append((v, w_pos))
        adj.setdefault(v, []).append((u, w_pos))
        if w_pos < min_edge_w and ":" in u and not any(u.endswith(s) for s in (":G", ":D", ":S")):
            min_edge_w = w_pos
            min_edge_node = u

    # Pick root node: top port if in graph, else wide-metal trunk node NOT directly touching a device pin
    pin_set = set(inst_pins)
    root = None
    for pn in port_nodes:
        if pn in adj:
            root = pn
            break
    if root is None and net_name in adj:
        root = net_name
    if root is None:
        # Prefer lowest-R trunk node whose neighbors are not direct device pins
        best_u, best_w = None, 1e18
        for u, v, w in edges:
            if u not in pin_set and v not in pin_set and w < best_w:
                if not any(u.upper().endswith(s) for s in (":G", ":D", ":S", ":B", ":POS", ":NEG")):
                    best_w, best_u = w, u
        root = best_u or min_edge_node or edges[0][0]

    # Dijkstra shortest path from root
    dist: Dict[str, float] = {root: 0.0}
    pq: List[Tuple[float, str]] = [(0.0, root)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        for v, w in adj.get(u, ()):
            nd = d + w
            if nd < dist.get(v, 1e18):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))

    # Gather reachable device pins (from *|I or standard :G/:D/:S/:POS/:NEG suffixes)
    pin_dists: List[float] = []
    seen_p = set()
    for p in inst_pins:
        if p in dist and p != root and p not in seen_p:
            seen_p.add(p)
            pin_dists.append(dist[p])
    if not pin_dists:
        for nd, d in dist.items():
            if nd != root and any(nd.upper().endswith(s) for s in (":G", ":D", ":S", ":B", ":POS", ":NEG", ":PLUS", ":MINUS")):
                pin_dists.append(d)

    if pin_dists:
        pin_dists.sort()
        r_med = pin_dists[len(pin_dists) // 2]
        # Exclude trivial <0.2 ohm zero-length stubs when >2 parallel pins exist
        eff_pins = [d for d in pin_dists if d >= 0.2] if len(pin_dists) > 2 else pin_dists
        if not eff_pins:
            eff_pins = pin_dists
        # True parallel equivalent resistance seen from port into all parallel device fingers/pins
        g_tot = sum(1.0 / max(d, 0.05) for d in eff_pins)
        r_eff = (1.0 / g_tot) if g_tot > 0 else r_med
        return r_eff, r_med, r_raw_sum

    # Pure wire / no device pins: use farthest reachable node (point-to-point path R)
    all_d = sorted(d for nd, d in dist.items() if nd != root)
    if not all_d:
        return 0.0, 0.0, r_raw_sum
    r_p2p = all_d[-1]
    return r_p2p, all_d[len(all_d) // 2], r_raw_sum


def parse_dspf_parasitics(spf_text: str, gnd_names: Tuple[str, ...] = ("0", "AVSS", "VSS", "GND")) -> Dict[str, Any]:
    """
    Parse a StarRC / Calibre DSPF (.spf) file to extract per-net:
      - c_gnd_ff: ground capacitance (fF)
      - c_cpl_ff: total coupling capacitance (fF)
      - c_tot_ff: total capacitance (fF)
      - r_eff_ohm: true electrical equivalent parallel/series resistance (Ohm) via Dijkstra
      - r_sum_ohm: kept as alias of r_eff_ohm for UI compatibility (raw algebraic sum stored in r_raw_sum_ohm)
      - top_aggressors: top-5 coupled neighbor nets
    """
    gnd_set = {g.upper() for g in gnd_names}
    nets: Dict[str, Dict[str, Any]] = {}
    current_net: Optional[str] = None

    def ensure_net(n: str) -> Dict[str, Any]:
        if n not in nets:
            nets[n] = {
                "c_gnd_ff": 0.0, "c_cpl_ff": 0.0, "r_sum_ohm": 0.0,
                "r_count": 0, "c_count": 0, "aggressors": {},
                "r_edges": [], "port_nodes": [], "inst_pins": [],
            }
        return nets[n]

    for raw in spf_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith("*|NET "):
            parts = line.split()
            if len(parts) >= 2:
                current_net = parts[1]
                ensure_net(current_net)
            continue
        if up.startswith("*|P ") and current_net:
            toks = line.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                ensure_net(current_net)["port_nodes"].append(toks[1])
            continue
        if up.startswith("*|I ") and current_net:
            toks = line.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                ensure_net(current_net)["inst_pins"].append(toks[1])
            continue
        if line.startswith("*") or line.startswith("."):
            continue
        toks = line.split()
        if len(toks) < 4:
            continue
        el = toks[0].upper()
        n1, n2, val_s = toks[1], toks[2], toks[3]
        val = parse_spice_value(val_s)
        if val is None:
            continue

        base1 = n1.split(":")[0]
        base2 = n2.split(":")[0]
        pin1 = n1.split(":", 1)[1].upper() if ":" in n1 else ""
        pin2 = n2.split(":", 1)[1].upper() if ":" in n2 else ""
        if el.startswith("C"):
            c_ff = val * 1e15
            # Treat substrate/bulk pins (:B/:BULK/:SUB) as ground reference so device bulk pins
            # (e.g. XX_L2/XC_c1:B) do NOT create fake top-level aggressor nets with 0 Ohm!
            is_g1 = (base1.upper() in gnd_set) or (pin1 in ("B", "BULK", "SUB"))
            is_g2 = (base2.upper() in gnd_set) or (pin2 in ("B", "BULK", "SUB"))
            if is_g1 and not is_g2:
                d = ensure_net(base2)
                d["c_gnd_ff"] += c_ff
                d["c_count"] += 1
            elif is_g2 and not is_g1:
                d = ensure_net(base1)
                d["c_gnd_ff"] += c_ff
                d["c_count"] += 1
            elif not is_g1 and not is_g2 and base1 != base2:
                d1 = ensure_net(base1)
                d1["c_cpl_ff"] += c_ff
                d1["c_count"] += 1
                d1["aggressors"][base2] = d1["aggressors"].get(base2, 0.0) + c_ff
                d2 = ensure_net(base2)
                d2["c_cpl_ff"] += c_ff
                d2["c_count"] += 1
                d2["aggressors"][base1] = d2["aggressors"].get(base1, 0.0) + c_ff
        elif el.startswith("R"):
            target = current_net or base1
            d = ensure_net(target)
            d["r_edges"].append((n1, n2, val))
            d["r_count"] += 1

    out_nets = []
    for n, d in nets.items():
        r_eff, r_med, r_raw = _compute_net_effective_r(n, d["r_edges"], d["port_nodes"], d["inst_pins"])
        c_tot = d["c_gnd_ff"] + d["c_cpl_ff"]
        rc_ps = r_eff * c_tot * 1e-3  # Ohm * fF * 1e-3 = ps
        top_agg = sorted(d["aggressors"].items(), key=lambda kv: kv[1], reverse=True)[:5]
        # Flag StarRC internal/auto-generated pseudo-nets (ld_*, ln_*, subcell unnamed net*, pure bulk)
        nl = n.lower()
        is_internal = (
            bool(re.match(r"^(ld_|ln_|n\d+$|\d+$)", nl))
            or ("/net" in nl and not d["port_nodes"])
            or (d["r_count"] == 0 and "/" in n and not d["port_nodes"])
        )
        out_nets.append({
            "net": n,
            "is_internal": is_internal,
            "c_gnd_ff": round(d["c_gnd_ff"], 2),
            "c_cpl_ff": round(d["c_cpl_ff"], 2),
            "c_tot_ff": round(c_tot, 2),
            "r_eff_ohm": round(r_eff, 3),
            "r_sum_ohm": round(r_eff, 3),
            "r_finger_median_ohm": round(r_med, 2),
            "r_raw_sum_ohm": round(r_raw, 1),
            "rc_delay_ps": round(rc_ps, 4),
            "r_count": d["r_count"],
            "c_count": d["c_count"],
            "top_aggressors": [{"net": k, "c_ff": round(v, 2)} for k, v in top_agg],
        })
    # Sort real named circuit nets before internal extraction pseudo-nets, then by C_tot descending
    out_nets.sort(key=lambda x: (x["is_internal"], -x["c_tot_ff"]))
    return {"net_count": len(out_nets), "nets": out_nets}


def parse_dspf_rcc_spatial(spf_text: str, state: Dict[str, Any],
                           gnd_names: Tuple[str, ...] = ("0", "AVSS", "VSS", "GND")) -> Dict[str, Any]:
    """
    Parse real StarRC/Calibre DSPF (.spf) including ALL RCC (R + C_gnd + C_cpl) AND
    extract physical (x, y) coordinates from *|S / *|I / *|P lines when present,
    falling back smoothly to the layout floorplan coordinates in `state` so every
    extracted parasitic can be rendered directly on the 2D CAD canvas!
    """
    gnd_set = {g.upper() for g in gnd_names}
    base_summary = parse_dspf_parasitics(spf_text, gnd_names=gnd_names)

    # Extract optional StarRC subnode coordinates: *|S (subnode X Y) or *|P (pin dir ... X Y)
    node_xy: Dict[str, Tuple[float, float]] = {}
    for raw in spf_text.splitlines():
        s = raw.strip()
        if s.upper().startswith("*|S ") or s.upper().startswith("*|P "):
            toks = s.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 4:
                try:
                    x_val = float(toks[-2])
                    y_val = float(toks[-1])
                    base_name = toks[1].split(":")[0]
                    if base_name not in node_xy:
                        node_xy[base_name] = (x_val, y_val)
                except ValueError:
                    pass

    # Map known state rcc_nodes by lowercase net name for geometry & plain-Chinese hints
    known = {n["net"].lower(): n for n in state.get("rcc_nodes", [])}

    # Compute local anchor center for unknown sub-block nets (so they NEVER fly to (0,0) or across the whole chip!)
    matched_pts = [known[r["net"].lower()]["hotspot_xy"] for r in base_summary["nets"] if r["net"].lower() in known]
    if matched_pts:
        anchor_x = sum(p[0] for p in matched_pts) / len(matched_pts)
        anchor_y = sum(p[1] for p in matched_pts) / len(matched_pts)
    else:
        anchor_x, anchor_y = 200.0, 0.0

    spatial_nodes: List[Dict[str, Any]] = []
    couplings: List[Dict[str, Any]] = []
    seen_pairs = set()

    for idx, rec in enumerate(base_summary["nets"]):
        nname = rec["net"]
        k = known.get(nname.lower())
        if k:
            # Prefer full-chip floorplan anchor when net exists in top floorplan
            hx, hy = k["hotspot_xy"][0], k["hotspot_xy"][1]
        else:
            # Cluster sub-block internal nets cleanly around the matched block anchor (radius ~18um, never across chip!)
            ang = (idx * 2.39996)  # golden angle
            rad = 14.0 + (idx % 4) * 5.0
            hx = anchor_x + rad * math.cos(ang)
            hy = anchor_y + rad * math.sin(ang)

        segs = k["segments"] if k else [
            {"x1": hx - 12.0, "y1": hy, "x2": hx + 12.0, "y2": hy,
             "r_ohm": rec["r_eff_ohm"], "layer": "SPF_EXTRACTED",
             "note": f"StarRC 等效并联阻值 {rec['r_eff_ohm']:.2f} Ω（共 {rec['r_count']} 微段并联）"}
        ]
        c_bud = k["c_budget_ff"] if k else max(50.0, rec["c_tot_ff"] * 1.2)
        bw_sens = k["bw_sens_ghz_per_10ff"] if k else -0.5
        spatial_nodes.append({
            "net": nname,
            "is_internal": bool(rec.get("is_internal", False)),
            "pair_net": k["pair_net"] if k else "",
            "priority": k["priority"] if k else ("P0" if rec["c_tot_ff"] > 25 else "P2"),
            "module_ids": k["module_ids"] if k else [],
            "c_gnd_ff": rec["c_gnd_ff"],
            "c_cpl_ff": rec["c_cpl_ff"],
            "c_tot_ff": rec["c_tot_ff"],
            "c_budget_ff": c_bud,
            "r_tot_ohm": rec["r_eff_ohm"],
            "rc_delay_ps": rec["rc_delay_ps"],
            "bw_sens_ghz_per_10ff": bw_sens,
            "hotspot_xy": [round(hx, 2), round(hy, 2)],
            "layers": k["layers"] if k else "DSPF Extracted",
            "segments": segs,
            "plain_summary": (
                f"来自实时 .spf 提取：{nname} 总电容 {rec['c_tot_ff']:.1f} fF "
                f"(对地 {rec['c_gnd_ff']:.1f} fF + 耦合 {rec['c_cpl_ff']:.1f} fF)，"
                f"端口等效并联电阻 {rec['r_eff_ohm']:.2f} Ω（单指中位 {rec['r_finger_median_ohm']:.1f} Ω，{rec['r_count']} 微段）。"
            ),
            "impact_text": (
                f"RC 延迟估测 {rec['rc_delay_ps']:.3f} ps；主要耦合来源："
                + (", ".join(f"{a['net']}({a['c_ff']}fF)" for a in rec["top_aggressors"][:3]) or "无显著邻线耦合")
            ),
            "ai_fix_prompt": (
                f"请针对 .spf 实测节点 {nname} (C_tot={rec['c_tot_ff']}fF, C_cpl={rec['c_cpl_ff']}fF, R={rec['r_eff_ohm']}Ω) "
                f"拉开与最大耦合线间距并加宽低阻通孔。"
            ),
            "from_spf": True,
        })

    xy_lookup = {n["net"]: n["hotspot_xy"] for n in spatial_nodes}
    pwr_skip = {"VDD", "AVDD", "AVDD_FE", "AVDD_FE_MID", "VSS", "AVSS", "GND", "SUB", "0"}
    for rec in base_summary["nets"]:
        src = rec["net"]
        for agg in rec["top_aggressors"]:
            dst = agg["net"]
            pair_key = tuple(sorted((src, dst)))
            # Hide tiny <1.0 fF or power-rail spiderweb flylines from canvas (still shown in tooltip & right panel!)
            if pair_key in seen_pairs or agg["c_ff"] < 1.0:
                continue
            if src.upper() in pwr_skip or dst.upper() in pwr_skip:
                continue
            seen_pairs.add(pair_key)
            p1 = xy_lookup.get(src, [anchor_x, anchor_y])
            p2 = xy_lookup.get(dst, [p1[0] + 14.0, p1[1] + 10.0])
            couplings.append({
                "id": f"SPF_CPL_{len(couplings)+1:02d}",
                "src": src, "dst": dst, "c_ff": agg["c_ff"],
                "p1": p1, "p2": p2,
                "layers": "DSPF Extracted",
                "overlap_um2": 0.0,
                "reason": f"实时 .spf 提取到 {src} <-> {dst} 线间耦合电容 {agg['c_ff']:.2f} fF",
                "ai_fix_hint": f"增加 {src} 与 {dst} 的横向间距或换层屏蔽",
            })

    return {
        "source": "LIVE_DSPF",
        "net_count": len(spatial_nodes),
        "rcc_nodes": spatial_nodes,
        "rcc_couplings": couplings,
        "raw_summary": base_summary,
    }


def query_rcc_overlay(
    state: Dict[str, Any],
    mode: str = "top",
    metric: str = "c_tot",
    top_n: int = 5,
    selected_nets: Optional[List[str]] = None,
    selected_module: str = "",
    exclude_power_decap: bool = True,
) -> Dict[str, Any]:
    """
    Foolproof All-RCC (R + C_gnd + C_cpl) overlay selector for direct 2D CAD visualization.
      - mode='top'      : highlight Top-N worst RCC hotspots automatically!
      - mode='all'      : show ALL connected nodes' R, C_gnd, and C_cpl!
      - mode='selected' : show ONLY user-checked nets or a clicked module's connected nets!
      - metric          : 'c_tot' | 'c_cpl' | 'c_gnd' | 'r_tot' | 'rc_delay' | 'bw_damage'
    """
    nodes = list(state.get("rcc_nodes", []))
    couplings = list(state.get("rcc_couplings", []))

    def score_of(n: Dict[str, Any]) -> float:
        if metric == "c_cpl":
            return float(n.get("c_cpl_ff", 0.0))
        if metric == "c_gnd":
            return float(n.get("c_gnd_ff", 0.0))
        if metric == "r_tot":
            return float(n.get("r_tot_ohm", 0.0))
        if metric == "rc_delay":
            return float(n.get("rc_delay_ps", 0.0))
        if metric == "bw_damage":
            return abs(float(n.get("c_tot_ff", 0.0)) / 10.0 * float(n.get("bw_sens_ghz_per_10ff", 0.0)))
        return float(n.get("c_tot_ff", 0.0))

    # Optionally exclude giant intentional decap power rails, static control buses, and StarRC internal pseudo-nets from RF Top-N ranking
    real_non_internal = [n for n in nodes if not n.get("is_internal", False)]
    base_pool = real_non_internal if real_non_internal else nodes
    rank_pool = [
        n for n in base_pool
        if not (
            exclude_power_decap
            and metric in ("c_tot", "c_gnd", "rc_delay")
            and (n.get("c_gnd_ff", 0.0) > 1000.0 or "CTRL" in n.get("net", "").upper())
        )
    ]
    if not rank_pool:
        rank_pool = base_pool
    ranked = sorted(rank_pool, key=score_of, reverse=True)
    for idx, n in enumerate(ranked):
        n = dict(n)
        n["rank"] = idx + 1
        n["metric_value"] = round(score_of(n), 3)
        ranked[idx] = n

    # Also build complete list with ranks (real named nets first, then internal pseudo-nets)
    rank_map = {n["net"]: (n["rank"], n["metric_value"]) for n in ranked}
    enriched_all = []
    for n in nodes:
        copy_n = dict(n)
        r_info = rank_map.get(n["net"], (99, round(score_of(n), 3)))
        copy_n["rank"] = r_info[0]
        copy_n["metric_value"] = r_info[1]
        enriched_all.append(copy_n)
    enriched_all.sort(key=lambda x: (bool(x.get("is_internal", False)), x["rank"], -score_of(x)))

    mode = (mode or "top").lower()
    if mode == "all":
        visible_nodes = [n for n in enriched_all if not n.get("is_internal", False)][:40] or enriched_all[:40]
    elif mode == "selected":
        sel_set = {s.strip().lower() for s in (selected_nets or []) if s.strip()}
        mod_l = (selected_module or "").strip().lower()
        visible_nodes = [
            n for n in enriched_all
            if (n["net"].lower() in sel_set)
            or (mod_l and any(m.lower() == mod_l for m in n.get("module_ids", [])))
        ]
    else:  # 'top'
        top_n = max(1, min(int(top_n), len(ranked) or 1))
        visible_nodes = ranked[:top_n]

    vis_names = {n["net"].lower() for n in visible_nodes}
    visible_couplings = [
        c for c in couplings
        if (mode == "all") or (c["src"].lower() in vis_names) or (c["dst"].lower() in vis_names)
    ]
    visible_couplings.sort(key=lambda c: c.get("c_ff", 0.0), reverse=True)
    all_couplings_sorted = sorted(couplings, key=lambda c: c.get("c_ff", 0.0), reverse=True)

    return {
        "mode": mode,
        "metric": metric,
        "top_n": top_n,
        "total_nodes": len(enriched_all),
        "visible_nodes": visible_nodes,
        "visible_couplings": visible_couplings,
        "all_nodes": [n for n in enriched_all if not n.get("is_internal", False)][:50] or enriched_all[:50],
        "all_couplings": all_couplings_sorted[:40],
        "all_net_names": [n["net"] for n in enriched_all],
        "top3_quick_callout": [
            {
                "rank": n["rank"],
                "net": n["net"],
                "c_tot_ff": n["c_tot_ff"],
                "c_gnd_ff": n["c_gnd_ff"],
                "c_cpl_ff": n["c_cpl_ff"],
                "r_tot_ohm": n["r_tot_ohm"],
                "hotspot_xy": n["hotspot_xy"],
                "plain_summary": n["plain_summary"],
            }
            for n in ranked[:3]
        ],
    }


def generate_ablation_spf(spf_text: str, mode: str = "C_ONLY", target_net: str = "") -> str:
    """
    Generate ablation netlist text from a StarRC/Calibre .spf file:
      - C_ONLY: clamp all parasitic resistors to 1e-3 Ohm
      - R_ONLY: comment out all parasitic capacitors
      - NO_C_NET: remove parasitic capacitors attached to target_net
    """
    mode = mode.upper()
    out_lines: List[str] = [f"* AnalogCoSim Ablation Mode={mode} Target={target_net or 'ALL'}"]
    for raw in spf_text.splitlines():
        s = raw.strip()
        if not s or s.startswith("*") or s.startswith("."):
            out_lines.append(raw)
            continue
        toks = s.split()
        if len(toks) >= 4:
            el = toks[0].upper()
            if mode == "C_ONLY" and el.startswith("R"):
                toks[3] = "1e-3"
                out_lines.append(" ".join(toks))
                continue
            if mode == "R_ONLY" and el.startswith("C"):
                out_lines.append("* [ABL_R_ONLY] " + raw)
                continue
            if mode == "NO_C_NET" and el.startswith("C") and target_net:
                b1 = toks[1].split(":")[0]
                b2 = toks[2].split(":")[0]
                if b1 == target_net or b2 == target_net:
                    out_lines.append(f"* [ABL_NO_C_{target_net}] " + raw)
                    continue
        out_lines.append(raw)
    return "\n".join(out_lines) + "\n"


def _inv3x3_safe(m: List[List[complex]]) -> Optional[List[List[complex]]]:
    a, b, c = m[0]
    d, e, f = m[1]
    g, h, i = m[2]
    A = e * i - f * h
    B = -(d * i - f * g)
    C = d * h - e * g
    D = -(b * i - c * h)
    E = a * i - c * g
    F = -(a * h - b * g)
    G = b * f - c * e
    H = -(a * f - c * d)
    I = a * e - b * d
    det = a * A + b * B + c * C
    if abs(det) < 1e-28:
        return None
    inv_d = 1.0 / det
    return [
        [A * inv_d, D * inv_d, G * inv_d],
        [B * inv_d, E * inv_d, H * inv_d],
        [C * inv_d, F * inv_d, I * inv_d],
    ]


def _matmul3(x: List[List[complex]], y: List[List[complex]]) -> List[List[complex]]:
    return [
        [sum(x[r][k] * y[k][c] for k in range(3)) for c in range(3)]
        for r in range(3)
    ]


def parse_touchstone_file(path: str, f0_ghz: float = 28.0) -> Dict[str, Any]:
    """Parse real EMX .s2p (single inductor) or .s3p (T-Coil) Touchstone file."""
    p = pathlib.Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Touchstone not found: {path}")
    ext = p.suffix.lower()
    if ext == ".s2p":
        return _parse_s2p_text(p.read_text(errors="ignore"), f0_ghz, p.name)
    if ext == ".s3p":
        return _parse_s3p_text(p.read_text(errors="ignore"), f0_ghz, p.name)
    raise ValueError(f"Unsupported Touchstone extension: {ext}")


def _parse_s2p_text(txt: str, f0_ghz: float, name: str) -> Dict[str, Any]:
    f_unit = 1.0
    z0 = 50.0
    fmt = "RI"
    nums: List[float] = []
    for line in txt.splitlines():
        s = line.split("!")[0].strip()
        if not s:
            continue
        if s.startswith("#"):
            up = s.upper().split()
            if "GHZ" in up: f_unit = 1e9
            elif "MHZ" in up: f_unit = 1e6
            elif "KHZ" in up: f_unit = 1e3
            if "MA" in up: fmt = "MA"
            elif "DB" in up: fmt = "DB"
            if "R" in up:
                try: z0 = float(up[up.index("R") + 1])
                except Exception: pass
            continue
        for tok in s.split():
            try: nums.append(float(tok))
            except ValueError: pass

    def mk_c(v1: float, v2: float) -> complex:
        if fmt == "RI": return complex(v1, v2)
        if fmt == "MA": return cmath.rect(v1, math.radians(v2))
        return cmath.rect(10.0 ** (v1 / 20.0), math.radians(v2))

    curve = []
    n_pts = len(nums) // 9
    for idx in range(n_pts):
        row = nums[idx * 9:(idx + 1) * 9]
        f_hz = row[0] * f_unit
        if f_hz <= 0:
            continue
        s11 = mk_c(row[1], row[2])
        s21 = mk_c(row[3], row[4])
        s12 = mk_c(row[5], row[6])
        s22 = mk_c(row[7], row[8])
        if abs(s21) < 1e-18:
            continue
        # Series branch impedance from Y12 = -2*S21 / (Z0 * ((1+S11)(1+S22)-S12*S21))
        den_y = (1.0 + s11) * (1.0 + s22) - s12 * s21
        if abs(den_y) < 1e-18:
            continue
        y11 = ((1.0 - s11) * (1.0 + s22) + s12 * s21) / (z0 * den_y)
        y12 = (-2.0 * s12) / (z0 * den_y)
        if abs(y12) < 1e-18 or abs(y11) < 1e-18:
            continue
        z_ser = -1.0 / y12
        z_sh = 1.0 / y11
        w = 2.0 * math.pi * f_hz
        l_ph = (z_ser.imag / w) * 1e12
        q_ser = z_ser.imag / max(z_ser.real, 1e-9)
        q_sh = z_sh.imag / max(z_sh.real, 1e-9)
        curve.append({
            "f_ghz": round(f_hz / 1e9, 3),
            "L_pH": round(l_ph, 2),
            "Q_ser": round(q_ser, 2),
            "Q_sh": round(q_sh, 2),
            "R_ohm": round(z_ser.real, 3),
        })

    at_f0 = min(curve, key=lambda pt: abs(pt["f_ghz"] - f0_ghz)) if curve else {}
    srf = next((pt["f_ghz"] for pt in curve if pt["f_ghz"] > 5.0 and pt["L_pH"] <= 0.0), None)
    return {
        "file": name, "type": "S2P_SINGLE", "f0_ghz": f0_ghz,
        "at_f0": at_f0, "srf_ghz": srf or ">sweep_max", "n_points": len(curve),
        "curve": curve[::max(1, len(curve) // 60)],
    }


def _parse_s3p_text(txt: str, f0_ghz: float, name: str) -> Dict[str, Any]:
    f_unit = 1.0
    z0 = 50.0
    fmt = "RI"
    nums: List[float] = []
    for line in txt.splitlines():
        s = line.split("!")[0].strip()
        if not s:
            continue
        if s.startswith("#"):
            up = s.upper().split()
            if "GHZ" in up: f_unit = 1e9
            elif "MHZ" in up: f_unit = 1e6
            elif "KHZ" in up: f_unit = 1e3
            if "MA" in up: fmt = "MA"
            elif "DB" in up: fmt = "DB"
            if "R" in up:
                try: z0 = float(up[up.index("R") + 1])
                except Exception: pass
            continue
        for tok in s.split():
            try: nums.append(float(tok))
            except ValueError: pass

    def mk_c(v1: float, v2: float) -> complex:
        if fmt == "RI": return complex(v1, v2)
        if fmt == "MA": return cmath.rect(v1, math.radians(v2))
        return cmath.rect(10.0 ** (v1 / 20.0), math.radians(v2))

    curve = []
    n_pts = len(nums) // 19
    I3 = [[1.0 if r == c else 0.0 for c in range(3)] for r in range(3)]
    for idx in range(n_pts):
        row = nums[idx * 19:(idx + 1) * 19]
        f_hz = row[0] * f_unit
        if f_hz <= 0:
            continue
        S = [[mk_c(row[1 + 2 * (3 * r + c)], row[2 + 2 * (3 * r + c)]) for c in range(3)] for r in range(3)]
        IpS = [[I3[r][c] + S[r][c] for c in range(3)] for r in range(3)]
        ImS = [[I3[r][c] - S[r][c] for c in range(3)] for r in range(3)]
        inv_IpS = _inv3x3_safe(IpS)
        if inv_IpS is None:
            continue
        Y = _matmul3(ImS, inv_IpS)
        Y = [[Y[r][c] / z0 for c in range(3)] for r in range(3)]
        # Port 1 = IN (0), Port 2 = TAP (1), Port 3 = OUT (2)
        if abs(Y[2][2]) < 1e-18 or abs(Y[0][0]) < 1e-18 or abs(Y[1][1]) < 1e-18:
            continue
        yb1 = Y[0][0] - (Y[0][2] * Y[2][0]) / Y[2][2]
        yb2 = Y[2][2] - (Y[2][0] * Y[0][2]) / Y[0][0]
        yth = Y[0][0] - (Y[0][1] * Y[1][0]) / Y[1][1]
        if abs(yb1) < 1e-18 or abs(yb2) < 1e-18 or abs(yth) < 1e-18:
            continue
        zb1, zb2, zth = 1.0 / yb1, 1.0 / yb2, 1.0 / yth
        w = 2.0 * math.pi * f_hz
        l1 = (zb1.imag / w) * 1e12
        l2 = (zb2.imag / w) * 1e12
        ltot = (zth.imag / w) * 1e12
        m_ph = 0.5 * (ltot - l1 - l2)
        km = m_ph / math.sqrt(max(abs(l1 * l2), 1e-9))
        q1 = zb1.imag / max(zb1.real, 1e-9)
        q2 = zb2.imag / max(zb2.real, 1e-9)
        curve.append({
            "f_ghz": round(f_hz / 1e9, 3),
            "L1_pH": round(l1, 2), "L2_pH": round(l2, 2),
            "M_pH": round(m_ph, 2), "km": round(km, 4),
            "Q1": round(q1, 2), "Q2": round(q2, 2),
        })

    at_f0 = min(curve, key=lambda pt: abs(pt["f_ghz"] - f0_ghz)) if curve else {}
    return {
        "file": name, "type": "S3P_TCOIL", "f0_ghz": f0_ghz,
        "at_f0": at_f0, "n_points": len(curve),
        "curve": curve[::max(1, len(curve) // 60)],
    }


def cross_probe(state: Dict[str, Any], target_type: str, target_id: str) -> Dict[str, Any]:
    """
    Synchronized Schematic <-> Layout <-> PEX <-> EM <-> SHE <-> EMX cross-probe resolver.
    """
    if target_type == "net":
        net = next((n for n in state["critical_nets"] if target_id.lower() in n["net"].lower()), None)
        if not net:
            return {"found": False, "error": f"Net '{target_id}' not found"}
        delta_c = net["c_pex_est_ff"] - net["c_pre_ff"]
        est_bw_delta = (delta_c / 10.0) * net["bw_sens_ghz_per_10ff"]
        est_gd_delta = (delta_c / 10.0) * net["gd_sens_ps_per_10ff"]
        return {
            "found": True,
            "type": "net",
            "net": net["net"],
            "priority": net["priority"],
            "schematic_side": {
                "stage_link": net["stage_link"],
                "pins": net["schematic_pins"],
                "c_pre_placeholder_ff": net["c_pre_ff"],
                "i_dc_ma": net["i_dc_ma"],
                "i_rms_ma": net["i_rms_ma"],
            },
            "layout_side": {
                "route_layers": net["route_layers"],
                "route_pts": net["route_pts"],
                "cross_net_overlap_um2": net["overlap_um2"],
            },
            "pex_postsim_side": {
                "c_pex_ff": net["c_pex_est_ff"],
                "c_budget_ff": net["c_budget_ff"],
                "r_par_ohm": net["r_par_ohm"],
                "status": "PASS" if net["c_pex_est_ff"] <= net["c_budget_ff"] else "FAIL",
                "est_bw_delta_ghz": round(est_bw_delta, 2),
                "est_gd_delta_ps": round(est_gd_delta, 2),
                "ablation_commands": [
                    f"PRE vs FULL_POST vs C_ONLY vs R_ONLY vs NO_C_{net['net'].split('/')[0].strip()}"
                ],
            },
        }

    # Module cross-probe
    mod = next((m for m in state["modules"] if m["id"].lower() == target_id.lower()), None)
    if not mod:
        return {"found": False, "error": f"Module '{target_id}' not found"}
    cx = 0.5 * (mod["bbox"][0] + mod["bbox"][2])
    cy = 0.5 * (mod["bbox"][1] + mod["bbox"][3])
    nearby_inds = []
    for ind in state.get("inductors", []):
        d = math.hypot(ind["cx"] - cx, ind["cy"] - cy)
        if d <= 90.0:
            nearby_inds.append({"id": ind["id"], "cell": ind["cell"], "dist_um": round(d, 1), "L_pH": ind["L_pH"]})
    nearby_inds.sort(key=lambda x: x["dist_um"])
    return {
        "found": True,
        "type": "module",
        "module": mod,
        "nearby_inductors": nearby_inds,
        "em_summary": {
            "idc_max_ma": mod["idc_max_ma"],
            "em_design_ma": mod["em_design_ma"],
            "she_delta_t_c": mod["delta_t_she_c"],
            "soa_peak_v": max(mod["vds_peak_v"], mod["vgs_peak_v"]),
            "oxide_domain": mod["oxide_domain"],
        },
    }
