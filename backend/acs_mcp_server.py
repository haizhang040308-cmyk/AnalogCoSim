#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
acs_mcp_server.py — Zero-Dependency Standard MCP (Model Context Protocol) Server
for AnalogCoSim (JSON-RPC 2.0 over stdio).

Allows ANY MCP-compatible LLM harness — Antigravity, Claude Code, Cursor, Windsurf,
or DeepSeek Harness (HarnessAMS) — to call AnalogCoSim's deterministic post-layout
audit, StarRC .spf parasitic ablation, Calibre ERC classifier, GDSII reader,
Touchstone .s2p inspector, GSGSG T-Coil optimizer, 0-PDK self-check, and always-on
safety fence WITHOUT locking into a single vendor runtime!

Zero third-party dependencies (100% Python 3 stdlib).
"""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any, Dict, List, Optional

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.acs_selfcheck import run_zero_pdk_selfcheck
from backend.auto_ind_gen_v4 import optimize_gsgsg_tcoil
from backend.bus_supervisor import (
    audit_block_a_active,
    audit_block_b_emx,
    audit_block_c_topsim,
    audit_block_p_presim,
    classify_erc_findings,
)
from backend.pdk_manager import PROFILES_DIR, load_pdk_profile
from backend.pdk_parasitic_db import (
    DEMO_VERIFY_GEOMETRIES_180NM,
    audit_continuity_and_zero_branch,
    audit_em_and_irdrop_110c,
    build_default_unified_db,
    calibrate_dual_temp_tcr_from_spfs,
    eval_vg_diff_load_parasitics,
    generate_orthogonal_testkey_coupon,
    invert_unified_db_from_spf,
    predict_circuit_from_unified_db,
    recommend_gbw_optimal_geometry,
    scan_pdk_parasitic_sources,
    synthesize_demo_testkey_spf,
    synthesize_demo_verify_spf,
    verify_parasitic_db_accuracy,
)
from backend.pex_emx_co_inspector import (
    generate_ablation_spf,
    parse_dspf_parasitics,
    parse_touchstone_file,
)
from backend.presim_parasitic_predictor import (
    calibrate_predictor_from_spf,
    generate_pex_surrogate_netlist,
    predict_node_parasitics,
)
from backend.safety_fence import check_tool_call_safety
from backend.signoff_manager import parse_gds_bytes_to_colayout_state

SERVER_INFO = {
    "name": "analogcosim-mcp",
    "version": "2.5.0",
}
PROTOCOL_VERSION = "2024-11-05"

TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "acs_selfcheck",
        "description": "Run AnalogCoSim 7-stage zero-PDK golden self-check (runtime, open PDKs, GDSII, SPF ablation, D-Supervisor 2-round fuse, safety fence, pre-sim parasitic perception).",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "acs_parse_spf_and_ablate",
        "description": "Parse a StarRC/Calibre DSPF (.spf) netlist to compute Dijkstra equivalent R_eff, C_gnd, C_cpl, top coupling aggressors, and optionally generate a C_ONLY, R_ONLY, or NO_C_<NET> ablation netlist.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spf_text": {"type": "string", "description": "Raw DSPF .spf text (or supply spf_path)."},
                "spf_path": {"type": "string", "description": "Path to a local .spf file."},
                "ablation_mode": {"type": "string", "enum": ["NONE", "C_ONLY", "R_ONLY", "NO_C_NET"], "default": "NONE"},
                "target_net": {"type": "string", "description": "Target net name when ablation_mode=NO_C_NET."},
            },
        },
    },
    {
        "name": "acs_classify_calibre_erc",
        "description": "Classify Calibre LVS/ERC findings into 4 buckets: REAL_HAZARD (Soft-Connect/Floating Well/Missing Tap), KNOWN_DUMMY, INFO, and UNCLASSIFIED.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lvs_report_text": {"type": "string", "description": "Calibre .lvs.report / ERC summary text."},
                "lvs_report_path": {"type": "string", "description": "Optional path to local .lvs.report file."},
            },
        },
    },
    {
        "name": "acs_audit_block_signoff",
        "description": "Run AnalogCoSim's Independent Read-Only Supervisor (D) hard-evidence audit for block P_PRE_SIM, A_ACTIVE_LAYOUT, B_EMX_PASSIVE, or C_TOP_POSTSIM (anti-fake-postsim 4-factor check).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "block_id": {"type": "string", "enum": ["P_PRE_SIM", "A_ACTIVE_LAYOUT", "B_EMX_PASSIVE", "C_TOP_POSTSIM"]},
                "evidence": {"type": "object", "description": "Structured evidence dictionary for the selected block."},
            },
            "required": ["block_id", "evidence"],
        },
    },
    {
        "name": "acs_inspect_touchstone_s2p",
        "description": "Parse a Touchstone .s2p file to verify passivity (max |S| <= 1) and extract differential L(f), Q(f), SRF, and insertion loss.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "s2p_path": {"type": "string", "description": "Path to a local .s2p Touchstone file."},
            },
            "required": ["s2p_path"],
        },
    },
    {
        "name": "acs_optimize_gsgsg_tcoil",
        "description": "Synthesize a GSGSG-aware (100/125/150 um pitch) MFED Bridged T-Coil with CPW launch inductance absorption, EM/HBM metal width, and PDK-generic SKILL call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gsgsg_pitch_um": {"type": "number", "default": 100.0},
                "role": {"type": "string", "enum": ["RX_IN", "TX_OUT"], "default": "RX_IN"},
                "c_pad_ff": {"type": "number", "default": 30.0},
                "c_esd_ff": {"type": "number", "default": 50.0},
                "c_load_ff": {"type": "number", "default": 40.0},
                "pdk_id": {"type": "string", "default": "130nm"},
            },
        },
    },
    {
        "name": "acs_parse_gds_summary",
        "description": "Read a binary GDSII (.gds) file in pure Python without Virtuoso, returning top cell, bounding box, shape/label counts, and per-layer breakdown.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gds_path": {"type": "string", "description": "Path to local binary .gds file."},
                "pdk_id": {"type": "string", "default": "130nm"},
            },
            "required": ["gds_path"],
        },
    },
    {
        "name": "acs_check_safety_fence",
        "description": "Test a proposed tool command or file path against AnalogCoSim's always-on PDK, credential, bare-SSH, and .cdslck safety red lines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string"},
                "args": {"type": "object"},
            },
            "required": ["tool_name"],
        },
    },
    {
        "name": "acs_predict_presim_parasitics",
        "description": "Layout-Aware Pre-Sim Parasitic Perception: predict TYPICAL/RCMAX wire R, C_gnd, C_cpl, iso-width (m, nf) gate R_g*C_in sweet spot, predicted -3 dB BW impact, switchable pex_surrogate.scs netlist, and optional real-SPF calibration before drawing layout.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "net_name": {"type": "string", "default": "MID_P"},
                "pdk_id": {"type": "string", "default": "130nm"},
                "wire_len_um": {"type": "number", "default": 65.0},
                "wire_width_um": {"type": "number", "default": 1.2},
                "neighbor_spacing_um": {"type": "number", "default": 0.6},
                "overlap_len_um": {"type": "number", "default": 28.0},
                "r_load_ohm": {"type": "number", "default": 180.0},
                "c_intrinsic_ff": {"type": "number", "default": 110.0},
                "l_peak_ph": {"type": "number", "default": 1150.0},
                "m_mult": {"type": "integer", "default": 2},
                "nf_fingers": {"type": "integer", "default": 16},
                "w_finger_um": {"type": "number", "default": 2.0},
                "dual_gate_strap": {"type": "boolean", "default": True},
                "include_surrogate_scs": {"type": "boolean", "default": True},
                "calibrate_spf_path": {"type": "string", "description": "Optional extracted .spf file to calibrate predictor against real silicon layout."},
            },
        },
    },
    {
        "name": "acs_scan_pdk_parasitic_route",
        "description": "AnalogCoSim V2.3.1 Stage-A Three-Path PDK Scanner: inspect a PDK directory, explicit user-specified EMX .proc (primary + corner2), .itf/.ircx/.ict/Assura procfile+p2lvsfile/Calibre xRC rules, .map LayerMap, or .s2p/.s3p Touchstone files against 4 criteria (including partial #beginHide/use_encryption guards) and route to DIRECT_PARSE, HYBRID_CALIBRATION, or TESTKEY_PEX.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdk_dir": {"type": "string", "description": "Optional local PDK directory path."},
                "rule_file_path": {"type": "string", "description": "Optional explicit single .itf / .ircx / .ict / Assura procfile / Calibre xRC rules path (prevents multi-stack overwrite)."},
                "emx_proc_path": {"type": "string", "description": "Optional user-specified primary EMX .proc file path (plaintext parsed directly; encrypted bound into EMX calibration cmd)."},
                "emx_proc_corner2_path": {"type": "string", "description": "Optional second-corner EMX .proc path (e.g. RCMAX)."},
                "layermap_path": {"type": "string", "description": "Optional target PDK .map / .layermap path for exact Test-Key GDS layers."},
                "inline_files": {"type": "object", "description": "Optional dict of {filename: text} rule/EMX .proc/.ircx/.itf/.ict/procfile/p2lvsfile/Calibre xRC rules snippets."},
                "sparam_texts": {"type": "object", "description": "Optional dict of {filename: s2p/s3p text} to anchor EMX passive L/Q/SRF."},
                "pdk_id": {"type": "string", "default": "180nm"},
                "corner": {"type": "string", "default": "TYPICAL"},
            },
        },
    },
    {
        "name": "acs_generate_testkey_coupon",
        "description": "AnalogCoSim V2.3.1 Stage-B2: Generate a 6-in-1 Orthogonal Process Calibration Coupon (MOS local, 2-L/2-W metal lines, 3-spacing lateral pairs, cross-layer overlap plates, 2-count via chains, passive array) outputting binary GDSII, LVS SPICE, SKILL, and Calibre xRC / StarRC command decks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdk_id": {"type": "string", "default": "180nm"},
                "include_gds_b64": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "acs_build_verify_predict_pdk_db",
        "description": "AnalogCoSim V2.3.1 End-to-End Unified Process Parasitic DB Pipeline: invert/merge from Orthogonal Test-Key or arbitrary circuit .spf (Calibre xRC & StarRC, with routing-contamination detection), run split C_gnd/C_cpl/R & dual-corner/dual-temp Accuracy Verification Gate, and predict via 3 decoupled modes across 5 BEOL corners (TYPICAL/CMAX/CMIN/RCMAX/RCMIN) & temperature (tc1/tc2/tnom=25) with Planar/FinFET CPE dedup, series-stack abutment, DUMMY_TIED skip, Spectre multi= support, and Spectre-verified 0-error wrapper output.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdk_id": {"type": "string", "default": "180nm"},
                "corner": {"type": "string", "enum": ["TYPICAL", "CMAX", "CMIN", "RCMAX", "RCMIN"], "default": "TYPICAL"},
                "predict_corner": {"type": "string", "enum": ["TYPICAL", "CMAX", "CMIN", "RCMAX", "RCMIN"]},
                "temp_c": {"type": "number", "default": 25.0},
                "double_gate": {"type": "boolean", "default": True},
                "apply_cpe_dedup": {"type": "boolean", "default": True},
                "spf_text": {"type": "string", "description": "Optional extracted .spf text (Test-Key or arbitrary circuit)."},
                "spf_path": {"type": "string", "description": "Optional local .spf path."},
                "use_demo_testkey_spf": {"type": "boolean", "default": False},
                "verify_spf_text": {"type": "string", "description": "Optional ground-truth verification .spf text."},
                "hot_verify_spf_text": {"type": "string", "description": "Optional extreme-corner/high-temp verification .spf text."},
                "hot_corner": {"type": "string", "default": "RCMAX"},
                "hot_temp_c": {"type": "number", "default": 110.0},
                "predict_mode": {"type": "string", "enum": ["SCHEMATIC_ONLY", "FLOORPLAN_PREROUTE", "LAYOUT_GEOMETRY_FAST_CALC"], "default": "SCHEMATIC_ONLY"},
                "spice_netlist": {"type": "string", "description": "Arbitrary SPICE/Spectre subcircuit netlist (Planar or FinFET nfin) for SCHEMATIC_ONLY prediction."},
                "layout_geometries": {"type": "array", "description": "Optional per-net layout geometries for verification or Mode-3 fast calculation."},
                "continuous_solver_mode": {"type": "boolean", "default": False, "description": "Enable V2.4.0 C^inf smooth relaxation (zero integer-K step cliffs)."},
                "i_branch_ma": {"type": "number", "default": 0.0, "description": "DC branch current (mA) for auto K_trunk and Push-Pull Y-tree IR-drop audit."},
                "double_gate_frac": {"type": "number", "description": "Optional continuous double-gate fraction f_dg in [0.0..1.0]."},
                "layout_access_style": {"type": "string", "enum": ["HORIZONTAL_COMB", "VERTICAL_BAR_VIA", "AUTO"], "default": "HORIZONTAL_COMB", "description": "V2.5.0 Layout access style (Comb LAD=0.72 vs Bar-Via LAD=0.93)."},
                "sweep_nfin": {"type": "boolean", "default": False, "description": "V2.5.0 Asymmetric P/N multi-nfin (2/4/6/8) 0 mW sweep in GBW advisor."},
                "em_auto_bus": {"type": "boolean", "default": True, "description": "V2.5.0 Closed-loop 110C EM auto-bus widening feedback."},
                "run_gbw_advisor": {"type": "boolean", "default": False, "description": "Include V2.5.0 0 mW GBW tau_sum + Bar-Via + multi-nfin recommendation."},
                "run_em_audit": {"type": "boolean", "default": False, "description": "Include V2.4.0 110C EM / IR-Drop <-> capacitance guardrail."},
                "run_continuity_audit": {"type": "boolean", "default": False, "description": "Include V2.4.0 169-point continuous_solver_mode audit."},
                "run_vg_load": {"type": "boolean", "default": False, "description": "Include V2.5.0 center virtual-ground differential load (RLOAD_VG_DIFF) evaluation."},
                "run_dual_temp_tcr": {"type": "boolean", "default": False, "description": "Include V2.5.0 dual-temp (25C->110C) MOL/Via vs upper-Cu TCR decoupling."},
            },
        },
    },
]


def _safe_read_text(path_str: str) -> str:
    chk = check_tool_call_safety("read_file", {"path": path_str})
    if not chk["allowed"]:
        raise PermissionError(f"[{chk['rule_id']}] {chk['reason']}")
    p = pathlib.Path(path_str)
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {path_str}")
    return p.read_text(encoding="utf-8", errors="replace")


def execute_mcp_tool(name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    args = arguments or {}
    # Pre-execute always-on safety fence on every tool call (except the fence tester itself)
    if name != "acs_check_safety_fence":
        fence = check_tool_call_safety(name, args)
        if not fence["allowed"]:
            return {"ok": False, "blocked_by_safety_fence": True, **fence}

    if name == "acs_selfcheck":
        return run_zero_pdk_selfcheck()

    if name == "acs_parse_spf_and_ablate":
        spf_text = args.get("spf_text") or ""
        if not spf_text and args.get("spf_path"):
            spf_text = _safe_read_text(str(args["spf_path"]))
        parsed = parse_dspf_parasitics(spf_text)
        mode = str(args.get("ablation_mode", "NONE")).upper()
        ablation_preview = ""
        if mode in ("C_ONLY", "R_ONLY", "NO_C_NET"):
            ab_full = generate_ablation_spf(spf_text, mode=mode, target_net=str(args.get("target_net", "")))
            ablation_preview = ab_full[:2000]
        return {
            "ok": True,
            "net_count": parsed.get("net_count", len(parsed.get("nets", []))),
            "top_nets": parsed.get("nets", [])[:10],
            "ablation_mode": mode,
            "ablation_preview": ablation_preview,
        }

    if name == "acs_classify_calibre_erc":
        txt = args.get("lvs_report_text") or ""
        if not txt and args.get("lvs_report_path"):
            txt = _safe_read_text(str(args["lvs_report_path"]))
        return {"ok": True, **classify_erc_findings(txt)}

    if name == "acs_audit_block_signoff":
        bid = str(args.get("block_id", "")).upper()
        ev = args.get("evidence") or {}
        if bid == "P_PRE_SIM":
            return {"ok": True, **audit_block_p_presim(ev)}
        if bid == "A_ACTIVE_LAYOUT":
            return {"ok": True, **audit_block_a_active(ev)}
        if bid == "B_EMX_PASSIVE":
            return {"ok": True, **audit_block_b_emx(ev)}
        if bid == "C_TOP_POSTSIM":
            return {"ok": True, **audit_block_c_topsim(ev)}
        raise ValueError(f"Unknown block_id: {bid}")

    if name == "acs_inspect_touchstone_s2p":
        s2p_path = str(args["s2p_path"])
        chk = check_tool_call_safety("read_file", {"path": s2p_path})
        if not chk["allowed"]:
            raise PermissionError(f"[{chk['rule_id']}] {chk['reason']}")
        res = parse_touchstone_file(pathlib.Path(s2p_path))
        return {"ok": True, **res}

    if name == "acs_optimize_gsgsg_tcoil":
        pdk_id = str(args.get("pdk_id", "130nm"))
        pdk = load_pdk_profile(pdk_id, PROFILES_DIR)
        res = optimize_gsgsg_tcoil(
            gsgsg_pitch_um=float(args.get("gsgsg_pitch_um", 100.0)),
            role=str(args.get("role", "RX_IN")),
            c_pad_ff=float(args.get("c_pad_ff", 30.0)),
            c_esd_ff=float(args.get("c_esd_ff", 50.0)),
            c_load_ff=float(args.get("c_load_ff", 40.0)),
            pdk_profile=pdk,
        )
        return {"ok": True, **res}

    if name == "acs_parse_gds_summary":
        gds_path = str(args["gds_path"])
        chk = check_tool_call_safety("read_file", {"path": gds_path})
        if not chk["allowed"]:
            raise PermissionError(f"[{chk['rule_id']}] {chk['reason']}")
        p = pathlib.Path(gds_path)
        if not p.is_file():
            raise FileNotFoundError(f"GDS file not found: {gds_path}")
        pdk = load_pdk_profile(str(args.get("pdk_id", "130nm")), PROFILES_DIR)
        st = parse_gds_bytes_to_colayout_state(p.read_bytes(), active_pdk=pdk, source_path=str(p))
        layer_counts: Dict[str, int] = {}
        for sh in st.get("oa_shapes", []):
            lyr = str(sh.get("l") or sh.get("layer") or "UNK")
            layer_counts[lyr] = layer_counts.get(lyr, 0) + 1
        return {
            "ok": True,
            "top_cell": st.get("project", {}).get("top_core", ""),
            "die_bbox_um": st.get("project", {}).get("die_bbox", []),
            "shape_count": len(st.get("oa_shapes", [])),
            "label_count": len(st.get("oa_labels", [])),
            "layer_counts": layer_counts,
        }

    if name == "acs_check_safety_fence":
        return check_tool_call_safety(str(args.get("tool_name", "")), args.get("args") or {})

    if name == "acs_predict_presim_parasitics":
        pred = predict_node_parasitics(
            net_name=str(args.get("net_name", "MID_P")),
            pdk_id=str(args.get("pdk_id", "130nm")),
            wire_len_um=float(args.get("wire_len_um", 65.0)),
            wire_width_um=float(args.get("wire_width_um", 1.2)),
            neighbor_spacing_um=float(args.get("neighbor_spacing_um", 0.6)),
            overlap_len_um=float(args.get("overlap_len_um", 28.0)),
            r_load_ohm=float(args.get("r_load_ohm", 180.0)),
            c_intrinsic_ff=float(args.get("c_intrinsic_ff", 110.0)),
            l_peak_ph=float(args.get("l_peak_ph", 1150.0)),
            m_mult=int(args.get("m_mult", 2)),
            nf_fingers=int(args.get("nf_fingers", 16)),
            w_finger_um=float(args.get("w_finger_um", 2.0)),
            dual_gate_strap=bool(args.get("dual_gate_strap", True)),
        )
        out: Dict[str, Any] = {"ok": True, "prediction": pred}
        if args.get("include_surrogate_scs", True):
            out["surrogate_scs"] = generate_pex_surrogate_netlist([pred], corner="rcmax")
        if args.get("calibrate_spf_path"):
            spf_txt = _safe_read_text(str(args["calibrate_spf_path"]))
            out["calibration"] = calibrate_predictor_from_spf(pred, spf_txt, corner="rcmax")
        return out

    if name == "acs_scan_pdk_parasitic_route":
        for pk in ("pdk_dir", "rule_file_path", "emx_proc_path", "emx_proc_corner2_path", "layermap_path"):
            pv = str(args.get(pk) or "").strip()
            if pv:
                chk = check_tool_call_safety("read_file", {"path": pv})
                if not chk["allowed"]:
                    raise PermissionError(f"[{chk['rule_id']}] {chk['reason']}")
        return scan_pdk_parasitic_sources(
            pdk_dir=str(args.get("pdk_dir") or "").strip(),
            inline_files=args.get("inline_files") or {},
            pdk_id=str(args.get("pdk_id", "180nm")),
            corner=str(args.get("corner", "TYPICAL")),
            emx_proc_path=str(args.get("emx_proc_path") or "").strip(),
            emx_proc_corner2_path=str(args.get("emx_proc_corner2_path") or "").strip(),
            rule_file_path=str(args.get("rule_file_path") or "").strip(),
            layermap_path=str(args.get("layermap_path") or "").strip(),
            sparam_texts=args.get("sparam_texts") or {},
        )

    if name == "acs_generate_testkey_coupon":
        pdk_id = str(args.get("pdk_id", "180nm"))
        try:
            pdk_prof = load_pdk_profile(pdk_id, PROFILES_DIR)
        except Exception:
            pdk_prof = None
        return generate_orthogonal_testkey_coupon(
            pdk_profile=pdk_prof,
            pdk_id=pdk_id,
            include_gds_b64=bool(args.get("include_gds_b64", False)),
        )

    if name == "acs_build_verify_predict_pdk_db":
        pdk_id = str(args.get("pdk_id", "180nm"))
        corner = str(args.get("corner", "TYPICAL"))
        spf_txt = str(args.get("spf_text") or "").strip()
        if not spf_txt and args.get("spf_path"):
            spf_txt = _safe_read_text(str(args["spf_path"]))
        if not spf_txt and bool(args.get("use_demo_testkey_spf", False)):
            spf_txt = synthesize_demo_testkey_spf(pdk_id=pdk_id, corner=corner)
        if spf_txt:
            inv = invert_unified_db_from_spf(spf_txt, pdk_id=pdk_id, corner=corner)
            db = inv["db"]
        else:
            inv = {"ok": True, "mode": "DEFAULT_DB", "updated_count": 0}
            db = build_default_unified_db(pdk_id=pdk_id, corner=corner)
        ver_res = None
        geoms = args.get("layout_geometries") or DEMO_VERIFY_GEOMETRIES_180NM
        temp_c = float(args.get("temp_c", 25.0))
        double_gate = bool(args.get("double_gate", True))
        apply_cpe_dedup = bool(args.get("apply_cpe_dedup", True))
        hot_corner = str(args.get("hot_corner", "RCMAX"))
        hot_temp_c = float(args.get("hot_temp_c", 110.0))
        if args.get("verify_spf_text"):
            ver_res = verify_parasitic_db_accuracy(
                db, str(args["verify_spf_text"]), layout_geometries=geoms,
                temp_c=temp_c, double_gate=double_gate,
                hot_ground_truth_spf=str(args.get("hot_verify_spf_text") or ""),
                hot_corner=hot_corner, hot_temp_c=hot_temp_c,
            )["verification"]
        elif bool(args.get("use_demo_testkey_spf", False)):
            ver_res = verify_parasitic_db_accuracy(
                db, synthesize_demo_verify_spf(db, temp_c=temp_c), layout_geometries=geoms,
                temp_c=temp_c, double_gate=double_gate,
            )["verification"]
        pred_res = None
        acc_style = str(args.get("layout_access_style") or "HORIZONTAL_COMB")
        em_auto = bool(args.get("em_auto_bus", True))
        if args.get("spice_netlist") or args.get("layout_geometries"):
            pred_res = predict_circuit_from_unified_db(
                db=db,
                mode=str(args.get("predict_mode", "SCHEMATIC_ONLY")),
                spice_netlist=str(args.get("spice_netlist") or ""),
                layout_geometries=geoms,
                corner=str(args.get("predict_corner") or corner),
                temp_c=temp_c,
                double_gate=double_gate,
                apply_cpe_dedup=apply_cpe_dedup,
                double_gate_frac=float(args["double_gate_frac"]) if args.get("double_gate_frac") is not None else None,
                continuous_solver_mode=bool(args.get("continuous_solver_mode", False)),
                i_branch_ma=float(args.get("i_branch_ma", 0.0)),
                layout_access_style="VERTICAL_BAR_VIA" if acc_style.upper() == "VERTICAL_BAR_VIA" else "HORIZONTAL_COMB",
                em_auto_bus=em_auto,
            )
        out_v24: Dict[str, Any] = {
            "ok": True,
            "inversion": {k: v for k, v in inv.items() if k != "db"},
            "db_meta": db.get("meta"),
            "verification": ver_res,
            "prediction": pred_res,
        }
        if bool(args.get("run_gbw_advisor", False)):
            out_v24["gbw_advisor"] = recommend_gbw_optimal_geometry(
                db, corner=str(args.get("predict_corner") or corner), temp_c=temp_c,
                layout_access_style=acc_style, sweep_nfin=bool(args.get("sweep_nfin", False)), em_auto_bus=em_auto,
            )
        if bool(args.get("run_em_audit", False)):
            out_v24["em_audit"] = audit_em_and_irdrop_110c(db, i_dc_ma=max(float(args.get("i_branch_ma", 22.0)), 1.0), width_um=0.88, corner=str(args.get("predict_corner") or corner), temp_c=temp_c)
        if bool(args.get("run_continuity_audit", False)):
            out_v24["continuity_audit"] = audit_continuity_and_zero_branch(db, temp_c=temp_c)
        if bool(args.get("run_vg_load", False)):
            out_v24["vg_diff_load"] = eval_vg_diff_load_parasitics(db, corner=str(args.get("predict_corner") or corner), temp_c=temp_c)
        if bool(args.get("run_dual_temp_tcr", False)):
            cor_eff = str(args.get("predict_corner") or corner)
            tcr = calibrate_dual_temp_tcr_from_spfs(
                db,
                synthesize_demo_testkey_spf(pdk_id=pdk_id, corner=cor_eff, tool_style="STARRC", temp_c=25.0),
                synthesize_demo_testkey_spf(pdk_id=pdk_id, corner=cor_eff, tool_style="STARRC", temp_c=110.0),
            )
            out_v24["dual_temp_tcr"] = {k: v for k, v in tcr.items() if k != "db"}
        return out_v24

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_jsonrpc_message(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pure-function JSON-RPC 2.0 handler (also directly unit-testable without subprocess)."""
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    try:
        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOL_SPECS}
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            out = execute_mcp_tool(tname, targs)
            result = {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                "isError": not bool(out.get("ok", out.get("allowed", True))),
            }
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": str(exc)},
        }


def serve_stdio() -> None:
    """Run MCP server over stdin/stdout (supports both NDJSON and Content-Length framing)."""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        line = stdin.readline()
        if not line:
            break
        s = line.decode("utf-8", errors="replace").strip()
        if not s:
            continue
        if s.lower().startswith("content-length:"):
            length = int(s.split(":", 1)[1].strip())
            while True:
                hdr = stdin.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdin.read(length).decode("utf-8", errors="replace")
            msg = json.loads(body)
            resp = handle_jsonrpc_message(msg)
            if resp is not None:
                raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                stdout.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
                stdout.flush()
        else:
            msg = json.loads(s)
            resp = handle_jsonrpc_message(msg)
            if resp is not None:
                stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                stdout.flush()


if __name__ == "__main__":
    serve_stdio()
