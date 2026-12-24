# -*- coding: utf-8 -*-
"""
pdk_manager.py — PDK-Agnostic Profile Loader, Validator & Auto-Intake Engine.

Allows engineers and AI agents to:
  1. Switch freely across ANY foundry/node PDK profile (pdk_profiles/*.json) without
     touching a single line of Python or SKILL code.
  2. Import a custom PDK JSON profile or auto-synthesize a new profile directly from
     user-provided PDK files (LayerMap / Techfile / Calibre DRC / EM table / EMX .proc).
  3. Present an unambiguous "New PDK Intake Checklist" telling the user exactly which
     minimal files and parameters are required (P0 Mandatory vs P1 Optional).
"""
import json
import os
import pathlib
import re
from typing import Any, Dict, List, Optional

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
PROFILES_DIR = ROOT_DIR / "pdk_profiles"
SAFE_PDK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{1,48}$")

# Explicit, foolproof checklist shown in UI & CLI whenever onboarding a brand-new unknown PDK
NEW_PDK_INTAKE_CHECKLIST: Dict[str, Any] = {
    "title": "接入全新未知 PDK 工艺所需文件与参数清单",
    "summary": "只需提供 P0 必填 4 项（文件或路径），AI 即可自动生成并校验新的 PDK Profile JSON，后续全部审计、RCC 透视、GSGSG T-Coil 优化与 SKILL 建图自动切换生效！",
    "p0_mandatory_files": [
        {
            "item": "1. Stream Layer Map 或 Techfile (.map / .tf)",
            "why": "确定真实顶层厚铜名称（如 M5/M4 vs OI/OA vs M9/M8）、过孔名、制造网格与 *DUB/DMEXCL 禁填层编号，杜绝画错层或 Metal-Option 混用。",
            "example": "foundry_pdk.layermap / virtuoso tech.tf",
        },
        {
            "item": "2. Calibre DRC & LVS 规则卡 (.drc / .lvs) 或规则说明 PDF/TXT",
            "why": "确定 Fin/Grid 对齐步进、最小/最大免开槽线宽、过孔阵列间距、45°斜边要求（FLAG SKEW）、金属栈选项（如 METAL_OPTION）与禁用内部单元清单。",
            "example": "foundry_pdk.drc + .lvs",
        },
        {
            "item": "3. EM 电流密度表（110°C DC/RMS 限值，通常在 DRC/DRM 文档或 .ict/.em 文件中）",
            "why": "驱动 110°C 全路径 EM 自动体检、过桥细颈扫描与 T-Coil 线宽下限核算。",
            "example": "每层 J_dc (mA/um)、单孔 I_via (mA) 与 W_max_unslotted (um)",
        },
        {
            "item": "4. 器件工作电压与沟长红线（核心 Core VDD / IO VDD、SOA 上限、合法沟长范围）",
            "why": "驱动 0-SOA 栅氧 TDDB/10 年寿命扫描、2V/高电压去耦堆叠判定与是否需要 Bulk 子 DNW 隔离。",
            "example": "Core 0.8V (SOA<=0.88V), IO 1.8V (SOA<=1.98V), L_max=242nm, Bulk vs SOI",
        },
    ],
    "p1_optional_highspeed_files": [
        {
            "item": "5. EMX 工艺文件 (.proc) 与 StarRC/Calibre PEX 提取卡 (.nxtgrd / xrc.rules)",
            "why": "启用一键真机 3D EMX 电感/T-Coil 综合与 StarRC .spf 全套 RCC 投影。",
            "example": "EMX_*_TYPICAL_enc.proc / StarRC .nxtgrd",
        },
        {
            "item": "6. 目标封装/探针参数（GSGSG 间距 100/125/150 µm、Pad 尺寸、ESD 电容、HBM 等级）",
            "why": "用于 AutoIndGen v4.0 自动吸收 CPW 引出电感并做 MFED 非对称 T-Coil 协同优化。",
            "example": "GSGSG=100um, Pad=50um, C_esd=55fF, 2kV HBM",
        },
    ],
}


def validate_pdk_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Validate structure & safety of a PDK profile dict; raise ValueError on missing required fields."""
    if not isinstance(profile, dict):
        raise ValueError("PDK profile must be a JSON object")
    pid = str(profile.get("pdk_id", "")).strip().lower()
    if not SAFE_PDK_ID_RE.match(pid):
        raise ValueError(f"Invalid pdk_id '{pid}': must match ^[a-z0-9][a-z0-9_-]{{1,48}}$")
    profile["pdk_id"] = pid

    for req_sec in ("display_name", "grid", "devices", "metal_stack", "em_rules_110c"):
        if req_sec not in profile:
            raise ValueError(f"PDK profile missing required section: '{req_sec}'")

    ms = profile["metal_stack"]
    for req_k in ("top_coil_layer", "second_coil_layer", "underpass_layer", "top_via_layer", "second_via_layer"):
        if not str(ms.get(req_k, "")).strip():
            raise ValueError(f"metal_stack missing required layer name: '{req_k}'")

    if not isinstance(profile["em_rules_110c"], dict) or not profile["em_rules_110c"]:
        raise ValueError("em_rules_110c must contain at least one metal layer rule")

    # Sanity numeric checks
    g = profile["grid"]
    if float(g.get("mfg_grid_um", 0.001)) <= 0:
        raise ValueError("grid.mfg_grid_um must be > 0")
    dev = profile["devices"]
    if float(dev.get("core_soa_max_v", 0.88)) <= 0 or float(dev.get("io_soa_max_v", 1.98)) <= 0:
        raise ValueError("devices SOA voltage limits must be > 0")
    return profile


def list_pdk_profiles(profiles_dir: pathlib.Path = PROFILES_DIR) -> List[Dict[str, Any]]:
    """Discover all valid *.json PDK profiles in pdk_profiles/."""
    out: List[Dict[str, Any]] = []
    if not profiles_dir.is_dir():
        return out
    for p in sorted(profiles_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            validate_pdk_profile(data)
            out.append({
                "pdk_id": data["pdk_id"],
                "display_name": data["display_name"],
                "foundry": data.get("foundry", "Custom"),
                "node_nm": data.get("node_nm", 0),
                "transistor_arch": data.get("transistor_arch", "CMOS"),
                "metal_option": data.get("metal_option", ""),
                "verified_on_silicon_pdk": bool(data.get("verified_on_silicon_pdk", False)),
                "top_coil_layer": data["metal_stack"]["top_coil_layer"],
                "second_coil_layer": data["metal_stack"]["second_coil_layer"],
                "notes": data.get("notes", ""),
                "file": p.name,
            })
        except Exception:
            continue
    return out


def load_pdk_profile(pdk_id: str, profiles_dir: pathlib.Path = PROFILES_DIR) -> Dict[str, Any]:
    """Load a specific PDK profile by pdk_id, preventing path traversal."""
    pid = str(pdk_id or "").strip().lower()
    if not SAFE_PDK_ID_RE.match(pid):
        raise ValueError(f"Invalid pdk_id: {pdk_id!r}")
    target = (profiles_dir / f"{pid}.json").resolve()
    target.relative_to(profiles_dir.resolve())
    if not target.is_file():
        # Also search by internal pdk_id field in case filename differs
        for cand in profiles_dir.glob("*.json"):
            data = json.loads(cand.read_text(encoding="utf-8"))
            if str(data.get("pdk_id", "")).lower() == pid:
                return validate_pdk_profile(data)
        raise FileNotFoundError(f"PDK profile '{pid}' not found in {profiles_dir}")
    return validate_pdk_profile(json.loads(target.read_text(encoding="utf-8")))


def save_pdk_profile(profile: Dict[str, Any], profiles_dir: pathlib.Path = PROFILES_DIR) -> pathlib.Path:
    """Validate and save a custom/imported PDK profile JSON cleanly."""
    clean = validate_pdk_profile(profile)
    profiles_dir.mkdir(parents=True, exist_ok=True)
    target = (profiles_dir / f"{clean['pdk_id']}.json").resolve()
    target.relative_to(profiles_dir.resolve())
    target.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def auto_extract_pdk_from_text(
    pdk_id: str,
    display_name: str,
    layer_map_text: str = "",
    drc_or_em_text: str = "",
    node_nm: int = 28,
    transistor_arch: str = "Planar_Bulk",
    core_vdd_v: float = 0.9,
    io_vdd_v: float = 1.8,
) -> Dict[str, Any]:
    """
    Intelligent PDK Profile Synthesizer:
    Parses raw snippets from a user's LayerMap (.map) and/or DRC/EM file to automatically
    infer top thick-metal coil layers, via layers, *DUB/DMEXCL keepout layers, and EM limits,
    producing a ready-to-use PDK Profile JSON (with explicit warnings for any inferred defaults).
    """
    pid = str(pdk_id or "custom_pdk").strip().lower()
    if not SAFE_PDK_ID_RE.match(pid):
        pid = re.sub(r"[^a-z0-9_\-]", "_", pid)[:40] or "custom_pdk"

    found_layers: List[str] = []
    dub_layers: List[str] = []
    for raw in layer_map_text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        toks = s.split()
        if toks:
            lname = toks[0]
            if lname not in found_layers:
                found_layers.append(lname)
            if re.search(r"(DUB|DMEXCL|DMYBLK|NOFILL)$", lname, re.I) and lname not in dub_layers:
                dub_layers.append(lname)

    # Smart top-metal inference across OpenPDK / Foundry conventions
    def pick_layer(candidates: List[str], default_name: str) -> str:
        upper_map = {l.upper(): l for l in found_layers}
        for c in candidates:
            if c.upper() in upper_map:
                return upper_map[c.upper()]
        return default_name

    top_coil = pick_layer(["met5", "TM2", "OI", "M11", "M10", "M9", "M8", "M7", "M6", "METAL6", "AP"], "M9")
    sec_coil = pick_layer(["met4", "TM1", "OA", "M10", "M9", "M8", "M7", "M6", "M5", "METAL5"], "M8")
    if sec_coil == top_coil:
        sec_coil = "M8" if top_coil != "M8" else "M7"
    underpass = pick_layer(["E2", "UB", "OB", "M8", "M7", "M6", "M5", "M4", "METAL4"], "M7")
    if underpass in (top_coil, sec_coil):
        underpass = pick_layer(["E1", "M7", "M6", "M5", "M4", "METAL4"], "M6")
    pad_layer = pick_layer(["ALPA", "LD", "LB", "AP", "AL", "PAD"], "AP")
    top_via = pick_layer(["via4", "TV2", "VOI", "VI", "VIA9", "VIA8", "VIA7", "VIA6", "VIA5"], "VIA8")
    sec_via = pick_layer(["via3", "TV1", "VOA", "VA", "VIA8", "VIA7", "VIA6", "VIA5", "VIA4"], "VIA7")
    if sec_via == top_via:
        sec_via = "VIA7" if top_via != "VIA7" else "VIA6"

    # Extract any explicit J_dc (mA/um) numbers from DRC/EM snippet: e.g. "M5 12.0 mA/um"
    em_rules: Dict[str, Dict[str, Any]] = {}
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9_]{1,6})\b[^\n]{0,24}?(\d+(?:\.\d+)?)\s*mA/u?m", drc_or_em_text, re.I):
        lyr, jval = m.group(1), float(m.group(2))
        if 0.2 <= jval <= 50.0:
            em_rules[lyr] = {
                "j_dc": round(jval, 2), "rms_a": round(jval * 1.2, 2), "rms_b": 1.0,
                "w_min": 0.10, "w_max": 12.0, "rule": f"AUTO_EM_{lyr}",
            }

    # Ensure core & top coil layers always have safe fallback EM rules
    em_rules.setdefault("M1", {"j_dc": 2.0, "rms_a": 4.0, "rms_b": 0.1, "w_min": 0.05, "w_max": 3.0, "rule": "EST_M1"})
    em_rules.setdefault(underpass, {"j_dc": 5.0, "rms_a": 6.0, "rms_b": 1.0, "w_min": 0.20, "w_max": 10.0, "rule": f"EST_{underpass}"})
    em_rules.setdefault(sec_coil, {"j_dc": 10.0, "rms_a": 13.0, "rms_b": 4.0, "w_min": 0.80, "w_max": 12.0, "rule": f"EST_{sec_coil}"})
    em_rules.setdefault(top_coil, {"j_dc": 11.0, "rms_a": 15.0, "rms_b": 5.0, "w_min": 1.00, "w_max": 12.0, "rule": f"EST_{top_coil}"})

    is_finfet = "finfet" in transistor_arch.lower() or node_nm <= 16
    is_soi = "soi" in transistor_arch.lower()

    profile = {
        "pdk_id": pid,
        "display_name": display_name.strip() or f"Custom {node_nm}nm PDK ({pid})",
        "foundry": "User Imported",
        "node_nm": int(node_nm),
        "transistor_arch": transistor_arch,
        "metal_option": f"Auto-Detected ({top_coil}/{sec_coil}/{underpass})",
        "verified_on_silicon_pdk": False,
        "grid": {
            "mfg_grid_um": 0.001 if node_nm <= 16 else 0.005,
            "fin_pitch_um": 0.048 if is_finfet else 0.005,
            "chipb_base_um": 0.0,
            "chipb_step_um": 0.005,
            "enforce_45deg_skew": True,
        },
        "devices": {
            "core_vdd_v": float(core_vdd_v),
            "core_soa_max_v": round(float(core_vdd_v) * 1.10, 2),
            "io_vdd_v": float(io_vdd_v),
            "io_soa_max_v": round(float(io_vdd_v) * 1.10, 2),
            "legal_short_l_nm": [max(12, int(node_nm))],
            "legal_long_l_range_nm": [max(12, int(node_nm)), 242 if is_finfet else 10000],
            "forbidden_cell_regex": "do_not_use",
            "whitelisted_dummy_cells": [],
            "requires_sub_dnw_for_elevated_nmos": not is_soi,
        },
        "metal_stack": {
            "top_coil_layer": top_coil,
            "second_coil_layer": sec_coil,
            "underpass_layer": underpass,
            "pad_layer": pad_layer,
            "forbid_pad_layer_in_coil": True,
            "forbidden_stack_layers": [],
            "top_via_layer": top_via,
            "second_via_layer": sec_via,
            "via_cut_um": 0.414 if node_nm <= 16 else 0.360,
            "via_array_space_um": 0.600 if node_nm <= 16 else 0.450,
            "via_array_space_min_um": 0.592 if node_nm <= 16 else 0.400,
            "dub_keepout_layers": dub_layers or ["DMEXCL"],
            "cpw_l_ph_per_um": 0.60,
            "cpw_c_ff_per_um": 0.11,
            "hbm_width_um_per_kv": 0.80,
            "coil_w_min_um": 0.85 if node_nm <= 16 else 1.20,
            "coil_w_max_unslotted_um": 11.0,
        },
        "em_rules_110c": em_rules,
        "eda_paths": {"emx_proc": "", "calibre_drc": "", "layer_map": ""},
        "notes": f"由用户提供的 LayerMap({len(found_layers)} 层) 与 DRC/EM 文本自动提取生成；请核对顶层金属与 EM 限值后用于流片签核。",
    }
    return validate_pdk_profile(profile)


def scan_server_for_pdks(srv: Dict[str, Any], search_roots: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Zero-AI automatic server PDK discovery: scans common foundry/PDK roots (plus cds.lib
    and any user-specified directory) to find *.layermap, *.drc, *.ant, *.lvs, *.nxtgrd,
    and *_tran.map files so users can switch or upgrade PDKs without needing AI!
    """
    import base64 as _b64
    import subprocess as _sp
    from backend.remote_connector import _build_ssh_base_cmd

    wd = str(srv.get("work_dir") or ".").rstrip("/")
    roots = [r.strip() for r in (search_roots or []) if str(r).strip()]
    if not roots:
        roots = [wd, "/home/Libs", "/opt/pdk", "/eda/pdk", "/pdk"]

    py_code = f"""
import json, os, pathlib, re

roots = {roots!r}
# Also inspect work_dir/cds.lib for tech library roots
wd = pathlib.Path({wd!r})
cds = wd / "cds.lib"
if cds.is_file():
    for line in cds.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r'^\\s*DEFINE\\s+(\\S+)\\s+(\\S+)', line)
        if m:
            p = pathlib.Path(os.path.expandvars(m.group(2)))
            if not p.is_absolute():
                p = (wd / p).resolve()
            if p.is_dir() and any(k in m.group(1).lower() for k in ("sky130","tsmc","gf","umc","hh","pdk","tech","cmos","soi","finfet","sky")):
                roots.append(str(p.parent))

seen_roots = []
for r in roots:
    rp = pathlib.Path(r)
    if rp.is_dir() and str(rp) not in seen_roots:
        seen_roots.append(str(rp))

layermaps, drcs, ants, lvss, nxtgrds, tranmaps, procs = [], [], [], [], [], [], []
for r in seen_roots:
    base = pathlib.Path(r)
    for cur, dirs, files in os.walk(str(base)):
        depth = len(pathlib.Path(cur).relative_to(base).parts)
        # Skip massive archive/backup/sim dirs and cap depth for speed (<3s)
        dirs[:] = [d for d in dirs if d not in (".git","simulation","EMX_work",".tmp_acs","old_versions","rram_backup") and not d.startswith(".") and "backup" not in d.lower()]
        if depth > 6:
            dirs[:] = []
            continue
        for fn in files:
            low = fn.lower()
            fp = os.path.join(cur, fn)
            if low.endswith(".layermap") and len(layermaps) < 30:
                layermaps.append(fp)
            elif low.endswith(".drc") and len(drcs) < 30:
                drcs.append(fp)
            elif low.endswith(".ant") and len(ants) < 20:
                ants.append(fp)
            elif low.endswith(".lvs") and len(lvss) < 30:
                lvss.append(fp)
            elif low.endswith(".nxtgrd") and len(nxtgrds) < 60:
                nxtgrds.append(fp)
            elif (low.endswith("_tran.map") or low.endswith("tran.map")) and len(tranmaps) < 25:
                tranmaps.append(fp)
            elif low.endswith(".proc") and len(procs) < 20:
                procs.append(fp)

def _nxtgrd_rank(p):
    pl = p.lower()
    if "rcmax_ccworst" in pl: return 0
    if "rcmax_cworst" in pl: return 1
    if "rcmax" in pl: return 2
    if "cmax" in pl: return 3
    if "typical" in pl: return 4
    if "rcmin" in pl: return 5
    if "cmin" in pl: return 6
    return 7

nxtgrds.sort(key=lambda x: (_nxtgrd_rank(x), x))

# Group discovered candidates by layermap / PDK root (strict same-family deck matching, NEVER cross-node mix!)
candidates = []
for lm in layermaps:
    p = pathlib.Path(lm)
    pdk_root = str(p.parent.parent)
    family_dir = str(p.parent.parent.parent)
    stem = p.parent.parent.name or p.stem
    m_nd = re.search(r"(?:sky130|tsmc|gf|umc|hh)?(\\d{{2,3}})(?:nm|sfe|hpc|hkc|hk|soi|cmos|lp|rf)?", stem, re.I)
    nd_tok = m_nd.group(1) if m_nd else ""
    def _best(lst):
        # 1. Strict match inside exact same PDK root
        for x in lst:
            if x.startswith(pdk_root):
                return x
        # 2. Match inside same foundry-node parent folder (e.g. /home/Libs/SKY130_28HKCP/)
        for x in lst:
            if family_dir != "/" and family_dir != "/home/Libs" and x.startswith(family_dir):
                return x
        # 3. Match by node token (e.g. "28" or "12") — NEVER fall back to a different node!
        if nd_tok:
            for x in lst:
                if re.search("(?<![0-9])" + nd_tok + "(?:nm|sfe|hpc|hkc|hk|soi|cmos)", x, re.I):
                    return x
        return ""
    candidates.append({{
        "suggested_id": re.sub(r"[^a-z0-9_]+", "_", stem.lower()).strip("_")[:40] or "auto_pdk",
        "display_name": stem[:64],
        "pdk_root": pdk_root,
        "layermap": lm,
        "drc_deck": _best(drcs),
        "ant_deck": _best(ants),
        "lvs_deck": _best(lvss),
        "starrc_nxtgrd": _best(nxtgrds),
        "starrc_tran_map": _best(tranmaps),
        "emx_proc": _best(procs),
    }})

print(json.dumps({{
    "ok": True,
    "scanned_roots": seen_roots,
    "candidates": candidates,
    "counts": {{"layermaps": len(layermaps), "drcs": len(drcs), "lvss": len(lvss), "nxtgrds": len(nxtgrds), "procs": len(procs)}},
}}, ensure_ascii=False))
"""
    if srv.get("mode") == "SSH":
        b64 = _b64.b64encode(py_code.encode("utf-8")).decode("ascii")
        cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""
        proc = _sp.run(_build_ssh_base_cmd(srv, timeout_s=15) + [cmd], capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "SSH PDK scan failed").strip()[:300])
        return json.loads(proc.stdout.strip())
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(py_code, {})
    return json.loads(buf.getvalue().strip())


def auto_import_server_pdk(
    srv: Dict[str, Any],
    pdk_id: str,
    display_name: str,
    layermap_path: str,
    drc_deck: str = "",
    ant_deck: str = "",
    lvs_deck: str = "",
    starrc_nxtgrd: str = "",
    starrc_tran_map: str = "",
    emx_proc: str = "",
    node_nm: int = 12,
    core_vdd_v: float = 0.8,
    io_vdd_v: float = 1.8,
) -> Dict[str, Any]:
    """
    Read a real *.layermap directly from the connected server (SSH or local), parse ALL
    drawing/pin/label/DUB layers + exact GDS layer:datatype numbers + Virtuoso LSW palette,
    bind the discovered DRC/ANT/LVS/StarRC/EMX .proc decks, and return a validated PDK profile!
    """
    import subprocess as _sp
    from backend.remote_connector import _build_ssh_base_cmd

    lm_text = ""
    if layermap_path:
        lp = str(layermap_path).strip()
        if ".." in lp or not lp.lower().endswith((".layermap", ".map", ".tf")):
            raise ValueError(f"Only .layermap/.map/.tf files can be read for PDK auto-import: {lp!r}")
        if srv.get("mode") == "SSH":
            cmd = f"python3 -c \"import pathlib; print(pathlib.Path({lp!r}).read_text(encoding='utf-8', errors='ignore')[:350000])\""
            proc = _sp.run(_build_ssh_base_cmd(srv, timeout_s=15) + [cmd], capture_output=True, text=True, timeout=25)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout or "Failed to read remote layermap").strip()[:300])
            lm_text = proc.stdout
        else:
            p = pathlib.Path(lp)
            if p.is_file():
                lm_text = p.read_text(encoding="utf-8", errors="ignore")[:350000]

    # Auto-detect node_nm cleanly across OpenPDK / Foundry / UMC naming conventions
    m_node = re.search(r"(\d{2,3})\s*(?:nm|sfe|hpc|hkc|hk|soi|cmos|lp|rf|ff|ull)", f"{pdk_id} {display_name}", re.I)
    if m_node:
        node_nm = int(m_node.group(1))
    is_soi = bool(re.search(r"soi|45sp|22fdx", f"{pdk_id} {display_name}", re.I))
    is_fin = node_nm <= 16 and not is_soi
    arch = "RF_SOI" if is_soi else ("FinFET_Bulk" if is_fin else "Planar_Bulk")
    if node_nm >= 180:
        core_vdd_v, io_vdd_v = 1.8, 3.3
    elif node_nm >= 28:
        core_vdd_v, io_vdd_v = 0.9, 1.8

    prof = auto_extract_pdk_from_text(
        pdk_id=pdk_id, display_name=display_name or pdk_id,
        layer_map_text=lm_text, drc_or_em_text="",
        node_nm=node_nm, transistor_arch=arch,
        core_vdd_v=core_vdd_v, io_vdd_v=io_vdd_v,
    )

    # Parse full GDS layer:datatype map & Virtuoso LSW layer_palette from real layermap!
    gds_map: Dict[str, str] = {}
    palette: List[Dict[str, Any]] = []
    seen_pal = set()
    metal_colors = ["#3b82f6", "#ec4899", "#10b981", "#f59e0b", "#8b5cf6", "#06b6d4", "#f97316", "#22d3ee", "#a78bfa", "#34d399", "#fb7185", "#fde047"]
    m_idx = 0
    for line in lm_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        lname, purp, lno_s, dt_s = parts[0], parts[1].lower(), parts[2], parts[3]
        if not (lno_s.isdigit() and dt_s.isdigit()):
            continue
        if purp not in ("drawing", "pin", "label"):
            continue
        gds_map[f"{lno_s}:{dt_s}"] = lname
        if purp == "drawing" and lname not in seen_pal and len(palette) < 90:
            seen_pal.add(lname)
            u = lname.upper()
            if "DUB" in u or "EXCL" in u or "DMY" in u or "BLK" in u:
                grp, col, alp, pat, z = "keepout", "#f59e0b", 0.08, "outline", 39
            elif u in ("DNW", "NW", "NWELL", "PW", "PWELL", "BFMOAT", "DG", "SN", "SP", "NP", "PP") or u.startswith(("LVT", "SVT", "HVT", "ULVT")):
                grp, col, alp, pat, z = "well", "#a855f7", 0.14, "hatch45", 2
            elif u in ("AA", "OD", "RX", "DIFF", "FIN"):
                grp, col, alp, pat, z = "feol", "#22c55e" if u != "FIN" else "#4ade80", 0.72, "solid", 6
            elif u in ("GT", "PO", "PC", "POLY1", "POLY2"):
                grp, col, alp, pat, z = "feol", "#ef4444", 0.86, "solid", 7
            elif u in ("M0", "M0G", "MD"):
                grp, col, alp, pat, z = "meol", "#06b6d4" if u != "M0G" else "#fbbf24", 0.80, "solid", 9
            elif u.startswith(("V", "CT", "CO", "CA", "TTV", "APV", "RV")) and not u.startswith("VDD"):
                grp, col, alp, pat, z = "via", "#f8fafc", 0.95, "viaX", 25
            else:
                grp = "metal"
                col = metal_colors[m_idx % len(metal_colors)]
                pat = "hatch45" if (m_idx % 2 == 0) else "hatch135"
                alp = 0.76
                z = 11 + min(m_idx, 24)
                m_idx += 1
            palette.append({"name": lname, "label": lname, "group": grp, "color": col, "alpha": alp, "pattern": pat, "z": z})

    if palette:
        prof["layer_palette"] = palette
    prof["gds_layer_map"] = gds_map
    grd_low = str(starrc_nxtgrd or "").lower()
    inferred_corner = (
        "RCMAX_ccworst" if "rcmax_ccworst" in grd_low
        else ("RCMAX_cworst" if "rcmax_cworst" in grd_low
              else ("RCMAX" if "rcmax" in grd_low
                    else ("CMAX" if "cmax" in grd_low
                          else ("TYPICAL" if "typical" in grd_low
                                else ("RCMIN" if "rcmin" in grd_low
                                      else ("CMIN" if "cmin" in grd_low else "RCMAX_ccworst"))))))
    )
    prof["signoff_decks"] = {
        "drc_deck": drc_deck, "ant_deck": ant_deck, "lvs_deck": lvs_deck,
        "starrc_nxtgrd": starrc_nxtgrd, "starrc_tran_map": starrc_tran_map, "pex_corner": inferred_corner,
    }
    prof["eda_paths"] = {
        "emx_proc": emx_proc,
        "calibre_drc": drc_deck,
        "calibre_ant": ant_deck,
        "calibre_lvs": lvs_deck,
        "starrc_nxtgrd": starrc_nxtgrd,
        "starrc_tran_map": starrc_tran_map,
        "layer_map": layermap_path,
    }
    prof["notes"] = f"零AI自动从服务器扫描解析生成（LayerMap 共解析 {len(gds_map)} 条 GDS 映射 / {len(palette)} 个可视化图层），已自动绑定 DRC/LVS/StarRC/EMX(.proc) 文件。"
    return validate_pdk_profile(prof)
