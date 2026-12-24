# -*- coding: utf-8 -*-
"""
virtuoso_lib_browser.py — Read-Only Virtuoso Library Manager (cds.lib -> Lib -> Cell -> View)
for both Company-Local Linux Servers and Remote SSH EDA Servers.

Capabilities:
  1. Parse `cds.lib` in ANY user-selected work_dir (resolving DEFINE & relative paths,
     strictly read-only, zero OA writes).
  2. List Libraries -> Cells -> Views (schematic, schematic_lvs, layout, symbol, etc.)
     for a classic 3-column Virtuoso Library Manager UI right inside CoLayout!
  3. Load any chosen Lib/Cell/View read-only via `colayout_oa_bridge.il` and synthesize
     a CoLayout project state snapshot so the user can switch designs effortlessly!
"""
import json
import pathlib
import re
import shlex
import subprocess
from typing import Any, Dict, List, Optional

from backend.remote_connector import (
    SAFE_IDENT_RE,
    SAFE_PATH_RE,
    _build_ssh_base_cmd,
    bootstrap_remote_worker,
    build_remote_env_preamble,
)

SAFE_LIB_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")


def browse_workdir_dirs(srv: Dict[str, Any], target_dir: str = "",
                        local_browse_root: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """
    Visual Home / Work-Dir folder browser (pure read-only) for Library Manager.
    Pass target_dir="" or "~" to jump straight into the server's Home directory!
    Marks every subfolder containing `cds.lib` with `has_cds_lib=True`.
    """
    td = str(target_dir or "").strip()
    if srv.get("mode") == "SSH":
        if td in ("", "~"):
            dir_expr = '"$HOME"'
        else:
            if not SAFE_PATH_RE.match(td) or ".." in td:
                raise ValueError(f"Unsafe directory path: {td!r}")
            dir_expr = shlex.quote(td)
        py_script = (
            "import json, os, pathlib; "
            "home = str(pathlib.Path.home()); "
            "raw = os.environ.get('COLAY_BROWSE_DIR', '') or home; "
            "p = pathlib.Path(raw).expanduser().resolve(); "
            "dirs = [{'name': c.name, 'path': str(c), 'has_cds_lib': (c / 'cds.lib').is_file()} "
            "for c in sorted(p.iterdir(), key=lambda x: x.name.lower()) "
            "if c.is_dir() and not c.name.startswith('.')] if p.is_dir() else []; "
            "dirs.sort(key=lambda d: (not d['has_cds_lib'], d['name'].lower())); "
            "print(json.dumps({'ok': True, 'mode': 'SSH', 'home_dir': home, 'current_dir': str(p), "
            "'parent_dir': str(p.parent) if str(p) != '/' else '/', "
            "'current_has_cds_lib': (p / 'cds.lib').is_file(), 'dirs': dirs[:200]}))"
        )
        cmd = f"COLAY_BROWSE_DIR={dir_expr} python3 -c {shlex.quote(py_script)}"
        proc = subprocess.run(_build_ssh_base_cmd(srv, timeout_s=8) + [cmd],
                              capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"SSH browse dir failed: {(proc.stderr or proc.stdout).strip()[:200]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])

    # Local / Company-server mode (strictly confined to local_browse_root)
    root = (local_browse_root or pathlib.Path.home()).resolve()
    cur = root if td in ("", "~") else pathlib.Path(td).resolve()
    try:
        cur.relative_to(root)
    except ValueError:
        raise PermissionError(f"Directory outside allowed browse_root ({root}) blocked")
    dirs = []
    if cur.is_dir():
        for c in sorted(cur.iterdir(), key=lambda x: x.name.lower()):
            try:
                if c.is_dir() and not c.name.startswith("."):
                    dirs.append({
                        "name": c.name,
                        "path": str(c),
                        "has_cds_lib": (c / "cds.lib").is_file(),
                    })
            except OSError:
                continue
    dirs.sort(key=lambda d: (not d["has_cds_lib"], d["name"].lower()))
    parent = str(cur.parent) if cur != root else str(root)
    return {
        "ok": True,
        "mode": "LOCAL",
        "home_dir": str(root),
        "current_dir": str(cur),
        "parent_dir": parent,
        "current_has_cds_lib": (cur / "cds.lib").is_file(),
        "dirs": dirs[:200],
    }


def _parse_cds_lib_lines(cds_text: str, base_dir: str) -> List[Dict[str, str]]:
    """Parse DEFINE statements from cds.lib text."""
    libs: List[Dict[str, str]] = []
    seen = set()
    for raw in cds_text.splitlines():
        s = raw.split("--")[0].split("#")[0].strip()
        if not s:
            continue
        m = re.match(r"^DEFINE\s+(\S+)\s+(\S+)", s, re.I)
        if not m:
            continue
        lname, lpath = m.group(1), m.group(2).strip('"').strip("'")
        if not SAFE_LIB_NAME_RE.match(lname):
            continue
        if lpath.startswith("./") or (not lpath.startswith("/") and not lpath.startswith("$")):
            lpath = base_dir.rstrip("/") + "/" + lpath.lstrip("./")
        if lname in seen:
            continue
        seen.add(lname)
        libs.append({"name": lname, "path": lpath})
    return libs


def list_libraries(srv: Dict[str, Any], work_dir_override: str = "",
                   local_browse_root: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """Read cds.lib from selected SSH server or local company server."""
    if srv.get("mode") == "SSH":
        wd = (work_dir_override or srv.get("work_dir") or "").strip()
        if not wd or not SAFE_PATH_RE.match(wd) or ".." in wd:
            raise ValueError(f"Invalid work_dir for cds.lib: {wd!r}")
        cmd = f"test -f {shlex.quote(wd + '/cds.lib')} && cat {shlex.quote(wd + '/cds.lib')} || echo __NO_CDS_LIB__"
        proc = subprocess.run(_build_ssh_base_cmd(srv, timeout_s=8) + [cmd],
                              capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"SSH read cds.lib failed: {(proc.stderr or proc.stdout).strip()[:200]}")
        if "__NO_CDS_LIB__" in proc.stdout:
            return {"ok": True, "work_dir": wd, "has_cds_lib": False, "libraries": [], "note": f"{wd} 下未找到 cds.lib"}
        libs = _parse_cds_lib_lines(proc.stdout, wd)
        return {"ok": True, "work_dir": wd, "has_cds_lib": True, "libraries": libs}

    # Local mode (e.g. company Linux server running CoLayout directly!)
    root = (local_browse_root or pathlib.Path.home()).resolve()
    wd_p = pathlib.Path(work_dir_override).resolve() if work_dir_override else root
    try:
        wd_p.relative_to(root)
    except ValueError:
        raise PermissionError(f"work_dir outside allowed browse_root ({root}) blocked")
    cds = wd_p / "cds.lib"
    if not cds.is_file():
        return {"ok": True, "work_dir": str(wd_p), "has_cds_lib": False, "libraries": [],
                "note": f"当前本地目录 {wd_p} 下未找到 cds.lib（切到 SSH 服务器或指定含 cds.lib 的工作目录即可加载）"}
    libs = _parse_cds_lib_lines(cds.read_text(encoding="utf-8", errors="ignore"), str(wd_p))
    return {"ok": True, "work_dir": str(wd_p), "has_cds_lib": True, "libraries": libs}


def list_cells_in_library(srv: Dict[str, Any], lib_path: str,
                          local_browse_root: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """List cells (subdirectories containing views) inside a chosen Virtuoso OA library."""
    lp = str(lib_path or "").strip()
    if srv.get("mode") == "SSH":
        if not SAFE_PATH_RE.match(lp) or ".." in lp:
            raise ValueError(f"Unsafe library path: {lp!r}")
        cmd = f"find {shlex.quote(lp)} -mindepth 1 -maxdepth 1 -type d ! -name '.*' -printf '%f\\n' 2>/dev/null | sort | head -n 250"
        proc = subprocess.run(_build_ssh_base_cmd(srv, timeout_s=8) + [cmd],
                              capture_output=True, text=True, timeout=15)
        cells = [c.strip() for c in proc.stdout.splitlines() if c.strip() and SAFE_LIB_NAME_RE.match(c.strip())]
        return {"ok": True, "lib_path": lp, "cells": cells}

    root = (local_browse_root or pathlib.Path.home()).resolve()
    p = pathlib.Path(lp).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        raise PermissionError("Library path outside allowed browse_root blocked")
    if not p.is_dir():
        return {"ok": True, "lib_path": lp, "cells": []}
    cells = sorted(d.name for d in p.iterdir() if d.is_dir() and not d.name.startswith("."))[:250]
    return {"ok": True, "lib_path": lp, "cells": cells}


def list_views_in_cell(srv: Dict[str, Any], lib_path: str, cell_name: str,
                       local_browse_root: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """List views (layout, schematic, schematic_lvs, symbol, etc.) inside a chosen cell."""
    lp = str(lib_path or "").strip()
    cn = str(cell_name or "").strip()
    if not SAFE_LIB_NAME_RE.match(cn):
        raise ValueError(f"Invalid cell name: {cn!r}")

    if srv.get("mode") == "SSH":
        if not SAFE_PATH_RE.match(lp) or ".." in lp:
            raise ValueError(f"Unsafe library path: {lp!r}")
        cpath = lp.rstrip("/") + "/" + cn
        cmd = f"find {shlex.quote(cpath)} -mindepth 1 -maxdepth 1 -type d ! -name '.*' -printf '%f\\n' 2>/dev/null | sort"
        proc = subprocess.run(_build_ssh_base_cmd(srv, timeout_s=8) + [cmd],
                              capture_output=True, text=True, timeout=15)
        views = [v.strip() for v in proc.stdout.splitlines() if v.strip() and SAFE_LIB_NAME_RE.match(v.strip())]
        return {"ok": True, "cell": cn, "views": views}

    root = (local_browse_root or pathlib.Path.home()).resolve()
    p = (pathlib.Path(lp) / cn).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        raise PermissionError("Cell path outside allowed browse_root blocked")
    views = sorted(d.name for d in p.iterdir() if d.is_dir() and not d.name.startswith(".")) if p.is_dir() else []
    return {"ok": True, "cell": cn, "views": views}


def convert_oa_snapshot_to_colayout_state(oa: Dict[str, Any], active_pdk_id: str) -> Dict[str, Any]:
    """Convert a real read-only OA JSON snapshot into a valid CoLayout project state for live canvas inspection."""
    bb = oa.get("bbox") or [0.0, 0.0, 100.0, 100.0]
    x1, y1, x2, y2 = [float(v) for v in bb]
    if abs(x2 - x1) < 1.0:
        x1, x2 = 0.0, 200.0
    if abs(y2 - y1) < 1.0:
        y1, y2 = -100.0, 100.0
    pad_x = max(10.0, (x2 - x1) * 0.12)
    pad_y = max(10.0, (y2 - y1) * 0.12)
    die_bb = [round(x1 - pad_x, 2), round(y1 - pad_y, 2), round(x2 + pad_x, 2), round(y2 + pad_y, 2)]

    lib = oa.get("library", "UNKNOWN_LIB")
    cell = oa.get("cell", "UNKNOWN_CELL")
    view = oa.get("view", "layout")
    audit = oa.get("audit", {})

    # Map real OA sub-instances into CoLayout modules (cap at 40 largest non-dummy instances for crispness)
    raw_insts = [
        i for i in oa.get("instances", [])
        if "dummy" not in str(i.get("cell", "")).lower()
    ]
    raw_insts.sort(
        key=lambda i: abs((i["bbox"][2] - i["bbox"][0]) * (i["bbox"][3] - i["bbox"][1])),
        reverse=True,
    )
    modules = []
    for idx, inst in enumerate(raw_insts[:40]):
        modules.append({
            "id": str(inst.get("name") or f"INST_{idx}"),
            "cell": str(inst.get("cell") or "CELL"),
            "island": "OA_TOP_BOUNDARY",
            "stage": "OA_LOADED",
            "priority": "P0" if idx < 5 else "P1",
            "bbox": [float(v) for v in inst.get("bbox", [x1, y1, x2, y2])],
            "status": "FLOORPLAN_LOCKED",
            "agent_permission": "READ_ONLY",
            "human_approved": False,
            "requires_sub_dnw": False,
            "power_mw": 0.0,
            "idc_max_ma": 0.0,
            "em_design_ma": 0.0,
            "delta_t_she_c": 0.0,
            "vds_peak_v": 0.0,
            "vgs_peak_v": 0.0,
            "oxide_domain": "0.8V_LVT",
            "devices": [{"inst": inst.get("name", ""), "model": f"{inst.get('lib','')}/{inst.get('cell','')}"}],
            "subcells": [],
            "notes": f"来自真实 Virtuoso OA 只读导出 ({inst.get('lib','')}/{inst.get('cell','')}/{inst.get('view','')})",
        })

    if not modules:
        modules.append({
            "id": cell, "cell": cell, "island": "OA_TOP_BOUNDARY", "stage": "OA_LOADED",
            "priority": "P0", "bbox": [x1, y1, x2, y2], "status": "FLOORPLAN_LOCKED",
            "agent_permission": "READ_ONLY", "human_approved": False, "requires_sub_dnw": False,
            "power_mw": 0.0, "idc_max_ma": 0.0, "em_design_ma": 0.0, "delta_t_she_c": 0.0,
            "vds_peak_v": 0.0, "vgs_peak_v": 0.0, "oxide_domain": "0.8V_LVT",
            "devices": [], "subcells": [],
            "notes": f"叶子单元 {lib}/{cell}/{view}（含 {len(oa.get('instances',[]))} 个子实例 / {len(oa.get('terminals',[]))} 个端口）",
        })

    # Filter foundry watermarks & unevaluated Cadence ILLabels defensively at backend too
    junk_re = re.compile(
        r"^(?:&\s*(?:Vendor|Foundry|Metric|Copyright)|(?:cdsParam|cdsTerm|cdsName|ilInstPath)\s*\(|\[@(?:instanceName|cellName|partName|libName)\]$)"
        r"|Semiconductor Manufacturing|Reference PDK|TW0G",
        re.I,
    )
    clean_labels = [
        lb for lb in (oa.get("labels", []) or [])
        if str(lb.get("txt", "")).strip() and not junk_re.search(str(lb.get("txt", "")).strip())
    ][:400]

    # Do NOT fabricate fake 0.0fF / 0.0Ω RCC hotspot badges on un-extracted OA views!
    # Real RCC overlays appear ONLY when a genuine StarRC .spf file is loaded/projected.
    rcc_nodes: List[Dict[str, Any]] = []
    view_l = str(view).lower()
    is_sch_view = view_l.startswith("schematic") or view_l == "symbol"

    return {
        "active_pdk_id": active_pdk_id,
        "loaded_from_oa": True,
        "oa_view_kind": "schematic" if is_sch_view else "layout",
        "oa_lib": lib,
        "oa_cell": cell,
        "oa_view": view,
        "paired_sch_view": str(oa.get("paired_sch_view") or ""),
        "paired_lay_view": str(oa.get("paired_lay_view") or ""),
        "oa_audit_summary": audit,
        "oa_instances": oa.get("instances", [])[:400],
        "oa_shapes": oa.get("shapes", [])[:25000],
        "oa_labels": clean_labels,
        "oa_terminals": oa.get("terminals", [])[:200],
        "project": {
            "name": f"[Virtuoso OA] {lib} / {cell} / {view}",
            "pdk": active_pdk_id,
            "metal_option": "OA_LIVE",
            "oa_library": lib,
            "top_core": cell,
            "top_chip": cell,
            "lvs_view": view,
            "floorplan_plan": f"Live Read-Only OA Snapshot ({x2-x1:.2f} x {y2-y1:.2f} um)",
            "die_bbox": die_bb,
            "rf_core_bbox": [x1, y1, x2, y2],
            "full_analog_core_bbox": [x1, y1, x2, y2],
            "gsgsg_pitch_um": 100.0,
            "fin_grid_um": 0.001,
            "chipb_height_um": round(y2 - y1, 3),
        },
        "islands": [
            {
                "id": "OA_TOP_BOUNDARY",
                "name": f"OA Top Cell: {lib}/{cell}/{view}",
                "bbox": [x1, y1, x2, y2],
                "guard_ring": "OA Read-Only Boundary",
                "color": "#38bdf8",
                "role": f"Alt-Stack={audit.get('bad_alt_stack_layers',0)}, ForbiddenDNU={audit.get('forbidden_do_not_use',0)}, Unbound={audit.get('missing_unbound_masters',0)}, DUB={audit.get('has_dub_keepout')}",
            }
        ],
        "modules": modules,
        "inductors": [],
        "critical_nets": [],
        "em_branches": [],
        "rcc_nodes": rcc_nodes,
        "rcc_couplings": [],
        "agent_proposals": [],
        "agent_tasks": [],
        "review_log": [
            {
                "timestamp": "OA Live Import",
                "author": "Virtuoso Library Manager Bridge",
                "target": f"{lib}/{cell}/{view}",
                "severity": "INFO" if (audit.get("bad_alt_stack_layers", 0) == 0 and audit.get("missing_unbound_masters", 0) == 0) else "WARN",
                "message": (
                    f"只读导入 {lib}/{cell}/{view} ({x2-x1:.2f}×{y2-y1:.2f}µm) | "
                    f"Alt-Stack误层={audit.get('bad_alt_stack_layers',0)} | 禁用单元={audit.get('forbidden_do_not_use',0)} | "
                    f"悬空引用={audit.get('missing_unbound_masters',0)} | *DUB={audit.get('has_dub_keepout')}"
                ),
            }
        ],
    }


_WORKER_READY_KEYS: set = set()


def load_oa_design_readonly(srv: Dict[str, Any], lib: str, cell: str, view: str,
                            work_dir_override: str = "") -> Dict[str, Any]:
    """Invoke read-only Virtuoso `ocean -nograph` + `coLayExportCellSnapshot` with zlib compression."""
    import base64 as _b64
    import zlib as _zlib
    for val, nm in [(lib, "lib"), (cell, "cell"), (view, "view")]:
        if not SAFE_IDENT_RE.match(val):
            raise ValueError(f"Unsafe OA {nm}: {val!r}")
    if srv.get("mode") != "SSH":
        raise ValueError("当前为纯本地模式，请先在顶栏选择一台 SSH 服务器后再从 Virtuoso OA 导入设计")

    wd = (work_dir_override or srv.get("work_dir") or "").strip()
    if not wd or not SAFE_PATH_RE.match(wd) or ".." in wd:
        raise ValueError(f"Invalid work_dir: {wd!r}")

    # Bootstrap remote worker once per process/workdir instead of repeating SSH+scp on every OA read
    bkey = (str(srv.get("id", "")), wd.rstrip("/"))
    if bkey not in _WORKER_READY_KEYS:
        srv_copy = dict(srv)
        srv_copy["work_dir"] = wd
        bootstrap_remote_worker(srv_copy)
        _WORKER_READY_KEYS.add(bkey)

    out_json = f"{wd.rstrip('/')}/.acs_worker/oa_load_{lib}_{cell}_{view}.json"
    il_tmp = f"{wd.rstrip('/')}/.acs_worker/run_load_{cell}_{view}.il"
    log_tmp = f"{wd.rstrip('/')}/.acs_worker/run_load_{cell}_{view}.log"
    remote_cmd = (
        build_remote_env_preamble(srv)
        + f"cd {shlex.quote(wd)}; rm -f {shlex.quote(out_json)}; "
        f"printf 'load(\"{wd.rstrip('/')}/.acs_worker/acs_oa_bridge.il\")\\n"
        f"coLayExportCellSnapshot(\"{lib}\" \"{cell}\" \"{view}\" \"{out_json}\")\\nexit()\\n' > {shlex.quote(il_tmp)}; "
        f"timeout --kill-after=10s 50s ocean -nograph < {shlex.quote(il_tmp)} > {shlex.quote(log_tmp)} 2>&1; "
        f"if [ -f {shlex.quote(out_json)} ]; then "
        f"python3 -c \"import base64,pathlib,sys,zlib; raw=pathlib.Path({out_json!r}).read_bytes(); sys.stdout.write('Z64:'+base64.b64encode(zlib.compress(raw,6)).decode('ascii'))\"; "
        f"else tail -n 12 {shlex.quote(log_tmp)} >&2; exit 1; fi"
    )
    proc = subprocess.run(_build_ssh_base_cmd(srv, timeout_s=10) + [remote_cmd],
                          capture_output=True, text=True, timeout=65)
    out = proc.stdout.strip()
    if proc.returncode == 0 and "Z64:" in out:
        zpart = out.split("Z64:", 1)[1].strip()
        return json.loads(_zlib.decompress(_b64.b64decode(zpart)).decode("utf-8"))
    if proc.returncode != 0 or not out.startswith("{"):
        raise RuntimeError(f"Read-only Virtuoso OA export failed for {lib}/{cell}/{view}: {(proc.stderr or out)[:240]}")
    return json.loads(out)
