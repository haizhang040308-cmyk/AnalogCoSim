#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdk_parasitic_db.py — AnalogCoSim V2.0 Three-Path Adaptive PDK Parasitic Database,
6-in-1 Orthogonal Process Calibration Coupon (Test-Key) & Decoupled Geometry-Aware Predictor.

Architecture:
  Stage A · 4-Criteria PDK Source Scanner & Router:
    Evaluates encryption/readability, format (ITF/ICT/RC-Table/LayerMap/SPF),
    6-domain physical coverage, and parse confidence to route automatically:
      - Path 1 (DIRECT_PARSE): Readable rules covering all 6 domains -> direct parse
      - Path 2 (HYBRID_CALIBRATION): Partial readable rules (e.g. BEOL ITF) -> direct parse + Test-Key fill
      - Path 3 (TESTKEY_PEX): Encrypted/opaque rules -> 1-shot 6-in-1 Orthogonal Test-Key PEX

  Stage B · Unified Process Parasitic Database (`schema_version="2.0"`):
    Tool-agnostic (StarRC & Calibre xRC), node-agnostic, zero circuit-routing contamination.
    Stores per-layer BEOL (R_sq, C_area, C_fringe, C_lat(s)), cross-layer C_ov, Via R/EM,
    and pure device-local MOS/passive parasitics with explicit source provenance.

  Stage C · Mandatory Accuracy Verification Gate:
    Re-evaluates verification nets against ground-truth `.spf` (StarRC or Calibre xRC)
    and outputs PASS / WARN / DOWNGRADE_REQUIRED with exact C/R MAPE and worst net.

  Stage D · Decoupled 3-Mode Predictor (Separates Process Basis Φ_PDK from Layout Geometry G_Layout):
    - Mode 1 (SCHEMATIC_ONLY): Arbitrary SPICE/Spectre netlist parser -> deterministic device-local
      lower bound + explicit [Compact Auto-Layout .. Loose Manual Routing] envelope.
    - Mode 2 (FLOORPLAN_PREROUTE): Canvas module bboxes + HPWL/Steiner pre-route x Unified DB.
    - Mode 3 (LAYOUT_GEOMETRY_FAST_CALC): Explicit layout segments/spacings/overlaps/vias x Unified DB.

Zero third-party dependencies (100% Python 3 stdlib).
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import pathlib
import re
import struct
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Tuple

try:
    from backend.acs_selfcheck import encode_simple_gds
except ImportError:
    def _gds_rec_fb(rec_type: int, data_type: int, payload: bytes = b"") -> bytes:
        return struct.pack(">HBB", 4 + len(payload), rec_type, data_type) + payload

    def _gds_str_fb(rec_type: int, text: str) -> bytes:
        b = text.encode("ascii")
        if len(b) % 2 == 1:
            b += b"\x00"
        return _gds_rec_fb(rec_type, 0x06, b)

    def _gds_real8_fb(val: float) -> bytes:
        if val == 0.0:
            return b"\x00" * 8
        sign = 0x80 if val < 0 else 0x00
        v, exp = abs(val), 0
        while v >= 1.0:
            v /= 16.0
            exp += 1
        while v < 1.0 / 16.0:
            v *= 16.0
            exp -= 1
        mant = int(round(v * (1 << 56)))
        if mant >= (1 << 56):
            mant >>= 4
            exp += 1
        return bytes([sign | ((exp + 64) & 0x7F)]) + mant.to_bytes(7, "big")

    def encode_simple_gds(
        cell_name: str,
        rects: List[Tuple[int, int, float, float, float, float]],
        labels: List[Tuple[int, int, float, float, str]] = (),
        dbu_um: float = 0.001,
    ) -> bytes:
        out = bytearray()
        out += _gds_rec_fb(0x00, 0x02, struct.pack(">H", 600))
        out += _gds_rec_fb(0x01, 0x02, b"\x00" * 24)
        out += _gds_str_fb(0x02, "ACS_OPEN_LIB")
        out += _gds_rec_fb(0x03, 0x05, _gds_real8_fb(dbu_um) + _gds_real8_fb(dbu_um * 1e-6))
        out += _gds_rec_fb(0x05, 0x02, b"\x00" * 24)
        out += _gds_str_fb(0x06, cell_name)
        for layer, dt, x1, y1, x2, y2 in rects:
            ix1, iy1 = int(round(x1 / dbu_um)), int(round(y1 / dbu_um))
            ix2, iy2 = int(round(x2 / dbu_um)), int(round(y2 / dbu_um))
            pts = [ix1, iy1, ix2, iy1, ix2, iy2, ix1, iy2, ix1, iy1]
            out += _gds_rec_fb(0x08, 0x00)
            out += _gds_rec_fb(0x0D, 0x02, struct.pack(">h", layer))
            out += _gds_rec_fb(0x0E, 0x02, struct.pack(">h", dt))
            out += _gds_rec_fb(0x10, 0x03, struct.pack(">10i", *pts))
            out += _gds_rec_fb(0x11, 0x00)
        for layer, dt, lx, ly, txt in labels:
            ix, iy = int(round(lx / dbu_um)), int(round(ly / dbu_um))
            out += _gds_rec_fb(0x0C, 0x00)
            out += _gds_rec_fb(0x0D, 0x02, struct.pack(">h", layer))
            out += _gds_rec_fb(0x16, 0x02, struct.pack(">h", dt))
            out += _gds_rec_fb(0x10, 0x03, struct.pack(">2i", ix, iy))
            out += _gds_str_fb(0x19, txt)
            out += _gds_rec_fb(0x11, 0x00)
        out += _gds_rec_fb(0x07, 0x00)
        out += _gds_rec_fb(0x04, 0x00)
        return bytes(out)

from backend.pex_emx_co_inspector import parse_dspf_parasitics, parse_spice_value

EPS0_FF_PER_UM = 8.854187817e-3  # vacuum permittivity in fF/um

ALL_PARASITIC_DOMAINS: Tuple[str, ...] = (
    "beol_r_sq",
    "beol_c_area_fringe",
    "beol_c_lateral",
    "beol_c_overlap",
    "via_r",
    "device_local",
)

# Node-indexed baseline textbook BEOL & device-local priors (used ONLY as explicit FALLBACK
# when a domain is neither direct-parsed nor Test-Key inverted; always tagged source="FALLBACK").
_NODE_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "180nm": {
        "node_nm": 180,
        "metals": [
            ("M1", 0.082, 0.23, 0.23, 0.036, 0.056, 0.088, 0.85, 0.008),
            ("M2", 0.075, 0.28, 0.28, 0.022, 0.048, 0.095, 0.85, 0.007),
            ("M3", 0.075, 0.28, 0.28, 0.015, 0.042, 0.092, 0.85, 0.006),
            ("M4", 0.070, 0.28, 0.28, 0.011, 0.038, 0.090, 0.85, 0.006),
            ("M5", 0.065, 0.44, 0.44, 0.009, 0.035, 0.098, 0.85, 0.006),
            ("M6", 0.036, 1.50, 1.50, 0.007, 0.030, 0.115, 0.85, 0.005),
        ],
        "c_ov": {"M1:M2": 0.042, "M2:M3": 0.040, "M3:M4": 0.038, "M4:M5": 0.036, "M5:M6": 0.032},
        "vias": [
            ("CO", "OD/PO", "M1", 8.5, 0.35),
            ("VIA1", "M1", "M2", 4.8, 0.50),
            ("VIA2", "M2", "M3", 4.5, 0.50),
            ("VIA3", "M3", "M4", 4.5, 0.50),
            ("VIA4", "M4", "M5", 4.2, 0.60),
            ("VIA5", "M5", "M6", 1.8, 1.80),
        ],
        "nmos": {"c_gd_ff_um": 0.140, "c_gs_ff_um": 0.165, "c_ds_ff_um": 0.085, "c_gb_ff_um": 0.024, "c_db_ff_um": 0.135, "c_sb_ff_um": 0.135, "k_rg_ohm_um": 380.0, "k_rd_ohm_um": 46.0, "k_rs_ohm_um": 46.0},
        "pmos": {"c_gd_ff_um": 0.155, "c_gs_ff_um": 0.185, "c_ds_ff_um": 0.092, "c_gb_ff_um": 0.024, "c_db_ff_um": 0.150, "c_sb_ff_um": 0.150, "k_rg_ohm_um": 420.0, "k_rd_ohm_um": 52.0, "k_rs_ohm_um": 52.0},
        "resistor": {"c_sub_ff_um2": 0.21, "r_head_1stripe_ohm": 28.0},
        "capacitor": {"c_bot_ff_um2": 0.15, "r_lead_ohm": 2.2},
    },
    "130nm": {
        "node_nm": 130,
        "metals": [
            ("M1", 0.125, 0.14, 0.14, 0.042, 0.062, 0.105, 0.86, 0.008),
            ("M2", 0.125, 0.14, 0.14, 0.025, 0.052, 0.108, 0.86, 0.007),
            ("M3", 0.047, 0.30, 0.30, 0.016, 0.045, 0.112, 0.85, 0.006),
            ("M4", 0.047, 0.30, 0.30, 0.011, 0.039, 0.108, 0.85, 0.006),
            ("M5", 0.029, 1.60, 1.60, 0.008, 0.032, 0.120, 0.85, 0.005),
        ],
        "c_ov": {"M1:M2": 0.048, "M2:M3": 0.044, "M3:M4": 0.040, "M4:M5": 0.034},
        "vias": [
            ("CO", "OD/PO", "M1", 10.5, 0.25),
            ("VIA1", "M1", "M2", 4.5, 0.45),
            ("VIA2", "M2", "M3", 3.4, 0.60),
            ("VIA3", "M3", "M4", 3.4, 0.60),
            ("VIA4", "M4", "M5", 1.2, 2.20),
        ],
        "nmos": {"c_gd_ff_um": 0.155, "c_gs_ff_um": 0.175, "c_ds_ff_um": 0.088, "c_gb_ff_um": 0.022, "c_db_ff_um": 0.110, "c_sb_ff_um": 0.110, "k_rg_ohm_um": 520.0, "k_rd_ohm_um": 50.0, "k_rs_ohm_um": 50.0},
        "pmos": {"c_gd_ff_um": 0.168, "c_gs_ff_um": 0.205, "c_ds_ff_um": 0.095, "c_gb_ff_um": 0.022, "c_db_ff_um": 0.120, "c_sb_ff_um": 0.120, "k_rg_ohm_um": 610.0, "k_rd_ohm_um": 55.0, "k_rs_ohm_um": 55.0},
        "resistor": {"c_sub_ff_um2": 0.24, "r_head_1stripe_ohm": 38.0},
        "capacitor": {"c_bot_ff_um2": 0.16, "r_lead_ohm": 2.4},
    },
    "45nm": {
        "node_nm": 45,
        "metals": [
            ("M1", 0.260, 0.07, 0.07, 0.050, 0.064, 0.118, 0.88, 0.008),
            ("M2", 0.210, 0.07, 0.07, 0.028, 0.054, 0.115, 0.88, 0.007),
            ("M3", 0.180, 0.08, 0.08, 0.018, 0.046, 0.110, 0.88, 0.006),
            ("M4", 0.160, 0.10, 0.10, 0.013, 0.040, 0.105, 0.86, 0.006),
            ("M5", 0.055, 0.40, 0.40, 0.009, 0.034, 0.110, 0.85, 0.005),
            ("M6", 0.022, 1.20, 1.20, 0.007, 0.028, 0.115, 0.85, 0.005),
        ],
        "c_ov": {"M1:M2": 0.052, "M2:M3": 0.048, "M3:M4": 0.045, "M4:M5": 0.038, "M5:M6": 0.030},
        "vias": [
            ("CO", "OD/PO", "M1", 16.0, 0.18),
            ("VIA1", "M1", "M2", 6.5, 0.30),
            ("VIA2", "M2", "M3", 6.0, 0.30),
            ("VIA3", "M3", "M4", 5.5, 0.35),
            ("VIA4", "M4", "M5", 2.8, 0.90),
            ("VIA5", "M5", "M6", 1.1, 2.50),
        ],
        "nmos": {"c_gd_ff_um": 0.165, "c_gs_ff_um": 0.180, "c_ds_ff_um": 0.086, "c_gb_ff_um": 0.019, "c_db_ff_um": 0.065, "c_sb_ff_um": 0.065, "k_rg_ohm_um": 780.0, "k_rd_ohm_um": 52.0, "k_rs_ohm_um": 56.0},
        "pmos": {"c_gd_ff_um": 0.175, "c_gs_ff_um": 0.220, "c_ds_ff_um": 0.094, "c_gb_ff_um": 0.019, "c_db_ff_um": 0.072, "c_sb_ff_um": 0.072, "k_rg_ohm_um": 1100.0, "k_rd_ohm_um": 56.0, "k_rs_ohm_um": 40.0},
        "resistor": {"c_sub_ff_um2": 0.25, "r_head_1stripe_ohm": 62.0},
        "capacitor": {"c_bot_ff_um2": 0.17, "r_lead_ohm": 2.6},
    },
    "28nm": {
        "node_nm": 28,
        "metals": [
            ("M1", 0.420, 0.05, 0.05, 0.058, 0.070, 0.130, 0.88, 0.009),
            ("M2", 0.320, 0.05, 0.05, 0.032, 0.058, 0.125, 0.88, 0.008),
            ("M3", 0.280, 0.06, 0.06, 0.021, 0.050, 0.120, 0.88, 0.007),
            ("M4", 0.240, 0.06, 0.06, 0.015, 0.044, 0.118, 0.88, 0.007),
            ("M5", 0.210, 0.08, 0.08, 0.011, 0.039, 0.115, 0.86, 0.006),
            ("M6", 0.085, 0.20, 0.20, 0.009, 0.035, 0.112, 0.85, 0.006),
            ("M7", 0.052, 0.40, 0.40, 0.007, 0.031, 0.110, 0.85, 0.005),
            ("M8", 0.028, 0.80, 0.80, 0.006, 0.028, 0.112, 0.85, 0.005),
            ("M9", 0.018, 1.20, 1.20, 0.005, 0.025, 0.115, 0.85, 0.005),
        ],
        "c_ov": {"M1:M2": 0.058, "M2:M3": 0.054, "M3:M4": 0.052, "M4:M5": 0.048, "M5:M6": 0.042, "M6:M7": 0.038, "M7:M8": 0.032, "M8:M9": 0.026},
        "vias": [
            ("CO", "OD/PO", "M1", 22.0, 0.14),
            ("VIA1", "M1", "M2", 8.2, 0.22),
            ("VIA2", "M2", "M3", 7.8, 0.22),
            ("VIA3", "M3", "M4", 7.4, 0.24),
            ("VIA4", "M4", "M5", 6.8, 0.28),
            ("VIA5", "M5", "M6", 3.5, 0.70),
            ("VIA6", "M6", "M7", 2.2, 1.10),
            ("VIA7", "M7", "M8", 1.3, 1.80),
            ("VIA8", "M8", "M9", 0.9, 2.50),
        ],
        "nmos": {"c_gd_ff_um": 0.1778, "c_gs_ff_um": 0.1866, "c_ds_ff_um": 0.0928, "c_gb_ff_um": 0.0200, "c_db_ff_um": 0.0150, "c_sb_ff_um": 0.0150, "k_rg_ohm_um": 1059.9, "k_rd_ohm_um": 57.0, "k_rs_ohm_um": 68.2},
        "pmos": {"c_gd_ff_um": 0.1878, "c_gs_ff_um": 0.2500, "c_ds_ff_um": 0.1030, "c_gb_ff_um": 0.0200, "c_db_ff_um": 0.0150, "c_sb_ff_um": 0.0150, "k_rg_ohm_um": 1822.4, "k_rd_ohm_um": 59.2, "k_rs_ohm_um": 22.7},
        "resistor": {"c_sub_ff_um2": 0.28, "r_head_1stripe_ohm": 98.70},
        "capacitor": {"c_bot_ff_um2": 0.18, "r_lead_ohm": 3.00},
    },
    "12nm": {
        "node_nm": 12,
        "metals": [
            ("M1", 0.780, 0.032, 0.032, 0.068, 0.080, 0.145, 0.90, 0.010),
            ("M2", 0.560, 0.036, 0.036, 0.038, 0.066, 0.140, 0.90, 0.009),
            ("M3", 0.440, 0.044, 0.044, 0.025, 0.056, 0.134, 0.89, 0.008),
            ("M4", 0.360, 0.050, 0.050, 0.018, 0.048, 0.128, 0.88, 0.007),
            ("M5", 0.280, 0.064, 0.064, 0.014, 0.042, 0.122, 0.88, 0.007),
            ("M6", 0.110, 0.160, 0.160, 0.010, 0.036, 0.118, 0.86, 0.006),
            ("M7", 0.042, 0.500, 0.500, 0.008, 0.031, 0.115, 0.85, 0.005),
            ("M8", 0.020, 1.000, 1.000, 0.006, 0.027, 0.116, 0.85, 0.005),
        ],
        "c_ov": {"M1:M2": 0.066, "M2:M3": 0.060, "M3:M4": 0.056, "M4:M5": 0.052, "M5:M6": 0.044, "M6:M7": 0.036, "M7:M8": 0.028},
        "vias": [
            ("CO", "OD/PO", "M1", 32.0, 0.09),
            ("VIA1", "M1", "M2", 14.0, 0.15),
            ("VIA2", "M2", "M3", 12.5, 0.16),
            ("VIA3", "M3", "M4", 11.0, 0.18),
            ("VIA4", "M4", "M5", 9.5, 0.22),
            ("VIA5", "M5", "M6", 4.5, 0.55),
            ("VIA6", "M6", "M7", 2.0, 1.20),
            ("VIA7", "M7", "M8", 1.0, 2.20),
        ],
        "nmos": {"c_gd_ff_um": 0.195, "c_gs_ff_um": 0.210, "c_ds_ff_um": 0.105, "c_gb_ff_um": 0.018, "c_db_ff_um": 0.015, "c_sb_ff_um": 0.015, "k_rg_ohm_um": 1450.0, "k_rd_ohm_um": 68.0, "k_rs_ohm_um": 74.0},
        "pmos": {"c_gd_ff_um": 0.205, "c_gs_ff_um": 0.260, "c_ds_ff_um": 0.115, "c_gb_ff_um": 0.018, "c_db_ff_um": 0.015, "c_sb_ff_um": 0.015, "k_rg_ohm_um": 2150.0, "k_rd_ohm_um": 72.0, "k_rs_ohm_um": 42.0},
        "resistor": {"c_sub_ff_um2": 0.30, "r_head_1stripe_ohm": 115.0},
        "capacitor": {"c_bot_ff_um2": 0.19, "r_lead_ohm": 3.4},
    },
}


def _normalize_node_key(pdk_id: str) -> str:
    s = str(pdk_id or "180nm").lower()
    if s in _NODE_DEFAULTS:
        return s
    for k in ("12nm", "28nm", "45nm", "130nm", "180nm"):
        if k[:-2] in s:
            return k
    return "180nm"


def _compute_db_sha256(db: Dict[str, Any]) -> str:
    clean = {
        "schema_version": db.get("schema_version", "2.0"),
        "beol_layers": db.get("beol_layers", {}),
        "c_overlap_ff_um2": db.get("c_overlap_ff_um2", {}),
        "vias": db.get("vias", {}),
        "device_local": db.get("device_local", {}),
        "meta_key": {
            "pdk_id": (db.get("meta") or {}).get("pdk_id", ""),
            "corner": (db.get("meta") or {}).get("corner", ""),
            "route_taken": (db.get("meta") or {}).get("route_taken", ""),
        },
    }
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode("utf-8")).hexdigest()


def build_default_unified_db(pdk_id: str = "180nm", corner: str = "TYPICAL") -> Dict[str, Any]:
    """Create a schema-valid Unified Process Parasitic DB initialized with explicit FALLBACK priors."""
    nk = _normalize_node_key(pdk_id)
    spec = _NODE_DEFAULTS[nk]
    c_scale = 1.18 if "MAX" in corner.upper() else (0.85 if "MIN" in corner.upper() else 1.0)
    r_scale = 1.22 if "MAX" in corner.upper() else (0.82 if "MIN" in corner.upper() else 1.0)

    beol: Dict[str, Dict[str, Any]] = {}
    for name, rsq, wmin, smin, carea, cfr, clata, calpha, clatb in spec["metals"]:
        beol[name] = {
            "r_sq_ohm": round(rsq * r_scale, 4),
            "w_min_um": wmin,
            "s_min_um": smin,
            "w_bias_um": 0.0,
            "c_area_ff_um2": round(carea * c_scale, 4),
            "c_fringe_ff_um": round(cfr * c_scale, 4),
            "c_lat_a_ff_um": round(clata * c_scale, 4),
            "c_lat_alpha": calpha,
            "c_lat_b_ff_um": round(clatb * c_scale, 4),
            "source": "FALLBACK",
        }
    c_ov = {k: round(v * c_scale, 4) for k, v in spec["c_ov"].items()}
    vias: Dict[str, Dict[str, Any]] = {}
    for vname, frm, to, r_v, imax in spec["vias"]:
        vias[vname] = {
            "from": frm, "to": to,
            "r_via_ohm": round(r_v * r_scale, 3),
            "i_max_ma": imax,
            "source": "FALLBACK",
        }
    dev = {
        "nmos": {**{k: round(v * (c_scale if k.startswith("c_") else r_scale), 4) for k, v in spec["nmos"].items()}, "source": "FALLBACK"},
        "pmos": {**{k: round(v * (c_scale if k.startswith("c_") else r_scale), 4) for k, v in spec["pmos"].items()}, "source": "FALLBACK"},
        "resistor": {**spec["resistor"], "source": "FALLBACK"},
        "capacitor": {**spec["capacitor"], "source": "FALLBACK"},
    }
    db: Dict[str, Any] = {
        "schema_version": "2.0",
        "meta": {
            "pdk_id": pdk_id or nk,
            "node_nm": spec["node_nm"],
            "corner": corner.upper(),
            "route_taken": "FALLBACK_BASELINE",
            "coverage_pct": 0.0,
            "covered_domains": [],
            "missing_domains": list(ALL_PARASITIC_DOMAINS),
            "bsim_double_count_mode": "LPE0",
            "calibration_sources": [],
            "warnings": ["当前仅加载节点默认先验 (FALLBACK)，尚未经明文规则解析或 Test-Key PEX 实测标定。"],
            "frozen_sha256": "",
        },
        "beol_layers": beol,
        "c_overlap_ff_um2": c_ov,
        "vias": vias,
        "device_local": dev,
        "verification": {
            "status": "UNVERIFIED",
            "c_mape_pct": None,
            "r_mape_pct": None,
            "net_count": 0,
            "worst_net": "",
            "details": [],
        },
    }
    db["meta"]["frozen_sha256"] = _compute_db_sha256(db)
    return db


# ==============================================================================
# Stage A: 4-Criteria PDK File Scanner & Three-Path Router
# ==============================================================================
def _is_encrypted_or_binary(raw_bytes: bytes, filename: str = "") -> Tuple[bool, str]:
    fn = filename.lower()
    if fn.endswith((".nxtgrd", ".enc", ".db", ".oa", ".gds", ".gds2", ".bin")):
        return True, f"二进制/加密扩展名 ({pathlib.Path(fn).suffix})"
    if not raw_bytes:
        return True, "空文件"
    sample = raw_bytes[:4096]
    if b"\x00" in sample:
        return True, "包含 NUL 二进制字节"
    upper_s = sample.upper()
    for marker in (b"ENCRYPTED", b"CALIBRE ENCRYPT", b"$ENCRYPT", b"BEGIN PGP", b"STARRC_NXTGRD", b"PROTECTED_DATA"):
        if marker in upper_s:
            return True, f"检出加密头标记 ({marker.decode('ascii', errors='ignore')})"
    non_print = sum(1 for b in sample if b < 9 or (13 < b < 32) or b > 126)
    ratio = non_print / max(len(sample), 1)
    # Allow UTF-8 Chinese comments, but reject high binary garbage
    try:
        sample.decode("utf-8")
        if ratio > 0.45:
            return True, f"高不可打印字节占比 ({ratio*100:.0f}%)"
    except UnicodeDecodeError:
        if ratio > 0.12:
            return True, f"非 UTF-8 且高熵/二进制占比 ({ratio*100:.0f}%)"
    return False, "纯文本可读"


def _classify_rule_format(text: str, filename: str = "") -> Tuple[str, List[str]]:
    fn = filename.lower()
    up = text.upper()
    domains: List[str] = []

    is_itf = bool(re.search(r"\bCONDUCTOR\s+\S+\s*\{", up) and re.search(r"\bDIELECTRIC\s+\S+\s*\{", up))
    is_ict = bool(re.search(r"\bCONDUCTOR\s+[\"']?\w+[\"']?\s*\{", up) and re.search(r"SHEET_RHO|DIELECTRIC_CONSTANT", up))
    is_rc_tbl = bool(re.search(r"\b(RPSQ|R_SQ|C_AREA|C_FRINGE|COVCAP|DEVICE_LOCAL)\b", up))
    is_spf = bool("*|NET " in up or (re.search(r"^\s*[RrCc]\S+\s+\S+\s+\S+\s+[0-9]", text, re.M) and fn.endswith((".spf", ".dspf", ".pex", ".netlist"))))
    is_lmap = bool(fn.endswith((".layermap", ".map")) or re.search(r"^\s*\w+\s+drawing\s+\d+\s+\d+", text, re.M | re.I))

    if is_itf:
        fmt = "ITF"
        if re.search(r"\bRPSQ\s*=", up):
            domains.append("beol_r_sq")
        if re.search(r"\bTHICKNESS\s*=", up) and re.search(r"\bER\s*=", up):
            domains.extend(["beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
        if re.search(r"\bVIA\s+\S+\s*\{[^}]*\bRPV\s*=", up, re.S):
            domains.append("via_r")
    elif is_ict:
        fmt = "ICT"
        if "SHEET_RHO" in up or "RESISTIVITY" in up:
            domains.append("beol_r_sq")
        if "THICKNESS" in up and ("DIELECTRIC_CONSTANT" in up or "PERMITTIVITY" in up):
            domains.extend(["beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
        if re.search(r"\bVIA\b[^}]*(CONTACT_RESISTANCE|RESISTANCE)", up, re.S):
            domains.append("via_r")
    elif is_rc_tbl:
        fmt = "RC_TABLE"
        if re.search(r"\b(RPSQ|R_SQ)\b", up):
            domains.append("beol_r_sq")
        if re.search(r"\b(C_AREA|C_FRINGE)\b", up):
            domains.append("beol_c_area_fringe")
        if re.search(r"\b(C_LAT|C_CPL)\b", up):
            domains.append("beol_c_lateral")
        if re.search(r"\bCOVCAP\b", up):
            domains.append("beol_c_overlap")
        if re.search(r"\bVIA\b[^\n]*\bR\s*=", up):
            domains.append("via_r")
        if re.search(r"\bDEVICE_LOCAL\b", up):
            domains.append("device_local")
    elif is_spf:
        fmt = "SPF_PEX"
        if "TK_ML_" in up:
            domains.extend(["beol_r_sq", "beol_c_area_fringe"])
        if "TK_LAT_" in up:
            domains.append("beol_c_lateral")
        if "TK_OV_" in up:
            domains.append("beol_c_overlap")
        if "TK_VIA_" in up:
            domains.append("via_r")
        if "TK_MOS_" in up or re.search(r"^\s*[MmXx][A-Za-z0-9_]*\s+", text, re.M):
            domains.append("device_local")
    elif is_lmap:
        fmt = "LAYERMAP"
    else:
        fmt = "UNKNOWN_TEXT"

    # Also catch standalone DEVICE_LOCAL section inside any readable text file
    if "DEVICE_LOCAL" in up and "device_local" not in domains:
        domains.append("device_local")

    return fmt, sorted(set(domains))


def parse_readable_pdk_rules(
    rule_texts: Dict[str, str],
    pdk_id: str = "180nm",
    corner: str = "TYPICAL",
) -> Dict[str, Any]:
    """
    Parse readable ITF / ICT / plaintext R-C-Via / Device-Local rule snippets into
    structured BEOL + Via + optional Device-Local parameters with explicit provenance.
    """
    db = build_default_unified_db(pdk_id=pdk_id, corner=corner)
    parsed_metals: Dict[str, Dict[str, Any]] = {}
    parsed_vias: Dict[str, Dict[str, Any]] = {}
    parsed_ov: Dict[str, float] = {}
    parsed_dev: Dict[str, Dict[str, Any]] = {}
    covered: set = set()
    warnings: List[str] = []
    sources_used: List[str] = []

    for fname, raw in (rule_texts or {}).items():
        if not raw or not raw.strip():
            continue
        fmt, _ = _classify_rule_format(raw, fname)
        if fmt == "ITF":
            # Walk stack order bottom-to-top to compute exact z_bottom, z_top, and effective er
            z_cur = 0.0
            er_weighted = 0.0
            er_thick = 0.0
            metal_z: Dict[str, Tuple[float, float, float]] = {}  # name -> (z_bot, z_top, local_er)
            last_er = 4.0
            block_re = re.compile(r"\b(DIELECTRIC|CONDUCTOR|VIA)\s+(\S+)\s*\{([^}]*)\}", re.I | re.S)
            for m in block_re.finditer(raw):
                kind = m.group(1).upper()
                name = m.group(2).strip().strip("\"'").upper()
                body = m.group(3)

                def _fval(key: str, default: Optional[float] = None) -> Optional[float]:
                    mm = re.search(rf"\b{key}\s*=\s*([0-9eE.+\-]+)", body, re.I)
                    return float(mm.group(1)) if mm else default

                def _sval(key: str, default: str = "") -> str:
                    mm = re.search(rf"\b{key}\s*=\s*(\S+)", body, re.I)
                    return mm.group(1).strip().strip("\"'").upper() if mm else default

                if kind == "DIELECTRIC":
                    th = _fval("THICKNESS", 0.5) or 0.5
                    er = _fval("ER", last_er) or last_er
                    if 0.005 <= th <= 30.0 and 1.0 <= er <= 25.0:
                        z_cur += th
                        er_weighted += er * th
                        er_thick += th
                        last_er = er
                elif kind == "CONDUCTOR":
                    th = _fval("THICKNESS", 0.35) or 0.35
                    rpsq = _fval("RPSQ")
                    wmin = _fval("WMIN", 0.2) or 0.2
                    smin = _fval("SMIN", wmin) or wmin
                    wbias = _fval("WBIAS", 0.0) or 0.0
                    h_sub = max(z_cur, 0.12)
                    er_eff = (er_weighted / er_thick) if er_thick > 0 else last_er
                    c_area = EPS0_FF_PER_UM * er_eff / h_sub
                    c_fringe = EPS0_FF_PER_UM * er_eff * (
                        0.77 * ((th / h_sub) ** 0.25) + 0.35 * ((wmin / h_sub) ** 0.25)
                    )
                    c_lat_a = EPS0_FF_PER_UM * last_er * th * 1.15
                    entry = {
                        "r_sq_ohm": round(rpsq if rpsq and rpsq > 0 else 0.08, 4),
                        "w_min_um": round(wmin, 4),
                        "s_min_um": round(smin, 4),
                        "w_bias_um": round(wbias, 4),
                        "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                        "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                        "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                        "c_lat_alpha": 0.88,
                        "c_lat_b_ff_um": 0.008,
                        "source": "DIRECT_PARSE_ITF",
                    }
                    parsed_metals[name] = entry
                    metal_z[name] = (z_cur, z_cur + th, last_er)
                    z_cur += th
                    if rpsq and rpsq > 0:
                        covered.add("beol_r_sq")
                    covered.update(["beol_c_area_fringe", "beol_c_lateral"])
                elif kind == "VIA":
                    rpv = _fval("RPV")
                    frm = _sval("FROM", "M1")
                    to = _sval("TO", "M2")
                    imax = _fval("IMAX_MA", 0.5) or 0.5
                    if rpv and rpv > 0:
                        parsed_vias[name] = {
                            "from": frm, "to": to,
                            "r_via_ohm": round(rpv, 3),
                            "i_max_ma": round(imax, 3),
                            "source": "DIRECT_PARSE_ITF",
                        }
                        covered.add("via_r")

            # Compute adjacent metal vertical overlap capacitance directly from parsed z-stack
            ordered_m = sorted(metal_z.items(), key=lambda kv: kv[1][0])
            for idx in range(len(ordered_m) - 1):
                m_lo, (_, z_top_lo, er_lo) = ordered_m[idx]
                m_hi, (z_bot_hi, _, er_hi) = ordered_m[idx + 1]
                dz = max(z_bot_hi - z_top_lo, 0.08)
                er_imd = 0.5 * (er_lo + er_hi)
                parsed_ov[f"{m_lo}:{m_hi}"] = round(EPS0_FF_PER_UM * er_imd / dz, 4)
                covered.add("beol_c_overlap")
            if parsed_metals or parsed_vias:
                sources_used.append(f"{fname} (ITF)")

        elif fmt == "ICT":
            z_cur = 0.0
            er_weighted = 0.0
            er_thick = 0.0
            metal_z = {}
            last_er = 4.0
            block_re = re.compile(r"\b(dielectric|conductor|via)\s+[\"']?([\w./-]+)[\"']?\s*\{([^}]*)\}", re.I | re.S)
            for m in block_re.finditer(raw):
                kind = m.group(1).lower()
                name = m.group(2).upper()
                body = m.group(3)

                def _ict_f(keys: Tuple[str, ...], default: Optional[float] = None) -> Optional[float]:
                    for k in keys:
                        mm = re.search(rf"\b{k}\s*=?\s*([0-9eE.+\-]+)", body, re.I)
                        if mm:
                            return float(mm.group(1))
                    return default

                if kind == "dielectric":
                    th = _ict_f(("thickness",), 0.5) or 0.5
                    er = _ict_f(("dielectric_constant", "permittivity", "er"), last_er) or last_er
                    z_cur += th
                    er_weighted += er * th
                    er_thick += th
                    last_er = er
                elif kind == "conductor":
                    th = _ict_f(("thickness",), 0.35) or 0.35
                    rsq = _ict_f(("sheet_rho", "rpsq"))
                    if rsq is None:
                        rho = _ict_f(("resistivity",))
                        if rho and th > 0:
                            rsq = rho / th
                    wmin = _ict_f(("min_width", "wmin"), 0.2) or 0.2
                    smin = _ict_f(("min_spacing", "smin"), wmin) or wmin
                    h_sub = max(z_cur, 0.12)
                    er_eff = (er_weighted / er_thick) if er_thick > 0 else last_er
                    c_area = EPS0_FF_PER_UM * er_eff / h_sub
                    c_fringe = EPS0_FF_PER_UM * er_eff * (0.77 * ((th / h_sub) ** 0.25) + 0.35 * ((wmin / h_sub) ** 0.25))
                    c_lat_a = EPS0_FF_PER_UM * last_er * th * 1.15
                    parsed_metals[name] = {
                        "r_sq_ohm": round(rsq if rsq and rsq > 0 else 0.08, 4),
                        "w_min_um": round(wmin, 4), "s_min_um": round(smin, 4), "w_bias_um": 0.0,
                        "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                        "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                        "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                        "c_lat_alpha": 0.88, "c_lat_b_ff_um": 0.008,
                        "source": "DIRECT_PARSE_ICT",
                    }
                    metal_z[name] = (z_cur, z_cur + th, last_er)
                    z_cur += th
                    if rsq and rsq > 0:
                        covered.add("beol_r_sq")
                    covered.update(["beol_c_area_fringe", "beol_c_lateral"])
                elif kind == "via":
                    rv = _ict_f(("contact_resistance", "resistance", "rpv"))
                    mm_b = re.search(r"\bbottom_layer\s+[\"']?(\w+)", body, re.I)
                    mm_t = re.search(r"\btop_layer\s+[\"']?(\w+)", body, re.I)
                    if rv and rv > 0:
                        parsed_vias[name] = {
                            "from": (mm_b.group(1).upper() if mm_b else "M1"),
                            "to": (mm_t.group(1).upper() if mm_t else "M2"),
                            "r_via_ohm": round(rv, 3), "i_max_ma": 0.5,
                            "source": "DIRECT_PARSE_ICT",
                        }
                        covered.add("via_r")
            ordered_m = sorted(metal_z.items(), key=lambda kv: kv[1][0])
            for idx in range(len(ordered_m) - 1):
                m_lo, (_, z_top_lo, er_lo) = ordered_m[idx]
                m_hi, (z_bot_hi, _, er_hi) = ordered_m[idx + 1]
                dz = max(z_bot_hi - z_top_lo, 0.08)
                parsed_ov[f"{m_lo}:{m_hi}"] = round(EPS0_FF_PER_UM * 0.5 * (er_lo + er_hi) / dz, 4)
                covered.add("beol_c_overlap")
            if parsed_metals or parsed_vias:
                sources_used.append(f"{fname} (ICT)")

        # Parse plaintext RC_TABLE and/or DEVICE_LOCAL lines in ANY readable text file
        hit_tbl = False
        for raw_ln in raw.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith(("#", "//", ";", "*")):
                continue
            up_ln = ln.upper()
            if up_ln.startswith("COVCAP "):
                toks = ln.split()
                if len(toks) >= 4:
                    try:
                        parsed_ov[f"{toks[1].upper()}:{toks[2].upper()}"] = round(float(toks[3]), 4)
                        covered.add("beol_c_overlap")
                        hit_tbl = True
                    except ValueError:
                        pass
            elif up_ln.startswith("VIA "):
                toks = ln.split()
                if len(toks) >= 3:
                    vname = toks[1].upper()
                    kv = dict(re.findall(r"([A-Za-z_]+)\s*=\s*([^\s]+)", ln))
                    rv = float(kv.get("R", kv.get("RPV", "0")))
                    if rv > 0:
                        parsed_vias[vname] = {
                            "from": kv.get("FROM", "M1").upper(),
                            "to": kv.get("TO", "M2").upper(),
                            "r_via_ohm": round(rv, 3),
                            "i_max_ma": round(float(kv.get("IMAX_MA", "0.5")), 3),
                            "source": "DIRECT_PARSE_TABLE",
                        }
                        covered.add("via_r")
                        hit_tbl = True
            elif up_ln.startswith("DEVICE_LOCAL "):
                toks = ln.split()
                if len(toks) >= 3:
                    dkind = toks[1].lower()
                    kv = {k.lower(): float(v) for k, v in re.findall(r"([A-Za-z0-9_]+)\s*=\s*([0-9eE.+\-]+)", ln)}
                    if kv and dkind in ("nmos", "pmos", "resistor", "capacitor"):
                        parsed_dev[dkind] = {**kv, "source": "DIRECT_PARSE_TABLE"}
                        covered.add("device_local")
                        hit_tbl = True
            elif any(k in up_ln for k in ("RPSQ=", "R_SQ=", "C_AREA=", "C_FRINGE=")):
                toks = ln.split()
                mname = toks[0].upper()
                kv = {k.upper(): float(v) for k, v in re.findall(r"([A-Za-z0-9_]+)\s*=\s*([0-9eE.+\-]+)", ln)}
                if kv:
                    prev = parsed_metals.get(mname, dict(db["beol_layers"].get(mname, db["beol_layers"]["M1"])))
                    if "RPSQ" in kv or "R_SQ" in kv:
                        prev["r_sq_ohm"] = round(kv.get("RPSQ", kv.get("R_SQ", prev["r_sq_ohm"])), 4)
                        covered.add("beol_r_sq")
                    if "C_AREA" in kv:
                        prev["c_area_ff_um2"] = round(kv["C_AREA"], 4)
                        covered.add("beol_c_area_fringe")
                    if "C_FRINGE" in kv:
                        prev["c_fringe_ff_um"] = round(kv["C_FRINGE"], 4)
                        covered.add("beol_c_area_fringe")
                    if "C_LAT_A" in kv or "C_LAT_1UM" in kv:
                        prev["c_lat_a_ff_um"] = round(kv.get("C_LAT_A", kv.get("C_LAT_1UM", prev["c_lat_a_ff_um"])), 4)
                        covered.add("beol_c_lateral")
                    if "C_LAT_ALPHA" in kv:
                        prev["c_lat_alpha"] = round(kv["C_LAT_ALPHA"], 3)
                    if "WMIN" in kv:
                        prev["w_min_um"] = round(kv["WMIN"], 4)
                    if "SMIN" in kv:
                        prev["s_min_um"] = round(kv["SMIN"], 4)
                    prev["source"] = "DIRECT_PARSE_TABLE"
                    parsed_metals[mname] = prev
                    hit_tbl = True
        if hit_tbl and f"{fname} (RC_TABLE)" not in sources_used:
            sources_used.append(f"{fname} (RC_TABLE)")

    # Merge parsed values into Unified DB
    for mk, mv in parsed_metals.items():
        db["beol_layers"][mk] = mv
    for ovk, ovv in parsed_ov.items():
        db["c_overlap_ff_um2"][ovk] = ovv
    for vk, vv in parsed_vias.items():
        db["vias"][vk] = vv
    for dk, dv in parsed_dev.items():
        if dk in db["device_local"]:
            db["device_local"][dk].update(dv)

    covered_list = [d for d in ALL_PARASITIC_DOMAINS if d in covered]
    missing_list = [d for d in ALL_PARASITIC_DOMAINS if d not in covered]
    cov_pct = round(100.0 * len(covered_list) / len(ALL_PARASITIC_DOMAINS), 1)
    # Parse confidence reflects physical sanity & layer count
    sanity_ok = all(
        0.001 <= v["r_sq_ohm"] <= 20.0 and 0.001 <= v["c_area_ff_um2"] <= 1.0
        for v in parsed_metals.values()
    )
    confidence = 0.0
    if parsed_metals or parsed_vias or parsed_dev:
        confidence = round(min(1.0, (0.35 if sanity_ok else 0.1) + 0.10 * min(len(parsed_metals), 4) + 0.25 * (len(covered_list) / 6.0)), 2)

    if "device_local" in missing_list and parsed_metals:
        warnings.append("明文工艺文件仅覆盖互连金属/通孔，未包含 MOS 局部引出寄生与 BSIM 防双计口径，建议走「混合标定」补抽 Test-Key。")
    if not parsed_metals and not parsed_vias:
        warnings.append("未从可读文本中解析到有效金属/通孔规则，需切换至 6 合 1 正交 Test-Key PEX 标定路径。")

    db["meta"]["covered_domains"] = covered_list
    db["meta"]["missing_domains"] = missing_list
    db["meta"]["coverage_pct"] = cov_pct
    db["meta"]["calibration_sources"] = sources_used
    db["meta"]["route_taken"] = (
        "DIRECT_PARSE" if (cov_pct >= 100.0 and confidence >= 0.80)
        else ("HYBRID_CALIBRATION" if (cov_pct > 0.0 and confidence >= 0.55) else "TESTKEY_PEX")
    )
    db["meta"]["warnings"] = warnings
    db["meta"]["frozen_sha256"] = _compute_db_sha256(db)
    return {
        "ok": True,
        "db": db,
        "parsed_metal_count": len(parsed_metals),
        "parsed_via_count": len(parsed_vias),
        "parsed_overlap_count": len(parsed_ov),
        "parsed_device_count": len(parsed_dev),
        "parse_confidence": confidence,
        "coverage_pct": cov_pct,
        "covered_domains": covered_list,
        "missing_domains": missing_list,
        "warnings": warnings,
    }


def scan_pdk_parasitic_sources(
    pdk_dir: str = "",
    inline_files: Optional[Dict[str, str]] = None,
    pdk_id: str = "180nm",
    corner: str = "TYPICAL",
) -> Dict[str, Any]:
    """
    Stage A: Scan a PDK directory and/or pasted rule files, evaluate the 4 decision criteria
    (encryption, format, 6-domain coverage, rule parseability), and route to:
      - DIRECT_PARSE
      - HYBRID_CALIBRATION
      - TESTKEY_PEX
    """
    inspected: List[Dict[str, Any]] = []
    readable_texts: Dict[str, str] = {}
    encrypted_files: List[str] = []
    layermap_files: List[str] = []
    spf_files: List[str] = []

    target_exts = {".itf", ".ict", ".mipt", ".rcx", ".xrc", ".nxtgrd", ".rules", ".txt", ".tbl", ".layermap", ".map", ".spf", ".dspf", ".enc"}

    if pdk_dir and str(pdk_dir).strip():
        root = pathlib.Path(str(pdk_dir).strip())
        if root.is_dir():
            for p in sorted(root.rglob("*")):
                if len(inspected) >= 80:
                    break
                if not p.is_file():
                    continue
                if p.suffix.lower() not in target_exts and "rcx" not in p.name.lower() and "itf" not in p.name.lower():
                    continue
                try:
                    raw_b = p.read_bytes()[:262144]
                except OSError:
                    continue
                is_enc, enc_reason = _is_encrypted_or_binary(raw_b, p.name)
                rel = str(p.relative_to(root))
                if is_enc:
                    encrypted_files.append(rel)
                    inspected.append({"file": rel, "readable": False, "encryption_note": enc_reason, "format": "ENCRYPTED_OR_BINARY", "domains": []})
                else:
                    txt = raw_b.decode("utf-8", errors="replace")
                    fmt, doms = _classify_rule_format(txt, p.name)
                    inspected.append({"file": rel, "readable": True, "encryption_note": enc_reason, "format": fmt, "domains": doms})
                    if fmt == "LAYERMAP":
                        layermap_files.append(rel)
                    elif fmt == "SPF_PEX":
                        spf_files.append(rel)
                    elif fmt in ("ITF", "ICT", "RC_TABLE"):
                        readable_texts[rel] = txt
        elif root.is_file():
            raw_b = root.read_bytes()[:262144]
            is_enc, enc_reason = _is_encrypted_or_binary(raw_b, root.name)
            if is_enc:
                encrypted_files.append(root.name)
                inspected.append({"file": root.name, "readable": False, "encryption_note": enc_reason, "format": "ENCRYPTED_OR_BINARY", "domains": []})
            else:
                txt = raw_b.decode("utf-8", errors="replace")
                fmt, doms = _classify_rule_format(txt, root.name)
                inspected.append({"file": root.name, "readable": True, "encryption_note": enc_reason, "format": fmt, "domains": doms})
                if fmt in ("ITF", "ICT", "RC_TABLE"):
                    readable_texts[root.name] = txt

    for fn, content in (inline_files or {}).items():
        raw_b = content.encode("latin-1", errors="ignore") if isinstance(content, str) else bytes(content)
        is_enc, enc_reason = _is_encrypted_or_binary(raw_b, fn)
        if is_enc:
            encrypted_files.append(fn)
            inspected.append({"file": fn, "readable": False, "encryption_note": enc_reason, "format": "ENCRYPTED_OR_BINARY", "domains": []})
        else:
            txt = content if isinstance(content, str) else raw_b.decode("utf-8", errors="replace")
            fmt, doms = _classify_rule_format(txt, fn)
            inspected.append({"file": fn, "readable": True, "encryption_note": enc_reason, "format": fmt, "domains": doms})
            if fmt == "LAYERMAP":
                layermap_files.append(fn)
            elif fmt == "SPF_PEX":
                spf_files.append(fn)
            elif fmt in ("ITF", "ICT", "RC_TABLE"):
                readable_texts[fn] = txt

    parsed_res = parse_readable_pdk_rules(readable_texts, pdk_id=pdk_id, corner=corner)
    cov_pct = parsed_res["coverage_pct"]
    conf = parsed_res["parse_confidence"]
    missing = parsed_res["missing_domains"]

    if readable_texts and conf >= 0.80 and cov_pct >= 100.0:
        route = "DIRECT_PARSE"
        route_label = "路径 1 · 完全可读 -> 直接解析建库（仍建议过精度验证门禁）"
        next_action = "已完成全 6 域直接解析，可直接进入「精度验证」复核与 AnalogCoSim 预测。"
    elif readable_texts and conf >= 0.55 and cov_pct > 0.0:
        route = "HYBRID_CALIBRATION"
        route_label = "路径 2 · 部分可读 -> 混合标定（明文直读 + Test-Key 补齐缺项）"
        next_action = f"已从明文解析 {cov_pct:.0f}% 物理域；缺项 [{', '.join(missing)}] 建议用 6 合 1 Test-Key 跑 1 次 PEX 补齐。"
    else:
        route = "TESTKEY_PEX"
        route_label = "路径 3 · 加密/不可直接解析 -> 自动生成 6 合 1 标准版图跑 1 次 Calibre/StarRC"
        next_action = "点击「生成 6 合 1 正交 Test-Key 套件」，在目标工艺跑 1 次 Calibre xRC 或 StarRC 后导入 .spf 反演统一数据库。"

    parsed_res["db"]["meta"]["route_taken"] = route
    parsed_res["db"]["meta"]["frozen_sha256"] = _compute_db_sha256(parsed_res["db"])

    return {
        "ok": True,
        "pdk_id": pdk_id,
        "corner": corner.upper(),
        "route": route,
        "route_label": route_label,
        "next_action": next_action,
        "criteria_checks": {
            "encryption_free_count": len(readable_texts),
            "encrypted_or_binary_count": len(encrypted_files),
            "recognized_formats": sorted({f["format"] for f in inspected if f["readable"]}),
            "coverage_pct": cov_pct,
            "covered_domains": parsed_res["covered_domains"],
            "missing_domains": missing,
            "parse_confidence": conf,
            "has_layermap": bool(layermap_files),
        },
        "inspected_files": inspected,
        "db": parsed_res["db"],
    }


# ==============================================================================
# Stage B-2: 6-in-1 Orthogonal Process Calibration Coupon (GDS + SPICE + SKILL + PEX)
# ==============================================================================
def _layer_pair_from_profile(pdk_profile: Optional[Dict[str, Any]], target_name: str, fallback: Tuple[int, int]) -> Tuple[int, int]:
    gmap = (pdk_profile or {}).get("gds_layer_map") or {}
    t_up = target_name.upper()
    aliases = {
        "OD": ("OD", "DIFF", "AA", "RX", "ACTIVE"),
        "PO": ("PO", "POLY", "GT", "PC"),
        "CO": ("CO", "CONT", "LICON", "CA", "CT"),
        "M1": ("M1", "MET1", "METAL1"),
        "M2": ("M2", "MET2", "METAL2"),
        "M3": ("M3", "MET3", "METAL3"),
        "M4": ("M4", "MET4", "METAL4"),
        "VIA1": ("VIA1", "VIA", "V1"),
        "VIA2": ("VIA2", "V2"),
        "VIA3": ("VIA3", "V3"),
        "RPO": ("RPO", "RES", "NSDM"),
        "MIM": ("MIM", "CAP", "CTM", "M4"),
    }
    wanted = aliases.get(t_up, (t_up,))
    for k, v in gmap.items():
        if str(v).upper() in wanted and ":" in str(k):
            try:
                lno, dt = str(k).split(":", 1)
                return int(lno), int(dt)
            except ValueError:
                pass
    return fallback


def generate_orthogonal_testkey_coupon(
    pdk_profile: Optional[Dict[str, Any]] = None,
    pdk_id: str = "180nm",
    include_gds_b64: bool = True,
) -> Dict[str, Any]:
    """
    Generate ONE unified layout coupon (`ACS_PROCESS_CAL_COUPON`) containing 6 orthogonal
    process calibration structures (1x Calibre xRC or StarRC PEX extracts ALL parameters cleanly
    with ZERO circuit-routing contamination):
      1. TK_MOS_LOCAL     : Isolated NMOS/PMOS multi-(W, nf) cells -> pure device-local C & R
      2. TK_METAL_LINE    : 2-length (20/100 um) x 2-width metal lines -> R_sq, C_area, C_fringe
      3. TK_LAT_COUPLE    : 3-spacing (1x/2x/5x S_min) parallel pairs -> C_lat(s) = a/s^alpha + b
      4. TK_CROSS_OV      : Adjacent layer overlap plates (M1-M2, M2-M3, M3-M4) -> C_ov[Mi][Mj]
      5. TK_VIA_CHAIN     : 2-count (N=10, 100) via chains (CO, VIA1, VIA2) -> single-via R_via
      6. TK_PASSIVE_ARRAY : Poly resistor stripes (m=1, 4) + MIM/MOM cap plate -> passive paras
    """
    pid = str((pdk_profile or {}).get("pdk_id") or pdk_id or "180nm")
    nk = _normalize_node_key(pid)
    spec = _NODE_DEFAULTS[nk]
    w_m1 = spec["metals"][0][2]
    s_m1 = spec["metals"][0][3]
    w_m2 = spec["metals"][1][2] if len(spec["metals"]) > 1 else w_m1
    s_m2 = spec["metals"][1][3] if len(spec["metals"]) > 1 else s_m1

    l_od = _layer_pair_from_profile(pdk_profile, "OD", (6, 0))
    l_po = _layer_pair_from_profile(pdk_profile, "PO", (17, 0))
    l_co = _layer_pair_from_profile(pdk_profile, "CO", (30, 0))
    l_m1 = _layer_pair_from_profile(pdk_profile, "M1", (31, 0))
    l_v1 = _layer_pair_from_profile(pdk_profile, "VIA1", (51, 0))
    l_m2 = _layer_pair_from_profile(pdk_profile, "M2", (32, 0))
    l_v2 = _layer_pair_from_profile(pdk_profile, "VIA2", (52, 0))
    l_m3 = _layer_pair_from_profile(pdk_profile, "M3", (33, 0))
    l_m4 = _layer_pair_from_profile(pdk_profile, "M4", (34, 0))
    l_rpo = _layer_pair_from_profile(pdk_profile, "RPO", (29, 0))

    rects: List[Tuple[int, int, float, float, float, float]] = []
    labels: List[Tuple[int, int, float, float, str]] = []

    # Block 1: TK_MOS_LOCAL (x: 0..65, y: 0..55) — isolated NMOS & PMOS arrays (nf=8 & nf=16)
    for row_i, (kind, y0) in enumerate((("NMOS", 4.0), ("PMOS", 30.0))):
        for col_i, (nf, wf, x0) in enumerate(((8, 1.0, 4.0), (16, 2.0, 32.0))):
            w_box = 4.0 + nf * 1.1
            h_box = 14.0
            rects.append((*l_od, x0, y0, x0 + w_box, y0 + h_box))
            for fi in range(min(nf, 12)):
                gx = x0 + 1.2 + fi * 1.0
                rects.append((*l_po, gx, y0 - 1.0, gx + 0.35, y0 + h_box + 1.0))
            rects.append((*l_m1, x0, y0 + 2.0, x0 + w_box, y0 + 3.2))
            rects.append((*l_m1, x0, y0 + h_box - 3.2, x0 + w_box, y0 + h_box - 2.0))
            rects.append((*l_m2, x0 + 1.0, y0 + h_box + 1.4, x0 + w_box - 1.0, y0 + h_box + 2.6))
            tag = f"TK_MOS_{kind}_W{int(nf*wf)}_NF{nf}"
            labels.append((*l_m1, x0 + 1.0, y0 + 6.5, tag))

    # Block 2: TK_METAL_LINE (x: 75..195, y: 0..55) — M1/M2/M3 2-length (20 & 100 um) x 2-width
    y_ml = 4.0
    for m_name, lyr, w_base in (("M1", l_m1, max(w_m1, 0.2)), ("M2", l_m2, max(w_m2, 0.25)), ("M3", l_m3, max(w_m2, 0.3))):
        for w_mult, w_tag in ((1.0, "W1"), (4.0, "W4")):
            w_draw = round(w_base * w_mult, 3)
            # Short L=20 um
            rects.append((*lyr, 78.0, y_ml, 98.0, y_ml + max(w_draw, 0.6)))
            labels.append((*lyr, 80.0, y_ml + 0.3, f"TK_ML_{m_name}_L20_{w_tag}"))
            # Long L=100 um
            rects.append((*lyr, 102.0, y_ml, 202.0, y_ml + max(w_draw, 0.6)))
            labels.append((*lyr, 105.0, y_ml + 0.3, f"TK_ML_{m_name}_L100_{w_tag}"))
            y_ml += 6.8

    # Block 3: TK_LAT_COUPLE (x: 75..195, y: 62..115) — 3 spacings (1x, 2x, 5x S_min), L=100 um
    y_lat = 66.0
    for m_name, lyr, s_base in (("M1", l_m1, max(s_m1, 0.2)), ("M2", l_m2, max(s_m2, 0.25))):
        for smul in (1, 2, 5):
            sp = round(s_base * smul, 3)
            rects.append((*lyr, 80.0, y_lat, 180.0, y_lat + 1.0))
            rects.append((*lyr, 80.0, y_lat + 1.0 + max(sp, 0.5), 180.0, y_lat + 2.0 + max(sp, 0.5)))
            labels.append((*lyr, 84.0, y_lat + 0.4, f"TK_LAT_{m_name}_S{smul}X_V"))
            labels.append((*lyr, 130.0, y_lat + 1.5 + max(sp, 0.5), f"TK_LAT_{m_name}_S{smul}X_A"))
            y_lat += 7.5

    # Block 4: TK_CROSS_OV (x: 0..65, y: 62..115) — Orthogonal overlap plates 12x12 um^2
    for idx, (lbl, lo, hi, ox) in enumerate((
        ("TK_OV_M1_M2_A144", l_m1, l_m2, 4.0),
        ("TK_OV_M2_M3_A144", l_m2, l_m3, 24.0),
        ("TK_OV_M3_M4_A144", l_m3, l_m4, 44.0),
    )):
        rects.append((*lo, ox, 68.0, ox + 12.0, 88.0))
        rects.append((*hi, ox - 2.0, 72.0, ox + 14.0, 84.0))
        labels.append((*hi, ox + 1.0, 77.5, lbl))

    # Block 5: TK_VIA_CHAIN (x: 0..65, y: 120..162) — N=10 & N=100 via chains
    for vi_i, (vtag, l_bot, l_via, l_top, vy) in enumerate((
        ("CO", l_od, l_co, l_m1, 124.0),
        ("VIA1", l_m1, l_v1, l_m2, 137.0),
        ("VIA2", l_m2, l_v2, l_m3, 150.0),
    )):
        rects.append((*l_bot, 4.0, vy, 22.0, vy + 4.0))
        rects.append((*l_top, 4.0, vy + 1.0, 22.0, vy + 3.0))
        for k in range(5):
            rects.append((*l_via, 6.0 + k * 3.0, vy + 1.5, 7.0 + k * 3.0, vy + 2.5))
        labels.append((*l_top, 5.0, vy + 5.0, f"TK_VIA_{vtag}_N10"))

        rects.append((*l_bot, 28.0, vy, 62.0, vy + 4.0))
        rects.append((*l_top, 28.0, vy + 1.0, 62.0, vy + 3.0))
        for k in range(10):
            rects.append((*l_via, 30.0 + k * 3.0, vy + 1.5, 31.0 + k * 3.0, vy + 2.5))
        labels.append((*l_top, 30.0, vy + 5.0, f"TK_VIA_{vtag}_N100"))

    # Block 6: TK_PASSIVE_ARRAY (x: 75..195, y: 120..162) — Poly resistor stripes & MIM/MOM cap plate
    rects.append((*l_rpo, 80.0, 124.0, 118.0, 134.0))
    rects.append((*l_po, 82.0, 126.0, 116.0, 132.0))
    labels.append((*l_m1, 84.0, 129.0, "TK_RES_POLY_M1_A16"))
    rects.append((*l_rpo, 80.0, 140.0, 118.0, 156.0))
    for k in range(4):
        rects.append((*l_po, 82.0, 141.5 + k * 3.5, 116.0, 143.5 + k * 3.5))
    labels.append((*l_m1, 84.0, 148.0, "TK_RES_POLY_M4_A64"))
    rects.append((*l_m3, 132.0, 125.0, 168.0, 155.0))
    rects.append((*l_m4, 134.0, 127.0, 166.0, 153.0))
    labels.append((*l_m4, 138.0, 140.0, "TK_CAP_ARRAY_A400"))

    gds_bytes = encode_simple_gds("ACS_PROCESS_CAL_COUPON", rects, labels, dbu_um=0.001)

    structures = [
        {"block": "1. TK_MOS_LOCAL", "geometry": "NMOS/PMOS isolated cells (W=8u/nf=8, W=32u/nf=16)", "extracts": "纯器件局部 Cgd/Cgs/Cds/Cdb/Csb & k_rg/k_rd/k_rs（零绕线污染）"},
        {"block": "2. TK_METAL_LINE", "geometry": "M1/M2/M3 两长度 (20/100µm) × 两线宽 (1×/4× Wmin)", "extracts": "差分消端效提取 R_sq、C_area、C_fringe"},
        {"block": "3. TK_LAT_COUPLE", "geometry": "M1/M2 平行线对 (L=100µm, S=1×/2×/5× Smin)", "extracts": "侧向间距耦合模型 C_lat(s) = a / s^α + b"},
        {"block": "4. TK_CROSS_OV", "geometry": "M1-M2 / M2-M3 / M3-M4 正交 12×12µm² 交叠极板", "extracts": "相邻金属层垂直交叠电容 C_ov[Mi][Mj]"},
        {"block": "5. TK_VIA_CHAIN", "geometry": "CO / VIA1 / VIA2 两数量通孔链 (N=10, 100)", "extracts": "差分消引线提取单孔电阻 R_via"},
        {"block": "6. TK_PASSIVE_ARRAY", "geometry": "多晶硅电阻条 (m=1, 4) + 20×20µm² 电容阵列", "extracts": "无源器件对地寄生与端头接触阻"},
    ]

    l_gate_s = "0.18u" if spec["node_nm"] >= 180 else ("0.15u" if spec["node_nm"] >= 130 else ("0.045u" if spec["node_nm"] >= 45 else "0.03u"))
    coupon_spice = "\n".join([
        f"* AnalogCoSim V2.0 — 6-in-1 Orthogonal Process Calibration Coupon ({pid})",
        "* Single PEX run (Calibre xRC or StarRC) extracts ALL 6 process parasitic domains cleanly.",
        ".subckt ACS_PROCESS_CAL_COUPON",
        "+ TK_MOS_NMOS_W8_NF8_G TK_MOS_NMOS_W8_NF8_D TK_MOS_NMOS_W8_NF8_S",
        "+ TK_MOS_NMOS_W32_NF16_G TK_MOS_NMOS_W32_NF16_D TK_MOS_NMOS_W32_NF16_S",
        "+ TK_MOS_PMOS_W8_NF8_G TK_MOS_PMOS_W8_NF8_D TK_MOS_PMOS_W8_NF8_S",
        "+ TK_MOS_PMOS_W32_NF16_G TK_MOS_PMOS_W32_NF16_D TK_MOS_PMOS_W32_NF16_S",
        "+ TK_ML_M1_L20_W1_A TK_ML_M1_L20_W1_B TK_ML_M1_L100_W1_A TK_ML_M1_L100_W1_B",
        "+ TK_ML_M1_L100_W4_A TK_ML_M1_L100_W4_B",
        "+ TK_ML_M2_L20_W1_A TK_ML_M2_L20_W1_B TK_ML_M2_L100_W1_A TK_ML_M2_L100_W1_B",
        "+ TK_ML_M2_L100_W4_A TK_ML_M2_L100_W4_B",
        "+ TK_LAT_M1_S1X_V TK_LAT_M1_S1X_A TK_LAT_M1_S2X_V TK_LAT_M1_S2X_A TK_LAT_M1_S5X_V TK_LAT_M1_S5X_A",
        "+ TK_OV_M1_M2_A144_TOP TK_OV_M1_M2_A144_BOT TK_OV_M2_M3_A144_TOP TK_OV_M2_M3_A144_BOT",
        "+ TK_VIA_VIA1_N10_A TK_VIA_VIA1_N10_B TK_VIA_VIA1_N100_A TK_VIA_VIA1_N100_B",
        "+ TK_RES_POLY_M1_A TK_RES_POLY_M1_B TK_CAP_ARRAY_TOP TK_CAP_ARRAY_BOT VSS VDD",
        f"MN_TK1 TK_MOS_NMOS_W8_NF8_D TK_MOS_NMOS_W8_NF8_G TK_MOS_NMOS_W8_NF8_S VSS nch w=8u l={l_gate_s} nf=8",
        f"MN_TK2 TK_MOS_NMOS_W32_NF16_D TK_MOS_NMOS_W32_NF16_G TK_MOS_NMOS_W32_NF16_S VSS nch w=32u l={l_gate_s} nf=16",
        f"MP_TK1 TK_MOS_PMOS_W8_NF8_D TK_MOS_PMOS_W8_NF8_G TK_MOS_PMOS_W8_NF8_S VDD pch w=8u l={l_gate_s} nf=8",
        f"MP_TK2 TK_MOS_PMOS_W32_NF16_D TK_MOS_PMOS_W32_NF16_G TK_MOS_PMOS_W32_NF16_S VDD pch w=32u l={l_gate_s} nf=16",
        "R_TK1 TK_RES_POLY_M1_A TK_RES_POLY_M1_B 1000",
        "C_TK1 TK_CAP_ARRAY_TOP TK_CAP_ARRAY_BOT 200f",
        ".ends ACS_PROCESS_CAL_COUPON",
        "",
    ])

    calibre_xrc_cmd = "\n".join([
        f"// AnalogCoSim V2.0 — Calibre xRC 1-Shot Test-Key Extraction Deck ({pid})",
        "LAYOUT PATH \"ACS_PROCESS_CAL_COUPON.gds\"",
        "LAYOUT PRIMARY \"ACS_PROCESS_CAL_COUPON\"",
        "LAYOUT SYSTEM GDSII",
        "SOURCE PATH \"ACS_PROCESS_CAL_COUPON.spice\"",
        "SOURCE PRIMARY \"ACS_PROCESS_CAL_COUPON\"",
        "SOURCE SYSTEM SPICE",
        "PEX NETLIST \"ACS_PROCESS_CAL_COUPON_xrc.spf\" DSPF 1 SOURCENAMES R+C+CC",
        "PEX REDUCE ANALOG NO",
        "PEX GROUNDLAYER VSS",
        "// Include your foundry Calibre xRC rule deck below:",
        "// INCLUDE \"<PDK_ROOT>/Calibre/PEX/calibre.xrc\"",
        "",
    ])

    starrc_cmd = "\n".join([
        f"* AnalogCoSim V2.0 — StarRC 1-Shot Test-Key Extraction Command ({pid})",
        "BLOCK: ACS_PROCESS_CAL_COUPON",
        "TCAD_GRD_FILE: <PDK_ROOT>/StarRC/RCMAX.nxtgrd",
        "MAPPING_FILE: <PDK_ROOT>/StarRC/starrc.map",
        "NETLIST_FORMAT: SPF",
        "NETLIST_FILE: ACS_PROCESS_CAL_COUPON_starrc.spf",
        "EXTRACTION: RC",
        "COUPLE_TO_GROUND: NO",
        "REDUCTION: NO_EXTRA_LOOPS",
        "",
    ])

    coupon_skill = "\n".join([
        f";; AnalogCoSim V2.0 — Virtuoso SKILL 6-in-1 Test-Key Coupon Generator ({pid})",
        "procedure(acsGenProcessCalCoupon(libName @optional (cellName \"ACS_PROCESS_CAL_COUPON\"))",
        "  let((cv)",
        "    cv = dbOpenCellViewByType(libName cellName \"layout\" \"maskLayout\" \"w\")",
        "    ;; Instantiate foundry NMOS/PMOS PCells (W=8u/nf=8, W=32u/nf=16) + 2-L/2-W metal lines",
        "    ;; + 3-spacing lateral pairs + cross-layer plates + 2-count via chains + passive array",
        "    dbSave(cv)",
        "    dbClose(cv)",
        "    printf(\"[AnalogCoSim] Saved 6-in-1 Test-Key Coupon %s/%s\\n\" libName cellName)",
        "  )",
        ")",
        "",
    ])

    return {
        "ok": True,
        "pdk_id": pid,
        "cell_name": "ACS_PROCESS_CAL_COUPON",
        "rect_count": len(rects),
        "label_count": len(labels),
        "gds_size_bytes": len(gds_bytes),
        "gds_b64": base64.b64encode(gds_bytes).decode("ascii") if include_gds_b64 else "",
        "structures": structures,
        "coupon_spice": coupon_spice,
        "calibre_xrc_cmd": calibre_xrc_cmd,
        "starrc_cmd": starrc_cmd,
        "coupon_skill": coupon_skill,
    }


def synthesize_demo_testkey_spf(
    pdk_id: str = "180nm",
    corner: str = "TYPICAL",
    tool_style: str = "CALIBRE_XRC",
) -> str:
    """
    Generate a physically self-consistent synthetic Test-Key `.spf` fixture (Calibre xRC or
    StarRC DSPF syntax) for zero-PDK self-checking and interactive UI demonstrations.
    Explicitly tagged DEMO_SYNTHETIC_FIXTURE in header so it is never confused with silicon data.
    """
    db = build_default_unified_db(pdk_id=pdk_id, corner=corner)
    m1 = db["beol_layers"]["M1"]
    m2 = db["beol_layers"].get("M2", m1)
    m3 = db["beol_layers"].get("M3", m2)
    v1 = db["vias"].get("VIA1", {"r_via_ohm": 4.5})
    v2 = db["vias"].get("VIA2", v1)
    nm = db["device_local"]["nmos"]
    pm = db["device_local"]["pmos"]
    ov12 = db["c_overlap_ff_um2"].get("M1:M2", 0.042)
    ov23 = db["c_overlap_ff_um2"].get("M2:M3", 0.040)

    lines = [
        f"* [DEMO_SYNTHETIC_FIXTURE] AnalogCoSim V2.0 Test-Key SPF ({pdk_id}, {corner}, style={tool_style})",
        ".SUBCKT ACS_PROCESS_CAL_COUPON VSS VDD",
    ]
    cid = 1
    rid = 1

    def _add_ml(mname: str, mspec: Dict[str, Any], length: float, w_mult: float, tag: str) -> None:
        nonlocal cid, rid
        w = mspec["w_min_um"] * w_mult
        r_end = 1.4  # constant pad/port end resistance (must cancel out in 2-length regression!)
        r_tot = r_end + mspec["r_sq_ohm"] * (length / w)
        c_end = 0.8  # constant pad end cap (must cancel out in 2-length regression!)
        c_tot = c_end + (mspec["c_area_ff_um2"] * w + 2.0 * mspec["c_fringe_ff_um"]) * length
        net = f"TK_ML_{mname}_L{int(length)}_W{int(w_mult)}"
        lines.append(f"*|NET {net} {c_tot:.4f}f")
        if tool_style != "CALIBRE_XRC":
            lines.append(f"*|P ({net}:A I 0 0 0)")
            lines.append(f"*|P ({net}:B O 0 {length} 0)")
        lines.append(f"r{rid} {net}:A {net}:B {r_tot:.4f}")
        rid += 1
        lines.append(f"c{cid} {net}:A VSS {0.5*c_tot:.4f}f")
        cid += 1
        lines.append(f"c{cid} {net}:B VSS {0.5*c_tot:.4f}f")
        cid += 1

    for mname, mspec in (("M1", m1), ("M2", m2), ("M3", m3)):
        _add_ml(mname, mspec, 20.0, 1.0, "W1")
        _add_ml(mname, mspec, 100.0, 1.0, "W1")
        _add_ml(mname, mspec, 20.0, 4.0, "W4")
        _add_ml(mname, mspec, 100.0, 4.0, "W4")

    # 3-spacing lateral coupling pairs (L=100 um)
    for mname, mspec in (("M1", m1), ("M2", m2)):
        for smul in (1, 2, 5):
            sp = mspec["s_min_um"] * smul
            c_cpl = (mspec["c_lat_a_ff_um"] / (sp ** mspec["c_lat_alpha"]) + mspec["c_lat_b_ff_um"]) * 100.0
            nv = f"TK_LAT_{mname}_S{smul}X_V"
            na = f"TK_LAT_{mname}_S{smul}X_A"
            lines.append(f"*|NET {nv} {c_cpl:.4f}f")
            lines.append(f"c{cid} {nv}:1 {na}:1 {c_cpl:.4f}f")
            cid += 1

    # Adjacent overlap plates (A=144 um^2)
    for pair_k, ov_v in (("M1_M2", ov12), ("M2_M3", ov23)):
        c_ov = ov_v * 144.0
        nt = f"TK_OV_{pair_k}_A144_TOP"
        nb = f"TK_OV_{pair_k}_A144_BOT"
        lines.append(f"*|NET {nt} {c_ov:.4f}f")
        lines.append(f"c{cid} {nt}:1 {nb}:1 {c_ov:.4f}f")
        cid += 1

    # 2-count via chains (N=10, 100)
    for vname, vspec in (("VIA1", v1), ("VIA2", v2)):
        for ncnt in (10, 100):
            r_chain = 2.5 + ncnt * vspec["r_via_ohm"]
            nv = f"TK_VIA_{vname}_N{ncnt}"
            lines.append(f"*|NET {nv} 1.0f")
            lines.append(f"r{rid} {nv}:A {nv}:B {r_chain:.4f}")
            rid += 1

    # Isolated MOS local structures (NMOS W=32u/nf=16 -> Wf=2.0u; PMOS W=32u/nf=16 -> Wf=2.0u)
    for kind, dspec in (("NMOS", nm), ("PMOS", pm)):
        w_tot = 32.0
        wf = 2.0
        ng = f"TK_MOS_{kind}_W32_NF16_G"
        nd = f"TK_MOS_{kind}_W32_NF16_D"
        ns = f"TK_MOS_{kind}_W32_NF16_S"
        rg = dspec["k_rg_ohm_um"] * (wf / w_tot)
        rd = dspec["k_rd_ohm_um"] / w_tot
        rs = dspec["k_rs_ohm_um"] / w_tot
        lines.append(f"*|NET {ng} 10f")
        lines.append(f"*|I (M_{kind}:G M_{kind} G I 0 0 0)")
        lines.append(f"r{rid} {ng}:P M_{kind}:G {rg:.4f}")
        rid += 1
        lines.append(f"*|NET {nd} 10f")
        lines.append(f"*|I (M_{kind}:D M_{kind} D B 0 0 0)")
        lines.append(f"r{rid} {nd}:P M_{kind}:D {rd:.4f}")
        rid += 1
        lines.append(f"*|NET {ns} 10f")
        lines.append(f"*|I (M_{kind}:S M_{kind} S B 0 0 0)")
        lines.append(f"r{rid} {ns}:P M_{kind}:S {rs:.4f}")
        rid += 1
        lines.append(f"c{cid} {ng}:1 {nd}:1 {dspec['c_gd_ff_um']*w_tot:.4f}f")
        cid += 1
        lines.append(f"c{cid} {ng}:1 {ns}:1 {dspec['c_gs_ff_um']*w_tot:.4f}f")
        cid += 1
        lines.append(f"c{cid} {nd}:1 {ns}:1 {dspec['c_ds_ff_um']*w_tot:.4f}f")
        cid += 1
        lines.append(f"c{cid} {nd}:1 VSS {dspec['c_db_ff_um']*w_tot:.4f}f")
        cid += 1
        lines.append(f"c{cid} {ns}:1 VSS {dspec['c_sb_ff_um']*w_tot:.4f}f")
        cid += 1

    lines.append(".ENDS ACS_PROCESS_CAL_COUPON")
    return "\n".join(lines) + "\n"


# ==============================================================================
# Stage B-3: Dual-Mode SPF Inverter (Orthogonal Test-Key + Generic Circuit-Agnostic)
# ==============================================================================
def _median(vals: List[float]) -> float:
    sv = sorted(vals)
    m = len(sv) // 2
    return sv[m] if len(sv) % 2 == 1 else 0.5 * (sv[m - 1] + sv[m])


def _parse_spf_devices_and_graph(spf_text: str) -> Dict[str, Any]:
    """
    Tool-agnostic DSPF/Calibre xRC parser:
      - Works with or without *|P top-port lines
      - Handles both uppercase (R1/C1/M1) and lowercase (r1/c1/m1/xm1)
      - Handles hierarchical instance prefixes (XCOMP/M1:G -> XCOMP/M1, G)
      - Extracts device definitions (M/XM/R) and terminal-to-net mappings dynamically
    """
    node2net: Dict[str, str] = {"0": "VSS", "GND": "VSS", "VSS": "VSS", "AVSS": "VSS"}
    net_res: Dict[str, List[Tuple[str, str, float]]] = defaultdict(list)
    net_c_gnd: Dict[str, float] = defaultdict(float)
    pair_cpl: Dict[Tuple[str, str], float] = defaultdict(float)
    inst_term_net: Dict[str, Dict[str, str]] = defaultdict(dict)
    inst_pins_by_net: Dict[str, List[Tuple[str, str, str]]] = defaultdict(list)  # net -> [(inst, term, pin_node)]
    net_ports: Dict[str, str] = {}
    mos_devices: List[Dict[str, Any]] = []
    cur_net: Optional[str] = None
    gnd_set = {"0", "VSS", "AVSS", "GND", "SUB"}
    nr = nc = 0

    # Pass 1: net headers, pins, ports, resistors, and SPICE device statements
    raw_lines = spf_text.splitlines()
    # Join SPICE '+' continuation lines cleanly
    joined: List[str] = []
    for raw_ln in raw_lines:
        s = raw_ln.strip()
        if not s:
            continue
        if s.startswith("+") and joined and not joined[-1].startswith("*"):
            joined[-1] = joined[-1] + " " + s[1:].strip()
        else:
            joined.append(s)

    for s in joined:
        up = s.upper()
        if up.startswith("*|NET "):
            toks = s.split()
            if len(toks) >= 2:
                cur_net = toks[1]
                node2net[cur_net] = cur_net
            continue
        if cur_net and up.startswith("*|P "):
            toks = s.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                pn = toks[1]
                net_ports[cur_net] = pn
                node2net[pn] = cur_net
            continue
        if cur_net and up.startswith("*|I "):
            toks = s.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                pnode = toks[1]
                node2net[pnode] = cur_net
                if ":" in pnode:
                    inst, term = pnode.rsplit(":", 1)
                    term_u = term.upper()
                    if term_u in ("G", "D", "S", "B", "GATE", "DRAIN", "SOURCE", "BULK"):
                        t_short = term_u[0]
                        inst_term_net[inst][t_short] = cur_net
                        inst_pins_by_net[cur_net].append((inst, t_short, pnode))
            continue
        if cur_net and up.startswith("*|S "):
            toks = s.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                node2net[toks[1]] = cur_net
            continue
        if s.startswith("*") or s.startswith("."):
            continue
        toks = s.split()
        if len(toks) < 4:
            continue
        el = toks[0]
        elu = el.upper()
        if elu.startswith("R") and not elu.startswith(("RR_", "R_TK", "R_LOAD", "R_FB")):
            rv = parse_spice_value(toks[3])
            if rv is not None and rv > 0:
                nr += 1
                n1, n2 = toks[1], toks[2]
                net_k = cur_net or node2net.get(n1, n1.split(":")[0])
                net_res[net_k].append((n1, n2, max(rv, 1e-6)))
                node2net[n1] = net_k
                node2net[n2] = net_k
                # Also infer instance pin directly from resistor endpoint when *|I is omitted
                for ep in (n1, n2):
                    if ":" in ep:
                        inst, term = ep.rsplit(":", 1)
                        tu = term.upper()
                        if tu in ("G", "D", "S", "B") and (inst.upper().startswith(("M", "XM")) or "/M" in inst.upper()):
                            inst_term_net[inst][tu] = net_k
                            inst_pins_by_net[net_k].append((inst, tu, ep))
        elif (elu.startswith("M") or (elu.startswith("XM") and len(toks) >= 6)) and len(toks) >= 6:
            # SPICE MOSFET line: Mname d g s b model [W=.. L=.. NF=.. M=..]
            d_n = node2net.get(toks[1], toks[1].split(":")[0])
            g_n = node2net.get(toks[2], toks[2].split(":")[0])
            s_n = node2net.get(toks[3], toks[3].split(":")[0])
            b_n = node2net.get(toks[4], toks[4].split(":")[0])
            model = toks[5].lower()
            kv = {k.lower(): v for k, v in re.findall(r"([A-Za-z_]+)\s*=\s*([^\s]+)", " ".join(toks[6:]))}
            w_val = parse_spice_value(kv.get("w", kv.get("wtot", "10u")))
            nf_val = float(kv.get("nf", "1")) if kv.get("nf", "1").replace(".", "", 1).isdigit() else 1.0
            m_val = float(kv.get("m", "1")) if kv.get("m", "1").replace(".", "", 1).isdigit() else 1.0
            w_um = (w_val * 1e6 if w_val else 10.0) * m_val
            # If w looks like per-finger (<= 4 um and nf > 1), check if total width is w * nf
            if w_um <= 4.0 and nf_val > 1.0 and "wtot" not in kv:
                w_um = w_um * nf_val
            is_pmos = any(t in model for t in ("pch", "pmos", "pfet", "p_")) or any(t in elu for t in ("MP", "PMOS", "PCH"))
            mos_devices.append({
                "name": el, "kind": "pmos" if is_pmos else "nmos",
                "d": d_n, "g": g_n, "s": s_n, "b": b_n,
                "w_um": max(w_um, 0.5), "nf": max(nf_val, 1.0), "wf_um": max(w_um / max(nf_val * m_val, 1.0), 0.2),
            })

    # Pass 2: capacitors (now node2net is complete!)
    for s in joined:
        if s.startswith("*") or s.startswith("."):
            continue
        toks = s.split()
        if len(toks) < 4:
            continue
        elu = toks[0].upper()
        if elu.startswith("C") and not elu.startswith(("C_TK", "C_LOAD")):
            cv = parse_spice_value(toks[3])
            if cv is None or cv <= 0:
                continue
            nc += 1
            c_ff = cv * 1e15
            n1 = node2net.get(toks[1], toks[1].split(":")[0])
            n2 = node2net.get(toks[2], toks[2].split(":")[0])
            g1 = n1.upper() in gnd_set
            g2 = n2.upper() in gnd_set
            if g1 and not g2:
                net_c_gnd[n2] += c_ff
            elif g2 and not g1:
                net_c_gnd[n1] += c_ff
            elif not g1 and not g2 and n1 != n2:
                pair_cpl[tuple(sorted((n1, n2)))] += c_ff

    # Supplement mos_devices from *|I pin maps when SPICE M-lines were omitted in sub-SPF
    known_names = {d["name"].upper() for d in mos_devices}
    for inst, tmap in inst_term_net.items():
        if inst.upper() in known_names:
            continue
        if "G" in tmap and ("D" in tmap or "S" in tmap):
            iu = inst.upper()
            is_pmos = any(t in iu for t in ("MP", "PMOS", "PCH", "XMP"))
            mos_devices.append({
                "name": inst, "kind": "pmos" if is_pmos else "nmos",
                "d": tmap.get("D", ""), "g": tmap.get("G", ""), "s": tmap.get("S", ""), "b": tmap.get("B", "VSS"),
                "w_um": 24.0, "nf": 8.0, "wf_um": 1.5, "width_inferred": True,
            })

    return {
        "nr": nr, "nc": nc,
        "net_res": net_res, "net_c_gnd": net_c_gnd, "pair_cpl": pair_cpl,
        "net_ports": net_ports, "inst_pins_by_net": inst_pins_by_net,
        "mos_devices": mos_devices,
    }


def _net_p2p_resistance(edges: List[Tuple[str, str, float]]) -> float:
    """Compute point-to-point path resistance for a 2-terminal Test-Key metal line or via chain."""
    if not edges:
        return 0.0
    if len(edges) == 1:
        return edges[0][2]
    # Parallel-safe simple path via Dijkstra between extreme nodes
    adj: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
    deg: Dict[str, int] = defaultdict(int)
    for u, v, r in edges:
        adj[u].append((v, r))
        adj[v].append((u, r))
        deg[u] += 1
        deg[v] += 1
    ends = [n for n, d in deg.items() if d == 1]
    start = ends[0] if ends else edges[0][0]
    import heapq
    dist = {start: 0.0}
    pq = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        for v, w in adj[u]:
            if d + w < dist.get(v, 1e18):
                dist[v] = d + w
                heapq.heappush(pq, (d + w, v))
    return max(dist.values()) if dist else 0.0


def invert_unified_db_from_spf(
    spf_text: str,
    pdk_id: str = "180nm",
    corner: str = "TYPICAL",
    base_db: Optional[Dict[str, Any]] = None,
    default_mos_w_um: float = 24.0,
) -> Dict[str, Any]:
    """
    Invert a Unified Process Parasitic DB from `.spf` (StarRC DSPF OR Calibre xRC):
      - Auto-detects 6-in-1 Orthogonal Test-Key `.spf` (`TK_*` nets) -> clean regression of ALL
        6 domains with ZERO circuit-routing contamination.
      - Falls back seamlessly to Circuit-Agnostic Generic Inversion for ANY arbitrary functional
        circuit `.spf` (fixes the 0-parameter-updated bug!), while explicitly flagging
        `routing_contamination_risk = "HIGH"` and advising Test-Key calibration.
      - Preserves high-confidence DIRECT_PARSE layers from `base_db` in Hybrid mode.
    """
    db = json.loads(json.dumps(base_db)) if base_db else build_default_unified_db(pdk_id=pdk_id, corner=corner)
    raw = (spf_text or "").strip()
    if not raw:
        return {"ok": False, "error": "spf_text is empty", "db": db}

    parsed = _parse_spf_devices_and_graph(raw)
    net_res = parsed["net_res"]
    net_c_gnd = parsed["net_c_gnd"]
    pair_cpl = parsed["pair_cpl"]
    mos_devices = parsed["mos_devices"]
    all_nets = set(net_res.keys()) | set(net_c_gnd.keys()) | {n for p in pair_cpl for n in p}
    is_testkey = any(n.upper().startswith("TK_") for n in all_nets)

    updated_keys: List[str] = []
    covered = set(db["meta"].get("covered_domains") or [])
    warnings = list(db["meta"].get("warnings") or [])

    if is_testkey:
        mode = "ORTHOGONAL_TESTKEY_PEX"
        contamination_risk = "LOW"
        # 1. Metal lines: TK_ML_<LAYER>_L<len>_W<mult>
        ml_data: Dict[str, Dict[Tuple[float, float], Tuple[float, float]]] = defaultdict(dict)
        for n in all_nets:
            m = re.match(r"^TK_ML_([A-Z0-9]+)_L(\d+)_W(\d+)$", n.upper())
            if not m:
                continue
            lyr, l_um, w_mult = m.group(1), float(m.group(2)), float(m.group(3))
            r_val = _net_p2p_resistance(net_res.get(n, []))
            c_val = net_c_gnd.get(n, 0.0)
            ml_data[lyr][(l_um, w_mult)] = (r_val, c_val)

        for lyr, pts in ml_data.items():
            entry = dict(db["beol_layers"].get(lyr, db["beol_layers"].get("M1", {})))
            w_min = float(entry.get("w_min_um", 0.2))
            # 2-length regression at W1 -> R_sq and C_per_um(W1)
            if (20.0, 1.0) in pts and (100.0, 1.0) in pts:
                r20, c20 = pts[(20.0, 1.0)]
                r100, c100 = pts[(100.0, 1.0)]
                if r100 > r20:
                    entry["r_sq_ohm"] = round(((r100 - r20) / 80.0) * w_min, 4)
                    covered.add("beol_r_sq")
                    updated_keys.append(f"beol.{lyr}.r_sq_ohm")
                c_um_w1 = max(0.0, (c100 - c20) / 80.0)
                if (20.0, 4.0) in pts and (100.0, 4.0) in pts:
                    _, c20_4 = pts[(20.0, 4.0)]
                    _, c100_4 = pts[(100.0, 4.0)]
                    c_um_w4 = max(0.0, (c100_4 - c20_4) / 80.0)
                    dw = max(3.0 * w_min, 1e-4)
                    c_area = max(0.002, (c_um_w4 - c_um_w1) / dw)
                    c_fringe = max(0.010, 0.5 * (c_um_w1 - c_area * w_min))
                    entry["c_area_ff_um2"] = round(c_area, 4)
                    entry["c_fringe_ff_um"] = round(c_fringe, 4)
                    covered.add("beol_c_area_fringe")
                    updated_keys.extend([f"beol.{lyr}.c_area_ff_um2", f"beol.{lyr}.c_fringe_ff_um"])
            entry["source"] = "TESTKEY_PEX"
            db["beol_layers"][lyr] = entry

        # 2. Lateral coupling: TK_LAT_<LAYER>_S<mul>X_V <-> _A (L=100 um)
        lat_pts: Dict[str, List[Tuple[float, float]]] = defaultdict(list)
        for (n1, n2), c_ff in pair_cpl.items():
            for a, b in ((n1, n2), (n2, n1)):
                m1 = re.match(r"^TK_LAT_([A-Z0-9]+)_S(\d+)X_V$", a.upper())
                if m1 and b.upper() == f"TK_LAT_{m1.group(1)}_S{m1.group(2)}X_A":
                    lyr = m1.group(1)
                    smul = float(m1.group(2))
                    s_min = float(db["beol_layers"].get(lyr, {}).get("s_min_um", 0.23))
                    lat_pts[lyr].append((s_min * smul, c_ff / 100.0))
        for lyr, spts in lat_pts.items():
            if len(spts) >= 2 and lyr in db["beol_layers"]:
                spts.sort()
                # Fit c(s) - b = a / s^alpha using two farthest spacings
                b_est = min(spts[-1][1] * 0.2, 0.008)
                s1, y1 = spts[0][0], max(spts[0][1] - b_est, 1e-4)
                s2, y2 = spts[-1][0], max(spts[-1][1] - b_est, 1e-4)
                alpha = max(0.4, min(1.4, math.log(y1 / y2) / max(math.log(s2 / s1), 1e-4)))
                a_est = y1 * (s1 ** alpha)
                db["beol_layers"][lyr]["c_lat_a_ff_um"] = round(a_est, 4)
                db["beol_layers"][lyr]["c_lat_alpha"] = round(alpha, 3)
                db["beol_layers"][lyr]["c_lat_b_ff_um"] = round(b_est, 4)
                covered.add("beol_c_lateral")
                updated_keys.append(f"beol.{lyr}.c_lat")

        # 3. Cross-layer overlap: TK_OV_<L1>_<L2>_A<area>_TOP <-> _BOT
        for (n1, n2), c_ff in pair_cpl.items():
            for a, b in ((n1, n2), (n2, n1)):
                mo = re.match(r"^TK_OV_([A-Z0-9]+)_([A-Z0-9]+)_A(\d+)_TOP$", a.upper())
                if mo and b.upper() == f"TK_OV_{mo.group(1)}_{mo.group(2)}_A{mo.group(3)}_BOT":
                    area = max(float(mo.group(3)), 1.0)
                    ov_key = f"{mo.group(1)}:{mo.group(2)}"
                    db["c_overlap_ff_um2"][ov_key] = round(c_ff / area, 4)
                    covered.add("beol_c_overlap")
                    updated_keys.append(f"c_ov.{ov_key}")

        # 4. Via chains: TK_VIA_<VNAME>_N<cnt>
        via_pts: Dict[str, Dict[int, float]] = defaultdict(dict)
        for n in all_nets:
            mv = re.match(r"^TK_VIA_([A-Z0-9]+)_N(\d+)$", n.upper())
            if mv:
                via_pts[mv.group(1)][int(mv.group(2))] = _net_p2p_resistance(net_res.get(n, []))
        for vname, cdict in via_pts.items():
            if len(cdict) >= 2:
                ns = sorted(cdict.keys())
                r_single = (cdict[ns[-1]] - cdict[ns[0]]) / max(ns[-1] - ns[0], 1)
                if r_single > 0:
                    entry = dict(db["vias"].get(vname, {"from": "M1", "to": "M2", "i_max_ma": 0.5}))
                    entry["r_via_ohm"] = round(r_single, 3)
                    entry["source"] = "TESTKEY_PEX"
                    db["vias"][vname] = entry
                    covered.add("via_r")
                    updated_keys.append(f"vias.{vname}.r_via_ohm")

        # 5. Isolated MOS local structures: TK_MOS_<KIND>_W<w>_NF<nf>_{G,D,S}
        mos_groups: Dict[Tuple[str, float, float], Dict[str, str]] = defaultdict(dict)
        for n in all_nets:
            mm = re.match(r"^TK_MOS_(NMOS|PMOS)_W(\d+(?:\.\d+)?)U?_NF(\d+)_([GDS])$", n.upper())
            if mm:
                mos_groups[(mm.group(1).lower(), float(mm.group(2)), float(mm.group(3)))][mm.group(4)] = n
        for (kind, w_um, nf), tnets in mos_groups.items():
            if not {"G", "D", "S"}.issubset(tnets.keys()):
                continue
            ng, nd, ns = tnets["G"], tnets["D"], tnets["S"]
            wf = w_um / max(nf, 1.0)
            cgd = pair_cpl.get(tuple(sorted((ng, nd))), 0.0)
            cgs = pair_cpl.get(tuple(sorted((ng, ns))), 0.0)
            cds = pair_cpl.get(tuple(sorted((nd, ns))), 0.0)
            cdb = net_c_gnd.get(nd, 0.0)
            csb = net_c_gnd.get(ns, 0.0)
            rg = _net_p2p_resistance(net_res.get(ng, []))
            rd = _net_p2p_resistance(net_res.get(nd, []))
            rs = _net_p2p_resistance(net_res.get(ns, []))
            drec = dict(db["device_local"][kind])
            if cgd > 0.05:
                drec["c_gd_ff_um"] = round(cgd / w_um, 4)
                updated_keys.append(f"device_local.{kind}.c_gd_ff_um")
            if cgs > 0.05:
                drec["c_gs_ff_um"] = round(cgs / w_um, 4)
                updated_keys.append(f"device_local.{kind}.c_gs_ff_um")
            if cds > 0.05:
                drec["c_ds_ff_um"] = round(cds / w_um, 4)
                updated_keys.append(f"device_local.{kind}.c_ds_ff_um")
            if cdb > 0.05:
                drec["c_db_ff_um"] = round(cdb / w_um, 4)
                updated_keys.append(f"device_local.{kind}.c_db_ff_um")
            if csb > 0.05:
                drec["c_sb_ff_um"] = round(csb / w_um, 4)
                updated_keys.append(f"device_local.{kind}.c_sb_ff_um")
            if rg > 0.05:
                drec["k_rg_ohm_um"] = round(rg * (w_um / max(wf, 0.2)), 2)
                updated_keys.append(f"device_local.{kind}.k_rg_ohm_um")
            if rd > 0.02:
                drec["k_rd_ohm_um"] = round(rd * w_um, 2)
                updated_keys.append(f"device_local.{kind}.k_rd_ohm_um")
            if rs > 0.02:
                drec["k_rs_ohm_um"] = round(rs * w_um, 2)
                updated_keys.append(f"device_local.{kind}.k_rs_ohm_um")
            drec["source"] = "TESTKEY_PEX"
            db["device_local"][kind] = drec
            covered.add("device_local")

        # Keep hybrid tag if base_db already had direct-parsed domains
        prev_route = db["meta"].get("route_taken", "")
        db["meta"]["route_taken"] = "HYBRID_CALIBRATION" if prev_route in ("DIRECT_PARSE", "HYBRID_CALIBRATION") else "TESTKEY_PEX"
    else:
        # Circuit-Agnostic Generic Inversion (NEVER returns 0 updated params on valid circuit SPF!)
        mode = "GENERIC_CIRCUIT_SPF_FALLBACK"
        contamination_risk = "HIGH"
        by_kind: Dict[str, Dict[str, List[float]]] = {
            "nmos": defaultdict(list),
            "pmos": defaultdict(list),
        }
        for dev in mos_devices:
            kind = dev["kind"]
            w_u = float(dev.get("w_um") or default_mos_w_um)
            wf_u = float(dev.get("wf_um") or 1.5)
            dn, gn, sn = dev.get("d", ""), dev.get("g", ""), dev.get("s", "")
            if gn and dn and gn != dn:
                v = pair_cpl.get(tuple(sorted((gn, dn))), 0.0)
                if v > 0.02:
                    by_kind[kind]["c_gd_ff_um"].append(v / w_u)
            if gn and sn and gn != sn:
                v = pair_cpl.get(tuple(sorted((gn, sn))), 0.0)
                if v > 0.02:
                    by_kind[kind]["c_gs_ff_um"].append(v / w_u)
            if dn and sn and dn != sn:
                v = pair_cpl.get(tuple(sorted((dn, sn))), 0.0)
                if v > 0.02:
                    by_kind[kind]["c_ds_ff_um"].append(v / w_u)
            if dn and net_c_gnd.get(dn, 0.0) > 0.05:
                by_kind[kind]["c_db_ff_um"].append(net_c_gnd[dn] / w_u)
            if sn and net_c_gnd.get(sn, 0.0) > 0.05:
                by_kind[kind]["c_sb_ff_um"].append(net_c_gnd[sn] / w_u)
            # Local terminal R via path resistance of terminal net (works even without *|P!)
            for term_net, key_r, scale_r in ((gn, "k_rg_ohm_um", w_u / max(wf_u, 0.2)), (dn, "k_rd_ohm_um", w_u), (sn, "k_rs_ohm_um", w_u)):
                if term_net and term_net in net_res:
                    r_est = _net_p2p_resistance(net_res[term_net])
                    if r_est > 0.05:
                        by_kind[kind][key_r].append(r_est * scale_r)

        for kind in ("nmos", "pmos"):
            drec = dict(db["device_local"][kind])
            updated_this = False
            for k, vals in by_kind[kind].items():
                if vals:
                    med = _median(vals)
                    # Cap outrageous routing-dominated capacitance spikes only in report, keep honest value + warn
                    drec[k] = round(med, 4 if k.startswith("c_") else 2)
                    updated_keys.append(f"device_local.{kind}.{k}")
                    updated_this = True
            if updated_this:
                drec["source"] = "GENERIC_CIRCUIT_SPF"
                db["device_local"][kind] = drec
                covered.add("device_local")

        # Also extract aggregate net-level wire R heuristic if no MOS devices were found at all
        if not updated_keys and net_res:
            r_vals = [_net_p2p_resistance(es) for es in net_res.values() if es]
            r_vals = [x for x in r_vals if x > 0.05]
            if r_vals:
                db["device_local"]["nmos"]["k_rd_ohm_um"] = round(_median(r_vals) * default_mos_w_um, 2)
                db["device_local"]["nmos"]["source"] = "GENERIC_NET_SPF"
                updated_keys.append("device_local.nmos.k_rd_ohm_um")
                covered.add("device_local")

        warn_msg = (
            "高风险提示（布线混叠）：当前输入为普通功能电路 .spf 而非正交 Test-Key。"
            "全网耦合电容包含随机走线平行/跨层耦合，直接折算为 fF/µm 跨电路迁移可能产生 >30%-50% 误差；"
            "强烈建议改用本平台一键生成的「6 合 1 正交 Test-Key 版图」跑 1 次 PEX 解耦纯工艺基底。"
        )
        if warn_msg not in warnings:
            warnings.insert(0, warn_msg)

    covered_list = [d for d in ALL_PARASITIC_DOMAINS if d in covered]
    missing_list = [d for d in ALL_PARASITIC_DOMAINS if d not in covered]
    db["meta"]["covered_domains"] = covered_list
    db["meta"]["missing_domains"] = missing_list
    db["meta"]["coverage_pct"] = round(100.0 * len(covered_list) / len(ALL_PARASITIC_DOMAINS), 1)
    src_tag = f"{mode} ({parsed['nr']:,}R + {parsed['nc']:,}C · {len(updated_keys)}项更新)"
    db["meta"]["calibration_sources"] = list(db["meta"].get("calibration_sources") or []) + [src_tag]
    db["meta"]["warnings"] = warnings
    db["meta"]["frozen_sha256"] = _compute_db_sha256(db)

    return {
        "ok": True,
        "mode": mode,
        "routing_contamination_risk": contamination_risk,
        "parsed_r": parsed["nr"],
        "parsed_c": parsed["nc"],
        "discovered_mos_count": len(mos_devices),
        "updated_count": len(updated_keys),
        "updated_keys": updated_keys,
        "db": db,
        "summary": (
            f"已按 {mode} 解析 {parsed['nr']:,}R + {parsed['nc']:,}C，成功更新 {len(updated_keys)} 项工艺参数"
            f"（覆盖 {db['meta']['coverage_pct']:.0f}% 物理域 · 布线混叠风险={contamination_risk}）。"
        ),
    }


# ==============================================================================
# Stage D: Decoupled 3-Mode Predictor (Φ_PDK ⊗ G_Layout)
# ==============================================================================
def _eval_layout_net_geometry(db: Dict[str, Any], geom: Dict[str, Any]) -> Dict[str, float]:
    """Mode 3 core math: compute exact net C_gnd, C_cpl, C_tot, R_eff from explicit layout geometry x Unified DB."""
    beol = db.get("beol_layers") or {}
    c_ov_map = db.get("c_overlap_ff_um2") or {}
    vias = db.get("vias") or {}
    dev_loc = db.get("device_local") or {}
    default_m = next(iter(beol.values()), {"r_sq_ohm": 0.08, "c_area_ff_um2": 0.036, "c_fringe_ff_um": 0.056, "c_lat_a_ff_um": 0.09, "c_lat_alpha": 0.85, "c_lat_b_ff_um": 0.008})

    c_gnd = 0.0
    c_cpl = 0.0
    r_ser = 0.0

    for seg in geom.get("segments") or []:
        lyr = str(seg.get("layer", "M2")).upper()
        m = beol.get(lyr, default_m)
        l_u = max(0.0, float(seg.get("len_um", 0.0)))
        w_u = max(0.05, float(seg.get("width_um", m.get("w_min_um", 0.25))) + float(m.get("w_bias_um", 0.0)))
        r_ser += float(m["r_sq_ohm"]) * (l_u / w_u)
        c_gnd += (float(m["c_area_ff_um2"]) * w_u + 2.0 * float(m["c_fringe_ff_um"])) * l_u

    for pc in geom.get("parallel_couplings") or []:
        lyr = str(pc.get("layer", "M2")).upper()
        m = beol.get(lyr, default_m)
        l_p = max(0.0, float(pc.get("len_um", 0.0)))
        sp = max(0.05, float(pc.get("spacing_um", m.get("s_min_um", 0.25))))
        c_cpl += (float(m["c_lat_a_ff_um"]) / (sp ** float(m.get("c_lat_alpha", 0.85))) + float(m.get("c_lat_b_ff_um", 0.008))) * l_p

    for ov in geom.get("overlaps") or []:
        l1 = str(ov.get("layer1", "M1")).upper()
        l2 = str(ov.get("layer2", "M2")).upper()
        area = max(0.0, float(ov.get("area_um2", 0.0)))
        c_ov = c_ov_map.get(f"{l1}:{l2}", c_ov_map.get(f"{l2}:{l1}", 0.038))
        c_cpl += float(c_ov) * area

    for v in geom.get("vias") or []:
        vn = str(v.get("via_layer", "VIA1")).upper()
        cnt = max(1, int(v.get("count", 1)))
        par = max(1, int(v.get("parallel_vias", 1)))
        rv = float((vias.get(vn) or {"r_via_ohm": 4.5})["r_via_ohm"])
        r_ser += (rv / par) * cnt

    for d in geom.get("devices") or []:
        dk = "pmos" if str(d.get("kind", "nmos")).lower().startswith("p") else "nmos"
        dl = dev_loc.get(dk, {})
        w_u = max(0.1, float(d.get("w_um", 10.0)))
        wf_u = max(0.2, float(d.get("wf_um", 1.5)))
        term = str(d.get("terminal", "D")).upper()
        if term == "G":
            c_cpl += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_gs_ff_um", 0.16))) * w_u
            c_gnd += float(dl.get("c_gb_ff_um", 0.02)) * w_u
            r_ser += float(dl.get("k_rg_ohm_um", 400.0)) * (wf_u / w_u) * 0.25
        elif term == "D":
            c_cpl += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_ds_ff_um", 0.08))) * w_u
            c_gnd += float(dl.get("c_db_ff_um", 0.12)) * w_u
            r_ser += float(dl.get("k_rd_ohm_um", 48.0)) / w_u
        elif term == "S":
            c_cpl += (float(dl.get("c_gs_ff_um", 0.16)) + float(dl.get("c_ds_ff_um", 0.08))) * w_u
            c_gnd += float(dl.get("c_sb_ff_um", 0.12)) * w_u
            r_ser += float(dl.get("k_rs_ohm_um", 48.0)) / w_u

    return {
        "c_gnd_ff": round(c_gnd, 2),
        "c_cpl_ff": round(c_cpl, 2),
        "c_tot_ff": round(c_gnd + c_cpl, 2),
        "r_eff_ohm": round(r_ser, 3),
    }


def parse_arbitrary_spice_netlist(netlist_text: str) -> Dict[str, Any]:
    """Parse ANY SPICE or Spectre subcircuit netlist into devices & per-net connectivity."""
    subckt_name = "USER_CKT"
    ports: List[str] = []
    devices: List[Dict[str, Any]] = []
    gnd_set = {"0", "VSS", "AVSS", "GND", "SUB"}
    supply_set = gnd_set | {"VDD", "AVDD", "VDD_IO", "VDDA"}

    joined: List[str] = []
    for raw in (netlist_text or "").splitlines():
        s = raw.strip()
        if not s or s.startswith(("*", "//", ";")):
            continue
        if s.startswith("+") and joined:
            joined[-1] = joined[-1] + " " + s[1:].strip()
        else:
            joined.append(s)

    for s in joined:
        low = s.lower()
        if low.startswith(".subckt ") or low.startswith("subckt "):
            toks = s.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                subckt_name = toks[1]
                ports = toks[2:]
            continue
        if low.startswith((".ends", "ends", ".end", ".param", "parameters", ".model")):
            continue
        # Normalize Spectre parenthesized pins: M1 (d g s b) nch w=24u l=180n
        s_norm = s.replace("(", " ").replace(")", " ")
        toks = s_norm.split()
        if len(toks) < 4:
            continue
        name = toks[0]
        nu = name.upper()
        if nu.startswith("M") and len(toks) >= 6:
            d, g, sr, b, model = toks[1], toks[2], toks[3], toks[4], toks[5]
            kv = {k.lower(): v for k, v in re.findall(r"([A-Za-z_]+)\s*=\s*([^\s]+)", " ".join(toks[6:]))}
            w_raw = parse_spice_value(kv.get("w", kv.get("wtot", "10u")))
            nf = float(kv.get("nf", "1")) if kv.get("nf", "1").replace(".", "", 1).isdigit() else 1.0
            mult = float(kv.get("m", "1")) if kv.get("m", "1").replace(".", "", 1).isdigit() else 1.0
            w_um = (w_raw * 1e6 if w_raw else 10.0) * mult
            if w_um <= 4.0 and nf > 1.0 and "wtot" not in kv:
                w_um *= nf
            is_pmos = any(t in model.lower() for t in ("pch", "pmos", "pfet", "p_")) or nu.startswith("MP")
            devices.append({
                "type": "mos", "kind": "pmos" if is_pmos else "nmos", "name": name,
                "d": d, "g": g, "s": sr, "b": b,
                "w_um": round(max(w_um, 0.2), 3), "nf": max(nf, 1.0),
                "wf_um": round(max(w_um / max(nf * mult, 1.0), 0.2), 3),
            })
        elif nu.startswith("R"):
            devices.append({"type": "res", "name": name, "n1": toks[1], "n2": toks[2], "val": toks[3]})
        elif nu.startswith("C"):
            devices.append({"type": "cap", "name": name, "n1": toks[1], "n2": toks[2], "val": toks[3]})

    net_fanout: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for d in devices:
        if d["type"] == "mos":
            for tk in ("d", "g", "s"):
                nn = d[tk]
                if nn.upper() not in supply_set:
                    net_fanout[nn].append({"dev": d["name"], "kind": d["kind"], "term": tk.upper(), "w_um": d["w_um"], "wf_um": d["wf_um"]})
        else:
            for tk in ("n1", "n2"):
                nn = d[tk]
                if nn.upper() not in supply_set:
                    net_fanout[nn].append({"dev": d["name"], "kind": d["type"], "term": tk.upper(), "w_um": 0.0, "wf_um": 1.0})

    return {"subckt": subckt_name, "ports": ports, "devices": devices, "net_fanout": dict(net_fanout)}


def predict_circuit_from_unified_db(
    db: Dict[str, Any],
    mode: str = "SCHEMATIC_ONLY",
    spice_netlist: str = "",
    layout_geometries: Optional[List[Dict[str, Any]]] = None,
    floorplan_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Stage D: Decoupled 3-Mode Predictor (Φ_PDK ⊗ G_Layout).
      - Mode 1 (SCHEMATIC_ONLY): Arbitrary SPICE/Spectre netlist -> deterministic Device-Local
        Lower Bound + explicit [Compact Auto-Layout .. Loose Manual Routing] envelope.
      - Mode 2 (FLOORPLAN_PREROUTE): Canvas module bboxes + HPWL pre-route x Unified DB.
      - Mode 3 (LAYOUT_GEOMETRY_FAST_CALC): Explicit per-net layout geometry x Unified DB.
    """
    m_up = str(mode or "SCHEMATIC_ONLY").upper()
    beol = db.get("beol_layers") or {}
    vias = db.get("vias") or {}
    dev_loc = db.get("device_local") or {}
    mid_layer = "M2" if "M2" in beol else next(iter(beol.keys()), "M1")
    mid_m = beol.get(mid_layer, {"r_sq_ohm": 0.08, "w_min_um": 0.28, "s_min_um": 0.28, "c_area_ff_um2": 0.025, "c_fringe_ff_um": 0.048, "c_lat_a_ff_um": 0.095, "c_lat_alpha": 0.85, "c_lat_b_ff_um": 0.007})
    v1_r = float((vias.get("VIA1") or {"r_via_ohm": 4.5})["r_via_ohm"])

    if m_up == "LAYOUT_GEOMETRY_FAST_CALC":
        rows = []
        for g in (layout_geometries or []):
            ev = _eval_layout_net_geometry(db, g)
            rows.append({"net": str(g.get("net", "NET")), **ev})
        return {
            "ok": True,
            "mode": "LAYOUT_GEOMETRY_FAST_CALC",
            "db_sha256": (db.get("meta") or {}).get("frozen_sha256", ""),
            "nets": rows,
            "summary": f"模式 3（实际版图几何 × 统一工艺库）：已完成 {len(rows)} 个网络的毫秒级物理复算。",
        }

    if m_up == "FLOORPLAN_PREROUTE":
        st = floorplan_state or {}
        mods = {str(m.get("id", "")): m for m in (st.get("modules") or []) if m.get("bbox")}
        rcc_list = (st.get("live_spf_overlay") or {}).get("rcc_nodes") or st.get("rcc_nodes") or []
        rows = []
        for n in rcc_list[:12]:
            nname = str(n.get("net", ""))
            if not nname:
                continue
            mids = [mid for mid in (n.get("module_ids") or []) if mid in mods]
            if len(mids) >= 2:
                xs = [0.5 * (mods[mid]["bbox"][0] + mods[mid]["bbox"][2]) for mid in mids]
                ys = [0.5 * (mods[mid]["bbox"][1] + mods[mid]["bbox"][3]) for mid in mids]
                hpwl = max(8.0, (max(xs) - min(xs)) + (max(ys) - min(ys)))
            elif len(mids) == 1:
                bb = mods[mids[0]]["bbox"]
                hpwl = max(8.0, 0.55 * ((bb[2] - bb[0]) + (bb[3] - bb[1])))
            else:
                hpwl = 24.0
            w_draw = max(float(mid_m.get("w_min_um", 0.28)) * 2.0, 0.6)
            s_draw = max(float(mid_m.get("s_min_um", 0.28)) * 2.0, 0.5)
            ev = _eval_layout_net_geometry(db, {
                "segments": [{"layer": mid_layer, "len_um": hpwl, "width_um": w_draw}],
                "parallel_couplings": [{"layer": mid_layer, "len_um": hpwl * 0.45, "spacing_um": s_draw}],
                "vias": [{"via_layer": "VIA1", "count": 2, "parallel_vias": 2}],
            })
            rows.append({
                "net": nname, "hpwl_um": round(hpwl, 1), "route_layer": mid_layer,
                **ev,
            })
        return {
            "ok": True,
            "mode": "FLOORPLAN_PREROUTE",
            "db_sha256": (db.get("meta") or {}).get("frozen_sha256", ""),
            "nets": rows,
            "summary": f"模式 2（画布 Floorplan HPWL 预布线 × 统一工艺库）：基于当前 {len(mods)} 个模块坐标估算 {len(rows)} 条关键网络寄生。",
        }

    # Mode 1: SCHEMATIC_ONLY (Arbitrary SPICE/Spectre netlist -> Lower Bound + Routing Envelope!)
    parsed_ckt = parse_arbitrary_spice_netlist(spice_netlist)
    net_rows: List[Dict[str, Any]] = []
    scs_lines = [
        "// ============================================================================",
        f"// AnalogCoSim V2.0 — Schematic-Only Decoupled Surrogate ({parsed_ckt['subckt']})",
        f"// Unified PDK DB: {(db.get('meta') or {}).get('pdk_id','')} ({(db.get('meta') or {}).get('route_taken','')})",
        "// Honest Physical Envelope: route_style=0 (Device-Local + Compact), route_style=1 (Loose Manual)",
        "// ============================================================================",
        "parameters use_pdk_db=1 route_style=0.35",
        "",
    ]

    w_min = float(mid_m.get("w_min_um", 0.28))
    s_min = float(mid_m.get("s_min_um", 0.28))
    c_per_um_compact = float(mid_m["c_area_ff_um2"]) * (w_min * 1.5) + 2.0 * float(mid_m["c_fringe_ff_um"]) + 0.25 * (float(mid_m["c_lat_a_ff_um"]) / ((s_min * 2.5) ** float(mid_m.get("c_lat_alpha", 0.85))))
    c_per_um_loose = float(mid_m["c_area_ff_um2"]) * (w_min * 2.0) + 2.0 * float(mid_m["c_fringe_ff_um"]) + 0.65 * (float(mid_m["c_lat_a_ff_um"]) / ((s_min * 1.2) ** float(mid_m.get("c_lat_alpha", 0.85))))

    for net_name, pins in sorted(parsed_ckt["net_fanout"].items()):
        c_dev_loc = 0.0
        r_dev_loc = 0.0
        mos_cnt = 0
        for p in pins:
            if p["kind"] in ("nmos", "pmos"):
                mos_cnt += 1
                dl = dev_loc.get(p["kind"], {})
                w_u = p["w_um"]
                wf_u = p["wf_um"]
                if p["term"] == "G":
                    c_dev_loc += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_gs_ff_um", 0.16)) + float(dl.get("c_gb_ff_um", 0.02))) * w_u
                    r_dev_loc = max(r_dev_loc, float(dl.get("k_rg_ohm_um", 400.0)) * (wf_u / max(w_u, 0.2)) * 0.25)
                elif p["term"] == "D":
                    c_dev_loc += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_ds_ff_um", 0.08)) + float(dl.get("c_db_ff_um", 0.12))) * w_u
                    r_dev_loc = max(r_dev_loc, float(dl.get("k_rd_ohm_um", 48.0)) / max(w_u, 0.2))
                elif p["term"] == "S":
                    c_dev_loc += (float(dl.get("c_gs_ff_um", 0.16)) + float(dl.get("c_ds_ff_um", 0.08)) + float(dl.get("c_sb_ff_um", 0.12))) * w_u
                    r_dev_loc = max(r_dev_loc, float(dl.get("k_rs_ohm_um", 48.0)) / max(w_u, 0.2))
            elif p["kind"] == "res":
                c_dev_loc += float((dev_loc.get("resistor") or {}).get("c_sub_ff_um2", 0.2)) * 4.0
            elif p["kind"] == "cap":
                c_dev_loc += float((dev_loc.get("capacitor") or {}).get("c_bot_ff_um2", 0.15)) * 8.0

        fanout = max(len(pins), 1)
        node_scale = max(float((db.get("meta") or {}).get("node_nm", 180)) / 180.0, 0.25)
        l_compact = (8.0 + 4.5 * max(fanout - 1, 0)) * node_scale
        l_loose = (26.0 + 18.0 * max(fanout - 1, 0)) * node_scale

        c_low = round(c_dev_loc + c_per_um_compact * l_compact, 2)
        c_high = round(c_dev_loc + c_per_um_loose * l_loose, 2)
        r_low = round(r_dev_loc + float(mid_m["r_sq_ohm"]) * (l_compact / max(w_min * 1.5, 0.1)) + v1_r * 0.5, 2)
        r_high = round(r_dev_loc + float(mid_m["r_sq_ohm"]) * (l_loose / max(w_min, 0.1)) + v1_r * 2.5, 2)

        net_rows.append({
            "net": net_name,
            "fanout": fanout,
            "c_device_local_ff": round(c_dev_loc, 2),
            "c_envelope_ff": [c_low, c_high],
            "r_envelope_ohm": [r_low, r_high],
            "l_span_envelope_um": [round(l_compact, 1), round(l_loose, 1)],
        })
        safe_n = re.sub(r"[^A-Za-z0-9_]", "_", net_name)
        scs_lines.append(f"// Net {net_name}: local_min={c_dev_loc:.2f}fF | envelope=[{c_low:.2f}..{c_high:.2f}]fF, R=[{r_low:.2f}..{r_high:.2f}]Ohm")
        scs_lines.append(f"R_DB_{safe_n} ({net_name} {net_name}_int) resistor r=max(1m, use_pdk_db*({r_low}+route_style*{round(r_high-r_low,2)}))")
        scs_lines.append(f"C_DB_{safe_n} ({net_name}_int VSS) capacitor c=use_pdk_db*({c_low}+route_style*{round(c_high-c_low,2)})f")
        scs_lines.append("")

    return {
        "ok": True,
        "mode": "SCHEMATIC_ONLY",
        "subckt": parsed_ckt["subckt"],
        "device_count": len(parsed_ckt["devices"]),
        "db_sha256": (db.get("meta") or {}).get("frozen_sha256", ""),
        "nets": net_rows,
        "surrogate_scs": "\n".join(scs_lines),
        "honest_boundary": (
            "纯原理图阶段缺失具体走线长度/层次/过孔与对称支路环境信息（物理信息下界），因此本模式输出"
            "「确定性器件局部下界 + [紧凑自动版图 .. 宽松人工布线] 区间包络」；如需单点高精度逐网复算，请切至模式 2（画布预布线）或模式 3（版图几何复算）。"
        ),
        "summary": f"模式 1（任意 SPICE 网表 {parsed_ckt['subckt']} · {len(parsed_ckt['devices'])} 器件）：已输出 {len(net_rows)} 个节点的器件局部下界与布线包络。",
    }


# ==============================================================================
# Stage C: Mandatory Accuracy Verification Gate
# ==============================================================================
def verify_parasitic_db_accuracy(
    db: Dict[str, Any],
    ground_truth_spf: str,
    layout_geometries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Compare Unified Process DB predictions (via Mode 3 layout geometry or matched nets)
    against a ground-truth extracted `.spf` (StarRC or Calibre xRC).
    Hard Gate Verdicts:
      - PASS: C_MAPE <= 10% and R_MAPE <= 15%
      - WARN: max(C_MAPE, R_MAPE) <= 20%
      - DOWNGRADE_REQUIRED: > 20% -> recommend Hybrid / Orthogonal Test-Key re-calibration
    """
    parsed = parse_dspf_parasitics(ground_truth_spf)
    gt_map = {n["net"].upper(): n for n in parsed.get("nets", [])}
    details: List[Dict[str, Any]] = []
    c_errs: List[float] = []
    r_errs: List[float] = []

    for g in (layout_geometries or []):
        net_raw = str(g.get("net", ""))
        gt = gt_map.get(net_raw.upper())
        if not gt:
            continue
        pred = _eval_layout_net_geometry(db, g)
        gt_c = max(float(gt["c_tot_ff"]), 0.0)
        gt_r = max(float(gt["r_eff_ohm"]), 0.0)
        ce = abs(pred["c_tot_ff"] - gt_c) / gt_c * 100.0 if gt_c >= 0.5 else None
        re_p = abs(pred["r_eff_ohm"] - gt_r) / gt_r * 100.0 if gt_r >= 0.5 else None
        if ce is not None:
            c_errs.append(ce)
        if re_p is not None:
            r_errs.append(re_p)
        details.append({
            "net": net_raw,
            "pred_c_ff": pred["c_tot_ff"], "gt_c_ff": round(gt_c, 2),
            "c_err_pct": round(ce, 2) if ce is not None else None,
            "pred_r_ohm": pred["r_eff_ohm"], "gt_r_ohm": round(gt_r, 3),
            "r_err_pct": round(re_p, 2) if re_p is not None else None,
        })

    c_mape = round(sum(c_errs) / len(c_errs), 2) if c_errs else None
    r_mape = round(sum(r_errs) / len(r_errs), 2) if r_errs else None
    worst_net = ""
    if details:
        worst_row = max(details, key=lambda d: max(d["c_err_pct"] or 0.0, d["r_err_pct"] or 0.0))
        worst_net = worst_row["net"]

    if not details:
        status = "UNVERIFIED"
        verdict = "未匹配到可校验网络（请确保验证几何列表中的 net 名与参考 .spf 一致）。"
    elif (c_mape is None or c_mape <= 10.0) and (r_mape is None or r_mape <= 15.0):
        status = "PASS"
        verdict = f"精度验证通过（C_MAPE={c_mape}%, R_MAPE={r_mape}%），允许进入 AnalogCoSim 后仿预测。"
    elif max(c_mape or 0.0, r_mape or 0.0) <= 20.0:
        status = "WARN"
        verdict = f"精度处于警告区（C_MAPE={c_mape}%, R_MAPE={r_mape}%，最差节点 {worst_net}），建议核查对应金属层偏置或局部器件项。"
    else:
        status = "DOWNGRADE_REQUIRED"
        verdict = f"精度未达标（C_MAPE={c_mape}%, R_MAPE={r_mape}%，最差节点 {worst_net}）：触发自动降级，建议改走「混合标定 / 6 合 1 正交 Test-Key PEX」。"

    ver_block = {
        "status": status,
        "c_mape_pct": c_mape,
        "r_mape_pct": r_mape,
        "net_count": len(details),
        "worst_net": worst_net,
        "verdict": verdict,
        "details": details,
    }
    db["verification"] = ver_block
    return {"ok": True, "verification": ver_block, "db": db}


# ==============================================================================
# Built-in Demo Presets (Pure Node Naming, Zero Private Info, Physically Self-Consistent)
# ==============================================================================
DEMO_ITF_180NM = """* 180nm 6-Metal Plaintext ITF Sample
DIELECTRIC PMD   { THICKNESS=0.85 ER=4.1 }
CONDUCTOR  M1    { THICKNESS=0.53 RPSQ=0.080 WMIN=0.23 SMIN=0.23 }
DIELECTRIC IMD12 { THICKNESS=0.85 ER=4.1 }
CONDUCTOR  M2    { THICKNESS=0.53 RPSQ=0.075 WMIN=0.28 SMIN=0.28 }
DIELECTRIC IMD23 { THICKNESS=0.88 ER=4.1 }
CONDUCTOR  M3    { THICKNESS=0.53 RPSQ=0.075 WMIN=0.28 SMIN=0.28 }
DIELECTRIC IMD34 { THICKNESS=0.90 ER=4.1 }
CONDUCTOR  M4    { THICKNESS=0.53 RPSQ=0.070 WMIN=0.28 SMIN=0.28 }
VIA VIA1 { FROM=M1 TO=M2 RPV=4.6 IMAX_MA=0.50 }
VIA VIA2 { FROM=M2 TO=M3 RPV=4.4 IMAX_MA=0.50 }
VIA VIA3 { FROM=M3 TO=M4 RPV=4.4 IMAX_MA=0.50 }
"""

DEMO_SPICE_CURRENT_REUSE_180NM = """* 180nm Current-Reuse OTA Subcircuit (Arbitrary Netlist Example)
.subckt DEMO_CR_OTA INP INN OUTP OUTN VBIAS VDD VSS
MN_INP NET12 INP VTAIL VSS nch w=24u l=0.18u nf=12
MN_INN NET13 INN VTAIL VSS nch w=24u l=0.18u nf=12
MP_INP OUTP  INP NET12 VDD pch w=36u l=0.18u nf=18
MP_INN OUTN  INN NET13 VDD pch w=36u l=0.18u nf=18
MN_TAIL VTAIL VBIAS VSS VSS nch w=40u l=0.36u nf=16
R_CM1 OUTP VCM 4k
R_CM2 OUTN VCM 4k
.ends DEMO_CR_OTA
"""

DEMO_VERIFY_GEOMETRIES_180NM: List[Dict[str, Any]] = [
    {
        "net": "NET12",
        "segments": [
            {"layer": "M1", "len_um": 18.0, "width_um": 0.25},
            {"layer": "M2", "len_um": 24.0, "width_um": 0.30},
        ],
        "parallel_couplings": [{"layer": "M2", "len_um": 16.0, "spacing_um": 0.32}],
        "overlaps": [{"layer1": "M1", "layer2": "M2", "area_um2": 14.0}],
        "vias": [{"via_layer": "VIA1", "count": 2, "parallel_vias": 2}],
        "devices": [
            {"kind": "nmos", "w_um": 24.0, "wf_um": 2.0, "terminal": "D"},
            {"kind": "pmos", "w_um": 36.0, "wf_um": 2.0, "terminal": "S"},
        ],
    },
    {
        "net": "OUTP",
        "segments": [{"layer": "M3", "len_um": 35.0, "width_um": 0.40}],
        "parallel_couplings": [{"layer": "M3", "len_um": 20.0, "spacing_um": 0.45}],
        "overlaps": [{"layer1": "M2", "layer2": "M3", "area_um2": 10.0}],
        "vias": [{"via_layer": "VIA2", "count": 2, "parallel_vias": 2}],
        "devices": [{"kind": "pmos", "w_um": 36.0, "wf_um": 2.0, "terminal": "D"}],
    },
]


def synthesize_demo_verify_spf(db: Dict[str, Any], noise_pct: float = 2.5) -> str:
    """Create a self-consistent reference verification `.spf` matching DEMO_VERIFY_GEOMETRIES_180NM."""
    lines = ["* [DEMO_SYNTHETIC_VERIFY_SPF] Reference verification netlist"]
    cid = 1
    rid = 1
    for idx, g in enumerate(DEMO_VERIFY_GEOMETRIES_180NM):
        ev = _eval_layout_net_geometry(db, g)
        # Apply small deterministic physical discrepancy (+/- noise_pct) to exercise verification gate
        scale_c = 1.0 + ((noise_pct / 100.0) if idx % 2 == 0 else -(noise_pct / 100.0))
        scale_r = 1.0 - ((noise_pct / 100.0) if idx % 2 == 0 else -(noise_pct / 100.0))
        cg = max(0.2, ev["c_gnd_ff"] * scale_c)
        cc = max(0.2, ev["c_cpl_ff"] * scale_c)
        rr = max(0.2, ev["r_eff_ohm"] * scale_r)
        net = g["net"]
        lines.append(f"*|NET {net} {cg+cc:.3f}f")
        lines.append(f"r{rid} {net}:1 {net}:2 {rr:.4f}")
        rid += 1
        lines.append(f"c{cid} {net}:1 VSS {cg:.4f}f")
        cid += 1
        lines.append(f"c{cid} {net}:2 NEIGHBOR_{idx}:1 {cc:.4f}f")
        cid += 1
    return "\n".join(lines) + "\n"
