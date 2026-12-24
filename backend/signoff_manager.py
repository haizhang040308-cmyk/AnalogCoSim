#!/usr/bin/env python3
"""
signoff_manager.py — AnalogCoSim Unified Signoff Workspace & Pure-Python GDSII Reader.

Provides:
1. Pure-Python (stdlib-only) binary GDSII (.gds) stream parser -> Virtuoso 1:1
   multi-layer `oa_shapes` + `oa_labels` for instant browser rendering on ANY OS.
2. Clean, isolated per-cell Signoff Workspace organization on local/SSH server:
     <work_dir>/AnalogCoSim_Signoff/<CELL>/ (and backward-compatible CoLayout_Signoff/)
       ├── 01_gds/     (<CELL>.gds, oa_snapshot.json)
       ├── 02_drc/     (calibre_drc.runset, *.sum)
       ├── 03_lvs/     (calibre_lvs.runset, *.cdl, *.lvs.report)
       ├── 04_pex/     (starrc_cci.cmd, *.spf, starrc.log)
       └── manifest.json  (transparent invoked deck files + human edit/approval)
3. Real report parsers for Calibre DRC `.sum`, Calibre LVS `.lvs.report`, and
   Synopsys StarRC `.spf` (DSPF 1.3), linked directly to exact server file paths.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import math
import pathlib
import re
import shlex
import struct
import subprocess
import threading
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

from backend.pex_emx_co_inspector import parse_dspf_rcc_spatial
from backend.remote_connector import _build_ssh_base_cmd

SAFE_CELL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")
SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./:\-\s\\~]{1,320}$")

SIGNOFF_CACHE_DIR = pathlib.Path(__file__).resolve().parents[1] / "data" / "signoff_cache"
_SSH_SEM = threading.BoundedSemaphore(3)
_CACHE_LOCK = threading.Lock()
_MEM_CELLS_CACHE: Dict[str, Dict[str, Any]] = {}
_MEM_BUNDLE_CACHE: Dict[str, Dict[str, Any]] = {}


def clear_signoff_caches() -> None:
    """Clear in-memory signoff cell & bundle caches after background auto-sync updates symlinks."""
    with _CACHE_LOCK:
        _MEM_CELLS_CACHE.clear()
        _MEM_BUNDLE_CACHE.clear()


def _cache_slug(raw: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(raw or "").strip())
    return s[:96] or "default"


# =============================================================================
# 1. Pure-Python Binary GDSII Stream Parser (Zero External Dependencies)
# =============================================================================
def _gds_real8(b: bytes) -> float:
    """Decode 8-byte IBM System/360 floating point (GDSII 8-byte real)."""
    if len(b) != 8 or b == b"\x00" * 8:
        return 0.0
    sign = -1.0 if (b[0] & 0x80) else 1.0
    exp = (b[0] & 0x7F) - 64
    mant = int.from_bytes(b[1:8], "big") / float(1 << 56)
    return sign * mant * (16.0 ** exp)


def _transform_pt(x: float, y: float, ox: float, oy: float, reflect_x: bool, angle_deg: float, mag: float) -> Tuple[float, float]:
    px, py = x * mag, y * mag
    if reflect_x:
        py = -py
    if angle_deg:
        rad = math.radians(angle_deg)
        c, s = math.cos(rad), math.sin(rad)
        px, py = px * c - py * s, px * s + py * c
    return ox + px, oy + py


def parse_gds_bytes_to_colayout_state(
    data: bytes,
    active_pdk: Dict[str, Any],
    source_path: str = "",
    cell_override: str = "",
    max_shapes: int = 25000,
    oa_lib_hint: str = "",
) -> Dict[str, Any]:
    """
    Parse a real binary GDSII file directly into a CoLayout Virtuoso 1:1 multi-layer
    state dictionary (oa_shapes, oa_labels, modules, die_bbox, rf_core_bbox).
    """
    pos = 0
    n = len(data)
    dbu_to_um = 0.001  # default 1 nm = 0.001 um
    structs: Dict[str, Dict[str, Any]] = {}
    cur_struct: Optional[Dict[str, Any]] = None
    cur_el: Optional[Dict[str, Any]] = None

    while pos + 4 <= n:
        rec_len, rec_type, data_type = struct.unpack(">HBB", data[pos:pos + 4])
        if rec_len < 4 or pos + rec_len > n:
            break
        payload = data[pos + 4:pos + rec_len]
        pos += rec_len

        if rec_type == 0x03 and len(payload) >= 16:  # UNITS
            user_unit = _gds_real8(payload[0:8])
            meter_unit = _gds_real8(payload[8:16])
            if meter_unit > 0:
                dbu_to_um = meter_unit * 1e6
            elif user_unit > 0:
                dbu_to_um = user_unit
        elif rec_type == 0x05:  # BGNSTR
            cur_struct = {"name": "", "elems": [], "refs": []}
        elif rec_type == 0x06 and cur_struct is not None:  # STRNAME
            cur_struct["name"] = payload.rstrip(b"\x00").decode("ascii", errors="replace").strip()
            structs[cur_struct["name"]] = cur_struct
        elif rec_type == 0x07:  # ENDSTR
            cur_struct = None
        elif rec_type in (0x08, 0x09, 0x0A, 0x0B, 0x0C) and cur_struct is not None:
            # 08=BOUNDARY, 09=PATH, 0A=SREF, 0B=AREF, 0C=TEXT
            cur_el = {"kind": rec_type, "layer": 0, "dt": 0, "xy": [], "sname": "", "str": "",
                      "width": 0, "strans": 0, "angle": 0.0, "mag": 1.0, "cols": 1, "rows": 1}
        elif rec_type == 0x11 and cur_struct is not None and cur_el is not None:  # ENDEL
            if cur_el["kind"] in (0x0A, 0x0B):
                cur_struct["refs"].append(cur_el)
            else:
                cur_struct["elems"].append(cur_el)
            cur_el = None
        elif cur_el is not None:
            if rec_type == 0x0D and len(payload) >= 2:  # LAYER
                cur_el["layer"] = struct.unpack(">h", payload[:2])[0]
            elif rec_type in (0x0E, 0x16) and len(payload) >= 2:  # DATATYPE / TEXTTYPE
                cur_el["dt"] = struct.unpack(">h", payload[:2])[0]
            elif rec_type == 0x0F and len(payload) >= 4:  # WIDTH
                cur_el["width"] = abs(struct.unpack(">i", payload[:4])[0])
            elif rec_type == 0x10 and len(payload) >= 8:  # XY
                cnt = len(payload) // 4
                coords = struct.unpack(f">{cnt}i", payload[:cnt * 4])
                cur_el["xy"] = [(coords[i] * dbu_to_um, coords[i + 1] * dbu_to_um) for i in range(0, cnt - 1, 2)]
            elif rec_type == 0x12:  # SNAME
                cur_el["sname"] = payload.rstrip(b"\x00").decode("ascii", errors="replace").strip()
            elif rec_type == 0x13 and len(payload) >= 4:  # COLROW
                cur_el["cols"], cur_el["rows"] = struct.unpack(">hh", payload[:4])
            elif rec_type == 0x19:  # STRING
                cur_el["str"] = payload.rstrip(b"\x00").decode("ascii", errors="replace").strip()
            elif rec_type == 0x1A and len(payload) >= 2:  # STRANS
                cur_el["strans"] = struct.unpack(">H", payload[:2])[0]
            elif rec_type == 0x1B and len(payload) >= 8:  # MAG
                m = _gds_real8(payload[:8])
                if m > 0:
                    cur_el["mag"] = m
            elif rec_type == 0x1C and len(payload) >= 8:  # ANGLE
                cur_el["angle"] = _gds_real8(payload[:8])

    if not structs:
        raise ValueError("GDS 文件中未解析到任何有效 Cell 结构（请确认是合法二进制 GDSII 文件）")

    # Identify top cell (referenced by nobody, or explicit override)
    referenced = set()
    for st in structs.values():
        for rf in st["refs"]:
            referenced.add(rf["sname"])
    if cell_override and cell_override in structs:
        top_name = cell_override
    else:
        roots = [nm for nm in structs if nm not in referenced]
        top_name = roots[-1] if roots else list(structs.keys())[-1]

    # Build (layer, dt) -> PDK layer name resolver
    raw_map: Dict[str, str] = active_pdk.get("gds_layer_map") or {}
    exact_map: Dict[Tuple[int, int], str] = {}
    layer_only_map: Dict[int, str] = {}
    for k, lname in raw_map.items():
        if ":" in k:
            a, b = k.split(":", 1)
            try:
                li, di = int(a), int(b)
                exact_map[(li, di)] = lname
                if li not in layer_only_map:
                    layer_only_map[li] = lname
            except ValueError:
                pass

    def resolve_layer(lno: int, dt: int) -> str:
        if (lno, dt) in exact_map:
            return exact_map[(lno, dt)]
        if lno in layer_only_map and dt in (0, 40, 50, 55, 251, 254):
            return layer_only_map[lno]
        return f"L{lno}_{dt}"

    shapes: List[Dict[str, Any]] = []
    labels: List[Dict[str, Any]] = []
    top_instances: List[Dict[str, Any]] = []
    bbox = [1e12, 1e12, -1e12, -1e12]

    def expand_bb(x: float, y: float):
        if x < bbox[0]: bbox[0] = x
        if y < bbox[1]: bbox[1] = y
        if x > bbox[2]: bbox[2] = x
        if y > bbox[3]: bbox[3] = y

    def walk(sname: str, ox: float, oy: float, ref_x: bool, ang: float, mag: float, depth: int):
        if depth > 8 or len(shapes) >= max_shapes:
            return
        st = structs.get(sname)
        if not st:
            return
        for el in st["elems"]:
            if len(shapes) >= max_shapes:
                break
            xy = el["xy"]
            if not xy:
                continue
            lname = resolve_layer(el["layer"], el["dt"])
            if el["kind"] == 0x0C:  # TEXT
                if len(labels) < 600 and el["str"]:
                    tx, ty = _transform_pt(xy[0][0], xy[0][1], ox, oy, ref_x, ang, mag)
                    labels.append({"l": lname, "txt": el["str"], "xy": [round(tx, 3), round(ty, 3)], "d": depth})
                continue
            tpts = [_transform_pt(px, py, ox, oy, ref_x, ang, mag) for px, py in xy]
            for px, py in tpts:
                expand_bb(px, py)
            if el["kind"] == 0x09:  # PATH
                w_um = max(0.02, el["width"] * dbu_to_um * mag)
                shapes.append({
                    "l": lname, "t": "w", "d": depth, "n": "",
                    "w": round(w_um, 3),
                    "pts": [[round(p[0], 3), round(p[1], 3)] for p in tpts[:64]],
                })
            else:  # BOUNDARY
                xs = [p[0] for p in tpts]
                ys = [p[1] for p in tpts]
                # Check if axis-aligned rectangle (5 pts with closed ring)
                uniq = set((round(p[0], 4), round(p[1], 4)) for p in tpts)
                is_rect = len(uniq) <= 4 and len(set(round(x, 4) for x in xs)) <= 2 and len(set(round(y, 4) for y in ys)) <= 2
                if is_rect:
                    lu = lname.upper()
                    is_via = bool(re.match(r"^(V\d|VIA|RV\d|BV\d|EV\d|TTV\d|APV|CT$|CO$|CA$|M[2-9]_M[1-8]$|B1_M7$|B2_B1$|E1_B2$|E2_E1$|M4_E2$|M5_M4$)", lu))
                    shapes.append({
                        "l": lname, "t": "v" if is_via else "r", "d": depth, "n": "",
                        "b": [round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3)],
                    })
                else:
                    pts_clean = tpts[:-1] if len(tpts) > 3 and tpts[0] == tpts[-1] else tpts
                    shapes.append({
                        "l": lname, "t": "p", "d": depth, "n": "",
                        "pts": [[round(p[0], 3), round(p[1], 3)] for p in pts_clean[:64]],
                    })

        for rf in st["refs"]:
            if len(shapes) >= max_shapes:
                break
            child = rf["sname"]
            if "dummy" in child.lower():
                continue
            xy = rf["xy"]
            if not xy:
                continue
            rx = bool(rf["strans"] & 0x8000)
            c_ang = rf["angle"]
            c_mag = rf["mag"]
            if rf["kind"] == 0x0A:  # SREF
                cx, cy = _transform_pt(xy[0][0], xy[0][1], ox, oy, ref_x, ang, mag)
                n_ref = ref_x ^ rx
                n_ang = (ang - c_ang) if ref_x else (ang + c_ang)
                if depth == 0:
                    top_instances.append({"name": child, "xy": [round(cx, 3), round(cy, 3)]})
                walk(child, cx, cy, n_ref, n_ang, mag * c_mag, depth + 1)
            elif rf["kind"] == 0x0B and len(xy) >= 3:  # AREF
                cols = max(1, min(rf["cols"], 24))
                rows = max(1, min(rf["rows"], 24))
                p0, pcol, prow = xy[0], xy[1], xy[2]
                dx_c = (pcol[0] - p0[0]) / float(max(1, rf["cols"]))
                dy_c = (pcol[1] - p0[1]) / float(max(1, rf["cols"]))
                dx_r = (prow[0] - p0[0]) / float(max(1, rf["rows"]))
                dy_r = (prow[1] - p0[1]) / float(max(1, rf["rows"]))
                n_ref = ref_x ^ rx
                n_ang = (ang - c_ang) if ref_x else (ang + c_ang)
                for ic in range(cols):
                    for ir in range(rows):
                        if len(shapes) >= max_shapes:
                            break
                        lx = p0[0] + ic * dx_c + ir * dx_r
                        ly = p0[1] + ic * dy_c + ir * dy_r
                        cx, cy = _transform_pt(lx, ly, ox, oy, ref_x, ang, mag)
                        walk(child, cx, cy, n_ref, n_ang, mag * c_mag, depth + 1)

    walk(top_name, 0.0, 0.0, False, 0.0, 1.0, 0)
    if bbox[0] > bbox[2]:
        bbox = [0.0, 0.0, 50.0, 50.0]
    x1, y1, x2, y2 = [round(v, 3) for v in bbox]
    pad_x = max(1.0, (x2 - x1) * 0.12)
    pad_y = max(1.0, (y2 - y1) * 0.12)
    die_bb = [round(x1 - pad_x, 3), round(y1 - pad_y, 3), round(x2 + pad_x, 3), round(y2 + pad_y, 3)]

    pdk_id = active_pdk.get("pdk_id", "sky130_1p5m_open")
    layer_counts: Dict[str, int] = {}
    for s in shapes:
        layer_counts[s["l"]] = layer_counts.get(s["l"], 0) + 1

    resolved_lib = str(oa_lib_hint or "").strip()
    if not resolved_lib or not re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,63}$", resolved_lib):
        cand_parent = pathlib.PurePosixPath(str(source_path or "").replace("\\", "/")).parent.name
        if re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,63}$", cand_parent) and cand_parent.lower() not in ("gds", "01_gds", "colayout_signoff", "analogcosim_signoff"):
            resolved_lib = cand_parent
        else:
            resolved_lib = "DEMO_RF_LIB"

    return {
        "active_pdk_id": pdk_id,
        "loaded_from_oa": True,
        "loaded_from_gds": True,
        "oa_view_kind": "layout",
        "oa_lib": resolved_lib,
        "oa_cell": top_name,
        "oa_view": "gds",
        "paired_sch_view": "schematic_lvs",
        "gds_source_path": source_path,
        "oa_shapes": shapes,
        "oa_labels": labels,
        "oa_terminals": [{"name": lb["txt"], "dir": "inputOutput", "layer": lb["l"], "xy": lb["xy"]} for lb in labels[:120]],
        "gds_summary": {
            "top_cell": top_name,
            "struct_count": len(structs),
            "shape_count": len(shapes),
            "label_count": len(labels),
            "layer_counts": layer_counts,
            "bbox": [x1, y1, x2, y2],
            "source_path": source_path,
        },
        "project": {
            "name": f"[GDS 直读] {top_name}",
            "pdk": pdk_id,
            "metal_option": "GDS_LIVE",
            "oa_library": resolved_lib,
            "top_core": top_name,
            "top_chip": top_name,
            "lvs_view": "gds",
            "floorplan_plan": f"Direct GDSII Stream ({x2 - x1:.2f} × {y2 - y1:.2f} µm, {len(shapes)} shapes)",
            "die_bbox": die_bb,
            "rf_core_bbox": [x1, y1, x2, y2],
            "full_analog_core_bbox": [x1, y1, x2, y2],
            "gsgsg_pitch_um": 100.0,
            "fin_grid_um": 0.001,
            "chipb_height_um": round(y2 - y1, 3),
        },
        "islands": [{
            "id": "GDS_TOP_CELL",
            "name": f"GDS Top: {top_name}",
            "bbox": [x1, y1, x2, y2],
            "guard_ring": f"GDSII ({len(layer_counts)} layers)",
            "color": "#38bdf8",
        }],
        "modules": [{
            "id": top_name, "cell": top_name, "island": "GDS_TOP_CELL", "stage": "GDS_LOADED",
            "priority": "P0", "bbox": [x1, y1, x2, y2], "status": "FLOORPLAN_LOCKED",
            "agent_permission": "READ_ONLY", "human_approved": False, "requires_sub_dnw": False,
            "power_mw": 0.0, "idc_max_ma": 0.0, "em_design_ma": 0.0, "delta_t_she_c": 0.0,
            "vds_peak_v": 0.0, "vgs_peak_v": 0.0, "oxide_domain": "0.8V_LVT",
            "devices": [{"inst": f"{len(structs)} subcells", "model": f"{len(shapes)} real polygons/rects"}],
            "subcells": [ti["name"] for ti in top_instances[:20]],
            "notes": f"直接从真实 GDS 文件加载：{source_path}（{x2 - x1:.2f} × {y2 - y1:.2f} µm，{len(shapes)} 个几何体）",
        }],
        "inductors": [],
        "rcc_nodes": [],
        "rcc_couplings": [],
        "agent_proposals": [],
        "human_tasks": [],
        "schematic_crossprobe": {},
    }


# =============================================================================
# 2. Real Calibre LVS / DRC / StarRC SPF Report Parsers
# =============================================================================
def parse_calibre_lvs_report(text: str, file_path: str = "") -> Dict[str, Any]:
    """Parse authentic Calibre `.lvs.report` into structured summary + transparent file metadata."""
    verdict = "UNKNOWN"
    if re.search(r"#\s+CORRECT\s+#", text):
        verdict = "CORRECT"
    elif re.search(r"#\s+INCORRECT\s+#|NOT COMPARED", text):
        verdict = "INCORRECT"

    def _grab(lbl: str) -> str:
        m = re.search(rf"^{re.escape(lbl)}:\s*(.+)$", text, re.M)
        return m.group(1).strip() if m else ""

    # Device / Net / Port summary lines
    layout_nets = source_nets = layout_insts = source_insts = layout_ports = source_ports = ""
    m_port = re.search(r"Ports:\s+(\d+)\s+(\d+)", text)
    if m_port:
        layout_ports, source_ports = m_port.group(1), m_port.group(2)
    m_net = re.search(r"Nets:\s+(\d+)\s+(\d+)", text)
    if m_net:
        layout_nets, source_nets = m_net.group(1), m_net.group(2)
    m_inst = re.search(r"Instances:\s+(\d+)\s+(\d+)", text)
    if m_inst:
        layout_insts, source_insts = m_inst.group(1), m_inst.group(2)

    m_erc = re.search(r"TOTAL ERC Results\s*[:=]\s*(\d+)", text, re.I)
    erc_count = int(m_erc.group(1)) if m_erc else 0

    return {
        "verdict": verdict,
        "file_path": file_path or _grab("REPORT FILE NAME"),
        "layout_name": _grab("LAYOUT NAME"),
        "source_name": _grab("SOURCE NAME"),
        "rule_file": _grab("RULE FILE"),
        "creation_time": _grab("CREATION TIME"),
        "calibre_version": _grab("CALIBRE VERSION"),
        "ports": {"layout": layout_ports, "source": source_ports},
        "nets": {"layout": layout_nets, "source": source_nets},
        "instances": {"layout": layout_insts, "source": source_insts},
        "erc_count": erc_count,
        "raw_excerpt": "\n".join(text.splitlines()[:140]),
        "total_lines": len(text.splitlines()),
    }


def parse_calibre_drc_sum_full(text: str, file_path: str = "") -> Dict[str, Any]:
    """Parse authentic Calibre DRC/ANT `.sum` report with rule file metadata & density separation."""
    def _grab(lbl: str) -> str:
        m = re.search(rf"^{re.escape(lbl)}:\s*(.+)$", text, re.M)
        return m.group(1).strip() if m else ""

    violations: List[Dict[str, Any]] = []
    for line in text.splitlines():
        m = re.search(r"RULECHECK\s+(\S+)\s+.*TOTAL Result Count\s*=\s*(\d+)", line)
        if m:
            rule, cnt = m.group(1), int(m.group(2))
            if cnt > 0:
                is_dens = bool(re.search(r"(_D_|_DN_|DN_|DENS|DMY|OCCD|SLOTT|CHIPB|CORN_|NODMF|MD_R_1|DUMC|GT_A_4a|GT_R_13|GT_S_13|AA_S_13)", rule, re.I))
                violations.append({"rule": rule, "count": cnt, "is_density": is_dens})
    violations.sort(key=lambda x: (x["is_density"], -x["count"]))
    non_dens = [v for v in violations if not v["is_density"]]
    return {
        "verdict": "PASS" if len(non_dens) == 0 else "FAIL",
        "file_path": file_path,
        "rule_file": _grab("Rule File Pathname"),
        "rule_title": _grab("Rule File Title"),
        "layout_path": _grab("Layout Path(s)"),
        "primary_cell": _grab("Layout Primary Cell"),
        "exec_time": _grab("Execution Date/Time"),
        "calibre_version": _grab("Calibre Version"),
        "total_rules_failed": len(violations),
        "non_density_failed": len(non_dens),
        "density_failed": len(violations) - len(non_dens),
        "violations": violations[:100],
        "raw_excerpt": "\n".join(text.splitlines()[:120]),
        "total_lines": len(text.splitlines()),
    }


def parse_starrc_spf_full(text: str, file_path: str = "") -> Dict[str, Any]:
    """Parse real StarRC DSPF `.spf` header metadata + exact net/R/C statistics."""
    def _star(key: str) -> str:
        m = re.search(rf"^\*\|{key}\s+(.+)$", text, re.M)
        return m.group(1).strip().strip('"') if m else ""

    m_grd = re.search(r"TCAD_GRD_FILE\s+(\S+)", text)
    m_sub = re.search(r"^\.SUBCKT\s+(.+)$", text, re.M | re.I)
    parsed = parse_dspf_rcc_spatial(text, {"rcc_nodes": []})
    res_cnt = len(re.findall(r"^\s*R\S+\s+", text, re.M | re.I))
    cap_cnt = len(re.findall(r"^\s*C\S+\s+", text, re.M | re.I))
    return {
        "file_path": file_path,
        "design": _star("DESIGN"),
        "date": _star("DATE"),
        "program": _star("PROGRAM") or "StarRC",
        "version": _star("VERSION"),
        "tcad_grd_file": m_grd.group(1) if m_grd else "",
        "subckt_header": m_sub.group(1).strip() if m_sub else "",
        "net_count": parsed["net_count"],
        "res_count": res_cnt,
        "cap_count": cap_cnt,
        "top_nets": parsed["rcc_nodes"][:12],
        "rcc_parsed": parsed,
        "raw_excerpt": "\n".join(text.splitlines()[:110]),
        "total_lines": len(text.splitlines()),
        "size_kb": round(len(text.encode("utf-8", errors="ignore")) / 1024.0, 2),
    }


# =============================================================================
# 3. Organized Signoff Workspace Manager (Local & SSH)
# =============================================================================
def default_signoff_decks(
    active_pdk: Dict[str, Any],
    work_dir: str,
    cell_name: str,
    signoff_dir: str = "",
) -> Dict[str, Any]:
    """Return transparent default deck/file paths for DRC/ANT/LVS/StarRC PEX based on active PDK."""
    decks = dict(active_pdk.get("signoff_decks") or {})
    base = signoff_dir.rstrip("/") if signoff_dir else (work_dir.rstrip("/") + f"/AnalogCoSim_Signoff/{cell_name}")
    return {
        "signoff_root": base,
        "gds_file": f"{base}/01_gds/{cell_name}.gds",
        "drc_deck": decks.get("drc_deck", "<WORK_DIR>/Calibre/DRC/generic_rf_metal_stack.drc"),
        "ant_deck": decks.get("ant_deck", "<WORK_DIR>/Calibre/DRC/generic_rf_metal_stack.ant"),
        "lvs_deck": decks.get("lvs_deck", "<WORK_DIR>/Calibre/LVS/generic_pdk.lvs"),
        "cdl_netlist": f"{base}/03_lvs/{cell_name}.cdl",
        "starrc_nxtgrd": decks.get("starrc_nxtgrd", "<PDK_ROOT>/StarRC/generic_starrc_generic_rf_metal_stack_V1.20_REV1_0/NXTGRD/RCMAX_ccworst/GENERIC_1P13M_DV_3DM_Q1_3Q2_2B_2E_2TTMa_PAD_AL_RF_STACK_RCMAX_ccworst.nxtgrd"),
        "starrc_tran_map": decks.get("starrc_tran_map", "<PDK_ROOT>/StarRC/generic_starrc_generic_rf_metal_stack_V1.20_REV1_0/CCI_flow_for_CUI/CCIStarRC_GENERIC_generic_rf_metal_stack_tran.map"),
        "starrc_cell_map": decks.get("starrc_cell_map", "<PDK_ROOT>/StarRC/generic_starrc_generic_rf_metal_stack_V1.20_REV1_0/CCI_flow_for_CUI/CCIStarRC_GENERIC_generic_rf_metal_stack_cell.map"),
        "starrc_pin_file": decks.get("starrc_pin_file", "<PDK_ROOT>/StarRC/generic_starrc_generic_rf_metal_stack_V1.20_REV1_0/CCI_flow_for_CUI/CCIStarRC_GENERIC_generic_rf_metal_stack_device_pin_file"),
        "starrc_query_cmd": decks.get("starrc_query_cmd", "<PDK_ROOT>/StarRC/generic_starrc_generic_rf_metal_stack_V1.20_REV1_0/CCI_flow_for_CUI/query_cmd"),
        "pex_corner": decks.get("pex_corner", "RCMAX_ccworst"),
        "metal_option": active_pdk.get("metal_option", "1P5M (Open SKY130)"),
    }


def _run_remote_or_local_py(
    srv: Dict[str, Any],
    py_code: str,
    timeout_s: int = 45,
    retries: int = 1,
) -> Dict[str, Any]:
    """
    Execute a read/organize Python snippet on the active SSH or LOCAL server.
    Uses a concurrency gate (_SSH_SEM), zlib+base64 stdout compression (~9-10x smaller
    wire payload for multi-MB .spf/.summary bundles), and automatic retry on cold-SSH
    handshake stalls or transient campus/VPN packet drops.
    """
    if srv.get("mode") == "SSH":
        inner_b64 = base64.b64encode(py_code.encode("utf-8")).decode("ascii")
        wrapper = (
            "import base64,contextlib,io,sys,zlib;"
            f"code=base64.b64decode('{inner_b64}').decode('utf-8');"
            "buf=io.StringIO();"
            "ns={};\n"
            "with contextlib.redirect_stdout(buf): exec(code, ns)\n"
            "raw=buf.getvalue().strip().encode('utf-8');"
            "sys.stdout.write('Z64:'+base64.b64encode(zlib.compress(raw,6)).decode('ascii'))"
        )
        wb64 = base64.b64encode(wrapper.encode("utf-8")).decode("ascii")
        cmd = f"python3 -c \"import base64; exec(base64.b64decode('{wb64}').decode('utf-8'))\""
        last_err: Optional[Exception] = None
        for attempt in range(max(1, retries + 1)):
            try:
                with _SSH_SEM:
                    proc = subprocess.run(
                        _build_ssh_base_cmd(srv, timeout_s=15) + [cmd],
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                    )
                if proc.returncode != 0:
                    msg = (proc.stderr or proc.stdout or "SSH signoff query failed").strip()[:400]
                    if proc.returncode == 255 and attempt < retries:
                        last_err = RuntimeError(msg)
                        time.sleep(0.6 * (attempt + 1))
                        continue
                    raise RuntimeError(msg)
                out = proc.stdout.strip()
                if "Z64:" in out:
                    zpart = out.split("Z64:", 1)[1].strip()
                    decoded = zlib.decompress(base64.b64decode(zpart)).decode("utf-8")
                    return json.loads(decoded)
                return json.loads(out)
            except subprocess.TimeoutExpired as exc:
                last_err = RuntimeError(f"SSH 签核查询超时 ({timeout_s}s)，服务器连接繁忙")
                if attempt < retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                raise last_err from exc
            except Exception as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                raise
        raise last_err or RuntimeError("SSH signoff query failed")

    # Local mode
    ns: Dict[str, Any] = {}
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(py_code, ns)
    return json.loads(buf.getvalue().strip())


def _resolve_signoff_workdir(srv: Dict[str, Any], work_dir: str = "") -> str:
    wd = (work_dir or srv.get("work_dir") or ".").rstrip("/")
    return wd


def list_signoff_cells(
    srv: Dict[str, Any],
    active_pdk: Dict[str, Any],
    work_dir: str = "",
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """List organized signoff cell folders inside <work_dir>/CoLayout_Signoff/ with local instant cache."""
    wd = _resolve_signoff_workdir(srv, work_dir)
    srv_id = _cache_slug(srv.get("id") or srv.get("host") or "local")
    wd_hash = hashlib.sha1(wd.encode("utf-8")).hexdigest()[:10]
    ckey = f"{srv_id}__{wd_hash}"
    cells_cache_dir = SIGNOFF_CACHE_DIR / "cells"
    cells_cache_dir.mkdir(parents=True, exist_ok=True)
    disk_file = cells_cache_dir / f"{ckey}.json"

    if not force_refresh:
        with _CACHE_LOCK:
            if ckey in _MEM_CELLS_CACHE:
                cached = dict(_MEM_CELLS_CACHE[ckey])
                cached["default_decks_template"] = default_signoff_decks(active_pdk, wd, "<CELL_NAME>")
                cached["from_cache"] = True
                return cached
        if disk_file.is_file():
            try:
                cached = json.loads(disk_file.read_text(encoding="utf-8"))
                if cached.get("ok") and isinstance(cached.get("cells"), list):
                    with _CACHE_LOCK:
                        _MEM_CELLS_CACHE[ckey] = cached
                    out = dict(cached)
                    out["default_decks_template"] = default_signoff_decks(active_pdk, wd, "<CELL_NAME>")
                    out["from_cache"] = True
                    return out
            except Exception:
                pass

    code = f"""
import json, os, pathlib
wd = pathlib.Path({wd!r})
cands = [wd / "AnalogCoSim_Signoff", wd.parent / "AnalogCoSim_Signoff", wd / "CoLayout_Signoff", wd.parent / "CoLayout_Signoff"]
root = next((p for p in cands if p.is_dir()), cands[0])
cells = []
if root.is_dir():
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith('.'):
            continue
        has_std = (d / "manifest.json").is_file() or any((d / s).is_dir() for s in ("01_gds", "02_drc", "03_lvs", "04_pex"))
        if not has_std:
            continue
        def _pick(sub, exts):
            sd = d / sub
            if not sd.is_dir(): return []
            out = []
            files = [f for f in sd.iterdir() if f.is_file() and any(f.name.lower().endswith(e) for e in exts)]
            clow = d.name.lower()
            files.sort(key=lambda p: (0 if p.name.lower().startswith(clow + ".") else 1, -p.stat().st_mtime, p.name))
            for f in files:
                st = f.stat()
                out.append({{"name": f.name, "path": str(f), "size_kb": round(st.st_size/1024.0, 2)}})
            return out
        mf = d / "manifest.json"
        manifest = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {{}}
        g_l = _pick("01_gds", [".gds", ".gds2", ".gdsii"])
        d_l = _pick("02_drc", [".summary", ".sum", ".rpt", ".drc"])
        l_l = _pick("03_lvs", [".lvs.report", ".report", ".rpt", ".cdl"])
        p_l = _pick("04_pex", [".spf", ".dspf", ".spef", ".cmd"])
        completeness = int(bool(g_l)) + int(bool(d_l)) + int(bool(l_l)) + int(bool(p_l))
        cells.append({{
            "cell": d.name,
            "dir": str(d),
            "gds_files": g_l,
            "drc_files": d_l,
            "lvs_files": l_l,
            "pex_files": p_l,
            "completeness": completeness,
            "manifest": manifest,
        }})
cells.sort(key=lambda c: (0 if c["cell"] == "TIA_1A_N" else 1, -c.get("completeness", 0), c["cell"]))
print(json.dumps({{"ok": True, "signoff_root": str(root), "exists": root.is_dir(), "cells": cells}}, ensure_ascii=False))
"""
    try:
        res = _run_remote_or_local_py(srv, code, timeout_s=35, retries=1)
        res["synced_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _CACHE_LOCK:
            _MEM_CELLS_CACHE[ckey] = dict(res)
        try:
            disk_file.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        out = dict(res)
        out["default_decks_template"] = default_signoff_decks(active_pdk, wd, "<CELL_NAME>")
        out["from_cache"] = False
        return out
    except Exception as exc:
        if disk_file.is_file():
            try:
                cached = json.loads(disk_file.read_text(encoding="utf-8"))
                cached["default_decks_template"] = default_signoff_decks(active_pdk, wd, "<CELL_NAME>")
                cached["from_cache"] = True
                cached["cached_fallback"] = True
                cached["ssh_warning"] = str(exc)
                return cached
            except Exception:
                pass
        raise


def load_signoff_cell_bundle(
    srv: Dict[str, Any],
    active_pdk: Dict[str, Any],
    cell_name: str,
    work_dir: str = "",
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Read real DRC .sum, LVS .lvs.report, StarRC .spf, and manifest.json for a cell with instant local cache."""
    if not SAFE_CELL_RE.match(cell_name):
        raise ValueError(f"Invalid cell name: {cell_name!r}")
    wd = _resolve_signoff_workdir(srv, work_dir)
    srv_id = _cache_slug(srv.get("id") or srv.get("host") or "local")
    wd_hash = hashlib.sha1(wd.encode("utf-8")).hexdigest()[:10]
    bkey = f"{srv_id}__{wd_hash}__{_cache_slug(cell_name)}"
    bundles_dir = SIGNOFF_CACHE_DIR / "bundles"
    spf_cache_dir = SIGNOFF_CACHE_DIR / "spf"
    bundles_dir.mkdir(parents=True, exist_ok=True)
    spf_cache_dir.mkdir(parents=True, exist_ok=True)
    bundle_file = bundles_dir / f"{bkey}.json"

    if not force_refresh:
        with _CACHE_LOCK:
            if bkey in _MEM_BUNDLE_CACHE:
                out = dict(_MEM_BUNDLE_CACHE[bkey])
                out["from_cache"] = True
                return out
        if bundle_file.is_file():
            try:
                cached = json.loads(bundle_file.read_text(encoding="utf-8"))
                if cached.get("ok") and cached.get("cell") == cell_name:
                    with _CACHE_LOCK:
                        _MEM_BUNDLE_CACHE[bkey] = cached
                    out = dict(cached)
                    out["from_cache"] = True
                    return out
            except Exception:
                pass

    code = f"""
import json, pathlib
wd = pathlib.Path({wd!r})
cell_name = {cell_name!r}
clow = cell_name.lower()
roots = [wd / "AnalogCoSim_Signoff" / cell_name, wd.parent / "AnalogCoSim_Signoff" / cell_name, wd / "CoLayout_Signoff" / cell_name, wd.parent / "CoLayout_Signoff" / cell_name]
cdir = next((p for p in roots if p.is_dir()), roots[0])

def _rank_files(sd, exts, prefer_substr="", skip_substr=""):
    if not sd.is_dir(): return []
    seen = set()
    cands = []
    for f in sd.iterdir():
        if not f.is_file(): continue
        nl = f.name.lower()
        if skip_substr and skip_substr in nl: continue
        ext_idx = next((i for i, e in enumerate(exts) if nl.endswith(e)), -1)
        if ext_idx < 0 or f in seen: continue
        seen.add(f)
        exact_cell = 0 if (nl.startswith(clow + ".") or nl == clow) else 1
        pref_hit = 0 if (not prefer_substr or prefer_substr in nl) else 1
        cands.append((pref_hit, -f.stat().st_mtime, exact_cell, ext_idx, f.name, f))
    cands.sort(key=lambda t: t[:5])
    return [t[5] for t in cands]

def _read_first(sub, exts, max_bytes=450000, prefer_substr="", skip_substr=""):
    cands = _rank_files(cdir / sub, exts, prefer_substr=prefer_substr, skip_substr=skip_substr)
    if cands:
        f = cands[0]
        return str(f), f.read_bytes()[:max_bytes].decode("utf-8", errors="replace")
    return None, ""

def _first_path(sub, exts):
    cands = _rank_files(cdir / sub, exts)
    return str(cands[0]) if cands else ""

gds_p = _first_path("01_gds", [".gds", ".gds2", ".gdsii"])
cdl_p = _first_path("03_lvs", [".cdl", ".sp", ".cir", ".net"])
drc_p, drc_txt = _read_first("02_drc", [".summary", ".sum", ".rpt"], max_bytes=1200000, prefer_substr=".drc.", skip_substr=".ant.")
lvs_p, lvs_txt = _read_first("03_lvs", [".lvs.report", ".report", ".rpt"], max_bytes=800000, skip_substr=".short.")
spf_cands = _rank_files(cdir / "04_pex", [".spf", ".dspf"], prefer_substr="rcmax")
spf_p = str(spf_cands[0]) if spf_cands else ""
spf_meta = None
if spf_p:
    import re as _re
    sp_f = pathlib.Path(spf_p)
    st_sp = sp_f.stat()
    size_kb = round(st_sp.st_size / 1024.0, 2)
    design = date_s = prog_s = ver_s = tcad_grd = sub_hdr = ""
    net_cnt = res_cnt = cap_cnt = tot_lines = 0
    cctsmod0_cnt = cctsmod1_cnt = spf_cpre_cnt = 0
    excerpt = []
    with sp_f.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            tot_lines += 1
            if tot_lines <= 110:
                excerpt.append(line.rstrip("\\r\\n"))
            if tot_lines <= 80:
                if not design and line.startswith("*|DESIGN"):
                    design = line.split(None, 1)[1].strip().strip('"') if len(line.split(None, 1)) > 1 else ""
                elif not date_s and line.startswith("*|DATE"):
                    date_s = line.split(None, 1)[1].strip().strip('"') if len(line.split(None, 1)) > 1 else ""
                elif not prog_s and line.startswith("*|PROGRAM"):
                    prog_s = line.split(None, 1)[1].strip().strip('"') if len(line.split(None, 1)) > 1 else ""
                elif not ver_s and line.startswith("*|VERSION"):
                    ver_s = line.split(None, 1)[1].strip().strip('"') if len(line.split(None, 1)) > 1 else ""
                elif not tcad_grd and "TCAD_GRD_FILE" in line:
                    m_g = _re.search(r"TCAD_GRD_FILE\\s+(\\S+)", line)
                    if m_g: tcad_grd = m_g.group(1)
                elif not sub_hdr and line.upper().startswith(".SUBCKT "):
                    sub_hdr = line[8:].strip()
            if "cctsmod=0" in line:
                cctsmod0_cnt += 1
            elif "cctsmod=1" in line:
                cctsmod1_cnt += 1
            if ("C_PRE_" in line or "_ADD" in line) and not line.lstrip().startswith("*"):
                spf_cpre_cnt += 1
            ls = line.lstrip()
            if not ls:
                continue
            c0 = ls[0]
            if ls.startswith("*|NET "):
                net_cnt += 1
            elif c0 in ("R", "r") and not ls.startswith("*"):
                res_cnt += 1
            elif c0 in ("C", "c") and not ls.startswith("*"):
                cap_cnt += 1
    cdl_cpre_cnt = 0
    if cdl_p and pathlib.Path(cdl_p).is_file():
        cdl_raw = pathlib.Path(cdl_p).read_text(encoding="utf-8", errors="replace")
        cdl_cpre_cnt = len(_re.findall(r"(?i)C_PRE_|R_\\S*_ADD", cdl_raw))
    spf_meta = {{
        "file_path": spf_p, "design": design, "date": date_s, "program": prog_s or "StarRC",
        "version": ver_s, "tcad_grd_file": tcad_grd, "subckt_header": sub_hdr,
        "net_count": net_cnt, "res_count": res_cnt, "cap_count": cap_cnt,
        "lpe0_audit": {{
            "cdl_cpre": cdl_cpre_cnt, "spf_cpre": spf_cpre_cnt,
            "cctsmod0": cctsmod0_cnt, "cctsmod1": cctsmod1_cnt,
            "zero_double_count_ok": (cdl_cpre_cnt == 0 and spf_cpre_cnt == 0 and cctsmod1_cnt == 0),
        }},
        "top_nets": [], "raw_excerpt": "\\n".join(excerpt),
        "total_lines": tot_lines, "size_kb": size_kb,
    }}
mf = cdir / "manifest.json"
manifest = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {{}}
inv_check = dict({default_signoff_decks(active_pdk, wd, cell_name)!r})
inv_check["signoff_root"] = str(cdir)
inv_check.update(manifest.get("invoked_files") or {{}})
if gds_p: inv_check["gds_file"] = gds_p
if cdl_p: inv_check["cdl_netlist"] = cdl_p
exists_map = {{k: (bool(v) and pathlib.Path(str(v)).exists()) for k, v in inv_check.items() if isinstance(v, str) and v.startswith("/")}}
print(json.dumps({{
    "ok": True, "cell": cell_name, "dir": str(cdir),
    "gds_path": gds_p, "cdl_path": cdl_p,
    "drc_path": drc_p or "", "drc_text": drc_txt,
    "lvs_path": lvs_p or "", "lvs_text": lvs_txt,
    "spf_path": spf_p, "spf_meta": spf_meta,
    "manifest": manifest, "file_exists": exists_map,
}}, ensure_ascii=False))
"""
    try:
        raw = _run_remote_or_local_py(srv, code, timeout_s=45, retries=1)
    except Exception as exc:
        if bundle_file.is_file():
            try:
                cached = json.loads(bundle_file.read_text(encoding="utf-8"))
                cached["from_cache"] = True
                cached["cached_fallback"] = True
                cached["ssh_warning"] = str(exc)
                return cached
            except Exception:
                pass
        raise

    if raw.get("spf_text") and raw.get("spf_path"):
        spf_bname = pathlib.PurePosixPath(raw["spf_path"]).name
        try:
            (spf_cache_dir / _cache_slug(spf_bname)).write_text(raw["spf_text"], encoding="utf-8")
        except Exception:
            pass

    base_wd = str(pathlib.PurePosixPath(raw["dir"]).parent.parent) if raw.get("dir") else wd
    defaults = default_signoff_decks(active_pdk, base_wd, cell_name, signoff_dir=raw.get("dir", ""))
    manifest = raw.get("manifest") or {}
    invoked = dict(defaults)
    invoked.update(manifest.get("invoked_files") or {})
    if raw.get("gds_path"):
        invoked["gds_file"] = raw["gds_path"]
    if raw.get("cdl_path"):
        invoked["cdl_netlist"] = raw["cdl_path"]

    drc_parsed = parse_calibre_drc_sum_full(raw["drc_text"], raw["drc_path"]) if raw.get("drc_text") else None
    lvs_parsed = parse_calibre_lvs_report(raw["lvs_text"], raw["lvs_path"]) if raw.get("lvs_text") else None
    spf_parsed = raw.get("spf_meta") or (parse_starrc_spf_full(raw["spf_text"], raw["spf_path"]) if raw.get("spf_text") else None)

    # Auto-sync actual rule files & PEX corner discovered inside the real reports!
    # Skip overwriting formal PDK decks with temporary wrapper scripts under .tmp_*
    has_manual_approval = (manifest.get("approval") or {}).get("status") in ("APPROVED", "MODIFIED_APPROVED")
    if drc_parsed and drc_parsed.get("rule_file"):
        invoked["drc_deck_actual"] = drc_parsed["rule_file"]
        if not has_manual_approval and "/.tmp" not in drc_parsed["rule_file"]:
            invoked["drc_deck"] = drc_parsed["rule_file"]
    if lvs_parsed and lvs_parsed.get("rule_file"):
        invoked["lvs_deck_actual"] = lvs_parsed["rule_file"]
        if not has_manual_approval and "/.tmp" not in lvs_parsed["rule_file"]:
            invoked["lvs_deck"] = lvs_parsed["rule_file"]
    if spf_parsed and spf_parsed.get("tcad_grd_file"):
        grd_actual = spf_parsed["tcad_grd_file"]
        invoked["starrc_nxtgrd_actual"] = grd_actual
        if not has_manual_approval:
            invoked["starrc_nxtgrd"] = grd_actual
            grd_low = grd_actual.lower()
            if "rcmax_ccworst" in grd_low:
                invoked["pex_corner"] = "RCMAX_ccworst"
            elif "rcmax_cworst" in grd_low:
                invoked["pex_corner"] = "RCMAX_cworst"
            elif "rcmax" in grd_low:
                invoked["pex_corner"] = "RCMAX"
            elif "cmax" in grd_low:
                invoked["pex_corner"] = "CMAX"
            elif "rcmin" in grd_low:
                invoked["pex_corner"] = "RCMIN"
            elif "cmin" in grd_low:
                invoked["pex_corner"] = "CMIN"
            elif "typical" in grd_low:
                invoked["pex_corner"] = "TYPICAL"

    result = {
        "ok": True,
        "cell": cell_name,
        "signoff_dir": raw["dir"],
        "gds_path": raw.get("gds_path", ""),
        "invoked_files": invoked,
        "file_exists": raw.get("file_exists", {}),
        "approval": manifest.get("approval") or {
            "status": "PENDING_REVIEW",
            "approved_by": "",
            "approved_at": "",
            "human_notes": "请核对上方实际调用的 DRC / LVS / StarRC 文件路径；支持人工修改后点击批准。",
        },
        "drc": drc_parsed,
        "lvs": lvs_parsed,
        "spf": {k: v for k, v in spf_parsed.items() if k != "rcc_parsed"} if spf_parsed else None,
        "spf_rcc_parsed": spf_parsed.get("rcc_parsed") if spf_parsed else None,
        "synced_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "from_cache": False,
    }
    with _CACHE_LOCK:
        _MEM_BUNDLE_CACHE[bkey] = dict(result)
    try:
        bundle_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return result


def save_signoff_manifest_approval(
    srv: Dict[str, Any],
    cell_name: str,
    invoked_files: Dict[str, Any],
    approval_status: str,
    human_notes: str = "",
    work_dir: str = "",
) -> Dict[str, Any]:
    """Save human-edited invoked deck paths & approval decision into <CELL>/manifest.json."""
    if not SAFE_CELL_RE.match(cell_name):
        raise ValueError(f"Invalid cell name: {cell_name!r}")
    wd = _resolve_signoff_workdir(srv, work_dir)
    clean_inv = {}
    for k, v in (invoked_files or {}).items():
        sv = str(v or "").strip()
        if sv and not SAFE_PATH_RE.match(sv):
            raise ValueError(f"Unsafe path in {k}: {sv!r}")
        clean_inv[str(k)] = sv
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    manifest_obj = {
        "cell": cell_name,
        "updated_at": ts,
        "invoked_files": clean_inv,
        "approval": {
            "status": approval_status if approval_status in ("APPROVED", "MODIFIED_APPROVED", "REJECTED", "PENDING_REVIEW") else "APPROVED",
            "approved_by": "Human Reviewer",
            "approved_at": ts,
            "human_notes": str(human_notes or "").strip()[:400],
        },
    }
    code = f"""
import json, pathlib
wd = pathlib.Path({wd!r})
cell_name = {cell_name!r}
roots = [wd / "AnalogCoSim_Signoff" / cell_name, wd.parent / "AnalogCoSim_Signoff" / cell_name, wd / "CoLayout_Signoff" / cell_name, wd.parent / "CoLayout_Signoff" / cell_name]
cdir = next((p for p in roots if p.is_dir()), roots[0])
for sub in ("01_gds", "02_drc", "03_lvs", "04_pex"):
    (cdir / sub).mkdir(parents=True, exist_ok=True)
mf = cdir / "manifest.json"
old = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {{}}
new_m = {json.dumps(manifest_obj, ensure_ascii=False)}
old.update(new_m)
mf.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
exists_map = {{k: (bool(v) and pathlib.Path(str(v)).exists()) for k, v in new_m["invoked_files"].items() if isinstance(v, str) and v.startswith("/")}}
print(json.dumps({{"ok": True, "manifest_path": str(mf), "manifest": old, "file_exists": exists_map}}, ensure_ascii=False))
"""
    res = _run_remote_or_local_py(srv, code, timeout_s=30, retries=1)
    # Immediately update any cached bundle for this cell so subsequent UI reloads match 100%!
    srv_id = _cache_slug(srv.get("id") or srv.get("host") or "local")
    wd_hash = hashlib.sha1(wd.encode("utf-8")).hexdigest()[:10]
    bkey = f"{srv_id}__{wd_hash}__{_cache_slug(cell_name)}"
    bundle_file = SIGNOFF_CACHE_DIR / "bundles" / f"{bkey}.json"
    with _CACHE_LOCK:
        _MEM_CELLS_CACHE.clear()
        if bkey in _MEM_BUNDLE_CACHE:
            _MEM_BUNDLE_CACHE[bkey]["invoked_files"].update(clean_inv)
            _MEM_BUNDLE_CACHE[bkey]["approval"] = manifest_obj["approval"]
            _MEM_BUNDLE_CACHE[bkey]["file_exists"] = res.get("file_exists", {})
            try:
                bundle_file.write_text(json.dumps(_MEM_BUNDLE_CACHE[bkey], ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        elif bundle_file.is_file():
            try:
                bundle_file.unlink()
            except Exception:
                pass
    return res


def fetch_gds_from_server(
    srv: Dict[str, Any],
    gds_path: str,
    max_mb: float = 20.0,
    force_refresh: bool = False,
) -> bytes:
    """Safely read raw binary `.gds` bytes from local mirror cache or SSH server (zlib-compressed)."""
    gp = str(gds_path or "").strip()
    if not SAFE_PATH_RE.match(gp) or ".." in gp or not gp.lower().endswith((".gds", ".gds2", ".gdsii")):
        raise ValueError(f"Invalid GDS path: {gp!r}")
    max_bytes = int(max_mb * 1024 * 1024)
    gds_cache_dir = SIGNOFF_CACHE_DIR / "gds"
    gds_cache_dir.mkdir(parents=True, exist_ok=True)
    ph = hashlib.sha1(gp.encode("utf-8")).hexdigest()[:10]
    bname = _cache_slug(pathlib.PurePosixPath(gp).name)
    mirror_paths = [gds_cache_dir / f"{ph}__{bname}", gds_cache_dir / bname]

    if srv.get("mode") == "SSH":
        if not force_refresh:
            for mp in mirror_paths:
                if mp.is_file() and 0 < mp.stat().st_size <= max_bytes:
                    return mp.read_bytes()
        cmd = (
            "python3 -c \"import base64,pathlib,sys,zlib; "
            f"p=pathlib.Path({gp!r}); d=p.read_bytes(); "
            f"sys.exit('GDS too large') if len(d)>{max_bytes} else "
            "print('Z64:'+base64.b64encode(zlib.compress(d,6)).decode('ascii'))\""
        )
        with _SSH_SEM:
            proc = subprocess.run(
                _build_ssh_base_cmd(srv, timeout_s=15) + [cmd],
                capture_output=True,
                text=True,
                timeout=45,
            )
        if proc.returncode != 0:
            for mp in mirror_paths:
                if mp.is_file():
                    return mp.read_bytes()
            raise RuntimeError((proc.stderr or proc.stdout or "Failed to fetch GDS").strip()[:300])
        out = proc.stdout.strip()
        raw = zlib.decompress(base64.b64decode(out.split("Z64:", 1)[1].strip())) if "Z64:" in out else base64.b64decode(out)
        try:
            mirror_paths[0].write_bytes(raw)
            mirror_paths[1].write_bytes(raw)
        except Exception:
            pass
        return raw

    p = pathlib.Path(gp)
    if not p.is_file():
        for mp in mirror_paths:
            if mp.is_file():
                return mp.read_bytes()
        raise FileNotFoundError(f"GDS file not found: {gp}")
    d = p.read_bytes()
    if len(d) > max_bytes:
        raise ValueError(f"GDS exceeds {max_mb} MB direct-render limit")
    return d


def get_cached_spf_text(spf_path: str) -> Optional[str]:
    """Return locally cached StarRC .spf text if already synced during bundle inspection."""
    bname = _cache_slug(pathlib.PurePosixPath(str(spf_path or "")).name)
    fp = SIGNOFF_CACHE_DIR / "spf" / bname
    if fp.is_file() and fp.stat().st_size > 0:
        try:
            return fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None
    return None


def synthesize_cdl_to_schematic_state(
    cdl_text: str,
    cell_name: str,
    lib_name: str = "DEMO_RF_LIB",
    pdk_id: str = "sky130_1p5m_open",
) -> Dict[str, Any]:
    """
    Synthesize a clean, publication-grade Analog Canvas schematic state from a
    SPICE / CDL `.SUBCKT` netlist (e.g. `ESD_40fF.cdl`) when a standalone GDS/Signoff
    cell has no OA `schematic` view. Supports Diodes (dual-rail ESD clamps), R/C/L,
    MOSFETs, and subcircuit blocks with 1:1 net/instance cross-probing.
    """
    lines_joined: List[str] = []
    for raw in cdl_text.splitlines():
        s = raw.strip()
        if not s or s.startswith("*"):
            continue
        if s.startswith("+") and lines_joined:
            lines_joined[-1] += " " + s[1:].strip()
        else:
            lines_joined.append(s)

    ports: List[str] = []
    devs: List[Dict[str, Any]] = []
    in_target = False
    has_subckt = any(l.upper().startswith(".SUBCKT ") for l in lines_joined)

    for ln in lines_joined:
        up = ln.upper()
        if up.startswith(".SUBCKT "):
            toks = ln.split()
            sname = toks[1] if len(toks) > 1 else ""
            if sname.lower() == cell_name.lower() or not ports:
                in_target = True
                ports = [t for t in toks[2:] if "=" not in t]
                devs = []
            else:
                in_target = False
            continue
        if up.startswith(".ENDS"):
            if in_target and devs:
                break
            in_target = False
            continue
        if has_subckt and not in_target:
            continue
        if ln.startswith("."):
            continue
        toks = ln.split()
        if len(toks) < 3:
            continue
        inst_name = toks[0]
        params = [t for t in toks[1:] if "=" in t]
        plain = [t for t in toks[1:] if "=" not in t]
        if len(plain) < 2:
            continue
        model = plain[-1]
        nets = plain[:-1]
        p0 = inst_name[0].upper()
        ml = model.lower()
        if p0 == "D" or "dio" in ml:
            kind = "DIO"
        elif p0 == "R" or ml.startswith("r"):
            kind = "RES"
        elif p0 == "C" or "mom" in ml or "mim" in ml:
            kind = "CAP"
        elif p0 == "L" or "ind" in ml:
            kind = "IND"
        elif p0 == "M" or any(ml.startswith(k) for k in ("n", "p", "mn", "mp")):
            kind = "PMOS" if ml.startswith("p") or "pmos" in ml else "NMOS"
        else:
            kind = "SUBCKT"
        sz = " ".join(params[:3])
        devs.append({
            "name": inst_name,
            "cell": model,
            "kind": kind,
            "nets": nets,
            "size": sz,
        })

    if not devs and not ports:
        raise ValueError(f"CDL 网表中未解析到有效子电路: {cell_name}")

    def _is_vdd(n: str) -> bool:
        u = n.upper()
        return any(k in u for k in ("VDD", "VCC", "VPWR"))

    def _is_vss(n: str) -> bool:
        u = n.upper()
        return u in ("0", "GND", "VSS", "AVSS", "DVSS", "SUB") or "VSS" in u or "GND" in u

    all_nets: List[str] = list(dict.fromkeys(ports + [n for d in devs for n in d["nets"]]))
    vdd_net = next((n for n in all_nets if _is_vdd(n)), "VDD")
    vss_net = next((n for n in all_nets if _is_vss(n)), "VSS")
    sig_nets = [n for n in all_nets if n not in (vdd_net, vss_net)]
    if not sig_nets:
        sig_nets = [n for n in ports if n not in (vdd_net, vss_net)] or ["SIG"]

    y_top, y_mid, y_bot = 6.0, 3.0, 0.0
    col_step = 4.2
    x_left = 1.0
    sig_x: Dict[str, float] = {sn: round(x_left + 2.4 + idx * col_step, 3) for idx, sn in enumerate(sig_nets)}
    x_right = round(x_left + 2.4 + max(0, len(sig_nets) - 1) * col_step + 2.4, 3)

    shapes: List[Dict[str, Any]] = [
        {"l": "wire", "t": "w", "d": 0, "n": vdd_net, "w": 0.04, "pts": [[x_left, y_top], [x_right, y_top]]},
        {"l": "wire", "t": "w", "d": 0, "n": vss_net, "w": 0.04, "pts": [[x_left, y_bot], [x_right, y_bot]]},
    ]
    terminals: List[Dict[str, Any]] = []
    if vdd_net in all_nets:
        terminals.append({"name": vdd_net, "dir": "inputOutput", "layer": "", "xy": [x_left, y_top]})
    if vss_net in all_nets:
        terminals.append({"name": vss_net, "dir": "inputOutput", "layer": "", "xy": [x_left, y_bot]})

    labels: List[Dict[str, Any]] = []
    oa_instances: List[Dict[str, Any]] = []

    def _make_vert_diode_sym(cx: float, y_anode: float, y_cathode: float) -> List[Dict[str, Any]]:
        ym = 0.5 * (y_anode + y_cathode)
        dir_s = 1.0 if y_cathode >= y_anode else -1.0
        h_tri = 0.34 * dir_s
        y_base = round(ym - h_tri, 4)
        y_tip = round(ym + h_tri, 4)
        hw = 0.30
        return [
            {"t": "l", "pts": [[cx, round(y_anode, 4)], [cx, y_base]]},
            {"t": "p", "pts": [[round(cx - hw, 4), y_base], [round(cx + hw, 4), y_base], [cx, y_tip]]},
            {"t": "l", "pts": [[round(cx - hw * 1.12, 4), y_tip], [round(cx + hw * 1.12, 4), y_tip]]},
            {"t": "l", "pts": [[cx, y_tip], [cx, round(y_cathode, 4)]]},
        ]

    # Place signal ports & horizontal tap stubs cleanly (left side for odd/first, right side for second/even differential!)
    for idx, sn in enumerate(sig_nets):
        sx = sig_x[sn]
        if len(sig_nets) == 2 and idx == 1:
            px = x_right
        elif idx == 0:
            px = x_left
        else:
            px = sx
        if abs(px - sx) > 0.05:
            shapes.append({"l": "wire", "t": "w", "d": 0, "n": sn, "w": 0.0375, "pts": [[px, y_mid], [sx, y_mid]]})
        terminals.append({"name": sn, "dir": "inputOutput", "layer": "", "xy": [px, y_mid]})
        labels.append({"l": "wire", "txt": sn, "xy": [sx, round(y_mid + 0.12, 3)], "d": 0})

    slot_used: Dict[Tuple[str, str], int] = {}
    for idx, dv in enumerate(devs):
        nets = dv["nets"]
        n1 = nets[0]
        n2 = nets[1] if len(nets) > 1 else vss_net
        sig_hit = next((n for n in nets if n in sig_x), sig_nets[idx % len(sig_nets)])
        base_x = sig_x[sig_hit]

        is_upper = (_is_vdd(n1) or _is_vdd(n2)) and not (_is_vss(n1) or _is_vss(n2))
        is_lower = (_is_vss(n1) or _is_vss(n2)) and not (_is_vdd(n1) or _is_vdd(n2))
        band = "UP" if is_upper else ("DN" if is_lower else "MID")
        k_slot = (sig_hit, band)
        off_i = slot_used.get(k_slot, 0)
        slot_used[k_slot] = off_i + 1
        cx = round(base_x + off_i * 1.25, 3)

        if is_upper:
            ya_pos, yb_pos = (y_top, y_mid) if _is_vdd(n1) else (y_mid, y_top)
            y_lo, y_hi = y_mid + 0.55, y_top - 0.55
            p1_y = y_hi if ya_pos > yb_pos else y_lo
            p2_y = y_lo if ya_pos > yb_pos else y_hi
            shapes.append({"l": "wire", "t": "w", "d": 0, "n": vdd_net, "w": 0.03, "pts": [[cx, y_hi], [cx, y_top]]})
            shapes.append({"l": "wire", "t": "w", "d": 0, "n": sig_hit, "w": 0.03, "pts": [[cx, y_mid], [cx, y_lo]]})
            if abs(cx - base_x) > 0.05:
                shapes.append({"l": "wire", "t": "w", "d": 0, "n": sig_hit, "w": 0.03, "pts": [[base_x, y_mid], [cx, y_mid]]})
        elif is_lower:
            ya_pos, yb_pos = (y_bot, y_mid) if _is_vss(n1) else (y_mid, y_bot)
            y_lo, y_hi = y_bot + 0.55, y_mid - 0.55
            p1_y = y_lo if ya_pos < yb_pos else y_hi
            p2_y = y_hi if ya_pos < yb_pos else y_lo
            shapes.append({"l": "wire", "t": "w", "d": 0, "n": vss_net, "w": 0.03, "pts": [[cx, y_bot], [cx, y_lo]]})
            shapes.append({"l": "wire", "t": "w", "d": 0, "n": sig_hit, "w": 0.03, "pts": [[cx, y_hi], [cx, y_mid]]})
            if abs(cx - base_x) > 0.05:
                shapes.append({"l": "wire", "t": "w", "d": 0, "n": sig_hit, "w": 0.03, "pts": [[base_x, y_mid], [cx, y_mid]]})
        else:
            p1_y, p2_y = y_mid - 0.8, y_mid + 0.8
            y_lo, y_hi = p1_y, p2_y

        sym = _make_vert_diode_sym(cx, p1_y, p2_y) if dv["kind"] == "DIO" else []
        bbb = [round(cx - 0.36, 4), round(min(p1_y, p2_y), 4), round(cx + 0.36, 4), round(max(p1_y, p2_y), 4)]
        oa_instances.append({
            "name": dv["name"],
            "lib": "nda_foundry_pdk",
            "cell": dv["cell"],
            "view": "symbol",
            "orient": "R0",
            "kind": dv["kind"],
            "size": dv["size"],
            "has_sch": False,
            "sch_view": "",
            "has_lay": False,
            "bbox": bbb,
            "body_bbox": bbb,
            "conns": [
                {"p": "PLUS", "n": n1, "x": cx, "y": round(p1_y, 4)},
                {"p": "MINUS", "n": n2, "x": cx, "y": round(p2_y, 4)},
            ],
            "sym": sym,
        })

    oa_obj = {
        "ok": True,
        "lib": lib_name,
        "cell": cell_name,
        "view": "cdl_schematic",
        "view_kind": "schematic",
        "bbox": [0.0, -0.6, round(x_right + 1.0, 3), 6.6],
        "source": "CDL_SYNTHESIZED",
    }
    state = {
        "active_pdk_id": pdk_id,
        "loaded_from_oa": True,
        "oa_view_kind": "schematic",
        "oa_lib": lib_name,
        "oa_cell": cell_name,
        "oa_view": "cdl_schematic",
        "paired_sch_view": "cdl_schematic",
        "paired_lay_view": "gds",
        "oa_instances": oa_instances,
        "oa_shapes": shapes,
        "oa_labels": labels,
        "oa_terminals": terminals,
        "project": {
            "name": f"[CDL 原理图] {cell_name}",
            "pdk": pdk_id,
            "oa_library": lib_name,
            "top_core": cell_name,
            "top_chip": cell_name,
            "die_bbox": [0.0, -0.6, round(x_right + 1.0, 3), 6.6],
            "rf_core_bbox": [0.0, -0.6, round(x_right + 1.0, 3), 6.6],
        },
        "islands": [],
        "modules": [],
        "inductors": [],
        "rcc_nodes": [],
        "rcc_couplings": [],
        "agent_proposals": [],
        "agent_tasks": [],
    }
    return {"ok": True, "state": state, "oa": oa_obj}


def load_signoff_cdl_schematic(
    srv: Dict[str, Any],
    cell_name: str,
    lib_name: str = "DEMO_RF_LIB",
    pdk_id: str = "sky130_1p5m_open",
    work_dir: str = "",
) -> Optional[Dict[str, Any]]:
    """Try reading `<work_dir>/CoLayout_Signoff/<cell_name>/03_lvs/*.cdl` and synthesizing an Analog Canvas schematic."""
    if not SAFE_CELL_RE.match(cell_name):
        return None
    wd = _resolve_signoff_workdir(srv, work_dir)
    code = f"""
import json, pathlib
wd = pathlib.Path({wd!r})
cn = {cell_name!r}
clow = cn.lower()
roots = [wd / "AnalogCoSim_Signoff" / cn / "03_lvs", wd.parent / "AnalogCoSim_Signoff" / cn / "03_lvs", wd / "CoLayout_Signoff" / cn / "03_lvs", wd.parent / "CoLayout_Signoff" / cn / "03_lvs"]
sd = next((p for p in roots if p.is_dir()), None)
txt = ""
fp = ""
if sd:
    cands = [f for f in sd.iterdir() if f.is_file() and f.name.lower().endswith((".cdl", ".sp", ".cir", ".net"))]
    cands.sort(key=lambda p: (0 if p.name.lower().startswith(clow + ".") else 1, -p.stat().st_mtime, p.name))
    if cands:
        fp = str(cands[0])
        txt = cands[0].read_bytes()[:400000].decode("utf-8", errors="replace")
print(json.dumps({{"ok": bool(txt), "path": fp, "cdl": txt}}, ensure_ascii=False))
"""
    try:
        res = _run_remote_or_local_py(srv, code, timeout_s=20, retries=1)
        if res.get("ok") and res.get("cdl"):
            return synthesize_cdl_to_schematic_state(res["cdl"], cell_name, lib_name=lib_name, pdk_id=pdk_id)
    except Exception:
        return None
    return None


# =============================================================================
# 4. Two-Phase Workspace Auto-Scan & Selective Real-File Inspection
#    Phase 1: Fast metadata-only scan (user chooses which files to load/check)
#    Phase 2: Read & audit ONLY user-checked files (DRC/LVS+ERC/SPF/EMX/GDS)
# =============================================================================
def scan_signoff_candidates(
    srv: Dict[str, Any],
    cell_filter: str = "",
    work_dir: str = "",
    max_depth: int = 5,
    max_per_kind: int = 25,
) -> Dict[str, Any]:
    """Fast read-only scan of work_dir for recent GDS/DRC/LVS+ERC/SPF/EMX files (metadata only)."""
    wd = _resolve_signoff_workdir(srv, work_dir)
    cf = re.sub(r"[^A-Za-z0-9_.\-\s]", "", str(cell_filter or "").strip())[:80]
    depth = max(1, min(7, int(max_depth)))
    cap = max(5, min(60, int(max_per_kind)))

    code = f"""
import datetime, json, os, pathlib

wd = pathlib.Path({wd!r})
cf = {cf.lower()!r}.strip()
max_depth = {depth}
cap = {cap}
skip_dirs = {{
    ".git", "simulation", "old_versions", "lib_prune_backup", "rram_backup",
    "__pycache__", "node_modules", ".ahdlSimDB", "psf", "svdb", "star",
    "maestro", "test_states", "schematic", "schematic_lvs", "symbol", "layout", "extracted",
}}
prio_tokens = ("signoff", "sparam", "pex", "drc", "lvs", "emx", "gds", "starrc", "calibre", "win_lay")
buckets = {{"gds": [], "drc": [], "lvs": [], "spf": [], "snp": []}}

def classify(name_low):
    if name_low.endswith((".gds", ".gds2", ".gdsii")):
        return "gds"
    if name_low in ("lvs.report", "lvs.rep", "erc.rep", "erc.sum", "erc.report") or name_low.endswith((".lvs.report", ".lvs.rep", ".erc.sum", ".erc.report", ".erc.rep")):
        return "lvs"
    if name_low == "drc.summary" or name_low.endswith((".drc.summary", ".drc.rep", ".sum")):
        return "drc"
    if name_low.endswith((".spf", ".dspf")):
        return "spf"
    if name_low.endswith((".s2p", ".s3p", ".s4p")):
        return "snp"
    return ""

scanned = 0
if wd.is_dir():
    base_parts = len(wd.parts)
    for root, dirs, files in os.walk(str(wd)):
        cur = pathlib.Path(root)
        rel_depth = len(cur.parts) - base_parts
        if rel_depth >= max_depth:
            dirs[:] = []
        else:
            filtered = [
                d for d in dirs
                if d not in skip_dirs and not d.startswith(".") and "backup" not in d.lower()
            ]
            filtered.sort(key=lambda d: (0 if any(t in d.lower() for t in prio_tokens) else 1, d.lower()))
            dirs[:] = filtered
        for fn in files:
            scanned += 1
            if scanned > 60000:
                break
            kind = classify(fn.lower())
            if not kind:
                continue
            fp = cur / fn
            try:
                rel = fp.relative_to(wd).as_posix()
            except Exception:
                rel = fn
            if cf and (cf not in fn.lower()) and (cf not in rel.lower()):
                continue
            try:
                st = fp.stat()
                if st.st_size <= 0:
                    continue
                mtime = float(st.st_mtime)
                buckets[kind].append({{
                    "kind": kind,
                    "path": str(fp),
                    "rel_path": rel,
                    "name": fn,
                    "size_kb": round(st.st_size / 1024.0, 2),
                    "mtime": mtime,
                    "mtime_str": datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
                }})
            except Exception:
                continue
        if scanned > 60000:
            break

for k in buckets:
    buckets[k].sort(key=lambda x: (-x["mtime"], x["name"]))
    buckets[k] = buckets[k][:cap]

total = sum(len(v) for v in buckets.values())
print(json.dumps({{
    "ok": True,
    "work_dir": str(wd),
    "cell_filter": {cf!r},
    "scanned_files": scanned,
    "total_found": total,
    "candidates": buckets,
}}, ensure_ascii=False))
"""
    return _run_remote_or_local_py(srv, code, timeout_s=30, retries=1)


def inspect_selected_signoff_files(
    srv: Dict[str, Any],
    selections: List[Dict[str, Any]],
    work_dir: str = "",
) -> Dict[str, Any]:
    """Read and run real parsers ONLY on user-checked signoff files inside work_dir."""
    from backend.bus_supervisor import _parse_touchstone_max_sv, classify_erc_findings

    if not isinstance(selections, list) or not selections:
        raise ValueError("请先至少勾选 1 个文件再执行检查")
    if len(selections) > 16:
        raise ValueError("单次最多勾选 16 个文件执行检查")

    wd = _resolve_signoff_workdir(srv, work_dir)
    wd_norm = wd.replace("\\", "/").rstrip("/") + "/"
    cleaned: List[Dict[str, str]] = []
    for item in selections:
        kind = str((item or {}).get("kind", "")).strip().lower()
        fp = str((item or {}).get("path", "")).strip()
        if kind not in ("gds", "drc", "lvs", "spf", "snp"):
            raise ValueError(f"Unsupported artifact kind: {kind!r}")
        if not fp or ".." in fp or re.search(r"[\x00-\x1f;&|`$<>]", fp):
            raise ValueError(f"Unsafe file path rejected: {fp!r}")
        fp_norm = fp.replace("\\", "/")
        if srv.get("mode") == "SSH":
            if not SAFE_PATH_RE.match(fp):
                raise ValueError(f"Unsafe remote file path rejected: {fp!r}")
            if not fp_norm.startswith(wd_norm):
                raise PermissionError(f"File path outside server work_dir ({wd}): {fp}")
        else:
            wd_res = pathlib.Path(wd).resolve()
            fp_res = pathlib.Path(fp).resolve()
            try:
                fp_res.relative_to(wd_res)
            except ValueError as exc:
                raise PermissionError(f"File path outside local work_dir ({wd_res}): {fp}") from exc
            fp = str(fp_res)
        cleaned.append({"kind": kind, "path": fp})

    code = f"""
import datetime, json, pathlib

items = {cleaned!r}
out = []
for it in items:
    p = pathlib.Path(it["path"])
    rec = {{"kind": it["kind"], "path": it["path"], "name": p.name, "exists": p.is_file(), "size_kb": 0.0, "mtime_str": "", "text": ""}}
    if p.is_file():
        st = p.stat()
        rec["size_kb"] = round(st.st_size / 1024.0, 2)
        rec["mtime_str"] = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        if it["kind"] != "gds":
            rec["text"] = p.read_bytes()[:450000].decode("utf-8", errors="replace")
    out.append(rec)
print(json.dumps({{"ok": True, "files": out}}, ensure_ascii=False))
"""
    raw_res = _run_remote_or_local_py(srv, code, timeout_s=45, retries=1)
    results: List[Dict[str, Any]] = []
    counts = {"pass": 0, "warn": 0, "fail": 0}

    for f in raw_res.get("files") or []:
        kind = f["kind"]
        fp = f["path"]
        name = f["name"]
        if not f.get("exists"):
            counts["fail"] += 1
            results.append({
                "kind": kind,
                "path": fp,
                "name": name,
                "verdict": "FAIL",
                "headline": "文件不存在或已被移走",
                "details": {},
            })
            continue

        txt = f.get("text") or ""
        if kind == "drc":
            parsed = parse_calibre_drc_sum_full(txt, fp)
            ok = parsed["non_density_failed"] == 0
            verdict = "PASS" if ok else "FAIL"
            counts["pass" if ok else "fail"] += 1
            results.append({
                "kind": "drc",
                "path": fp,
                "name": name,
                "size_kb": f["size_kb"],
                "mtime_str": f["mtime_str"],
                "verdict": verdict,
                "headline": (
                    f"非密度硬违例 = 0（密度/Dummy 项 {parsed['density_failed']}）"
                    if ok
                    else f"检出 {parsed['non_density_failed']} 条非密度 DRC 硬违例（密度项 {parsed['density_failed']}）"
                ),
                "details": {
                    "non_density_failed": parsed["non_density_failed"],
                    "density_failed": parsed["density_failed"],
                    "rule_file": parsed["rule_file"],
                    "violations": parsed["violations"][:15],
                    "raw_excerpt": parsed["raw_excerpt"],
                },
            })
        elif kind == "lvs":
            parsed = parse_calibre_lvs_report(txt, fp)
            erc = classify_erc_findings(txt)
            lvs_ok = parsed["verdict"] == "CORRECT"
            erc_haz = int(erc.get("real_hazard_count", 0))
            if lvs_ok and erc_haz == 0:
                verdict = "PASS"
                counts["pass"] += 1
            elif parsed["verdict"] == "UNKNOWN" and erc_haz == 0:
                verdict = "WARN"
                counts["warn"] += 1
            else:
                verdict = "FAIL"
                counts["fail"] += 1
            results.append({
                "kind": "lvs",
                "path": fp,
                "name": name,
                "size_kb": f["size_kb"],
                "mtime_str": f["mtime_str"],
                "verdict": verdict,
                "headline": (
                    f"LVS={parsed['verdict']} · 真实 ERC 隐患={erc_haz}（可豁免/Dummy={erc.get('waivable_count', 0)}）"
                ),
                "details": {
                    "lvs_verdict": parsed["verdict"],
                    "ports": parsed["ports"],
                    "nets": parsed["nets"],
                    "instances": parsed["instances"],
                    "erc_total": parsed["erc_count"],
                    "erc_real_hazards": erc.get("real_hazards", []),
                    "erc_waivable_count": erc.get("waivable_count", 0),
                    "rule_file": parsed["rule_file"],
                    "raw_excerpt": parsed["raw_excerpt"],
                },
            })
        elif kind == "spf":
            parsed = parse_starrc_spf_full(txt, fp)
            grd = parsed.get("tcad_grd_file") or "未标明 Corner"
            is_rcw = bool(re.search(r"rcmax|rc_worst|ccworst", grd + " " + name, re.I))
            verdict = "PASS" if (parsed["net_count"] > 0 and is_rcw) else ("WARN" if parsed["net_count"] > 0 else "FAIL")
            counts["pass" if verdict == "PASS" else ("warn" if verdict == "WARN" else "fail")] += 1
            results.append({
                "kind": "spf",
                "path": fp,
                "name": name,
                "size_kb": f["size_kb"],
                "mtime_str": f["mtime_str"],
                "verdict": verdict,
                "headline": (
                    f"Nets={parsed['net_count']} · R={parsed['res_count']} · C={parsed['cap_count']} · Corner={grd}"
                ),
                "details": {
                    "design": parsed["design"],
                    "tcad_grd_file": grd,
                    "net_count": parsed["net_count"],
                    "res_count": parsed["res_count"],
                    "cap_count": parsed["cap_count"],
                    "top_nets": parsed["top_nets"][:8],
                    "raw_excerpt": parsed["raw_excerpt"],
                },
            })
        elif kind == "snp":
            ts = _parse_touchstone_max_sv(txt)
            pv = int(ts.get("passive_violations", 0))
            rec_err = float(ts.get("max_reciprocity_err", 0.0))
            pts = int(ts.get("num_freq_points", 0))
            if pts < 2 or pv > 0:
                verdict = "FAIL"
                counts["fail"] += 1
            elif rec_err > 0.02:
                verdict = "WARN"
                counts["warn"] += 1
            else:
                verdict = "PASS"
                counts["pass"] += 1
            corner_hint = (
                "RCMAX" if re.search(r"rcmax|rcw|rc_worst|ccworst", name + " " + txt[:600], re.I)
                else ("TYPICAL" if re.search(r"typ", name + " " + txt[:600], re.I) else "未标明角")
            )
            headline = (
                f"{ts['n_ports']}-Port · {pts} 频点 ({ts['f_min_ghz']}–{ts['f_max_ghz']} GHz) · "
                f"max|σ|={ts['max_sv_bound']} · 无源性违例={pv} · 互易误差={rec_err} · {corner_hint}"
            )
            results.append({
                "kind": "snp",
                "path": fp,
                "name": name,
                "size_kb": f["size_kb"],
                "mtime_str": f["mtime_str"],
                "verdict": verdict,
                "headline": headline,
                "details": {
                    "metrics": ts,
                    "corner_hint": corner_hint,
                    "raw_excerpt": "\n".join(txt.splitlines()[:60]),
                },
            })
        elif kind == "gds":
            counts["pass"] += 1
            results.append({
                "kind": "gds",
                "path": fp,
                "name": name,
                "size_kb": f["size_kb"],
                "mtime_str": f["mtime_str"],
                "verdict": "PASS",
                "headline": f"二进制 GDS 就绪（{f['size_kb']} KB），可点按钮直接 1:1 装载到版图画布",
                "details": {},
            })

    overall = "FAIL" if counts["fail"] > 0 else ("WARN" if counts["warn"] > 0 else "PASS")
    return {
        "ok": True,
        "work_dir": wd,
        "checked_count": len(results),
        "overall_verdict": overall,
        "summary_counts": counts,
        "results": results,
    }


# =============================================================================
# 5. Auto-Discover & Classify All 7 Invoked Signoff Decks + Non-Destructive
#    Archive Organizer (01_gds / 02_drc / 03_lvs / 04_pex via symlink or copy)
# =============================================================================
def auto_discover_signoff_decks(
    srv: Dict[str, Any],
    active_pdk: Dict[str, Any],
    cell_name: str = "",
    work_dir: str = "",
    search_roots: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Auto-search work_dir + PDK roots (via cds.lib & /home/Libs) and classify candidates
    into all 7 signoff invocation slots:
      gds_file, drc_deck, ant_deck, lvs_deck, cdl_netlist, starrc_nxtgrd, starrc_tran_map
    Strictly avoids .tmp_* wrappers and prefers RCMAX_ccworst for StarRC .nxtgrd!
    """
    wd = _resolve_signoff_workdir(srv, work_dir)
    cn = re.sub(r"[^A-Za-z0-9_.\-]", "", str(cell_name or "").strip())[:80]
    pdk_id = str((active_pdk or {}).get("pdk_id", "")).lower()
    node_nm = str((active_pdk or {}).get("node_nm", "")).strip()
    metal_opt = str((active_pdk or {}).get("metal_option", "")).lower()
    extra_roots = [str(r).strip() for r in (search_roots or []) if str(r).strip()]

    code = f"""
import json, os, pathlib, re

wd = pathlib.Path({wd!r})
cn = {cn!r}
clow = cn.lower()
node_nm = {node_nm!r}
metal_opt = {metal_opt!r}
extra_roots = {extra_roots!r}

roots = [str(wd)]
for r in extra_roots:
    if r not in roots:
        roots.append(r)

# Discover foundry PDK roots from work_dir/cds.lib and common system PDK dirs
cds = wd / "cds.lib"
if cds.is_file():
    for line in cds.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r'^\\s*DEFINE\\s+(\\S+)\\s+(\\S+)', line)
        if m:
            p = pathlib.Path(os.path.expandvars(m.group(2)))
            if not p.is_absolute():
                p = (wd / p).resolve()
            if p.is_dir() and any(k in m.group(1).lower() for k in ("sky130", "tsmc", "gf", "umc", "hh", "pdk", "tech", "cmos", "soi", "finfet", "sky")):
                if str(p.parent) not in roots:
                    roots.append(str(p.parent))

for common in ("/home/Libs", "/opt/pdk", "/eda/pdk", "/pdk"):
    if pathlib.Path(common).is_dir() and common not in roots:
        roots.append(common)

skip_dirs = {{
    ".git", "simulation", "EMX_work", "old_versions", "lib_prune_backup", "rram_backup",
    "__pycache__", "node_modules", ".ahdlSimDB", "maestro", "test_states",
    "schematic", "schematic_lvs", "symbol", "layout", "extracted",
}}
prio_dirs = ("signoff", "calibre", "drc", "lvs", "pex", "starrc", "nxtgrd", "cci", "sky130", "tsmc", "gf", "pdk")

cands = {{
    "gds_file": [],
    "drc_deck": [],
    "ant_deck": [],
    "lvs_deck": [],
    "cdl_netlist": [],
    "starrc_nxtgrd": [],
    "starrc_tran_map": [],
}}
seen_paths = set()

for idx_r, r in enumerate(roots):
    base = pathlib.Path(r)
    if not base.is_dir():
        continue
    is_wd = (idx_r == 0)
    max_depth = 5 if is_wd else 6
    base_parts = len(base.parts)
    visited = 0
    for root, dirs, files in os.walk(str(base)):
        cur = pathlib.Path(root)
        depth = len(cur.parts) - base_parts
        if depth >= max_depth:
            dirs[:] = []
        else:
            filt = [
                d for d in dirs
                if d not in skip_dirs and not d.startswith(".") and "backup" not in d.lower()
            ]
            filt.sort(key=lambda d: (0 if any(t in d.lower() for t in prio_dirs) else 1, d.lower()))
            dirs[:] = filt
        for fn in files:
            visited += 1
            if visited > 45000:
                break
            low = fn.lower()
            fp = str(cur / fn)
            if fp in seen_paths:
                continue
            slot = ""
            if is_wd and low.endswith((".gds", ".gds2", ".gdsii")):
                slot = "gds_file"
            elif is_wd and low.endswith((".cdl", ".sp", ".cir")):
                if not low.endswith(("_lay.sp", ".raw.sp")):
                    slot = "cdl_netlist"
            elif low.endswith(".drc"):
                slot = "drc_deck"
            elif low.endswith(".ant"):
                slot = "ant_deck"
            elif low.endswith(".lvs"):
                slot = "lvs_deck"
            elif low.endswith(".nxtgrd"):
                slot = "starrc_nxtgrd"
            elif low.endswith("_tran.map") or low.endswith("tran.map") or (low.endswith(".map") and "starrc" in fp.lower()):
                slot = "starrc_tran_map"
            if not slot:
                continue
            try:
                st = os.stat(fp)
                if st.st_size <= 0:
                    continue
                seen_paths.add(fp)
                cands[slot].append((fp, float(st.st_mtime)))
            except Exception:
                continue
        if visited > 45000:
            break

metal_toks = [t for t in ("top_coil", "alt_stack", "1p13m", "1p9m", "pad_al", "rf_stack") if t in metal_opt]
node_re = re.compile(r"(?<![0-9])" + re.escape(node_nm) + r"(?:nm|sfe|hpc|hkc|hk|soi|cmos)", re.I) if node_nm else None

def rank_cell_file(item):
    fp, mt = item
    nl = pathlib.Path(fp).name.lower()
    fl = fp.lower()
    cell_hit = 0 if (clow and clow in nl) else (1 if (clow and clow in fl) else 2)
    signoff_hit = 0 if ("signoff" in fl) else 1
    return (cell_hit, signoff_hit, -mt, nl)

def rank_deck(item, slot):
    fp, mt = item
    fl = fp.lower()
    nl = pathlib.Path(fp).name.lower()
    in_wd = 0 if fl.startswith(str(wd).lower()) else 1
    node_hit = 0 if (node_re and node_re.search(fl)) else 1
    metal_hit = 0 if (not metal_toks or any(t in fl for t in metal_toks)) else 1
    corner_rank = 0
    if slot == "starrc_nxtgrd":
        if "rcmax_ccworst" in fl: corner_rank = 0
        elif "rcmax_cworst" in fl: corner_rank = 1
        elif "rcmax" in fl: corner_rank = 2
        elif "cmax" in fl: corner_rank = 3
        elif "typical" in fl: corner_rank = 4
        elif "rcmin" in fl: corner_rank = 5
        elif "cmin" in fl: corner_rank = 6
        else: corner_rank = 7
        return (node_hit, corner_rank, metal_hit, in_wd, nl)
    return (node_hit, metal_hit, in_wd, -mt, nl)

out_cands = {{}}
recommended = {{}}
for slot in ("gds_file", "cdl_netlist"):
    ranked = sorted(cands[slot], key=rank_cell_file)[:12]
    out_cands[slot] = [x[0] for x in ranked]
    recommended[slot] = out_cands[slot][0] if out_cands[slot] else ""

for slot in ("drc_deck", "ant_deck", "lvs_deck", "starrc_nxtgrd", "starrc_tran_map"):
    ranked = sorted(cands[slot], key=lambda it: rank_deck(it, slot))[:12]
    out_cands[slot] = [x[0] for x in ranked]
    recommended[slot] = out_cands[slot][0] if out_cands[slot] else ""

# Prefer tran.map inside the same StarRC release root as the chosen .nxtgrd
best_grd = recommended.get("starrc_nxtgrd", "")
if best_grd and out_cands["starrc_tran_map"]:
    grd_root = str(pathlib.Path(best_grd).parent.parent.parent)
    for mp in out_cands["starrc_tran_map"]:
        if mp.startswith(grd_root):
            recommended["starrc_tran_map"] = mp
            break

grd_low = best_grd.lower()
pex_corner = (
    "RCMAX_ccworst" if "rcmax_ccworst" in grd_low
    else ("RCMAX_cworst" if "rcmax_cworst" in grd_low
          else ("RCMAX" if "rcmax" in grd_low
                else ("CMAX" if "cmax" in grd_low
                      else ("TYPICAL" if "typical" in grd_low
                            else ("RCMIN" if "rcmin" in grd_low
                                  else ("CMIN" if "cmin" in grd_low else "RCMAX_ccworst"))))))
)
exists_map = {{k: (bool(v) and pathlib.Path(v).is_file()) for k, v in recommended.items()}}
print(json.dumps({{
    "ok": True,
    "work_dir": str(wd),
    "cell": cn,
    "scanned_roots": roots,
    "recommended": recommended,
    "pex_corner": pex_corner,
    "candidates": out_cands,
    "file_exists": exists_map,
}}, ensure_ascii=False))
"""
    return _run_remote_or_local_py(srv, code, timeout_s=35, retries=1)


def organize_signoff_files(
    srv: Dict[str, Any],
    cell_name: str,
    files: List[Dict[str, Any]],
    work_dir: str = "",
    use_symlink: bool = True,
) -> Dict[str, Any]:
    """
    Non-destructively classify & archive selected signoff files into:
      <work_dir>/AnalogCoSim_Signoff/<cell_name>/{01_gds,02_drc,03_lvs,04_pex}/
    Uses POSIX symlinks by default (never moves or deletes original files!), falling
    back cleanly to read-only copy on Windows or when symlinks are unavailable.
    """
    cn = str(cell_name or "").strip()
    if not SAFE_CELL_RE.match(cn):
        raise ValueError(f"Invalid cell name for signoff archive: {cn!r}")
    if not isinstance(files, list) or not files:
        raise ValueError("请先至少勾选 1 个文件再执行归类整理")
    if len(files) > 32:
        raise ValueError("单次归类整理最多 32 个文件")

    wd = _resolve_signoff_workdir(srv, work_dir)
    wd_norm = wd.replace("\\", "/").rstrip("/") + "/"
    cleaned: List[Dict[str, str]] = []
    for item in files:
        fp = str((item or {}).get("path", "")).strip()
        kind = str((item or {}).get("kind", "")).strip().lower()
        if not fp or ".." in fp or re.search(r"[\x00-\x1f;&|`$<>]", fp):
            raise ValueError(f"Unsafe file path rejected: {fp!r}")
        fp_norm = fp.replace("\\", "/")
        if srv.get("mode") == "SSH":
            if not SAFE_PATH_RE.match(fp) or not fp_norm.startswith(wd_norm):
                raise PermissionError(f"Source file outside server work_dir ({wd}): {fp}")
        else:
            wd_res = pathlib.Path(wd).resolve()
            fp_res = pathlib.Path(fp).resolve()
            try:
                fp_res.relative_to(wd_res)
            except ValueError as exc:
                raise PermissionError(f"Source file outside local work_dir ({wd_res}): {fp}") from exc
            fp = str(fp_res)
        cleaned.append({"kind": kind, "path": fp})

    code = f"""
import datetime, json, os, pathlib, shutil

wd = pathlib.Path({wd!r})
cn = {cn!r}
items = {cleaned!r}
prefer_sym = {bool(use_symlink)!r}

# Reuse existing CoLayout_Signoff/<cn> if already present, otherwise AnalogCoSim_Signoff/<cn>
existing_co = wd / "CoLayout_Signoff" / cn
target_root = existing_co if existing_co.is_dir() else (wd / "AnalogCoSim_Signoff" / cn)
subdirs = {{
    "gds": target_root / "01_gds",
    "drc": target_root / "02_drc",
    "lvs": target_root / "03_lvs",
    "spf": target_root / "04_pex",
    "snp": target_root / "04_pex",
}}

def infer_bucket(kind, name_low):
    if kind in ("gds", "drc", "lvs", "spf", "snp"):
        return kind
    if name_low.endswith((".gds", ".gds2", ".gdsii")): return "gds"
    if name_low.endswith((".lvs.report", ".lvs.rep", ".erc.sum", ".erc.report", ".cdl", ".sp", ".cir")): return "lvs"
    if name_low.endswith((".drc.summary", ".drc.rep", ".sum", ".ant.summary")): return "drc"
    if name_low.endswith((".spf", ".dspf")): return "spf"
    if name_low.endswith((".s2p", ".s3p", ".s4p")): return "snp"
    return ""

archived = []
skipped = []
for it in items:
    src = pathlib.Path(it["path"])
    if not src.is_file():
        skipped.append({{"path": str(src), "reason": "not_found"}})
        continue
    bkt = infer_bucket(it["kind"], src.name.lower())
    if not bkt:
        skipped.append({{"path": str(src), "reason": "unsupported_type"}})
        continue
    dest_dir = subdirs[bkt]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = dest_dir / src.name
    try:
        if dst.exists() or dst.is_symlink():
            if dst.resolve() == src.resolve():
                skipped.append({{"path": str(src), "dest": str(dst), "reason": "already_in_place"}})
                continue
            dst = dest_dir / (src.stem + "_imported" + src.suffix)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
        mode_used = "copy"
        if prefer_sym and os.name != "nt":
            try:
                os.symlink(str(src), str(dst))
                mode_used = "symlink"
            except Exception:
                shutil.copy2(str(src), str(dst))
                mode_used = "copy"
        else:
            shutil.copy2(str(src), str(dst))
            mode_used = "copy"
        archived.append({{"bucket": bkt, "src": str(src), "dest": str(dst), "mode": mode_used}})
    except Exception as exc:
        skipped.append({{"path": str(src), "reason": str(exc)}})

mf = target_root / "manifest.json"
target_root.mkdir(parents=True, exist_ok=True)
manifest = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {{"cell": cn}}
hist = manifest.get("organized_history") or []
hist.append({{"at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "archived": archived}})
manifest["organized_history"] = hist[-20:]
mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

print(json.dumps({{
    "ok": True,
    "cell": cn,
    "target_root": str(target_root),
    "archived_count": len(archived),
    "skipped_count": len(skipped),
    "archived": archived,
    "skipped": skipped,
}}, ensure_ascii=False))
"""
    res = _run_remote_or_local_py(srv, code, timeout_s=30, retries=1)
    with _CACHE_LOCK:
        _MEM_CELLS_CACHE.clear()
        _MEM_BUNDLE_CACHE.clear()
    return res
