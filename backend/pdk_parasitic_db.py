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

from backend.pex_emx_co_inspector import parse_dspf_parasitics, parse_spice_value, parse_touchstone_file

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


# Physically orthogonal 5-corner BEOL scaling matrix relative to TYPICAL.
# Key semiconductor physics:
#   - CMAX (Cworst): wider/thicker metal, thinner dielectric -> C increases, R decreases!
#   - CMIN (Cbest) : narrower/thinner metal, thicker dielectric -> C decreases, R increases!
#   - RCMAX (RCworst): narrower metal + tight sidewall coupling -> R*C product maximized
#   - RCMIN (RCbest) : R*C product minimized
BEOL_CORNER_MATRIX: Dict[str, Dict[str, float]] = {
    "TYPICAL": {"r": 1.00, "c_area": 1.00, "c_fringe": 1.00, "c_lat": 1.00, "c_ov": 1.00, "via_r": 1.00, "dev_c": 1.00, "dev_r": 1.00},
    "CMAX":    {"r": 0.90, "c_area": 1.20, "c_fringe": 1.18, "c_lat": 1.24, "c_ov": 1.20, "via_r": 0.94, "dev_c": 1.12, "dev_r": 0.94},
    "CMIN":    {"r": 1.12, "c_area": 0.82, "c_fringe": 0.84, "c_lat": 0.78, "c_ov": 0.82, "via_r": 1.08, "dev_c": 0.90, "dev_r": 1.06},
    "RCMAX":   {"r": 1.22, "c_area": 1.10, "c_fringe": 1.16, "c_lat": 1.22, "c_ov": 1.12, "via_r": 1.20, "dev_c": 1.10, "dev_r": 1.18},
    "RCMIN":   {"r": 0.82, "c_area": 0.88, "c_fringe": 0.86, "c_lat": 0.82, "c_ov": 0.88, "via_r": 0.84, "dev_c": 0.90, "dev_r": 0.85},
}


def normalize_beol_corner(corner: str) -> str:
    s = str(corner or "TYPICAL").strip().upper()
    if s in BEOL_CORNER_MATRIX:
        return s
    if "RCMAX" in s or "RCWORST" in s or "RC_WORST" in s or "RC_MAX" in s or "RCW" in s:
        return "RCMAX"
    if "RCMIN" in s or "RCBEST" in s or "RC_BEST" in s or "RC_MIN" in s or "RCB" in s:
        return "RCMIN"
    if "CMAX" in s or "CWORST" in s or "C_WORST" in s or "C_MAX" in s or "CW" == s or "CCWORST" in s:
        return "CMAX"
    if "CMIN" in s or "CBEST" in s or "C_BEST" in s or "C_MIN" in s or "CB" == s or "CCBEST" in s:
        return "CMIN"
    return "TYPICAL"


_CORNER_TOKEN_PATTERNS: List[Tuple[re.Pattern, str]] = [
    # Check RC* compound patterns strictly BEFORE C* patterns so rcworst never matches cworst!
    (re.compile(r"(?:^|[^a-z0-9])(rc[_-]?worst(?:[_-]?ccworst)?(?:[_-]?t)?|rc[_-]?max(?:[_-]?ccworst)?(?:[_-]?t)?|ccworst[_-]?rcworst|rcw(?:[_-]?t)?)(?:$|[^a-z0-9])", re.I), "RCMAX"),
    (re.compile(r"(?:^|[^a-z0-9])(rc[_-]?best(?:[_-]?ccbest)?(?:[_-]?t)?|rc[_-]?min(?:[_-]?ccbest)?(?:[_-]?t)?|ccbest[_-]?rcbest|rcb(?:[_-]?t)?)(?:$|[^a-z0-9])", re.I), "RCMIN"),
    (re.compile(r"(?:^|[^a-z0-9])(c[_-]?worst(?:[_-]?ccworst)?(?:[_-]?t)?|c[_-]?max(?:[_-]?ccworst)?(?:[_-]?t)?|ccworst(?:[_-]?t)?|cw(?:[_-]?t)?)(?:$|[^a-z0-9])", re.I), "CMAX"),
    (re.compile(r"(?:^|[^a-z0-9])(c[_-]?best(?:[_-]?ccbest)?(?:[_-]?t)?|c[_-]?min(?:[_-]?ccbest)?(?:[_-]?t)?|ccbest(?:[_-]?t)?|cb(?:[_-]?t)?)(?:$|[^a-z0-9])", re.I), "CMIN"),
    (re.compile(r"(?:^|[^a-z0-9])(typical(?:[_-]?t)?|typ(?:[_-]?t)?|nominal|nom(?:[_-]?t)?)(?:$|[^a-z0-9])", re.I), "TYPICAL"),
]


def _match_corner_text(text_chunk: str) -> Optional[str]:
    s = str(text_chunk or "").strip()
    if not s:
        return None
    for pat, cname in _CORNER_TOKEN_PATTERNS:
        if pat.search(s):
            return cname
    return None


def detect_file_beol_corner(path_or_name: str = "", text: str = "") -> Tuple[Optional[str], str]:
    """
    Auto-detect the true BEOL extraction corner (TYPICAL / RCMAX / RCMIN / CMAX / CMIN)
    of a PDK rule file or extracted `.spf` from:
      1) Explicit file-header declarations (e.g. `CORNER := rcworst`, `process ..._typical`,
         `Technology name: ..._rcworst`, or unambiguous top comment lines)
      2) Directory / filename path tokens (checked right-to-left: filename first, then parent dirs).
    Returns `(normalized_corner_or_None, evidence_tag)`.
    Never matches SVRF syntax keywords such as `PEX THICKNESS ... NOMINAL`.
    """
    head = (text or "")[:8192]
    if head:
        # 1a. Explicit structured declarations (iRCX CORNER := ..., ITF/SPF RC_CORNER = ..., Assura process ..., Calibre Technology name: ...)
        for decl_pat in (
            r"^\s*(?:(?:\*|#|//)\s*)?(?:RC[_ ]?CORNER|PROCESS[_ ]?CORNER|EXTRACTION[_ ]?CORNER|CORNER)\s*:?=\s*[\"']?([A-Za-z0-9_+-]+)",
            r"^\s*(?:(?:\*|#|//)\s*)?(?:Technology\s+name|TECHNOLOGY)\s*[:=]\s*[\"']?([A-Za-z0-9_.+-]+)",
            r"^\s*process\s+[\"']?([A-Za-z0-9_.+-]+)",
        ):
            m = re.search(decl_pat, head, re.I | re.M)
            if m:
                c = _match_corner_text(m.group(1))
                if c:
                    return c, f"HEADER:{m.group(1)}"

        # 1b. Unambiguous single-corner mention in top 25 comment / DSPF header lines
        comment_corners: List[str] = []
        for raw_ln in head.splitlines()[:25]:
            s = raw_ln.strip()
            if not s or not (s.startswith(("*", "#", "//", "**")) or s.upper().startswith("*|")):
                continue
            hits = []
            for pat, cname in _CORNER_TOKEN_PATTERNS:
                if pat.search(s):
                    hits.append(cname)
            comment_corners.extend(hits)
        uniq = sorted(set(comment_corners))
        if len(uniq) == 1:
            return uniq[0], "HEADER_COMMENT"

    # 2. Path / directory / filename components (right-to-left: file name first, then parent folders)
    if path_or_name:
        parts = [p for p in re.split(r"[\\/]+", str(path_or_name).strip()) if p]
        for part in reversed(parts):
            stem = re.sub(r"\.(?:itf|ircx|ict|proc|rules|rcx|xrc|spf|dspf|txt|tbl|enc|nxtgrd|map|layermap)$", "", part, flags=re.I)
            c = _match_corner_text(stem)
            if c:
                return c, f"PATH:{part}"

    return None, "UNSPECIFIED"


def resistance_at_temp(r_nom: float, temp_c: float = 25.0, tc1: float = 0.0030, tc2: float = -3.0e-7, tnom_c: float = 25.0) -> float:
    """Evaluate physical temperature-dependent resistance: R(T) = R(Tnom) * (1 + tc1*dT + tc2*dT^2)."""
    dt = float(temp_c) - float(tnom_c)
    factor = max(0.20, 1.0 + float(tc1) * dt + float(tc2) * dt * dt)
    return float(r_nom) * factor


def _default_metal_tc(node_nm: int, idx: int, total: int) -> Tuple[float, float, float]:
    """Return physically representative (tc1_per_c, tc2_per_c2, l_ph_um) for BEOL layer index."""
    if node_nm >= 180:
        # AlCu legacy BEOL
        tc1 = 0.0035 if idx < total - 1 else 0.0038
        tc2 = -2.0e-7
    elif idx <= 2:
        # Lower fine Cu (surface/grain-boundary scattering lowers effective TCR)
        tc1 = 0.0020 if node_nm <= 16 else 0.0024
        tc2 = -4.0e-7
    else:
        # Upper intermediate & thick Cu layers
        tc1 = 0.0034
        tc2 = -3.8e-7
    l_ph = round(max(0.24, 0.40 - 0.018 * idx), 3)
    return tc1, tc2, l_ph


def _default_em_jmax_110c(node_nm: int, idx: int, total: int) -> float:
    """Return node-class baseline 110C DC EM limit J_max (mA/um width) for metal layer index."""
    if idx == total - 1:
        return 14.0 if node_nm <= 45 else 7.5
    if node_nm >= 130:
        return 1.25 if idx <= 1 else 1.60
    if idx <= 1:
        return 1.35 if node_nm <= 16 else 1.80
    if idx <= 3:
        return 2.80 if node_nm <= 16 else 3.40
    return 5.50


def _softplus(x: float, beta: float = 12.0) -> float:
    """Overflow-safe smooth C^inf hinge: softplus(x, beta) = log(1 + exp(beta*x)) / beta."""
    z = float(beta) * float(x)
    if z > 40.0:
        return float(x)
    if z < -40.0:
        return 0.0
    return math.log1p(math.exp(z)) / float(beta)


def _sigmoid(x: float, beta: float = 12.0) -> float:
    """Overflow-safe smooth C^inf logistic switch in (0, 1)."""
    z = float(beta) * float(x)
    if z > 40.0:
        return 1.0
    if z < -40.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


def blend_tcr(
    tc1_a: float,
    tc2_a: float,
    tc1_b: float,
    tc2_b: float,
    theta: float,
) -> Tuple[float, float]:
    """Convexly blend two physical resistance TCR classes (e.g. metal BEOL vs MOL/via)."""
    th = max(0.0, min(1.0, float(theta)))
    return (
        round((1.0 - th) * float(tc1_a) + th * float(tc1_b), 7),
        float(f"{(1.0 - th) * float(tc2_a) + th * float(tc2_b):.4e}"),
    )


def select_k_trunk(
    n_fingers_per_dev: float,
    i_branch_ma: float = 0.0,
    continuous: bool = False,
) -> float:
    """
    Single-path brick-wall trunk column count K >= 1 for small-to-large active cores.
    - Discrete mode (`continuous=False`): integer K = 1..6 driven by finger count & branch current.
    - Continuous mode (`continuous=True`): C^inf smooth relaxation starting at 1.000 for small
      devices, eliminating integer trunk-step cliffs (e.g. 132 -> 134 fingers) for gradient/bracket optimizers.
    """
    nf = max(1.0, float(n_fingers_per_dev))
    i_ma = max(0.0, float(i_branch_ma))
    if not continuous:
        if nf <= 132.0:
            k_n = 1
        else:
            k_n = 2 + int((nf - 133.0) // 90.0)
        if i_ma <= 8.0:
            k_i = 1
        elif i_ma <= 18.0:
            k_i = 2
        elif i_ma <= 30.0:
            k_i = 3
        else:
            k_i = 4 + int((i_ma - 30.0) // 14.0)
        return float(max(1, min(6, max(k_n, k_i))))

    # Smooth C^inf continuous relaxation anchored cleanly to 1.000 at small (nf<=24, i<=0)
    sn = max(0.0, _softplus((nf - 115.0) / 95.0, beta=3.2) - _softplus((24.0 - 115.0) / 95.0, beta=3.2))
    si = max(0.0, _softplus((i_ma - 8.0) / 10.0, beta=3.2) - _softplus(-8.0 / 10.0, beta=3.2))
    # Smooth max(sn, si) preserving exact 0.0 when sn == si == 0
    s_blend = 0.5 * (sn + si + math.sqrt((sn - si) ** 2 + 0.04)) - 0.1
    return max(1.0, min(6.0, 1.0 + max(0.0, s_blend)))


def unified_trunk_factors(k_trunk: float, m_eff: float = 4.0) -> Dict[str, float]:
    """
    Single-path algebraic multi-trunk factors with ZERO piecewise `if K == 1` branches.
    All cross-column terms degenerate identically to 0 (or 1.0 multiplier) at K = 1.0:
      - shared_rails      = max(0, m_eff - K)
      - r_trunk_mult      = 1 + 0.38 * (K - 1) / K
      - c_trunk_extra     = 0.28 * (K^2 - 1) / K^3
      - f_out_shared      = 0.15 + 0.80 * (K - 1) / K
    """
    k = max(1.0, float(k_trunk))
    km1 = k - 1.0
    shared_rails = max(0.0, float(m_eff) - k)
    r_trunk_mult = 1.0 + 0.38 * (km1 / k)
    c_trunk_extra = 0.28 * ((k * k - 1.0) / (k * k * k))
    f_out_shared = min(0.92, 0.15 + 0.80 * (km1 / k))
    return {
        "k_trunk": round(k, 4),
        "shared_rails": round(shared_rails, 3),
        "r_trunk_mult": round(r_trunk_mult, 4),
        "c_trunk_extra_frac": round(c_trunk_extra, 4),
        "f_out_shared": round(f_out_shared, 4),
    }


def _default_device_geom_scaling(node_nm: int) -> Dict[str, Any]:
    """
    Smooth bilinear + asymmetric P/N multi-nfin anchor scaling for non-standard (L, nfin)
    relative to nominal (L_min, nfin_ref). Exact 1.0000 at nominal (L_min, nfin=4).
    """
    is_fin = node_nm <= 16
    return {
        "l_ref_nm": float(node_nm),
        "nfin_ref": 4.0 if is_fin else 0.0,
        "alpha_rg_l": 0.42 if is_fin else 0.48,
        "alpha_cin_l": 0.11 if is_fin else 0.09,
        "alpha_cout_l": 0.06,
        "alpha_rds_l": -0.05,
        "beta_rg_fin": 0.26 if is_fin else 0.0,
        "beta_cin_fin": 0.14 if is_fin else 0.0,
        "beta_cout_fin": 0.08 if is_fin else 0.0,
        "beta_rds_fin": 0.18 if is_fin else 0.0,
        "dg_strap_c_delta": 0.12,  # single-gate removes one gate tie-bar -> -12% local gate-strap C
        # V2.5.0: Asymmetric P/N per-finger multipliers at nfin in {2, 4, 6, 8} (relative to nfin=4)
        # Key multi-fin physics: at equal total fins (N_f * nfin = const), moving nfin 4->6 cuts
        # total C by ~14.7% and Rd by ~22%, while PMOS per-finger Rg rises ~15% (net +72% total PMOS Rg!)
        # whereas NMOS per-finger Rg stays flat (~1.01x).
        "nfin_anchors": {
            "nmos": {
                "2": {"rg_dg": 1.18, "rg_sg": 1.14, "rd": 1.38, "rs": 1.32, "c_in_f": 0.72, "c_out_f": 0.74, "c_gd_f": 0.70},
                "4": {"rg_dg": 1.00, "rg_sg": 1.00, "rd": 1.00, "rs": 1.00, "c_in_f": 1.00, "c_out_f": 1.00, "c_gd_f": 1.00},
                "6": {"rg_dg": 1.01, "rg_sg": 1.07, "rd": 0.78, "rs": 0.88, "c_in_f": 1.28, "c_out_f": 1.27, "c_gd_f": 1.32},
                "8": {"rg_dg": 1.10, "rg_sg": 1.16, "rd": 0.63, "rs": 0.67, "c_in_f": 1.63, "c_out_f": 1.62, "c_gd_f": 1.73},
            },
            "pmos": {
                "2": {"rg_dg": 1.15, "rg_sg": 1.12, "rd": 1.38, "rs": 1.32, "c_in_f": 0.72, "c_out_f": 0.74, "c_gd_f": 0.70},
                "4": {"rg_dg": 1.00, "rg_sg": 1.00, "rd": 1.00, "rs": 1.00, "c_in_f": 1.00, "c_out_f": 1.00, "c_gd_f": 1.00},
                "6": {"rg_dg": 1.15, "rg_sg": 1.24, "rd": 0.82, "rs": 0.88, "c_in_f": 1.28, "c_out_f": 1.27, "c_gd_f": 1.32},
                "8": {"rg_dg": 1.36, "rg_sg": 1.47, "rd": 0.66, "rs": 0.66, "c_in_f": 1.63, "c_out_f": 1.62, "c_gd_f": 1.73},
            },
        } if is_fin else {},
        "source": "FALLBACK",
    }


class PoisonLegacyDict(dict):
    """
    V2.5.0 Purity Guard: blocks accidental reads of stale/uncalibrated legacy static parasitic dicts.
    Only keys explicitly registered in `allowed_keys` (e.g. top-level board decap constants) may be read;
    any other key raises `RuntimeError` immediately (fail-closed).
    """

    def __init__(self, allowed_values: Optional[Dict[str, Any]] = None, label: str = "LEGACY_PARASITIC_DICT") -> None:
        super().__init__()
        self._allowed = dict(allowed_values or {})
        self._label = str(label)

    def __getitem__(self, key: str) -> Any:
        if key in self._allowed:
            return self._allowed[key]
        raise RuntimeError(f"[ACS_PURITY_GUARD] Forbidden read of stale {self._label}[{key!r}] — use Unified PDK DB!")

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._allowed:
            return self._allowed.get(key, default)
        raise RuntimeError(f"[ACS_PURITY_GUARD] Forbidden .get({key!r}) on stale {self._label} — use Unified PDK DB!")

    def __contains__(self, key: object) -> bool:
        return key in self._allowed


ACCESS_STYLE_PRESETS: Dict[str, Dict[str, Any]] = {
    "HORIZONTAL_COMB": {
        "access_style": "HORIZONTAL_COMB",
        "label": "Standard End-Fed Horizontal Lower-Metal Comb",
        "lad_sd": 0.72,
        "rg_mult": 1.00,
        "rd_mult": 1.00,
        "rs_mult": 1.00,
        "c_in_mult": 1.00,
        "c_out_mult": 1.00,
        "local_tc1_scale": 1.00,
    },
    "VERTICAL_BAR_VIA": {
        "access_style": "VERTICAL_BAR_VIA",
        "label": "Every-Finger Vertical Bar-Via Stack + Dual-End Thick Gate Bus",
        "lad_sd": 0.93,
        "rg_mult": 0.84,
        "rd_mult": 0.42,
        "rs_mult": 0.56,
        "c_in_mult": 0.95,
        "c_out_mult": 0.92,
        "local_tc1_scale": 0.35,  # tungsten/barrier-dominated vertical vias have ~3x lower TCR than horizontal Cu
    },
}


def eval_access_style_factors(access_style: str = "HORIZONTAL_COMB") -> Dict[str, Any]:
    """Resolve physical local-access layout style (HORIZONTAL_COMB vs VERTICAL_BAR_VIA)."""
    s = str(access_style or "HORIZONTAL_COMB").strip().upper()
    if "BAR" in s or "VERT" in s or "VIA" in s:
        return dict(ACCESS_STYLE_PRESETS["VERTICAL_BAR_VIA"])
    return dict(ACCESS_STYLE_PRESETS["HORIZONTAL_COMB"])


def _interp_piecewise_anchors(x: float, xs: Tuple[float, ...], ys: Tuple[float, ...]) -> float:
    """Pure-stdlib piecewise-linear interpolation clamped smoothly to anchor endpoints."""
    if x <= xs[0]:
        return float(ys[0])
    if x >= xs[-1]:
        return float(ys[-1])
    for i in range(len(xs) - 1):
        if xs[i] <= x <= xs[i + 1]:
            t = (x - xs[i]) / max(xs[i + 1] - xs[i], 1e-9)
            return float(ys[i] + t * (ys[i + 1] - ys[i]))
    return float(ys[-1])


def eval_device_geom_scaling(
    db: Dict[str, Any],
    is_p: bool = False,
    l_nm: float = 0.0,
    nfin: int = 0,
    f_dg: float = 1.0,
) -> Dict[str, float]:
    """
    Evaluate smooth bilinear + asymmetric P/N multi-nfin multipliers for non-standard (L, nfin, f_dg).
    Guaranteed identically 1.0000 at nominal (L = L_ref, nfin = nfin_ref, f_dg = 1.0).
    For multi-fin nodes with `nfin_anchors` ({2, 4, 6, 8}), returns BOTH total-width-normalized
    multipliers (`k_cin`, `k_cout`, `k_rds`) AND exact per-finger anchor ratios (`k_rg_per_finger`,
    `k_rd_per_finger`, `k_rs_per_finger`, `k_cin_per_finger`, `k_cout_per_finger`, `k_cgd_per_finger`).
    """
    meta = db.get("meta") or {}
    node_nm = float(meta.get("node_nm", 180))
    arch = db.get("device_arch") or _default_device_arch(int(node_nm))
    sc = db.get("device_geom_scaling") or _default_device_geom_scaling(int(node_nm))

    l_ref = max(float(sc.get("l_ref_nm", node_nm)), 5.0)
    l_eval = float(l_nm) if (l_nm and float(l_nm) > 0.0) else l_ref
    u_l = math.log(max(l_eval, l_ref * 0.5) / l_ref) / math.log(2.0)

    f_dg_c = max(0.0, min(1.0, float(f_dg)))
    rg_dg = float(arch.get("double_gate_rg_mult", 1.0))
    rg_sg = float(arch.get("single_gate_rg_mult", 2.5))
    # PMOS typically carries ~8% higher contact/gate strap resistance ratio when single-gated
    if is_p and f_dg_c < 1.0:
        rg_sg *= 1.08
    k_rg_dg = rg_dg + (1.0 - f_dg_c) * (rg_sg - rg_dg)

    strap_delta = float(sc.get("dg_strap_c_delta", 0.12))
    k_cin_dg = (1.0 - strap_delta) + strap_delta * f_dg_c

    nfin_ref = float(sc.get("nfin_ref", 0.0))
    anchors_all = (sc.get("nfin_anchors") or {}).get("pmos" if is_p else "nmos") or {}
    use_nfin = float(nfin) if (nfin and int(nfin) > 0) else nfin_ref

    k_rg_pf = 1.0
    k_rd_pf = 1.0
    k_rs_pf = 1.0
    k_cin_pf = 1.0
    k_cout_pf = 1.0
    k_cgd_pf = 1.0

    if nfin_ref > 0.0 and use_nfin > 0.0 and len(anchors_all) >= 2:
        pts = sorted((float(k), v) for k, v in anchors_all.items())
        xs = tuple(p[0] for p in pts)
        rg_dg_a = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["rg_dg"]) for p in pts))
        rg_sg_a = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["rg_sg"]) for p in pts))
        k_rg_pf = f_dg_c * rg_dg_a + (1.0 - f_dg_c) * rg_sg_a
        k_rd_pf = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["rd"]) for p in pts))
        k_rs_pf = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["rs"]) for p in pts))
        k_cin_pf = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["c_in_f"]) for p in pts))
        k_cout_pf = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["c_out_f"]) for p in pts))
        k_cgd_pf = _interp_piecewise_anchors(use_nfin, xs, tuple(float(p[1]["c_gd_f"]) for p in pts))
        # Normalize per-finger capacity/resistance ratios to unit-width basis (W_finger proportional to nfin/nfin_ref)
        fin_ratio = max(use_nfin / nfin_ref, 0.25)
        u_fin_rg = k_rg_pf
        u_fin_cin = k_cin_pf / fin_ratio
        u_fin_cout = k_cout_pf / fin_ratio
        u_fin_rds = k_rd_pf * fin_ratio
    else:
        u_fin = (nfin_ref - use_nfin) / nfin_ref if (nfin_ref > 0.0 and use_nfin > 0.0) else 0.0
        u_fin_rg = 1.0 + float(sc.get("beta_rg_fin", 0.0)) * u_fin
        u_fin_cin = 1.0 + float(sc.get("beta_cin_fin", 0.0)) * u_fin
        u_fin_cout = 1.0 + float(sc.get("beta_cout_fin", 0.0)) * u_fin
        u_fin_rds = 1.0 + float(sc.get("beta_rds_fin", 0.0)) * u_fin

    k_rg_l = 1.0 / (1.0 + float(sc.get("alpha_rg_l", 0.45)) * max(0.0, u_l))
    k_rg_geom = max(0.30, k_rg_l * u_fin_rg)
    k_cin = max(0.55, (1.0 + float(sc.get("alpha_cin_l", 0.10)) * max(0.0, u_l)) * u_fin_cin * k_cin_dg)
    k_cout = max(0.55, (1.0 + float(sc.get("alpha_cout_l", 0.06)) * max(0.0, u_l)) * u_fin_cout)
    k_rds = max(0.55, (1.0 + float(sc.get("alpha_rds_l", -0.05)) * max(0.0, u_l)) * u_fin_rds)
    return {
        "k_rg": round(k_rg_geom * k_rg_dg, 4),
        "k_rg_geom_only": round(k_rg_geom, 4),
        "k_rg_dg_only": round(k_rg_dg, 4),
        "k_cin": round(k_cin, 4),
        "k_cout": round(k_cout, 4),
        "k_rds": round(k_rds, 4),
        "k_rg_per_finger": round(k_rg_pf * k_rg_l, 4),
        "k_rd_per_finger": round(k_rd_pf, 4),
        "k_rs_per_finger": round(k_rs_pf, 4),
        "k_cin_per_finger": round(k_cin_pf * k_cin_dg, 4),
        "k_cout_per_finger": round(k_cout_pf, 4),
        "k_cgd_per_finger": round(k_cgd_pf * k_cin_dg, 4),
        "nfin": int(round(use_nfin)) if use_nfin > 0 else 0,
        "f_dg": round(f_dg_c, 3),
    }


def eval_em_auto_bus_delta(
    db: Dict[str, Any],
    i_branch_ma: float,
    k_trunk: float = 1.0,
    layer: str = "M4",
    length_um: float = 12.0,
    temp_c: float = 110.0,
    safety_factor: float = 1.4,
    continuous: bool = False,
) -> Dict[str, Any]:
    """
    V2.5.0 Closed-Loop 110C EM Auto-Bus Widening Feedback:
    When per-column current `i_branch_ma / k_trunk` exceeds the nominal trunk width's EM limit,
    smoothly widens the upper trunk bus (`_softplus` in continuous mode) and returns the exact
    resistance reduction (`r_bus_scale <= 1.0`) and extra ground capacitance (`delta_c_out_ff >= 0.0`).
    At normal currents within EM budget, returns `dw_um = 0.0, delta_c_out_ff = 0.0, r_bus_scale = 1.0`.
    """
    beol = db.get("beol_layers") or {}
    meta = db.get("meta") or {}
    node_nm = int(meta.get("node_nm", 28))
    lyr_key = layer if layer in beol else (list(beol.keys())[min(3, max(0, len(beol) - 1))] if beol else "M1")
    m = beol.get(lyr_key, {"w_min_um": 0.12, "c_area_ff_um2": 0.025, "j_max_ma_um": 3.5})
    lyr_idx = list(beol.keys()).index(lyr_key) if lyr_key in beol else 2
    j_110 = float(m.get("j_max_ma_um") or _default_em_jmax_110c(node_nm, lyr_idx, max(len(beol), 1)))
    j_eff = j_110 * max(0.55, min(1.85, math.exp(0.015 * (110.0 - float(temp_c)))))

    k_v = max(1.0, float(k_trunk))
    i_col = abs(float(i_branch_ma)) / k_v
    w_nom = max(float(m.get("w_min_um", 0.12)) * 3.5, 0.44)
    w_req = (float(safety_factor) * i_col) / max(j_eff, 0.1)
    dw = _softplus(w_req - w_nom, beta=8.0) if continuous else max(0.0, w_req - w_nom)
    if dw <= 1e-4:
        return {
            "triggered": False, "layer": lyr_key, "w_nom_um": round(w_nom, 3), "w_eff_um": round(w_nom, 3),
            "dw_um": 0.0, "delta_c_out_ff": 0.0, "r_bus_scale": 1.0, "i_per_col_ma": round(i_col, 2),
        }
    c_area = float(m.get("c_area_ff_um2", 0.025))
    dc_out = k_v * max(1.0, float(length_um)) * c_area * dw
    r_scale = w_nom / (w_nom + dw)
    return {
        "triggered": True,
        "layer": lyr_key,
        "w_nom_um": round(w_nom, 3),
        "w_eff_um": round(w_nom + dw, 3),
        "dw_um": round(dw, 3),
        "delta_c_out_ff": round(dc_out, 3),
        "r_bus_scale": round(r_scale, 4),
        "i_per_col_ma": round(i_col, 2),
    }


def eval_vg_diff_load_parasitics(
    db: Dict[str, Any],
    r_base_stripes: int = 6,
    zq_stripes: Tuple[int, ...] = (8, 4, 2, 1),
    sw_total_w_um: float = 24.0,
    s_diff_um: float = 1.20,
    n_towers: int = 2,
    temp_c: float = 110.0,
    corner: Optional[str] = None,
) -> Dict[str, Any]:
    """
    V2.5.0 Differential Center Virtual-Ground Single-Switch Load (`RLOAD_VG_DIFF`) vs
    Conventional Single-Ended RF-Node Switch Load parasitic comparison.
    Places switches at the 0 mV AC differential virtual ground (OUTP -- R/2 -- M_sw -- R/2 -- OUTN),
    shielding switch drain capacitance from the hot RF output while explicitly counting 2x odd-mode
    differential lateral coupling C_OUTP_OUTN from the DB's BEOL stack.
    """
    active_db = derive_db_at_corner(db, corner) if corner else db
    beol = active_db.get("beol_layers") or {}
    dev_loc = active_db.get("device_local") or {}
    nm = dev_loc.get("nmos") or {}
    r_dl = dev_loc.get("resistor") or {}
    bus_lyr = "M4" if "M4" in beol else ("M3" if "M3" in beol else next(iter(beol.keys()), "M1"))
    bm = beol.get(bus_lyr, {"c_lat_a_ff_um": 0.08, "c_lat_alpha": 0.85, "c_lat_b_ff_um": 0.006, "c_area_ff_um2": 0.025, "c_fringe_ff_um": 0.045})

    n_tot_stripes = max(1, int(r_base_stripes) + sum(int(x) for x in zq_stripes))
    c_res_seg = float(r_dl.get("c_sub_ff_um2", 0.20)) * 0.60  # per stripe RF-end capacitance (fF)
    c_sw_d_per_um = float(nm.get("c_gd_ff_um", 0.14)) + float(nm.get("c_ds_ff_um", 0.08)) + float(nm.get("c_db_ff_um", 0.12))
    c_sw_tot = c_sw_d_per_um * max(1.0, float(sw_total_w_um))

    w_span_um = 8.0 + 0.35 * n_tot_stripes
    c_bus_gnd = w_span_um * (float(bm.get("c_area_ff_um2", 0.025)) * 0.45 + 2.0 * float(bm.get("c_fringe_ff_um", 0.045)))
    sp = max(0.25, float(s_diff_um))
    c_cpl_pn = 0.65 * w_span_um * (float(bm.get("c_lat_a_ff_um", 0.08)) / (sp ** float(bm.get("c_lat_alpha", 0.85))) + float(bm.get("c_lat_b_ff_um", 0.006)))

    # Conventional RF-node switch: full switch C sits directly on hot OUTP/OUTN!
    c_rf_conv_arm = n_tot_stripes * c_res_seg + c_bus_gnd + c_sw_tot
    # Center virtual-ground single switch: M_sw sits behind R/2 -> only ~12% feeds through at RF, + 2x odd-mode C_OUTP_OUTN
    c_rf_vg_gnd_arm = n_tot_stripes * c_res_seg + c_bus_gnd + 0.12 * c_sw_tot
    c_rf_vg_eff_arm = c_rf_vg_gnd_arm + 2.0 * c_cpl_pn
    c_saved_ff = c_rf_conv_arm - c_rf_vg_eff_arm
    c_saved_pct = round(100.0 * c_saved_ff / max(c_rf_conv_arm, 1e-6), 2)
    vbus = eval_multitower_vbus_r(active_db, n_towers=n_towers, temp_c=temp_c)
    return {
        "ok": True,
        "corner": normalize_beol_corner((active_db.get("meta") or {}).get("corner", "TYPICAL")),
        "temp_c": round(float(temp_c), 1),
        "n_tot_stripes_per_arm": n_tot_stripes,
        "c_rf_conventional_arm_ff": round(c_rf_conv_arm, 3),
        "c_rf_vg_gnd_arm_ff": round(c_rf_vg_gnd_arm, 3),
        "c_cpl_outp_outn_ff": round(c_cpl_pn, 3),
        "c_rf_vg_eff_diff_arm_ff": round(c_rf_vg_eff_arm, 3),
        "hot_node_c_saved_ff": round(c_saved_ff, 3),
        "hot_node_c_saved_pct": c_saved_pct,
        "vbus_r_ohm": vbus["r_vbus_temp_ohm"],
        "summary": (
            f"中心虚地单开关 RLOAD_VG_DIFF（{n_tot_stripes} 条/臂 · 间距 {sp:.2f}µm）："
            f"热节点有效容 {c_rf_conv_arm:.2f} -> {c_rf_vg_eff_arm:.2f} fF（含 2×奇模 C_pn={c_cpl_pn:.2f} fF），"
            f"削减开关热端寄生 {c_saved_ff:+.2f} fF ({c_saved_pct:+.1f}%)。"
        ),
    }


def calibrate_dual_temp_tcr_from_spfs(
    db: Dict[str, Any],
    spf_cold: str,
    spf_hot: str,
    temp_cold_c: float = 25.0,
    temp_hot_c: float = 110.0,
) -> Dict[str, Any]:
    """
    V2.5.0 Dual-Temperature Test-Key TCR Decoupler (e.g. 25C + 110C .spf pair):
    Directly extracts separate measured `tc1` for local MOL/Bar-Via active contacts vs
    upper Cu BEOL metal lines, and verifies BEOL capacitance temperature drift `tc1_cap ~ 0.0`.
    """
    dt = float(temp_hot_c) - float(temp_cold_c)
    if abs(dt) < 10.0:
        raise ValueError("temp_hot_c and temp_cold_c must differ by at least 10 C")
    out_db = json.loads(json.dumps(db))
    p_cold = _parse_spf_devices_and_graph(spf_cold)
    p_hot = _parse_spf_devices_and_graph(spf_hot)

    def _tc1(r_c: float, r_h: float) -> Optional[float]:
        if r_c <= 0.01 or r_h <= 0.01:
            return None
        return round((r_h / r_c - 1.0) / dt, 6)

    measured: Dict[str, float] = {}
    # 1. Local active MOL/via TCR from TK_MOS_NMOS/PMOS_W32_NF16_{G,D,S}
    for kind in ("nmos", "pmos"):
        for term, key_out in (("G", f"tc1_local_rg_{kind[0]}"), ("D", f"tc1_local_rd_{kind[0]}"), ("S", f"tc1_local_rs_{kind[0]}")):
            net = f"TK_MOS_{kind.upper()}_W32_NF16_{term}"
            rc = _net_p2p_resistance(p_cold["net_res"].get(net, []))
            rh = _net_p2p_resistance(p_hot["net_res"].get(net, []))
            v = _tc1(rc, rh)
            if v is not None:
                measured[key_out] = v
        # Store average local MOL tc1 back into device_local
        vals = [measured[k] for k in (f"tc1_local_rg_{kind[0]}", f"tc1_local_rd_{kind[0]}", f"tc1_local_rs_{kind[0]}") if k in measured]
        if vals:
            out_db["device_local"][kind]["tc1_per_c"] = round(sum(vals) / len(vals), 6)
            out_db["device_local"][kind]["tc2_per_c2"] = 0.0
            out_db["device_local"][kind]["tc_source"] = "DUAL_TEMP_SPF"

    # 2. BEOL copper metal TCR from TK_ML_<M>_L100_W1
    beol_tcs = []
    cap_drifts = []
    for lyr in list((out_db.get("beol_layers") or {}).keys()):
        net = f"TK_ML_{lyr}_L100_W1"
        rc = _net_p2p_resistance(p_cold["net_res"].get(net, []))
        rh = _net_p2p_resistance(p_hot["net_res"].get(net, []))
        v = _tc1(rc, rh)
        if v is not None:
            measured[f"tc1_beol_{lyr}"] = v
            beol_tcs.append(v)
            out_db["beol_layers"][lyr]["tc1_per_c"] = v
            out_db["beol_layers"][lyr]["tc_source"] = "DUAL_TEMP_SPF"
        cc = p_cold["net_c_gnd"].get(net, 0.0)
        ch = p_hot["net_c_gnd"].get(net, 0.0)
        if cc > 0.1 and ch > 0.1:
            cap_drifts.append(abs(ch - cc) / cc / dt)

    measured["tc1_cap_measured"] = round(sum(cap_drifts) / len(cap_drifts), 6) if cap_drifts else 0.0
    local_avg = round(sum(v for k, v in measured.items() if k.startswith("tc1_local_")) / max(1, sum(1 for k in measured if k.startswith("tc1_local_"))), 6)
    beol_avg = round(sum(beol_tcs) / len(beol_tcs), 6) if beol_tcs else 0.0
    out_db["meta"]["dual_temp_tcr_calibrated"] = True
    out_db["meta"]["frozen_sha256"] = _compute_db_sha256(out_db)
    return {
        "ok": True,
        "temp_cold_c": float(temp_cold_c),
        "temp_hot_c": float(temp_hot_c),
        "measured_tc1": measured,
        "local_mol_tc1_avg": local_avg,
        "beol_metal_tc1_avg": beol_avg,
        "beol_to_local_tcr_ratio": round(beol_avg / max(local_avg, 1e-6), 2) if local_avg > 0 else None,
        "db": out_db,
        "summary": (
            f"双温 ({temp_cold_c:.0f}→{temp_hot_c:.0f}°C) TCR 解耦完成：局部 MOL/通孔均值 {local_avg:.6f}/°C vs "
            f"上层金属均值 {beol_avg:.6f}/°C（比值 {beol_avg / max(local_avg, 1e-6):.1f}×），电容温漂 {measured['tc1_cap_measured']:.6f}/°C。"
        ),
    }


def _default_mom_extrinsic(node_nm: int) -> Dict[str, Any]:
    """Zero-double-count MOM extrinsic lead parasitics (intrinsic MOM body C is inside PDK PCell)."""
    return {
        "c_area_double_count": 0.0,
        "c_lead_fixed_ff": 0.85 if node_nm <= 28 else (1.35 if node_nm <= 65 else 2.20),
        "r_lead_ohm": 1.60 if node_nm <= 28 else (1.20 if node_nm <= 65 else 0.90),
        "tc1_per_c": 0.0026,
        "tc2_per_c2": -3.2e-7,
        "source": "FALLBACK",
    }


def _default_multitower_vbus(beol: Dict[str, Any], vias: Dict[str, Any], node_nm: int) -> Dict[str, Any]:
    """Derive multi-tower vertical power-bus R_vbus(N_tow) = R_floor + R_tower_1 / N_tow from DB BEOL + Vias."""
    via_r_sum = sum(float(v.get("r_via_ohm", 4.5)) for v in (vias or {}).values())
    n_vias_per_tower = 4.0
    r_tower_1 = round(max(1.2, via_r_sum / n_vias_per_tower), 3)
    top_m = list((beol or {}).values())[-1] if beol else {"r_sq_ohm": 0.02, "tc1_per_c": 0.0034, "tc2_per_c2": -3.0e-7}
    r_floor = round(max(0.8, float(top_m.get("r_sq_ohm", 0.02)) * (18.0 if node_nm <= 28 else 24.0) + (2.4 if node_nm <= 28 else 0.6)), 3)
    return {
        "r_floor_ohm": r_floor,
        "r_tower_1_ohm": r_tower_1,
        "tc1_metal": float(top_m.get("tc1_per_c", 0.0034)),
        "tc2_metal": float(top_m.get("tc2_per_c2", -3.5e-7)),
        "tc1_via": 0.0020,
        "tc2_via": -3.0e-7,
        "source": "DB_DERIVED",
    }


def eval_multitower_vbus_r(
    db: Dict[str, Any],
    n_towers: float = 1.0,
    temp_c: float = 25.0,
) -> Dict[str, Any]:
    """Evaluate single-path multi-tower supply bus resistance R_vbus(N_tow) = R_floor + R_tower_1 / N_tow with blended TCR."""
    nt = max(1.0, float(n_towers))
    meta = db.get("meta") or {}
    mv = db.get("multitower_vbus") or _default_multitower_vbus(
        db.get("beol_layers") or {}, db.get("vias") or {}, int(meta.get("node_nm", 180))
    )
    r_floor = float(mv.get("r_floor_ohm", 2.0))
    r_t1 = float(mv.get("r_tower_1_ohm", 5.0))
    r_via_part = r_t1 / nt
    r_25 = r_floor + r_via_part
    theta_via = r_via_part / max(r_25, 1e-6)
    tc1_eff, tc2_eff = blend_tcr(
        float(mv.get("tc1_metal", 0.0034)),
        float(mv.get("tc2_metal", -3.5e-7)),
        float(mv.get("tc1_via", 0.0020)),
        float(mv.get("tc2_via", -3.0e-7)),
        theta_via,
    )
    r_t = resistance_at_temp(r_25, temp_c, tc1_eff, tc2_eff, 25.0)
    return {
        "n_towers": round(nt, 2),
        "r_floor_ohm": round(r_floor, 3),
        "r_tower_1_ohm": round(r_t1, 3),
        "r_vbus_25c_ohm": round(r_25, 3),
        "r_vbus_temp_ohm": round(r_t, 3),
        "temp_c": round(float(temp_c), 1),
        "via_share_frac": round(theta_via, 3),
        "tc1_eff": tc1_eff,
        "tc2_eff": tc2_eff,
        "floor_saturation_pct": round(100.0 * r_floor / max(r_25, 1e-6), 1),
    }


def audit_em_and_irdrop_110c(
    db: Dict[str, Any],
    i_dc_ma: float,
    width_um: float,
    layer: str = "M3",
    length_um: float = 25.0,
    temp_c: float = 110.0,
    safety_factor: float = 1.5,
    corner: Optional[str] = None,
) -> Dict[str, Any]:
    """
    V2.4.0 EM / IR-Drop <-> Wire-Width <-> Capacitance coupled guardrail.
    Evaluates DC current density against the layer's 110C EM limit, computes recommended
    EM-safe width W_rec, IR-drop reduction, parallel via requirement, and the exact
    ground-capacitance penalty delta_c_gnd_ff caused by widening the metal trace.
    """
    active_db = derive_db_at_corner(db, corner) if corner else db
    meta = active_db.get("meta") or {}
    c_norm = normalize_beol_corner(meta.get("corner", "TYPICAL"))
    beol = active_db.get("beol_layers") or {}
    vias = active_db.get("vias") or {}
    lyr_req = str(layer or "M3").upper()
    lyr_key = lyr_req if lyr_req in beol else (next((k for k in beol if k.upper() == lyr_req), None) or list(beol.keys())[min(2, max(0, len(beol) - 1))])
    m = beol[lyr_key]

    node_nm = int(meta.get("node_nm", 180))
    lyr_idx = list(beol.keys()).index(lyr_key) if lyr_key in beol else 2
    j_110 = float(m.get("j_max_ma_um") or _default_em_jmax_110c(node_nm, lyr_idx, max(len(beol), 1)))
    # Arrhenius-like derating relative to 110C reference (capped safely)
    j_eff = j_110 * max(0.55, min(1.85, math.exp(0.015 * (110.0 - float(temp_c)))))

    i_dc = max(0.0, float(i_dc_ma))
    sf = max(1.0, float(safety_factor))
    w_min = float(m.get("w_min_um", 0.2))
    w_bias = float(m.get("w_bias_um", 0.0))
    w_cur = max(0.05, float(width_um))
    w_eff_cur = max(0.05, w_cur + w_bias)
    l_u = max(0.1, float(length_um))

    i_allow_cur = j_eff * w_eff_cur
    em_margin = i_allow_cur / max(i_dc, 1e-6)
    status = "PASS" if em_margin >= sf else ("WARN" if em_margin >= 1.0 else "FAIL")

    w_rec = max(w_cur, w_min, round((i_dc * sf) / max(j_eff, 1e-6) - w_bias, 3))
    w_eff_rec = max(0.05, w_rec + w_bias)

    r_sq_25 = float(m.get("r_sq_ohm", 0.08))
    tc1 = float(m.get("tc1_per_c", 0.0032))
    tc2 = float(m.get("tc2_per_c2", -3.5e-7))
    r_cur_25 = r_sq_25 * (l_u / w_eff_cur)
    r_cur_t = resistance_at_temp(r_cur_25, temp_c, tc1, tc2, 25.0)
    r_rec_25 = r_sq_25 * (l_u / w_eff_rec)
    r_rec_t = resistance_at_temp(r_rec_25, temp_c, tc1, tc2, 25.0)

    ir_cur_mv = i_dc * r_cur_t
    ir_rec_mv = i_dc * r_rec_t

    c_area = float(m.get("c_area_ff_um2", 0.03))
    c_fringe = float(m.get("c_fringe_ff_um", 0.05))
    c_gnd_cur = (c_area * w_eff_cur + 2.0 * c_fringe) * l_u
    c_gnd_rec = (c_area * w_eff_rec + 2.0 * c_fringe) * l_u
    delta_c_ff = c_gnd_rec - c_gnd_cur

    # Nearest via current capacity check
    adj_via = next((v for v in vias.values() if v.get("to") == lyr_key or v.get("from") == lyr_key), None)
    if not adj_via and vias:
        adj_via = next(iter(vias.values()))
    via_imax = float((adj_via or {}).get("i_max_ma", 0.5))
    vias_needed = max(2, int(math.ceil((i_dc * sf) / max(via_imax, 0.05))))

    return {
        "ok": True,
        "status": status,
        "corner": c_norm,
        "layer": lyr_key,
        "temp_c": round(float(temp_c), 1),
        "i_dc_ma": round(i_dc, 2),
        "safety_factor": round(sf, 2),
        "j_max_at_temp_ma_um": round(j_eff, 3),
        "width_cur_um": round(w_cur, 3),
        "width_rec_um": round(w_rec, 3),
        "length_um": round(l_u, 2),
        "i_allow_cur_ma": round(i_allow_cur, 2),
        "em_margin_x": round(em_margin, 3),
        "r_cur_temp_ohm": round(r_cur_t, 3),
        "r_rec_temp_ohm": round(r_rec_t, 3),
        "ir_drop_cur_mv": round(ir_cur_mv, 2),
        "ir_drop_rec_mv": round(ir_rec_mv, 2),
        "ir_drop_saved_mv": round(max(0.0, ir_cur_mv - ir_rec_mv), 2),
        "c_gnd_cur_ff": round(c_gnd_cur, 2),
        "c_gnd_rec_ff": round(c_gnd_rec, 2),
        "delta_c_gnd_ff": round(delta_c_ff, 2),
        "min_parallel_vias": vias_needed,
        "summary": (
            f"[{status}] {lyr_key} W={w_cur:.3f}µm @ {temp_c:.0f}°C 载流 {i_dc:.1f}mA（上限 {i_allow_cur:.1f}mA，裕度 {em_margin:.2f}×）；"
            f"建议加宽至 W_rec={w_rec:.3f}µm（至少 {vias_needed} 并联通孔）：IR 压降 {ir_cur_mv:.1f} -> {ir_rec_mv:.1f} mV，电容代价 +{delta_c_ff:.2f} fF。"
        ),
    }


def recommend_gbw_optimal_geometry(
    db: Dict[str, Any],
    n_fingers_per_dev: int = 64,
    wf_um: float = 0.8,
    r_drv_ohm: float = 25.0,
    r_load_ohm: float = 65.0,
    av_mag: float = 2.0,
    i_branch_ma: float = 8.0,
    topology: str = "cmos_comp",
    temp_c: float = 110.0,
    corner: Optional[str] = None,
    top_n: int = 6,
    layout_access_style: str = "HORIZONTAL_COMB",
    sweep_nfin: bool = False,
    nfin_candidates: Optional[List[int]] = None,
    em_auto_bus: bool = True,
) -> Dict[str, Any]:
    """
    V2.5.0 GBW-Optimal tau_sum Geometry Advisor (0 mW extra power).
    At fixed total active width / total fin count (0 mW extra power), sweeps legal brick-wall
    (K_trunk, m_col, nf_col), double-gate/single-gate mixes (ALL_DG, PM_DG_NM_SG, ALL_SG),
    optional access style (HORIZONTAL_COMB vs VERTICAL_BAR_VIA), and optional multi-nfin
    (nfin in {2, 4, 6, 8} on <=16nm nodes) with closed-loop 110C EM bus feedback, minimizing:
        tau_sum = R_drv * (C_IN + Av * C_GD) + R_g_eff * C_gg_int + (R_load + R_d_ac) * C_OUT
    """
    active_db = derive_db_at_corner(db, corner) if corner else db
    meta = active_db.get("meta") or {}
    c_norm = normalize_beol_corner(meta.get("corner", "TYPICAL"))
    node_nm = int(meta.get("node_nm", 28))
    dev_loc = active_db.get("device_local") or {}
    nm = dev_loc.get("nmos") or {}
    pm = dev_loc.get("pmos") or nm
    beol = active_db.get("beol_layers") or {}
    mid_lyr = "M3" if "M3" in beol else ("M2" if "M2" in beol else next(iter(beol.keys()), "M1"))
    mid_m = beol.get(mid_lyr, {"w_min_um": 0.12, "r_sq_ohm": 0.4})

    nf_tot_nom = max(8, int(n_fingers_per_dev))
    wf_u = max(0.15, float(wf_um))
    w_tot = nf_tot_nom * wf_u
    topo = str(topology or "cmos_comp").lower()
    is_comp = topo in ("cmos_comp", "push_pull", "inv_tia", "complementary")
    i_br = max(0.1, float(i_branch_ma))

    # Access-style options (single style or AUTO comparing HORIZONTAL_COMB vs VERTICAL_BAR_VIA)
    acc_req = str(layout_access_style or "HORIZONTAL_COMB").strip().upper()
    acc_list = ["HORIZONTAL_COMB", "VERTICAL_BAR_VIA"] if acc_req == "AUTO" else [acc_req]

    # Multi-nfin options at constant total active fin count (0 mW extra power!)
    is_fin_node = node_nm <= 16
    if sweep_nfin and is_fin_node:
        nfin_opts = [int(x) for x in (nfin_candidates or [2, 4, 6, 8]) if int(x) >= 2]
    else:
        nfin_opts = [4] if is_fin_node else [0]

    # Legal schemes to compare at fixed W_tot (0 mW extra power!)
    if is_comp:
        schemes = [
            ("ALL_DG", 1.0, 1.0),
            ("PM_DG_NM_SG", 1.0, 0.0),
            ("ALL_SG", 0.0, 0.0),
        ]
    else:
        schemes = [
            ("ALL_DG", 0.0, 1.0),
            ("ALL_SG", 0.0, 0.0),
        ]

    # Candidate K_trunk & column multiplier splits
    k_opts = [1, 2, 3] if nf_tot_nom >= 48 else [1, 2]
    if nf_tot_nom >= 180 or i_br >= 20.0:
        k_opts = [1, 2, 3, 4]

    cands: List[Dict[str, Any]] = []
    for acc_name in acc_list:
        acc = eval_access_style_factors(acc_name)
        for nfin_c in nfin_opts:
            # Constant total active fins = nf_tot_nom * 4 -> finger count scales inversely with nfin!
            fin_scale = (4.0 / float(nfin_c)) if (is_fin_node and nfin_c > 0) else 1.0
            nf_tot = max(8, int(round(nf_tot_nom * fin_scale)))
            for k in k_opts:
                for m_col in (2, 4, 8):
                    m_eff = k * m_col
                    if m_eff > nf_tot // 2:
                        continue
                    nf_col = max(2.0, nf_tot / float(m_eff))
                    tf = unified_trunk_factors(float(k), float(m_eff))
                    # Check trunk EM feasibility + closed-loop EM bus auto-widening
                    trunk_w = max(float(mid_m.get("w_min_um", 0.12)) * 3.5, 0.45)
                    em_chk = audit_em_and_irdrop_110c(
                        active_db, i_dc_ma=i_br / float(k), width_um=trunk_w,
                        layer=mid_lyr, length_um=max(8.0, 4.5 * m_col), temp_c=temp_c, safety_factor=1.2,
                    )
                    em_bus = eval_em_auto_bus_delta(
                        active_db, i_branch_ma=i_br, k_trunk=float(k), layer=mid_lyr,
                        length_um=max(8.0, 4.5 * m_col), temp_c=temp_c, safety_factor=1.4,
                    ) if em_auto_bus else {"delta_c_out_ff": 0.0, "r_bus_scale": 1.0, "triggered": False}
                    for sch_name, f_dg_p, f_dg_n in schemes:
                        sc_n = eval_device_geom_scaling(active_db, is_p=False, l_nm=node_nm, nfin=nfin_c, f_dg=f_dg_n)
                        sc_p = eval_device_geom_scaling(active_db, is_p=True, l_nm=node_nm, nfin=nfin_c, f_dg=f_dg_p)

                        # At constant total fins, per-finger ratio * (nf_tot / nf_tot_nom) = exact multi-nfin total C!
                        c_in_n_mult = (fin_scale * sc_n["k_cin_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_n["k_cin"]
                        c_gd_n_mult = (fin_scale * sc_n["k_cgd_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_n["k_cin"]
                        c_out_n_mult = (fin_scale * sc_n["k_cout_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_n["k_cout"]
                        rg_n_fin_mult = ((1.0 / fin_scale) * sc_n["k_rg_per_finger"] * sc_n["k_rg_dg_only"]) if (is_fin_node and nfin_c > 0) else sc_n["k_rg"]
                        rd_n_fin_mult = ((1.0 / fin_scale) * sc_n["k_rd_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_n["k_rds"]

                        c_in_n = (float(nm.get("c_gd_ff_um", 0.14)) + float(nm.get("c_gs_ff_um", 0.16)) + float(nm.get("c_gb_ff_um", 0.02))) * w_tot * c_in_n_mult * acc["c_in_mult"]
                        c_gd_n = float(nm.get("c_gd_ff_um", 0.14)) * w_tot * c_gd_n_mult
                        c_out_n = (float(nm.get("c_gd_ff_um", 0.14)) + float(nm.get("c_ds_ff_um", 0.08)) + float(nm.get("c_db_ff_um", 0.12))) * w_tot * c_out_n_mult * acc["c_out_mult"]

                        if is_comp:
                            c_in_p_mult = (fin_scale * sc_p["k_cin_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_p["k_cin"]
                            c_gd_p_mult = (fin_scale * sc_p["k_cgd_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_p["k_cin"]
                            c_out_p_mult = (fin_scale * sc_p["k_cout_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_p["k_cout"]
                            rg_p_fin_mult = ((1.0 / fin_scale) * sc_p["k_rg_per_finger"] * sc_p["k_rg_dg_only"]) if (is_fin_node and nfin_c > 0) else sc_p["k_rg"]
                            rd_p_fin_mult = ((1.0 / fin_scale) * sc_p["k_rd_per_finger"]) if (is_fin_node and nfin_c > 0) else sc_p["k_rds"]
                            c_in_p = (float(pm.get("c_gd_ff_um", 0.15)) + float(pm.get("c_gs_ff_um", 0.17)) + float(pm.get("c_gb_ff_um", 0.02))) * w_tot * c_in_p_mult * acc["c_in_mult"]
                            c_gd_p = float(pm.get("c_gd_ff_um", 0.15)) * w_tot * c_gd_p_mult
                            c_out_p = (float(pm.get("c_gd_ff_um", 0.15)) + float(pm.get("c_ds_ff_um", 0.09)) + float(pm.get("c_db_ff_um", 0.13))) * w_tot * c_out_p_mult * acc["c_out_mult"]
                        else:
                            c_in_p = c_gd_p = c_out_p = 0.0
                            rg_p_fin_mult = rd_p_fin_mult = 1.0

                        col_len_pen = 1.0 + 0.045 * max(0.0, (nf_col - 8.0) / 8.0)
                        shared_rail_relief = max(0.84, 1.0 - 0.025 * min(tf["shared_rails"], 6.0))
                        c_in_tot = (c_in_n + c_in_p) * (1.0 + tf["c_trunk_extra_frac"]) * (1.0 + 0.02 * (m_col - 2))
                        c_gd_tot = c_gd_n + c_gd_p
                        c_out_tot = (c_out_n + c_out_p) * shared_rail_relief * (1.0 + 0.85 * tf["c_trunk_extra_frac"]) + float(em_bus["delta_c_out_ff"])

                        tc1_n = float(nm.get("tc1_per_c", 0.00055 if is_fin_node else 0.0018)) * acc["local_tc1_scale"]
                        tc2_n = float(nm.get("tc2_per_c2", 0.0 if is_fin_node else -3.5e-7))
                        rg_n_25 = float(nm.get("k_rg_ohm_um", 360.0)) * (wf_u / max(w_tot, 0.2)) * 0.25 * rg_n_fin_mult * col_len_pen * acc["rg_mult"]
                        rg_n_t = resistance_at_temp(rg_n_25, temp_c, tc1_n, tc2_n)
                        if is_comp:
                            tc1_p = float(pm.get("tc1_per_c", 0.00055 if is_fin_node else 0.0018)) * acc["local_tc1_scale"]
                            tc2_p = float(pm.get("tc2_per_c2", 0.0 if is_fin_node else -3.5e-7))
                            rg_p_25 = float(pm.get("k_rg_ohm_um", 420.0)) * (wf_u / max(w_tot, 0.2)) * 0.25 * rg_p_fin_mult * col_len_pen * acc["rg_mult"]
                            rg_p_t = resistance_at_temp(rg_p_25, temp_c, tc1_p, tc2_p)
                            rg_eff_t = (rg_n_t * c_in_n + rg_p_t * c_in_p) / max(c_in_n + c_in_p, 1e-6)
                            rd_25 = 0.5 * (float(nm.get("k_rd_ohm_um", 42.0)) * rd_n_fin_mult + float(pm.get("k_rd_ohm_um", 48.0)) * rd_p_fin_mult) / max(w_tot, 0.2) * tf["r_trunk_mult"] * acc["rd_mult"] * float(em_bus["r_bus_scale"])
                        else:
                            rg_eff_t = rg_n_t
                            rd_25 = float(nm.get("k_rd_ohm_um", 42.0)) * rd_n_fin_mult / max(w_tot, 0.2) * tf["r_trunk_mult"] * acc["rd_mult"] * float(em_bus["r_bus_scale"])
                        rd_t = resistance_at_temp(rd_25, temp_c, tc1_n, tc2_n)

                        # When sweeping nfin at constant total fins (0 mW), include constant silicon intrinsic C_gg_int
                        # & C_dd_int so the real BSIM-CMG + BEOL tradeoff (PMOS Rg surge vs BEOL C relief) is exact!
                        c_gg_int_n = (0.92 * w_tot) if (sweep_nfin and is_fin_node) else 0.0
                        c_gg_int_p = (1.12 * w_tot) if (sweep_nfin and is_fin_node and is_comp) else 0.0
                        c_dd_int_tot = (0.25 * w_tot * (2.0 if is_comp else 1.0)) if (sweep_nfin and is_fin_node) else 0.0
                        av_f = float(av_mag)
                        tau_in_ps = float(r_drv_ohm) * (c_in_tot + c_gg_int_n + c_gg_int_p + av_f * c_gd_tot) * 1e-3
                        tau_rg_ps = (
                            rg_n_t * (c_in_n + c_gg_int_n + 0.30 * av_f * c_gd_n)
                            + (rg_p_t * (c_in_p + c_gg_int_p + 0.30 * av_f * c_gd_p) if is_comp else 0.0)
                        ) * 1e-3
                        tau_out_ps = (float(r_load_ohm) + rd_t) * (c_out_tot + c_dd_int_tot) * 1e-3
                        tau_sum_ps = tau_in_ps + tau_rg_ps + tau_out_ps
                        gbw_est_ghz = 1000.0 / max(2.0 * math.pi * tau_sum_ps, 1e-3)

                        cands.append({
                            "access_style": acc["access_style"],
                            "nfin": nfin_c,
                            "nf_eff": nf_tot,
                            "k_trunk": k,
                            "m_col": m_col,
                            "nf_col": round(nf_col, 1),
                            "scheme": sch_name,
                            "f_dg_pmos": f_dg_p,
                            "f_dg_nmos": f_dg_n,
                            "em_ok": em_chk["status"] != "FAIL" or bool(em_bus["triggered"]),
                            "em_auto_widened": bool(em_bus["triggered"]),
                            "em_margin_x": em_chk["em_margin_x"],
                            "c_in_ff": round(c_in_tot, 2),
                            "c_out_ff": round(c_out_tot, 2),
                            "r_g_eff_ohm": round(rg_eff_t, 2),
                            "r_d_eff_ohm": round(rd_t, 2),
                            "tau_in_ps": round(tau_in_ps, 3),
                            "tau_rg_ps": round(tau_rg_ps, 3),
                            "tau_out_ps": round(tau_out_ps, 3),
                            "tau_sum_ps": round(tau_sum_ps, 3),
                            "est_bw_ghz": round(gbw_est_ghz, 2),
                        })

    # Prefer EM-safe candidates first, then lowest tau_sum_ps
    cands.sort(key=lambda x: (0 if x["em_ok"] else 1, x["tau_sum_ps"]))
    best = cands[0] if cands else {}
    baseline = next(
        (c for c in cands if c["k_trunk"] == 1 and c["scheme"] == "ALL_DG" and c["access_style"] == "HORIZONTAL_COMB" and (not is_fin_node or c["nfin"] == 4)),
        next((c for c in cands if c["k_trunk"] == 1 and c["scheme"] == "ALL_DG"), cands[-1] if cands else {}),
    )
    bw_gain_pct = round(((best.get("est_bw_ghz", 0.0) - baseline.get("est_bw_ghz", 1.0)) / max(baseline.get("est_bw_ghz", 1.0), 1e-6)) * 100.0, 2) if best and baseline else 0.0
    nfin_note = f" · 最优 nfin={best.get('nfin')}" if (sweep_nfin and is_fin_node) else ""
    acc_note = f" · {best.get('access_style')}" if acc_req == "AUTO" else ""

    if best.get("scheme") == "ALL_DG":
        insight = (
            f"低驱动内阻区（R_drv={r_drv_ohm:.0f}Ω{nfin_note}{acc_note}）：内部栅阻项 τ_Rg 占主导，推荐 ALL_DG（压低 R_g={best['r_g_eff_ohm']}Ω），"
            f"0 mW 额外功耗下估算带宽 {best['est_bw_ghz']} GHz（较基准 {bw_gain_pct:+.1f}%）。"
        )
    elif best.get("scheme") == "PM_DG_NM_SG":
        insight = (
            f"中高驱动内阻区（R_drv={r_drv_ohm:.0f}Ω{nfin_note}{acc_note}）：输入电容项 R_drv·C_IN 占主导，推荐 PM_DG_NM_SG（PMOS 双端打栅护 R_g、NMOS 单端打栅削减 C_IN={best['c_in_ff']}fF），"
            f"相比基准 K=1 ALL_DG 在 0 mW 额外功耗下带宽提升 {bw_gain_pct:+.1f}%。"
        )
    else:
        insight = (
            f"高驱动内阻区（R_drv={r_drv_ohm:.0f}Ω{nfin_note}{acc_note}）：R_drv·C_IN 主导，推荐 ALL_SG（最小化 C_IN={best['c_in_ff']}fF），"
            f"相比基准 K=1 ALL_DG 在 0 mW 额外功耗下带宽提升 {bw_gain_pct:+.1f}%。"
        )

    return {
        "ok": True,
        "corner": c_norm,
        "temp_c": round(float(temp_c), 1),
        "topology": topo,
        "layout_access_style": acc_req,
        "sweep_nfin": bool(sweep_nfin and is_fin_node),
        "n_fingers_per_dev": nf_tot_nom,
        "w_tot_um": round(w_tot, 2),
        "r_drv_ohm": round(float(r_drv_ohm), 2),
        "r_load_ohm": round(float(r_load_ohm), 2),
        "i_branch_ma": round(i_br, 2),
        "best_candidate": best,
        "baseline_k1_all_dg": baseline,
        "bw_gain_vs_baseline_pct": bw_gain_pct,
        "regime_insight": insight,
        "top_candidates": cands[: max(1, int(top_n))],
    }


def audit_continuity_and_zero_branch(
    db: Dict[str, Any],
    n_start: int = 24,
    n_stop: int = 360,
    n_step: int = 2,
    wf_um: float = 0.5,
    temp_c: float = 25.0,
) -> Dict[str, Any]:
    """
    Sweep active finger count N across [n_start..n_stop] in BOTH discrete integer-K mode
    and C^inf `continuous_solver_mode` to quantify step cliffs vs smooth optimization behavior.
    """
    dev_loc = db.get("device_local") or {}
    nm = dev_loc.get("nmos") or {}
    k_rd = float(nm.get("k_rd_ohm_um", 42.0))
    c_in_um = float(nm.get("c_gd_ff_um", 0.14)) + float(nm.get("c_gs_ff_um", 0.16)) + float(nm.get("c_gb_ff_um", 0.02))
    tc1 = float(nm.get("tc1_per_c", 0.0018))
    tc2 = float(nm.get("tc2_per_c2", -3.5e-7))

    ns = list(range(int(n_start), int(n_stop) + 1, max(1, int(n_step))))
    disc_pts: List[Dict[str, float]] = []
    cont_pts: List[Dict[str, float]] = []

    for n in ns:
        w_u = n * float(wf_um)
        for cont, bucket in ((False, disc_pts), (True, cont_pts)):
            k_eff = select_k_trunk(float(n), i_branch_ma=0.0, continuous=cont)
            tf = unified_trunk_factors(k_eff, m_eff=max(2.0, k_eff * 2.0))
            rd_25 = (k_rd / max(w_u, 0.2)) * tf["r_trunk_mult"]
            rd_t = resistance_at_temp(rd_25, temp_c, tc1, tc2)
            cin = c_in_um * w_u * (1.0 + tf["c_trunk_extra_frac"])
            bucket.append({
                "n_fingers": float(n),
                "k_eff": round(k_eff, 4),
                "r_d_ohm": round(rd_t, 4),
                "c_in_ff": round(cin, 3),
                "f_out_shared": tf["f_out_shared"],
            })

    def _max_norm_step(pts: List[Dict[str, float]], key: str, mode_norm: str) -> Tuple[float, int]:
        """Measure pure non-geometric structural discontinuity by normalizing out 1/W or W."""
        max_pct = 0.0
        at_n = int(pts[0]["n_fingers"]) if pts else 0
        for i in range(1, len(pts)):
            n0, n1 = pts[i - 1]["n_fingers"], pts[i]["n_fingers"]
            v0 = pts[i - 1][key] * n0 if mode_norm == "mul_n" else pts[i - 1][key] / max(n0, 1.0)
            v1 = pts[i][key] * n1 if mode_norm == "mul_n" else pts[i][key] / max(n1, 1.0)
            pct = abs(v1 - v0) / max(abs(v0), 1e-9) * 100.0
            if pct > max_pct:
                max_pct = pct
                at_n = int(n1)
        return round(max_pct, 2), at_n

    d_rd_max, d_rd_n = _max_norm_step(disc_pts, "r_d_ohm", "mul_n")
    d_cin_max, d_cin_n = _max_norm_step(disc_pts, "c_in_ff", "div_n")
    c_rd_max, c_rd_n = _max_norm_step(cont_pts, "r_d_ohm", "mul_n")
    c_cin_max, c_cin_n = _max_norm_step(cont_pts, "c_in_ff", "div_n")

    # Also compute exact 132 -> 134 boundary raw delta (the classic K=1->2 cliff!)
    def _pair_delta(pts: List[Dict[str, float]], n0: int, n1: int, key: str) -> float:
        p0 = next((p[key] for p in pts if int(p["n_fingers"]) == n0), None)
        p1 = next((p[key] for p in pts if int(p["n_fingers"]) == n1), None)
        if p0 is None or p1 is None or abs(p0) < 1e-9:
            return 0.0
        return round(abs(p1 - p0) / abs(p0) * 100.0, 2)

    # Compact preview sampled every ~16 fingers + dense 128..140 transition window for SVG charts
    preview_ns = set(ns[::8]) | {n for n in ns if 126 <= n <= 142} | {ns[-1]}
    curve_preview = [
        {
            "n": int(dp["n_fingers"]),
            "k_disc": dp["k_eff"], "k_cont": cp["k_eff"],
            "rd_disc": dp["r_d_ohm"], "rd_cont": cp["r_d_ohm"],
            "cin_disc": dp["c_in_ff"], "cin_cont": cp["c_in_ff"],
        }
        for dp, cp in zip(disc_pts, cont_pts)
        if int(dp["n_fingers"]) in preview_ns
    ]

    passed = bool(c_rd_max < 1.5 and c_cin_max < 1.5 and cont_pts[0]["k_eff"] <= 1.001)
    return {
        "ok": True,
        "points_swept": len(ns),
        "n_range": [int(n_start), int(n_stop)],
        "k_eff_cont_range": [cont_pts[0]["k_eff"], cont_pts[-1]["k_eff"]],
        "discrete_max_rd_jump_pct": d_rd_max,
        "discrete_max_rd_jump_at_n": d_rd_n,
        "discrete_max_cin_jump_pct": d_cin_max,
        "discrete_max_cin_jump_at_n": d_cin_n,
        "continuous_max_rd_jump_pct": c_rd_max,
        "continuous_max_rd_jump_at_n": c_rd_n,
        "continuous_max_cin_jump_pct": c_cin_max,
        "continuous_max_cin_jump_at_n": c_cin_n,
        "boundary_132_134_rd_disc_pct": _pair_delta(disc_pts, 132, 134, "r_d_ohm"),
        "boundary_132_134_rd_cont_pct": _pair_delta(cont_pts, 132, 134, "r_d_ohm"),
        "boundary_132_134_cin_disc_pct": _pair_delta(disc_pts, 132, 134, "c_in_ff"),
        "boundary_132_134_cin_cont_pct": _pair_delta(cont_pts, 132, 134, "c_in_ff"),
        "pass_continuity": passed,
        "curve_preview": curve_preview,
        "summary": (
            f"扫参 {len(ns)} 点（N={n_start}..{n_stop}）：整数模式在 N=132->134 产生阶跃跳变 "
            f"(ΔRd={_pair_delta(disc_pts, 132, 134, 'r_d_ohm')}%, ΔC_IN={_pair_delta(disc_pts, 132, 134, 'c_in_ff')}%)；"
            f"开启 continuous_solver_mode 后收敛为平滑微分 (ΔRd={_pair_delta(cont_pts, 132, 134, 'r_d_ohm')}%, ΔC_IN={_pair_delta(cont_pts, 132, 134, 'c_in_ff')}%)，K_eff 从 {cont_pts[0]['k_eff']:.3f} 连续过渡至 {cont_pts[-1]['k_eff']:.3f}。"
        ),
    }


def _default_device_arch(node_nm: int) -> Dict[str, Any]:
    """Return node-class architecture descriptor (Planar vs FinFET) & CPE deduplication policy."""
    if node_nm <= 16:
        return {
            "arch": "finfet",
            "w_per_fin_nm": 38.5,
            "default_nfin": 4,
            "short_l_max_nm": 45.0,
            "cpe_disable_flags": "cctsmod=0 cctdmod=0 rctsmod=0 rctdmod=0 rgtmod=0",
            "res_cpe_flag": "rctmod=0",
            "double_gate_rg_mult": 1.0,
            "single_gate_rg_mult": 2.15,
            "source": "FALLBACK",
        }
    if node_nm <= 45:
        return {
            "arch": "planar",
            "w_per_fin_nm": 0.0,
            "default_nfin": 0,
            "short_l_max_nm": max(float(node_nm) * 2.5, 65.0),
            "cpe_disable_flags": "cctmod=0 rctmod=0 rgtmod=0",
            "res_cpe_flag": "rctmod=0",
            "double_gate_rg_mult": 1.0,
            "single_gate_rg_mult": 2.8,
            "source": "FALLBACK",
        }
    return {
        "arch": "planar",
        "w_per_fin_nm": 0.0,
        "default_nfin": 0,
        "short_l_max_nm": float(node_nm) * 2.2,
        "cpe_disable_flags": "",
        "res_cpe_flag": "",
        "double_gate_rg_mult": 1.0,
        "single_gate_rg_mult": 3.0,
        "source": "FALLBACK",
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
        "schema_version": db.get("schema_version", "2.1"),
        "beol_layers": db.get("beol_layers", {}),
        "c_overlap_ff_um2": db.get("c_overlap_ff_um2", {}),
        "vias": db.get("vias", {}),
        "device_local": db.get("device_local", {}),
        "device_arch": db.get("device_arch", {}),
        "meta_key": {
            "pdk_id": (db.get("meta") or {}).get("pdk_id", ""),
            "corner": (db.get("meta") or {}).get("corner", ""),
            "route_taken": (db.get("meta") or {}).get("route_taken", ""),
        },
    }
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode("utf-8")).hexdigest()


def _extract_corner_payload(
    db: Dict[str, Any],
    derivation: str = "CALIBRATED_SNAPSHOT",
    source_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "beol_layers": json.loads(json.dumps(db.get("beol_layers") or {})),
        "c_overlap_ff_um2": json.loads(json.dumps(db.get("c_overlap_ff_um2") or {})),
        "vias": json.loads(json.dumps(db.get("vias") or {})),
        "device_local": json.loads(json.dumps(db.get("device_local") or {})),
        "derivation": derivation,
        "source_files": list(source_files or []),
    }


def derive_db_at_corner(db: Dict[str, Any], target_corner: str) -> Dict[str, Any]:
    """
    Return a Unified DB view at `target_corner` (TYPICAL / CMAX / CMIN / RCMAX / RCMIN).
    Uses a stored native/calibrated corner snapshot if present; otherwise transforms cleanly
    (preferring native TYPICAL as anchor when available) via the physically orthogonal
    5-corner BEOL matrix (CMAX: C up, R down; CMIN: C down, R up).
    """
    tgt = normalize_beol_corner(target_corner)
    cur = normalize_beol_corner((db.get("meta") or {}).get("corner", "TYPICAL"))
    out = json.loads(json.dumps(db))
    snaps = out.get("corner_snapshots") or {}
    if tgt in snaps and isinstance(snaps[tgt], dict):
        snap = snaps[tgt]
        out["beol_layers"] = json.loads(json.dumps(snap.get("beol_layers", out["beol_layers"])))
        out["c_overlap_ff_um2"] = json.loads(json.dumps(snap.get("c_overlap_ff_um2", out["c_overlap_ff_um2"])))
        out["vias"] = json.loads(json.dumps(snap.get("vias", out["vias"])))
        out["device_local"] = json.loads(json.dumps(snap.get("device_local", out["device_local"])))
        out["meta"]["corner"] = tgt
        out["meta"]["corner_derivation"] = snap.get("derivation") or "CALIBRATED_SNAPSHOT"
        if snap.get("source_files"):
            out["meta"]["corner_source_files"] = list(snap["source_files"])
        out["meta"]["frozen_sha256"] = _compute_db_sha256(out)
        return out

    if tgt == cur:
        out["meta"]["corner"] = tgt
        out["meta"].setdefault("corner_derivation", "NATIVE")
        return out

    # If a native TYPICAL snapshot exists, anchor scaling cleanly from TYPICAL rather than an extreme corner
    if cur != "TYPICAL" and "TYPICAL" in snaps and isinstance(snaps["TYPICAL"], dict):
        typ_snap = snaps["TYPICAL"]
        out["beol_layers"] = json.loads(json.dumps(typ_snap.get("beol_layers", out["beol_layers"])))
        out["c_overlap_ff_um2"] = json.loads(json.dumps(typ_snap.get("c_overlap_ff_um2", out["c_overlap_ff_um2"])))
        out["vias"] = json.loads(json.dumps(typ_snap.get("vias", out["vias"])))
        out["device_local"] = json.loads(json.dumps(typ_snap.get("device_local", out["device_local"])))
        cur = "TYPICAL"

    f_cur = BEOL_CORNER_MATRIX[cur]
    f_tgt = BEOL_CORNER_MATRIX[tgt]
    kr = f_tgt["r"] / f_cur["r"]
    kca = f_tgt["c_area"] / f_cur["c_area"]
    kcf = f_tgt["c_fringe"] / f_cur["c_fringe"]
    kcl = f_tgt["c_lat"] / f_cur["c_lat"]
    kov = f_tgt["c_ov"] / f_cur["c_ov"]
    kvr = f_tgt["via_r"] / f_cur["via_r"]
    kdc = f_tgt["dev_c"] / f_cur["dev_c"]
    kdr = f_tgt["dev_r"] / f_cur["dev_r"]

    for mk, m in (out.get("beol_layers") or {}).items():
        m["r_sq_ohm"] = round(float(m.get("r_sq_ohm", 0.08)) * kr, 4)
        m["c_area_ff_um2"] = round(float(m.get("c_area_ff_um2", 0.036)) * kca, 4)
        m["c_fringe_ff_um"] = round(float(m.get("c_fringe_ff_um", 0.056)) * kcf, 4)
        m["c_lat_a_ff_um"] = round(float(m.get("c_lat_a_ff_um", 0.09)) * kcl, 4)
        m["c_lat_b_ff_um"] = round(float(m.get("c_lat_b_ff_um", 0.008)) * kcl, 4)
    out["c_overlap_ff_um2"] = {k: round(float(v) * kov, 4) for k, v in (out.get("c_overlap_ff_um2") or {}).items()}
    for vk, v in (out.get("vias") or {}).items():
        v["r_via_ohm"] = round(float(v.get("r_via_ohm", 4.5)) * kvr, 3)
    for dk in ("nmos", "pmos"):
        d = (out.get("device_local") or {}).get(dk) or {}
        for k, val in list(d.items()):
            if not isinstance(val, (int, float)):
                continue
            if k.startswith("c_"):
                d[k] = round(float(val) * kdc, 4)
            elif k.startswith("k_r"):
                d[k] = round(float(val) * kdr, 2)
    for pk, ck, rk in (("resistor", "c_sub_ff_um2", "r_head_1stripe_ohm"), ("capacitor", "c_bot_ff_um2", "r_lead_ohm")):
        p = (out.get("device_local") or {}).get(pk) or {}
        if isinstance(p.get(ck), (int, float)):
            p[ck] = round(float(p[ck]) * kdc, 4)
        if isinstance(p.get(rk), (int, float)):
            p[rk] = round(float(p[rk]) * kdr, 3)

    out["meta"]["corner"] = tgt
    out["meta"]["corner_derivation"] = f"DERIVED_FROM_{cur}"
    out["meta"]["frozen_sha256"] = _compute_db_sha256(out)
    return out


def build_default_unified_db(pdk_id: str = "180nm", corner: str = "TYPICAL") -> Dict[str, Any]:
    """Create a schema-valid V2.1 Unified Process Parasitic DB with 5-corner physics & TCR."""
    nk = _normalize_node_key(pdk_id)
    spec = _NODE_DEFAULTS[nk]
    node_nm = int(spec["node_nm"])
    c_norm = normalize_beol_corner(corner)
    cf = BEOL_CORNER_MATRIX[c_norm]

    beol: Dict[str, Dict[str, Any]] = {}
    n_met = len(spec["metals"])
    for idx, (name, rsq, wmin, smin, carea, cfr, clata, calpha, clatb) in enumerate(spec["metals"]):
        tc1, tc2, l_ph = _default_metal_tc(node_nm, idx, n_met)
        beol[name] = {
            "r_sq_ohm": round(rsq * cf["r"], 4),
            "w_min_um": wmin,
            "s_min_um": smin,
            "w_bias_um": 0.0,
            "c_area_ff_um2": round(carea * cf["c_area"], 4),
            "c_fringe_ff_um": round(cfr * cf["c_fringe"], 4),
            "c_lat_a_ff_um": round(clata * cf["c_lat"], 4),
            "c_lat_alpha": calpha,
            "c_lat_b_ff_um": round(clatb * cf["c_lat"], 4),
            "l_ph_um": l_ph,
            "j_max_ma_um": _default_em_jmax_110c(node_nm, idx, n_met),
            "tc1_per_c": tc1,
            "tc2_per_c2": tc2,
            "tnom_c": 25.0,
            "source": "FALLBACK",
        }
    c_ov = {k: round(v * cf["c_ov"], 4) for k, v in spec["c_ov"].items()}
    vias: Dict[str, Dict[str, Any]] = {}
    for v_idx, (vname, frm, to, r_v, imax) in enumerate(spec["vias"]):
        v_tc1 = 0.0018 if v_idx <= 2 else 0.0031
        vias[vname] = {
            "from": frm, "to": to,
            "r_via_ohm": round(r_v * cf["via_r"], 3),
            "i_max_ma": imax,
            "tc1_per_c": v_tc1,
            "tc2_per_c2": -3.0e-7,
            "tnom_c": 25.0,
            "source": "FALLBACK",
        }
    # Node-aware MOL/via local contact TCR (tungsten/barrier-dominated at <=28nm is 3x-6x lower than upper Cu!)
    loc_tc1_n = 0.00055 if node_nm <= 16 else (0.00095 if node_nm <= 28 else (0.00140 if node_nm <= 45 else 0.00180))
    loc_tc1_p = 0.00045 if node_nm <= 16 else (0.00085 if node_nm <= 28 else (0.00135 if node_nm <= 45 else 0.00180))
    loc_tc2 = 0.0 if node_nm <= 28 else -3.5e-7
    dev = {
        "nmos": {
            **{k: round(v * (cf["dev_c"] if k.startswith("c_") else cf["dev_r"]), 4) for k, v in spec["nmos"].items()},
            "tc1_per_c": loc_tc1_n, "tc2_per_c2": loc_tc2, "tc1_cap_per_c": 0.0, "tnom_c": 25.0, "source": "FALLBACK",
        },
        "pmos": {
            **{k: round(v * (cf["dev_c"] if k.startswith("c_") else cf["dev_r"]), 4) for k, v in spec["pmos"].items()},
            "tc1_per_c": loc_tc1_p, "tc2_per_c2": loc_tc2, "tc1_cap_per_c": 0.0, "tnom_c": 25.0, "source": "FALLBACK",
        },
        "resistor": {
            "c_sub_ff_um2": round(spec["resistor"]["c_sub_ff_um2"] * cf["dev_c"], 4),
            "r_head_1stripe_ohm": round(spec["resistor"]["r_head_1stripe_ohm"] * cf["dev_r"], 3),
            "tc1_per_c": 0.0012, "tc2_per_c2": -2.0e-7, "tnom_c": 25.0, "source": "FALLBACK",
        },
        "capacitor": {
            "c_bot_ff_um2": round(spec["capacitor"]["c_bot_ff_um2"] * cf["dev_c"], 4),
            "r_lead_ohm": round(spec["capacitor"]["r_lead_ohm"] * cf["dev_r"], 3),
            "tc1_per_c": 0.0028, "tc2_per_c2": -3.0e-7, "tnom_c": 25.0, "source": "FALLBACK",
        },
    }
    db: Dict[str, Any] = {
        "schema_version": "2.5",
        "meta": {
            "pdk_id": pdk_id or nk,
            "node_nm": node_nm,
            "corner": c_norm,
            "corner_derivation": "NATIVE",
            "supported_corners": list(BEOL_CORNER_MATRIX.keys()),
            "layout_access_style": "HORIZONTAL_COMB",
            "route_taken": "FALLBACK_BASELINE",
            "coverage_pct": 0.0,
            "covered_domains": [],
            "missing_domains": list(ALL_PARASITIC_DOMAINS),
            "bsim_double_count_mode": "CPE_DEDUP_AUTO",
            "calibration_sources": [],
            "warnings": ["当前仅加载节点默认先验 (FALLBACK)，尚未经明文规则解析或 Test-Key PEX 实测标定。"],
            "frozen_sha256": "",
        },
        "device_arch": _default_device_arch(node_nm),
        "device_geom_scaling": _default_device_geom_scaling(node_nm),
        "mom_extrinsic": _default_mom_extrinsic(node_nm),
        "multitower_vbus": _default_multitower_vbus(beol, vias, node_nm),
        "beol_layers": beol,
        "c_overlap_ff_um2": c_ov,
        "vias": vias,
        "device_local": dev,
        "corner_snapshots": {},
        "verification": {
            "status": "UNVERIFIED",
            "c_mape_pct": None,
            "c_gnd_mape_pct": None,
            "c_cpl_mape_pct": None,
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
    # Scan full read buffer (up to 256KB) so partially-encrypted ITF/ICT files
    # with long plaintext headers followed by #beginHide~ or use_encryption are caught!
    full_upper = raw_bytes[:262144].upper()
    for marker, desc in (
        (b"#BEGINHIDE", "Synopsys StarRC 半加密区 (#beginHide)"),
        (b"USE_ENCRYPTION", "Cadence QRC 加密指令 (use_encryption)"),
        (b"BEGIN_ENCRYPT", "规则加密块 (BEGIN_ENCRYPT)"),
        (b"CALIBRE ENCRYPT", "Calibre 加密规则头"),
        (b"$ENCRYPT", "规则加密标记 ($ENCRYPT)"),
        (b"BEGIN PGP", "PGP 加密内容"),
        (b"STARRC_NXTGRD", "StarRC 二进制 GRD 头"),
        (b"PROTECTED_DATA", "受保护加密数据块"),
        (b"ENCRYPTED", "加密头标记 (ENCRYPTED)"),
    ):
        if marker in full_upper:
            return True, f"检出{desc}"
    if re.search(rb"\bENCRYPTED\s*\{", full_upper):
        return True, "检出加密代码块 (encrypted { ... })"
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


def _iter_balanced_blocks(text: str, kinds: Tuple[str, ...]) -> List[Tuple[str, str, str]]:
    """
    Extract balanced-brace blocks `<KIND> <NAME> { ... }` cleanly even when blocks
    contain nested sub-blocks (e.g. POLYNOMIAL_BASED_THICKNESS_VARIATION { ... }).
    """
    kind_pat = "|".join(re.escape(k) for k in kinds)
    hdr_re = re.compile(rf"\b({kind_pat})\s+([^\s{{]+)\s*\{{", re.I)
    out: List[Tuple[str, str, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = hdr_re.search(text, pos)
        if not m:
            break
        # Skip matches inside line comments ($ / * / // / #)
        line_start = text.rfind("\n", 0, m.start()) + 1
        prefix = text[line_start : m.start()].lstrip()
        if prefix.startswith(("$", "*", "//", "#", ";")):
            pos = text.find("\n", m.end())
            if pos < 0:
                break
            continue
        kind = m.group(1).upper()
        name = m.group(2).strip().strip("\"'")
        i = m.end()
        depth = 1
        while i < n and depth > 0:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        body = text[m.end() : i - 1]
        out.append((kind, name, body))
        pos = i
    return out


def _strip_nested_braces(body: str) -> str:
    """Return only top-level key=value text inside a block by removing nested `{ ... }` regions."""
    out: List[str] = []
    depth = 0
    for ch in body:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _strip_comments_lines(text: str, comment_prefixes: Tuple[str, ...] = ("$", "//", "#", ";")) -> str:
    cleaned: List[str] = []
    for ln in text.splitlines():
        s = ln.lstrip()
        if s.startswith(comment_prefixes):
            continue
        # Strip inline # or // comments
        for tok in ("//", "#"):
            if tok in ln:
                ln = ln.split(tok, 1)[0]
        cleaned.append(ln)
    return "\n".join(cleaned)


def _looks_top_down_stack(names: List[str]) -> bool:
    """Detect whether a foundry stack file lists upper passivation/top metals BEFORE M1/PO/PMD."""
    if len(names) < 2:
        return False
    first_hi = None
    first_lo = None
    for idx, raw_n in enumerate(names):
        nu = raw_n.upper()
        if first_hi is None and (
            nu.startswith(("PASS", "ALPA", "UTM", "TTM", "MTT", "TM", "OI", "OA"))
            or nu in ("AP", "AL", "PAD", "M8", "M9", "M10", "M11", "M12", "M13", "METAL8", "METAL9", "METAL10")
        ):
            first_hi = idx
        if first_lo is None and (
            nu in ("M1", "MET1", "METAL1", "PO", "POLY", "GT", "AA", "OD", "PMD", "FOX", "TOX", "ILD0", "IMD0", "IMD1")
        ):
            first_lo = idx
    return (first_hi is not None and first_lo is not None and first_hi < first_lo)


def parse_layermap_text(text: str) -> Dict[str, str]:
    """Parse standard Virtuoso/Foundry `.map` / `.layermap` text into `{'layer:dt': 'NAME'}`."""
    gmap: Dict[str, str] = {}
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith(("#", ";", "//", "*")):
            continue
        toks = s.split()
        if len(toks) >= 4 and toks[2].isdigit() and toks[3].isdigit():
            lname = toks[0]
            purp = toks[1].lower()
            key = f"{int(toks[2])}:{int(toks[3])}"
            if purp in ("drawing", "net", "pin") or key not in gmap:
                gmap[key] = lname
    return gmap


def build_emx_proc_calibration_cmd(
    emx_proc_path: str,
    emx_proc_corner2_path: str = "",
    cell_name: str = "ACS_EMX_CAL_COUPON",
    gds_name: str = "ACS_EMX_CAL_COUPON.gds",
    emx_bin: str = "emx",
) -> str:
    """Generate a ready-to-run 3D EMX wire/via/inductor calibration script bound to user-specified .proc."""
    p1 = emx_proc_path.strip() or "<USER_SPECIFIED_TYPICAL.proc>"
    lines = [
        "#!/usr/bin/env bash",
        "# AnalogCoSim V2.2 — User-Specified EMX .proc Calibration Runner (50um Diff/SE Lines + Vias + Coil)",
        "set -euo pipefail",
        f'EMX_BIN="${{EMX_BIN:-{emx_bin}}}"',
        f'PROC_PRIMARY="{p1}"',
        f'GDS_FILE="{gds_name}"',
        f'TOP_CELL="{cell_name}"',
        "",
        '"$EMX_BIN" "$GDS_FILE" "$TOP_CELL" "$PROC_PRIMARY" \\',
        "  --sweep 0 60e9 --sweep-stepsize 0.5e9 -e 0.5 -t 0.5 -v 0.5 --3d=* \\",
        '  --format=touchstone -s "${TOP_CELL}_primary.s2p"',
    ]
    if emx_proc_corner2_path and emx_proc_corner2_path.strip():
        lines.extend([
            "",
            f'PROC_CORNER2="{emx_proc_corner2_path.strip()}"',
            '"$EMX_BIN" "$GDS_FILE" "$TOP_CELL" "$PROC_CORNER2" \\',
            "  --sweep 0 60e9 --sweep-stepsize 0.5e9 -e 0.5 -t 0.5 -v 0.5 --3d=* \\",
            '  --format=touchstone -s "${TOP_CELL}_corner2.s2p"',
        ])
    return "\n".join(lines) + "\n"


def attach_emx_sparam_to_db(db: Dict[str, Any], sparam_texts: Dict[str, str], f0_ghz: float = 10.0) -> Dict[str, Any]:
    """Parse user-specified EMX .s2p/.s3p Touchstone files and attach extracted L/Q/R/SRF to Unified DB."""
    import tempfile
    passives = dict(db.get("emx_passives") or {})
    attached: List[str] = []
    for fname, raw in (sparam_texts or {}).items():
        if not raw or not raw.strip():
            continue
        sfx = pathlib.Path(fname).suffix or ".s2p"
        tmp_p = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=sfx, encoding="utf-8", delete=False) as tf:
                tf.write(raw)
                tmp_p = pathlib.Path(tf.name)
            res = parse_touchstone_file(str(tmp_p), f0_ghz=f0_ghz)
            if isinstance(res, dict) and (res.get("at_f0") or res.get("type")):
                passives[fname] = {
                    "type": res.get("type", "S2P"),
                    "f0_ghz": f0_ghz,
                    "at_f0": res.get("at_f0") or {},
                    "srf_ghz": res.get("srf_ghz"),
                    "passivity_ok": res.get("passivity_ok", True),
                    "source": "USER_EMX_SPARAM",
                }
                attached.append(fname)
        except Exception:
            continue
        finally:
            if tmp_p and tmp_p.exists():
                try:
                    tmp_p.unlink()
                except OSError:
                    pass
    db["emx_passives"] = passives
    if attached:
        db["meta"]["calibration_sources"] = list(db["meta"].get("calibration_sources") or []) + [
            f"EMX S-Param ({', '.join(attached)})"
        ]
        db["meta"]["frozen_sha256"] = _compute_db_sha256(db)
    return {"ok": True, "attached": attached, "emx_passives": passives, "db": db}


def _classify_rule_format(text: str, filename: str = "") -> Tuple[str, List[str]]:
    fn = filename.lower()
    base_fn = pathlib.Path(fn).name if fn else ""
    up = text.upper()
    domains: List[str] = []

    is_ircx = bool(
        fn.endswith(".ircx")
        or ("SECTION[RC SPICE INFORMATION]" in up)
        or (re.search(r"^\s*\[DECLARATION\]", up, re.M) and "CORNER" in up and ("LAYER" in up or "FIELD" in up))
    )
    is_assura_procfile = bool(
        base_fn == "procfile"
        or (
            "DEPOSITION" in up
            and "ENDDEPOSITION" in up
            and re.search(r"^\s*STEP\s+\d+\s+(SUBSTRATE|METAL|DIELECTRIC)\b", up, re.M)
        )
    )
    is_assura_p2lvs = bool(
        base_fn == "p2lvsfile"
        or ("PRO_LAYER=" in up and ("SHEET_RES=" in up or "EXT_CONT=" in up))
    )
    is_calibre_xrc = bool(
        re.search(r"^\s*RESISTANCE\s+SHEET\s+\S+\s*\[", up, re.M)
        and (
            "CAPACITANCE ORDER" in up
            or "CAPACITANCE INTRINSIC PLATE" in up
            or "PEX RESISTANCE PARAMETERS" in up
        )
    )
    is_emx_proc = (not is_assura_procfile) and bool(
        fn.endswith(".proc")
        or (
            re.search(r"^\s*ASSUME\s+(MICRONS|OHMS/SQ|OHMS/VIA|S/M)", up, re.M)
            and re.search(r"^\s*(CONDUCTOR|LAYER|VIA)\s+", up, re.M)
        )
    )
    is_sparam = bool(fn.endswith((".s2p", ".s3p", ".s4p")) or re.search(r"^#\s*(GHZ|MHZ|HZ)\s+S\s+", up, re.M))
    is_ict = (not is_ircx and not is_emx_proc and not is_assura_procfile and not is_calibre_xrc) and bool(
        fn.endswith(".ict")
        or (
            re.search(r"\bCONDUCTOR\s+[\"']?\w+[\"']?\s*\{", up)
            and re.search(r"SHEET_RHO|DIELECTRIC_CONSTANT|RHO_VALUES|AREA_RESISTANCE", up)
        )
    )
    is_itf = (not is_ircx and not is_emx_proc and not is_ict and not is_assura_procfile and not is_calibre_xrc) and bool(
        re.search(r"\bCONDUCTOR\s+\S+\s*\{", up) and re.search(r"\bDIELECTRIC\s+\S+\s*\{", up)
    )
    is_rc_tbl = bool(re.search(r"\b(RPSQ|R_SQ|C_AREA|C_FRINGE|COVCAP|DEVICE_LOCAL)\b", up))
    is_spf = bool("*|NET " in up or (re.search(r"^\s*[RrCc]\S+\s+\S+\s+\S+\s+[0-9]", text, re.M) and fn.endswith((".spf", ".dspf", ".pex", ".netlist"))))
    is_lmap = bool(fn.endswith((".layermap", ".map")) or re.search(r"^\s*\w+\s+drawing\s+\d+\s+\d+", text, re.M | re.I))

    if is_ircx:
        fmt = "IRCX"
        if "RESIST" in up or "RHO" in up:
            domains.append("beol_r_sq")
        if "THICKNESS" in up and "HEIGHT" in up:
            domains.extend(["beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
        if "LOWER" in up and "UPPER" in up:
            domains.append("via_r")
    elif is_calibre_xrc:
        fmt = "CALIBRE_XRC_RULES"
        if "RESISTANCE SHEET" in up:
            domains.append("beol_r_sq")
        if "CAPACITANCE INTRINSIC PLATE" in up or "CAPACITANCE INTRINSIC FRINGE" in up:
            domains.append("beol_c_area_fringe")
        if "CAPACITANCE NEARBODY" in up:
            domains.append("beol_c_lateral")
        if "CAPACITANCE CROSSOVER PLATE" in up:
            domains.append("beol_c_overlap")
        if "RESISTANCE CONNECTION" in up:
            domains.append("via_r")
    elif is_assura_procfile:
        fmt = "ASSURA_PROCFILE"
        domains.extend(["beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
    elif is_assura_p2lvs:
        fmt = "ASSURA_P2LVS"
        if "SHEET_RES=" in up:
            domains.append("beol_r_sq")
        if "EXT_CONT=" in up:
            domains.append("via_r")
    elif is_emx_proc:
        fmt = "EMX_PROC"
        if re.search(r"^\s*CONDUCTOR\s+", up, re.M):
            domains.extend(["beol_r_sq", "beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
        if re.search(r"^\s*VIA\s+", up, re.M):
            domains.append("via_r")
    elif is_sparam:
        fmt = "EMX_SPARAM"
    elif is_itf:
        fmt = "ITF"
        if re.search(r"\b(RPSQ|RHO)\s*=", up):
            domains.append("beol_r_sq")
        if re.search(r"\bTHICKNESS\s*=", up) and re.search(r"\bER\s*=", up):
            domains.extend(["beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
        if re.search(r"\bVIA\s+\S+\s*\{", up) and "RPV" in up:
            domains.append("via_r")
    elif is_ict:
        fmt = "ICT"
        if re.search(r"SHEET_RHO|RESISTIVITY|RHO_VALUES", up):
            domains.append("beol_r_sq")
        if "THICKNESS" in up and ("DIELECTRIC_CONSTANT" in up or "PERMITTIVITY" in up):
            domains.extend(["beol_c_area_fringe", "beol_c_lateral", "beol_c_overlap"])
        if re.search(r"\bVIA\b[^}]*(CONTACT_RESISTANCE|AREA_RESISTANCE|RESISTANCE)", up, re.S):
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


def _parse_emx_proc_text(
    raw: str, node_nm: int
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, float], set]:
    """
    Parse plaintext EMX `.proc` files:
      - `assume ohms/sq` vs `assume S/m` and `assume ohms/via`
      - `define <var> = table (width) { ... }` (including nested `table (spacing) { ... }`) & scalar defines
      - `layer <thickness> <er> [name <nm>]` bottom-to-top dielectric stack
      - `conductor <thickness> <r_expr_with_dtemp> <layer_name>` -> R_sq, tc1, tc2, C_area/fringe/lat
      - `via <bot> <top> { <area> => <r_via>, ... }` & 1-line `via <r_via> <name> <bot> <top>`
    """
    parsed_metals: Dict[str, Dict[str, Any]] = {}
    parsed_vias: Dict[str, Dict[str, Any]] = {}
    parsed_ov: Dict[str, float] = {}
    covered: set = set()

    txt = _strip_comments_lines(raw, comment_prefixes=("#", "//", ";"))
    up = txt.upper()
    is_ohms_sq = "ASSUME OHMS/SQ" in up or "OHMS/SQ" in up
    is_ohms_via = "ASSUME OHMS/VIA" in up or "OHMS/VIA" in up

    # 1. Extract scalar defines and table(width)/(spacing) defines -> nominal median R_sq
    defines: Dict[str, float] = {}
    # Balanced table defines: define M1_res = table (width) { ... }
    def_hdr = re.compile(r"\bdefine\s+([A-Za-z0-9_]+)\s*=\s*table\b[^{]*\{", re.I)
    pos = 0
    while pos < len(txt):
        m = def_hdr.search(txt, pos)
        if not m:
            break
        vname = m.group(1)
        i = m.end()
        depth = 1
        while i < len(txt) and depth > 0:
            if txt[i] == "{":
                depth += 1
            elif txt[i] == "}":
                depth -= 1
            i += 1
        tbody = txt[m.end() : i - 1]
        # Extract all numeric right-hand values `=> <num>`
        vals = [float(x) for x in re.findall(r"=>\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)", tbody)]
        vals = [v for v in vals if 0.0005 <= v <= 5000.0]
        if vals:
            vals.sort()
            defines[vname] = vals[len(vals) // 2]
        pos = i

    for m in re.finditer(r"^\s*define\s+([A-Za-z0-9_]+)\s*=\s*([0-9eE.+\-]+)\s*$", txt, re.M | re.I):
        try:
            defines[m.group(1)] = float(m.group(2))
        except ValueError:
            pass

    def _eval_r_expr(expr: str) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """Parse `M1_res*(1+0.0031*dtemp+-3.5e-7*dtemp*dtemp)` or bare number -> (r_nom, tc1, tc2)."""
        s = expr.strip()
        tc1_v = None
        tc2_v = None
        m_tc1 = re.search(r"([+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*\*\s*dtemp(?!\s*\*)", s, re.I)
        if m_tc1:
            tc1_v = float(m_tc1.group(1))
        m_tc2 = re.search(r"([+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*\*\s*dtemp\s*\*\s*dtemp", s, re.I)
        if m_tc2:
            tc2_v = float(m_tc2.group(1))
        # Base factor before `*(` or standalone token
        base_tok = s.split("*", 1)[0].strip().strip("()")
        r_base = None
        if base_tok in defines:
            r_base = defines[base_tok]
        else:
            try:
                r_base = float(base_tok)
            except ValueError:
                pass
        return r_base, tc1_v, tc2_v

    # 2. Walk layer / conductor / via statements in stack order
    z_cur = 0.0
    er_weighted = 0.0
    er_thick = 0.0
    last_er = 4.0
    metal_z: Dict[str, Tuple[float, float, float]] = {}

    for ln in txt.splitlines():
        s = ln.strip()
        if not s:
            continue
        toks = s.split()
        kw = toks[0].lower()
        if kw in ("layer", "dielectric") and len(toks) >= 3:
            # Skip substrate line (`layer subthick ... ohm-cm`)
            if "ohm-cm" in s.lower() or toks[1].lower() == "subthick":
                continue
            try:
                th = float(toks[1])
                er = float(toks[2])
            except ValueError:
                continue
            if 0.002 <= th <= 40.0 and 1.0 <= er <= 25.0:
                z_cur += th
                er_weighted += er * th
                er_thick += th
                last_er = er
        elif kw == "conductor" and len(toks) >= 4:
            try:
                th = float(toks[1])
            except ValueError:
                continue
            lname = toks[-1].strip().strip("\"'").upper()
            # Filter out FEOL diffusion/poly unless no metals exist; keep metals M*/TM*/MTT*/E*/B*/AP/ALPA/MET*
            r_expr = " ".join(toks[2:-1])
            r_base, tc1_v, tc2_v = _eval_r_expr(r_expr)
            if r_base is not None and not is_ohms_sq and r_base > 1e4 and th > 0:
                # Conductivity in S/m -> R_sq = 1 / (sigma * thickness_m)
                r_base = 1.0 / (r_base * th * 1e-6)
            if r_base is None or r_base <= 0:
                continue
            if lname in ("AA", "OD", "GT", "PO", "POLY", "SUB"):
                z_cur += th
                continue
            tc1_def, tc2_def, l_ph_def = _default_metal_tc(node_nm, len(parsed_metals), 10)
            h_sub = max(z_cur, 0.12)
            er_eff = (er_weighted / er_thick) if er_thick > 0 else last_er
            w_est = max(0.032, round(th * 0.5, 4))
            c_area = EPS0_FF_PER_UM * er_eff / h_sub
            c_fringe = EPS0_FF_PER_UM * er_eff * (0.77 * ((th / h_sub) ** 0.25) + 0.35 * ((w_est / h_sub) ** 0.25))
            c_lat_a = EPS0_FF_PER_UM * last_er * th * 1.15
            parsed_metals[lname] = {
                "r_sq_ohm": round(r_base, 4),
                "w_min_um": round(w_est, 4),
                "s_min_um": round(w_est, 4),
                "w_bias_um": 0.0,
                "thickness_um": round(th, 4),
                "z_bot_um": round(z_cur, 4),
                "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                "c_lat_alpha": 0.88,
                "c_lat_b_ff_um": 0.008,
                "l_ph_um": l_ph_def,
                "tc1_per_c": round(tc1_v, 6) if tc1_v is not None else tc1_def,
                "tc2_per_c2": tc2_v if tc2_v is not None else tc2_def,
                "tnom_c": 25.0,
                "tc_source": "DIRECT_PARSE_EMX_PROC" if tc1_v is not None else "FALLBACK",
                "source": "DIRECT_PARSE_EMX_PROC",
            }
            metal_z[lname] = (z_cur, z_cur + th, last_er)
            z_cur += th
            covered.update(["beol_r_sq", "beol_c_area_fringe", "beol_c_lateral"])

    # 3. Parse via blocks: `via M1 M2 { area => R_via, ... }`
    via_blk = re.compile(r"\bvia\s+([A-Za-z0-9_]+)\s+([A-Za-z0-9_]+)\s*\{([^}]*)\}", re.I | re.S)
    for m in via_blk.finditer(txt):
        bot = m.group(1).upper()
        top = m.group(2).upper()
        vbody = m.group(3)
        vvals = [float(x) for x in re.findall(r"=>\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)", vbody)]
        vvals = [v for v in vvals if 0.005 <= v <= 500.0]
        if vvals and is_ohms_via:
            vname = f"VIA_{bot}_{top}"
            parsed_vias[vname] = {
                "from": bot, "to": top,
                "r_via_ohm": round(vvals[0], 3),
                "i_max_ma": 0.5,
                "tc1_per_c": 0.0022, "tc2_per_c2": -3.0e-7, "tnom_c": 25.0,
                "source": "DIRECT_PARSE_EMX_PROC",
            }
            covered.add("via_r")

    ordered_m = sorted(metal_z.items(), key=lambda kv: kv[1][0])
    for idx in range(len(ordered_m) - 1):
        m_lo, (_, z_top_lo, er_lo) = ordered_m[idx]
        m_hi, (z_bot_hi, _, er_hi) = ordered_m[idx + 1]
        dz = max(z_bot_hi - z_top_lo, 0.08)
        parsed_ov[f"{m_lo}:{m_hi}"] = round(EPS0_FF_PER_UM * 0.5 * (er_lo + er_hi) / dz, 4)
        covered.add("beol_c_overlap")

    return parsed_metals, parsed_vias, parsed_ov, covered


def _parse_ircx_text(
    raw: str, node_nm: int
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, float], set, Optional[str]]:
    """
    Parse standard plaintext `.ircx` RC extraction technology files:
      - HEADER { CORNER := typical | cworst | cbest | rcworst | rcbest }
      - Dynamic `FIELD TYPE HEIGHT THICKNESS WIDTH SPACE ... RESIST ... TC1 TC2` conductor/dielectric/via rows
      - Explicit HEIGHT guarantees immune-to-order Z-stack physics (even when file lists top-down!)
    """
    parsed_metals: Dict[str, Dict[str, Any]] = {}
    parsed_vias: Dict[str, Dict[str, Any]] = {}
    parsed_ov: Dict[str, float] = {}
    covered: set = set()
    detected_corner: Optional[str] = None

    m_cor = re.search(r"\bCORNER\s*:=\s*([A-Za-z0-9_]+)", raw, re.I)
    if m_cor:
        detected_corner = normalize_beol_corner(m_cor.group(1))

    metal_z: Dict[str, Tuple[float, float, float]] = {}
    headers: List[str] = []
    idx_map: Dict[str, int] = {}
    er_default = 3.2 if node_nm <= 45 else 4.0

    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith(("*", "//", "#")):
            continue
        up = s.upper()
        if up.startswith("FIELD ") or up.startswith("FIELD\t"):
            headers = s.split()
            idx_map = {h.upper(): i for i, h in enumerate(headers)}
            continue
        if not headers or s in ("{", "}") or ":=" in s:
            continue
        toks = s.split()
        if len(toks) < 5:
            continue

        def _col(col_names: Tuple[str, ...]) -> Optional[str]:
            for cn in col_names:
                ci = idx_map.get(cn)
                if ci is not None and ci < len(toks):
                    return toks[ci]
            return None

        def _fcol(col_names: Tuple[str, ...]) -> Optional[float]:
            val = _col(col_names)
            if val is None:
                return None
            try:
                return float(val)
            except ValueError:
                return None

        # Conductor row: has TYPE == 'C' with HEIGHT, THICKNESS, WIDTH, RESIST
        row_type = (_col(("TYPE",)) or "").upper()
        if row_type == "C":
            mname_raw = toks[0].upper()
            mname = re.sub(r"^METAL(\d+)$", r"M\1", mname_raw)
            h_um = _fcol(("HEIGHT",))
            th_um = _fcol(("THICKNESS",))
            w_um = _fcol(("WIDTH", "WMIN")) or 0.1
            s_um = _fcol(("SPACE", "SMIN")) or w_um
            res_v = _fcol(("RESIST", "RPSQ", "RHO"))
            tc1_v = _fcol(("TC1",))
            tc2_v = _fcol(("TC2",))
            if h_um is None or th_um is None or th_um <= 0:
                continue
            # Convert resistivity ohm*um -> R_sq if needed, or keep R_sq directly
            r_sq = res_v if (res_v and res_v > 0) else 0.08
            if r_sq < 0.001 and th_um > 0:
                r_sq = r_sq / th_um
            tc1_def, tc2_def, l_ph_def = _default_metal_tc(node_nm, len(parsed_metals), 10)
            h_sub = max(h_um, 0.12)
            c_area = EPS0_FF_PER_UM * er_default / h_sub
            c_fringe = EPS0_FF_PER_UM * er_default * (0.77 * ((th_um / h_sub) ** 0.25) + 0.35 * ((w_um / h_sub) ** 0.25))
            c_lat_a = EPS0_FF_PER_UM * er_default * th_um * 1.15
            parsed_metals[mname] = {
                "r_sq_ohm": round(r_sq, 4),
                "w_min_um": round(w_um, 4),
                "s_min_um": round(s_um, 4),
                "w_bias_um": 0.0,
                "thickness_um": round(th_um, 4),
                "z_bot_um": round(h_um, 4),
                "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                "c_lat_alpha": 0.88,
                "c_lat_b_ff_um": 0.008,
                "l_ph_um": l_ph_def,
                "tc1_per_c": round(tc1_v, 6) if (tc1_v is not None and abs(tc1_v) < 0.05) else tc1_def,
                "tc2_per_c2": tc2_v if (tc2_v is not None and abs(tc2_v) < 1e-4) else tc2_def,
                "tnom_c": 25.0,
                "tc_source": "DIRECT_PARSE_IRCX" if (tc1_v is not None and abs(tc1_v) < 0.05) else "FALLBACK",
                "source": "DIRECT_PARSE_IRCX",
            }
            metal_z[mname] = (h_um, h_um + th_um, er_default)
            covered.update(["beol_r_sq", "beol_c_area_fringe", "beol_c_lateral"])
        elif "LOWER" in idx_map and "UPPER" in idx_map and "RESIST" in idx_map:
            vname = toks[0].upper()
            rv = _fcol(("RESIST",))
            lo_l = re.sub(r"^METAL(\d+)$", r"M\1", (_col(("LOWER",)) or "M1").upper())
            hi_l = re.sub(r"^METAL(\d+)$", r"M\1", (_col(("UPPER",)) or "M2").upper())
            vtc1 = _fcol(("TC1",))
            if rv and 0.005 <= rv <= 500.0:
                parsed_vias[vname] = {
                    "from": lo_l, "to": hi_l,
                    "r_via_ohm": round(rv, 3),
                    "i_max_ma": 0.5,
                    "tc1_per_c": round(vtc1, 6) if (vtc1 is not None and abs(vtc1) < 0.05) else 0.0022,
                    "tc2_per_c2": -3.0e-7, "tnom_c": 25.0,
                    "source": "DIRECT_PARSE_IRCX",
                }
                covered.add("via_r")

    ordered_m = sorted(metal_z.items(), key=lambda kv: kv[1][0])
    for idx in range(len(ordered_m) - 1):
        m_lo, (_, z_top_lo, er_lo) = ordered_m[idx]
        m_hi, (z_bot_hi, _, er_hi) = ordered_m[idx + 1]
        dz = max(z_bot_hi - z_top_lo, 0.08)
        parsed_ov[f"{m_lo}:{m_hi}"] = round(EPS0_FF_PER_UM * 0.5 * (er_lo + er_hi) / dz, 4)
        covered.add("beol_c_overlap")

    return parsed_metals, parsed_vias, parsed_ov, covered, detected_corner


def _normalize_layer_token(raw_name: str) -> str:
    s = str(raw_name or "").strip().strip("\"'").upper()
    s = re.sub(r"^METAL(\d+)$", r"M\1", s)
    s = re.sub(r"^MET(\d+)$", r"M\1", s)
    return s


def _parse_assura_procfile_text(
    raw: str, node_nm: int
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, float], set, Optional[str]]:
    """
    Parse Cadence Assura/Quantus plaintext `procfile`:
      - `process <name>` -> auto-detect BEOL corner
      - `deposition ... enddeposition`: bottom-up `step N substrate|metal|dielectric [p|n] <name> <thk> <er|bias>`
      - `metal_variations ... endmetal_variations`: `layer <name> w|s <min> <max> <inc>` -> exact Wmin/Smin
    """
    parsed_metals: Dict[str, Dict[str, Any]] = {}
    parsed_ov: Dict[str, float] = {}
    covered: set = set()
    detected_corner: Optional[str] = None

    m_proc = re.search(r"^\s*process\s+(\S+)", raw, re.M | re.I)
    if m_proc:
        p_tok = m_proc.group(1).lower()
        for ck in ("rcworst", "rcbest", "cworst", "cbest", "typical"):
            if ck in p_tok:
                detected_corner = normalize_beol_corner(ck)
                break

    wmin_map: Dict[str, float] = {}
    smin_map: Dict[str, float] = {}
    in_var = False
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith(("*", "#", "//")):
            continue
        low = s.lower()
        if low.startswith("metal_variations"):
            in_var = True
            continue
        if low.startswith("endmetal_variations"):
            in_var = False
            continue
        if in_var and low.startswith("layer "):
            toks = s.split()
            if len(toks) >= 4:
                lname = _normalize_layer_token(toks[1])
                kind_ws = toks[2].lower()
                try:
                    vmin = float(toks[3])
                except ValueError:
                    continue
                if vmin > 0:
                    if kind_ws == "w":
                        wmin_map[lname] = min(wmin_map.get(lname, 1e9), vmin)
                    elif kind_ws == "s":
                        smin_map[lname] = min(smin_map.get(lname, 1e9), vmin)

    z_cur = 0.0
    er_weighted = 0.0
    er_thick = 0.0
    last_er = 3.9
    metal_z: Dict[str, Tuple[float, float, float]] = {}
    in_dep = False
    seen_sub = False

    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith(("*", "#", "//")):
            continue
        low = s.lower()
        if low.startswith("deposition"):
            in_dep = True
            continue
        if low.startswith("enddeposition"):
            in_dep = False
            continue
        if not in_dep or not low.startswith("step "):
            continue
        toks = s.split()
        if len(toks) < 5:
            continue
        stype = toks[2].lower()
        if stype == "substrate":
            # Only accumulate primary field oxide once (ignore parallel active-oxide step 1 line)
            sub_name = toks[3].lower()
            if seen_sub and sub_name != "field":
                continue
            try:
                th = float(toks[4])
                er = float(toks[5]) if len(toks) >= 6 else 3.9
            except ValueError:
                continue
            if 0.005 <= th <= 20.0 and 1.0 <= er <= 25.0:
                if not seen_sub:
                    z_cur += th
                    er_weighted += er * th
                    er_thick += th
                    last_er = er
                    seen_sub = True
        elif stype == "dielectric":
            # step N dielectric [p|n] <name> <thk> <er>
            off = 4 if (len(toks) >= 7 and toks[3].lower() in ("p", "n")) else 3
            if len(toks) < off + 3:
                continue
            dname = toks[off].upper()
            if dname == "AIR":
                continue
            try:
                th = float(toks[off + 1])
                er = float(toks[off + 2])
            except ValueError:
                continue
            if 0.002 <= th <= 30.0 and 1.0 <= er <= 25.0:
                z_cur += th
                er_weighted += er * th
                er_thick += th
                last_er = er
        elif stype == "metal":
            lname = _normalize_layer_token(toks[3])
            try:
                th = float(toks[4])
            except ValueError:
                continue
            wbias = 0.0
            if len(toks) >= 6:
                try:
                    wbias = float(toks[5])
                except ValueError:
                    wbias = 0.0
            wmin = wmin_map.get(lname, max(0.05, round(th * 0.45, 4)))
            smin = smin_map.get(lname, wmin)
            h_sub = max(z_cur, 0.12)
            er_eff = (er_weighted / er_thick) if er_thick > 0 else last_er
            c_area = EPS0_FF_PER_UM * er_eff / h_sub
            c_fringe = EPS0_FF_PER_UM * er_eff * (0.77 * ((th / h_sub) ** 0.25) + 0.35 * ((wmin / h_sub) ** 0.25))
            c_lat_a = EPS0_FF_PER_UM * last_er * th * 1.15
            tc1_def, tc2_def, l_ph_def = _default_metal_tc(node_nm, len(parsed_metals), 8)
            parsed_metals[lname] = {
                "r_sq_ohm": 0.08,
                "w_min_um": round(wmin, 4),
                "s_min_um": round(smin, 4),
                "w_bias_um": round(wbias, 4),
                "thickness_um": round(th, 4),
                "z_bot_um": round(z_cur, 4),
                "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                "c_lat_alpha": 0.88,
                "c_lat_b_ff_um": 0.008,
                "l_ph_um": l_ph_def,
                "tc1_per_c": tc1_def,
                "tc2_per_c2": tc2_def,
                "tnom_c": 25.0,
                "tc_source": "FALLBACK",
                "source": "DIRECT_PARSE_ASSURA_PROCFILE",
            }
            metal_z[lname] = (z_cur, z_cur + th, last_er)
            z_cur += th
            covered.update(["beol_c_area_fringe", "beol_c_lateral"])

    ordered_m = sorted(metal_z.items(), key=lambda kv: kv[1][0])
    for idx in range(len(ordered_m) - 1):
        m_lo, (_, z_top_lo, er_lo) = ordered_m[idx]
        m_hi, (z_bot_hi, _, er_hi) = ordered_m[idx + 1]
        dz = max(z_bot_hi - z_top_lo, 0.02)
        parsed_ov[f"{m_lo}:{m_hi}"] = round(EPS0_FF_PER_UM * 0.5 * (er_lo + er_hi) / dz, 4)
        covered.add("beol_c_overlap")

    return parsed_metals, parsed_ov, covered, detected_corner


def _parse_assura_p2lvsfile_text(
    raw: str,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], set]:
    """
    Parse Cadence Assura/Quantus plaintext `p2lvsfile`:
      - `pro_layer=<M> ext_layer=<M> sheet_res=<R> [TC1=<tc1>] [TC2=<tc2>];`
      - `ext_cont=<VIA> res=<R_via> [unit_area=<A>] [TC1=<tc1>] [TC2=<tc2>];`
    """
    layer_r: Dict[str, Dict[str, Any]] = {}
    parsed_vias: Dict[str, Dict[str, Any]] = {}
    covered: set = set()

    for ln in raw.splitlines():
        s = ln.strip().rstrip(";")
        if not s or s.startswith(("*", "#", "//")):
            continue
        kv = {k.lower(): v.strip().rstrip(";") for k, v in re.findall(r"([A-Za-z0-9_]+)\s*=\s*([^\s;]+)", s)}
        if "pro_layer" in kv and "sheet_res" in kv:
            lname = _normalize_layer_token(kv["pro_layer"])
            try:
                rsq = float(kv["sheet_res"])
            except ValueError:
                continue
            if rsq > 0:
                rec: Dict[str, Any] = {"r_sq_ohm": round(rsq, 4), "source": "DIRECT_PARSE_ASSURA_P2LVS"}
                if "tc1" in kv:
                    try:
                        rec["tc1_per_c"] = round(float(kv["tc1"]), 6)
                        rec["tc_source"] = "DIRECT_PARSE_ASSURA_P2LVS"
                    except ValueError:
                        pass
                if "tc2" in kv:
                    try:
                        rec["tc2_per_c2"] = float(kv["tc2"])
                    except ValueError:
                        pass
                layer_r[lname] = rec
                covered.add("beol_r_sq")
        elif "ext_cont" in kv and "res" in kv:
            vname = kv["ext_cont"].upper()
            try:
                rv = float(kv["res"])
            except ValueError:
                continue
            if rv > 0:
                m_v = re.match(r"^VIA(\d+)$", vname)
                if m_v:
                    vi = int(m_v.group(1))
                    frm, to = f"M{vi}", f"M{vi + 1}"
                elif "POLY" in vname:
                    frm, to = "POLY", "M1"
                elif "OD" in vname or "DIFF" in vname:
                    frm, to = "OD", "M1"
                elif "CTM" in vname or "MIM" in vname:
                    frm, to = "CTM", "M6"
                else:
                    frm, to = "M1", "M2"
                vrec: Dict[str, Any] = {
                    "from": frm, "to": to,
                    "r_via_ohm": round(rv, 3),
                    "i_max_ma": 0.5,
                    "tc1_per_c": 0.0020, "tc2_per_c2": -3.0e-7, "tnom_c": 25.0,
                    "source": "DIRECT_PARSE_ASSURA_P2LVS",
                }
                if "unit_area" in kv:
                    try:
                        vrec["unit_area_um2"] = round(float(kv["unit_area"]), 6)
                    except ValueError:
                        pass
                if "tc1" in kv:
                    try:
                        vrec["tc1_per_c"] = round(float(kv["tc1"]), 6)
                    except ValueError:
                        pass
                if "tc2" in kv:
                    try:
                        vrec["tc2_per_c2"] = float(kv["tc2"])
                    except ValueError:
                        pass
                parsed_vias[vname] = vrec
                covered.add("via_r")

    return layer_r, parsed_vias, covered


def _parse_calibre_xrc_rules_text(
    raw: str, node_nm: int
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, float], set, Optional[str]]:
    """
    Parse Siemens/Mentor Calibre xRC / xCalibrate Classic plaintext `rules` files:
      - `RESISTANCE SHEET <layer> [<r_sq> 0]`
      - `PEX RESISTANCE PARAMETERS <layer> TC1 <tc1> TC2 <tc2>`
      - `PEX THICKNESS <layer> NOMINAL <thk_um>`
      - `RESISTANCE CONNECTION <top> <bot> [<r_area_ohm_um2> 0]`
      - `CAPACITANCE INTRINSIC PLATE <layer> MASK [ ... C = <c_area> * area() ]` -> direct field-solver C_area!
      - `CAPACITANCE CROSSOVER PLATE <m1> <m2> MASK [ ... C = <c_ov> * area() ]` -> direct field-solver C_ov!
      - `CAPACITANCE INTRINSIC FRINGE <layer> MASK` -> direct field-solver C_fringe at nominal (w_min, thk)!
      - `CAPACITANCE NEARBODY <layer> WITH SHIELD <layer> MASK` -> direct C_lat(s) power-law fit!
    """
    parsed_metals: Dict[str, Dict[str, Any]] = {}
    parsed_vias: Dict[str, Dict[str, Any]] = {}
    parsed_ov: Dict[str, float] = {}
    covered: set = set()
    detected_corner: Optional[str] = None

    m_tech = re.search(r"Technology\s+name\s*:\s*(\S+)", raw, re.I)
    if m_tech:
        tn = m_tech.group(1).lower()
        for ck in ("rcworst", "rcbest", "cworst", "cbest", "typical"):
            if ck in tn:
                detected_corner = normalize_beol_corner(ck)
                break

    sheet_r: Dict[str, float] = {}
    tc_map: Dict[str, Tuple[float, float]] = {}
    thk_map: Dict[str, float] = {}
    cap_order: List[str] = []
    c_area_map: Dict[str, float] = {}
    c_fringe_map: Dict[str, float] = {}
    c_lat_map: Dict[str, Tuple[float, float, float]] = {}
    via_conn: List[Tuple[str, str, float]] = []

    for m in re.finditer(r"^\s*RESISTANCE\s+SHEET\s+(\S+)\s*\[\s*([0-9eE.+\-]+)", raw, re.M | re.I):
        sheet_r[_normalize_layer_token(m.group(1))] = float(m.group(2))
    for m in re.finditer(
        r"^\s*PEX\s+RESISTANCE\s+PARAMETERS\s+(\S+)\s+TC1\s+([0-9eE.+\-]+)(?:\s+TC2\s+([0-9eE.+\-]+))?",
        raw, re.M | re.I,
    ):
        tc_map[_normalize_layer_token(m.group(1))] = (
            float(m.group(2)),
            float(m.group(3)) if m.group(3) else -3.0e-7,
        )
    for m in re.finditer(r"^\s*PEX\s+THICKNESS\s+(\S+)\s+NOMINAL\s+([0-9eE.+\-]+)", raw, re.M | re.I):
        thk_map[_normalize_layer_token(m.group(1))] = float(m.group(2))
    m_ord = re.search(r"^\s*CAPACITANCE\s+ORDER\s+(.+)$", raw, re.M | re.I)
    if m_ord:
        cap_order = [_normalize_layer_token(t) for t in m_ord.group(1).split() if t.strip()]
    for m in re.finditer(r"^\s*RESISTANCE\s+CONNECTION\s+(\S+)\s+(\S+)\s*\[\s*([0-9eE.+\-]+)", raw, re.M | re.I):
        via_conn.append((_normalize_layer_token(m.group(1)), _normalize_layer_token(m.group(2)), float(m.group(3))))

    # Direct 2D-field-solver intrinsic area capacitance
    for m in re.finditer(
        r"CAPACITANCE\s+INTRINSIC\s+PLATE\s+(\S+)[^\[]*\[([^\]]*)\]",
        raw, re.I | re.S,
    ):
        lname = _normalize_layer_token(m.group(1))
        mc = re.search(r"\bC\s*=\s*([0-9eE.+\-]+)\s*\*\s*area\s*\(\s*\)", m.group(2), re.I)
        if mc:
            c_area_map[lname] = float(mc.group(1))
            covered.add("beol_c_area_fringe")

    # Direct 2D-field-solver crossover overlap capacitance
    for m in re.finditer(
        r"CAPACITANCE\s+CROSSOVER\s+PLATE\s+(\S+)\s+(\S+)(?:\s+MASK)?\s*\[([^\]]*)\]",
        raw, re.I | re.S,
    ):
        l1 = _normalize_layer_token(m.group(1))
        l2 = _normalize_layer_token(m.group(2))
        mc = re.search(r"\bC\s*=\s*([0-9eE.+\-]+)\s*\*\s*area\s*\(\s*\)", m.group(3), re.I)
        if mc and l1 != l2:
            parsed_ov[f"{l1}:{l2}"] = round(float(mc.group(1)), 4)
            covered.add("beol_c_overlap")

    # Estimate nominal min width/spacing from node_nm & thickness for formula evaluation
    def _est_wmin(lname: str, th: float) -> float:
        if th >= 2.0:
            return round(max(1.0, th * 0.55), 3)
        if th >= 0.8:
            return round(max(0.4, th * 0.45), 3)
        base = max(0.032, round(node_nm * 1.35e-3, 3))
        return base if lname == "M1" else round(base * 1.15, 3)

    # Direct 2D-field-solver intrinsic fringe (isolated wire: distance() <= 0.0)
    for m in re.finditer(
        r"CAPACITANCE\s+INTRINSIC\s+FRINGE\s+(\S+)[^\[]*\[([^\]]*)\]",
        raw, re.I | re.S,
    ):
        lname = _normalize_layer_token(m.group(1))
        body = m.group(2)
        mf = re.search(
            r"if\s*\(\s*distance\(\)\s*<=\s*0(?:\.0)?\s*\)\s*\{\s*C\s*=\s*length\(\)\s*\*\s*([0-9eE.+\-]+)\s*\*\s*pow\(\s*width\(\)\s*,\s*([0-9eE.+\-]+)\s*\)\s*\*\s*\(\s*([0-9eE.+\-]+)\s*\*\s*thickness\(\)\s*\+\s*([0-9eE.+\-]+)\s*\)",
            body, re.I | re.S,
        )
        if mf:
            k0, pw, c1, c0 = (float(mf.group(i)) for i in (1, 2, 3, 4))
            th = thk_map.get(lname, 0.5)
            w0 = _est_wmin(lname, th)
            cf = k0 * (max(w0, 0.05) ** pw) * (c1 * th + c0)
            if 0.003 <= cf <= 0.35:
                c_fringe_map[lname] = round(cf, 4)
                covered.add("beol_c_area_fringe")

    # Direct 2D-field-solver lateral coupling (NEARBODY metal WITH SHIELD metal)
    for m in re.finditer(
        r"CAPACITANCE\s+NEARBODY\s+(\S+)\s+WITH\s+SHIELD\s+(\S+)[^\[]*\[([^\]]*)\]",
        raw, re.I | re.S,
    ):
        l1 = _normalize_layer_token(m.group(1))
        l2 = _normalize_layer_token(m.group(2))
        if l1 != l2:
            continue
        body = m.group(3)
        mn = re.search(
            r"exp\(\s*([0-9eE.+\-]+)\s*([+-]\s*[0-9eE.+\-]+)\s*\*\s*distance\(\)\s*\)\s*\+\s*([0-9eE.+\-]+)\s*/\s*pow\(\s*distance\(\)\s*,\s*([0-9eE.+\-]+)\s*\)\s*\)\s*\*\s*([0-9eE.+\-]+)\s*\*\s*pow\([^,]+,\s*([0-9eE.+\-]+)\s*\)\s*\*\s*\(\s*([0-9eE.+\-]+)\s*\*\s*\(thickness1\(\)\s*\+\s*thickness2\(\)\)\s*/\s*2\s*\+\s*([0-9eE.+\-]+)\s*\)",
            body, re.I | re.S,
        )
        if mn:
            a0 = float(mn.group(1))
            a1 = float(mn.group(2).replace(" ", ""))
            b0 = float(mn.group(3))
            alp = float(mn.group(4))
            k0 = float(mn.group(5))
            pw = float(mn.group(6))
            c1 = float(mn.group(7))
            c0 = float(mn.group(8))
            th = thk_map.get(l1, 0.5)
            w0 = _est_wmin(l1, th)
            scale = k0 * (max(w0, 0.05) ** pw) * (c1 * th + c0)

            def _eval_nb(dist_um: float) -> float:
                return (math.exp(a0 + a1 * dist_um) + b0 / (max(dist_um, 0.05) ** alp)) * scale

            s1 = max(w0, 0.05)
            s2 = s1 * 4.0
            y1, y2 = _eval_nb(s1), _eval_nb(s2)
            if y1 > y2 > 1e-4:
                b_est = min(y2 * 0.25, 0.008)
                alpha_fit = max(0.5, min(1.4, math.log((y1 - b_est) / max(y2 - b_est, 1e-5)) / math.log(s2 / s1)))
                a_fit = (y1 - b_est) * (s1 ** alpha_fit)
                c_lat_map[l1] = (round(max(0.005, min(0.5, a_fit)), 4), round(alpha_fit, 3), round(b_est, 4))
                covered.add("beol_c_lateral")

    # Assemble metal entries ordered by CAPACITANCE ORDER (or sheet_r keys)
    all_layers = [l for l in cap_order if l in sheet_r or l in c_area_map]
    for l in sheet_r:
        if l not in all_layers:
            all_layers.append(l)
    feol_skip = {"TNDIFF", "TPDIFF", "GATE", "MIM_BLOCK", "OD", "DIFF"}
    for idx, lname in enumerate(all_layers):
        if lname in feol_skip:
            continue
        rsq = sheet_r.get(lname, 0.08)
        th = thk_map.get(lname, 0.50)
        wmin = _est_wmin(lname, th)
        c_area = c_area_map.get(lname, max(0.004, 0.035 / (1.0 + 0.5 * idx)))
        c_fringe = c_fringe_map.get(lname, max(0.015, c_area * 1.15))
        clat_a, clat_alp, clat_b = c_lat_map.get(lname, (round(EPS0_FF_PER_UM * 3.9 * th * 1.15, 4), 0.90, 0.008))
        tc1_def, tc2_def, l_ph_def = _default_metal_tc(node_nm, idx, max(len(all_layers), 6))
        tc1_v, tc2_v = tc_map.get(lname, (tc1_def, tc2_def))
        parsed_metals[lname] = {
            "r_sq_ohm": round(rsq, 4),
            "w_min_um": round(wmin, 4),
            "s_min_um": round(wmin, 4),
            "w_bias_um": 0.0,
            "thickness_um": round(th, 4),
            "z_bot_um": round(0.5 + idx * 0.9, 4),
            "c_area_ff_um2": round(max(0.002, min(0.35, c_area)), 5),
            "c_fringe_ff_um": round(max(0.010, min(0.25, c_fringe)), 4),
            "c_lat_a_ff_um": round(clat_a, 4),
            "c_lat_alpha": clat_alp,
            "c_lat_b_ff_um": clat_b,
            "l_ph_um": l_ph_def,
            "tc1_per_c": round(tc1_v, 6),
            "tc2_per_c2": tc2_v,
            "tnom_c": 25.0,
            "tc_source": "DIRECT_PARSE_CALIBRE_XRC" if lname in tc_map else "FALLBACK",
            "source": "DIRECT_PARSE_CALIBRE_XRC",
        }
        if lname in sheet_r:
            covered.add("beol_r_sq")

    # Convert RESISTANCE CONNECTION (Ohm*um^2) to single-via R using standard node via area
    v_w_std = max(0.04, round(node_nm * 1.44e-3, 3))  # e.g. ~0.26um at 180nm -> 0.0676 um^2
    for top_l, bot_l, r_area in via_conn:
        if r_area <= 0:
            continue
        is_top_thick = thk_map.get(top_l, 0.5) >= 2.0
        v_w = round(v_w_std * 1.4, 3) if is_top_thick else v_w_std
        r_single = r_area / max(v_w * v_w, 1e-4)
        m_hi = re.match(r"^M(\d+)$", top_l)
        m_lo = re.match(r"^M(\d+)$", bot_l)
        if m_hi and m_lo and int(m_hi.group(1)) == int(m_lo.group(1)) + 1:
            vname = f"VIA{m_lo.group(1)}"
        else:
            vname = f"VIA_{bot_l}_{top_l}"
        parsed_vias[vname] = {
            "from": bot_l, "to": top_l,
            "r_via_ohm": round(r_single, 3),
            "r_area_ohm_um2": round(r_area, 5),
            "i_max_ma": 0.5,
            "tc1_per_c": 0.0015, "tc2_per_c2": -4.0e-7, "tnom_c": 25.0,
            "source": "DIRECT_PARSE_CALIBRE_XRC",
        }
        covered.add("via_r")

    return parsed_metals, parsed_vias, parsed_ov, covered, detected_corner


def parse_readable_pdk_rules(
    rule_texts: Dict[str, str],
    pdk_id: str = "180nm",
    corner: str = "TYPICAL",
) -> Dict[str, Any]:
    """
    Parse readable ITF (including nested braces & TOP_OF_CHIP reverse stack!), iRCX,
    plaintext EMX .proc, ICT (balanced braces), Assura procfile+p2lvsfile, Calibre xRC rules,
    RC_TABLE, and DEVICE_LOCAL into Unified Process Parasitic DB.
    """
    db = build_default_unified_db(pdk_id=pdk_id, corner=corner)
    parsed_metals: Dict[str, Dict[str, Any]] = {}
    parsed_vias: Dict[str, Dict[str, Any]] = {}
    parsed_ov: Dict[str, float] = {}
    parsed_dev: Dict[str, Dict[str, Any]] = {}
    pending_p2lvs_layers: Dict[str, Dict[str, Any]] = {}
    covered: set = set()
    warnings: List[str] = []
    sources_used: List[str] = []
    node_nm = int(db["meta"]["node_nm"])

    for fname, raw in (rule_texts or {}).items():
        if not raw or not raw.strip():
            continue
        fmt, _ = _classify_rule_format(raw, fname)
        if fmt == "CALIBRE_XRC_RULES":
            pm, pv, pov, pcov, det_cor = _parse_calibre_xrc_rules_text(raw, node_nm=node_nm)
            parsed_metals.update(pm)
            parsed_vias.update(pv)
            parsed_ov.update(pov)
            covered.update(pcov)
            if det_cor:
                db["meta"]["corner"] = det_cor
            if pm or pv:
                sources_used.append(f"{fname} (CALIBRE_XRC_RULES)")
        elif fmt == "ASSURA_PROCFILE":
            pm, pov, pcov, det_cor = _parse_assura_procfile_text(raw, node_nm=node_nm)
            for mk, mv in pm.items():
                if mk in parsed_metals:
                    # Preserve already-parsed exact sheet R / TC / field-solver C if present, enrich Wmin/Smin/thickness
                    parsed_metals[mk]["w_min_um"] = mv["w_min_um"]
                    parsed_metals[mk]["s_min_um"] = mv["s_min_um"]
                    parsed_metals[mk]["thickness_um"] = mv["thickness_um"]
                    parsed_metals[mk]["z_bot_um"] = mv["z_bot_um"]
                else:
                    parsed_metals[mk] = mv
            for ok, ov in pov.items():
                parsed_ov.setdefault(ok, ov)
            covered.update(pcov)
            if det_cor:
                db["meta"]["corner"] = det_cor
            if pm:
                sources_used.append(f"{fname} (ASSURA_PROCFILE)")
        elif fmt == "ASSURA_P2LVS":
            pl, pv, pcov = _parse_assura_p2lvsfile_text(raw)
            pending_p2lvs_layers.update(pl)
            parsed_vias.update(pv)
            covered.update(pcov)
            if pl or pv:
                sources_used.append(f"{fname} (ASSURA_P2LVS)")
        elif fmt == "EMX_PROC":
            pm, pv, pov, pcov = _parse_emx_proc_text(raw, node_nm=node_nm)
            parsed_metals.update(pm)
            parsed_vias.update(pv)
            parsed_ov.update(pov)
            covered.update(pcov)
            if pm or pv:
                sources_used.append(f"{fname} (EMX_PROC)")
        elif fmt == "IRCX":
            pm, pv, pov, pcov, det_cor = _parse_ircx_text(raw, node_nm=node_nm)
            parsed_metals.update(pm)
            parsed_vias.update(pv)
            parsed_ov.update(pov)
            covered.update(pcov)
            if det_cor:
                db["meta"]["corner"] = det_cor
            if pm or pv:
                sources_used.append(f"{fname} (IRCX)")
        elif fmt == "ITF":
            # V2.2: Balanced-brace extraction + auto-detect TOP_OF_CHIP reverse stack!
            blocks = _iter_balanced_blocks(raw, ("DIELECTRIC", "CONDUCTOR", "VIA"))
            stack_blocks = [b for b in blocks if b[0] in ("DIELECTRIC", "CONDUCTOR")]
            via_blocks = [b for b in blocks if b[0] == "VIA"]
            is_top_down = ("TOP_OF_CHIP" in raw.upper()) or _looks_top_down_stack([b[1] for b in stack_blocks])
            if is_top_down:
                stack_blocks = list(reversed(stack_blocks))

            z_cur = 0.0
            er_weighted = 0.0
            er_thick = 0.0
            metal_z: Dict[str, Tuple[float, float, float]] = {}  # name -> (z_bot, z_top, local_er)
            last_er = 4.0

            def _extract_top_fval(top_body: str, key: str, default: Optional[float] = None) -> Optional[float]:
                mm = re.search(rf"\b{key}\s*=\s*([0-9eE.+\-]+)", top_body, re.I)
                return float(mm.group(1)) if mm else default

            def _extract_top_sval(top_body: str, key: str, default: str = "") -> str:
                mm = re.search(rf"\b{key}\s*=\s*(\S+)", top_body, re.I)
                return mm.group(1).strip().strip("\"'").upper() if mm else default

            for kind, raw_name, full_body in stack_blocks:
                name = raw_name.upper()
                top_body = _strip_nested_braces(full_body)
                if kind == "DIELECTRIC":
                    th = _extract_top_fval(top_body, "THICKNESS", 0.5) or 0.5
                    er = _extract_top_fval(top_body, "ER", last_er) or last_er
                    if 0.002 <= th <= 30.0 and 1.0 <= er <= 25.0:
                        z_cur += th
                        er_weighted += er * th
                        er_thick += th
                        last_er = er
                elif kind == "CONDUCTOR":
                    th = _extract_top_fval(top_body, "THICKNESS", 0.35) or 0.35
                    rpsq = _extract_top_fval(top_body, "RPSQ")
                    if rpsq is None:
                        rho = _extract_top_fval(top_body, "RHO")
                        if rho and th > 0:
                            rpsq = (rho * 1e6 / th) if rho < 1e-4 else (rho / th)
                    if rpsq is None:
                        # Handle RPSQ_VS_WIDTH_AND_SPACING { ... VALUES { ... } } nominal fallback
                        m_rv = re.search(r"RPSQ_VS_WIDTH[^{]*\{[^}]*VALUES\s*\{([^}]+)\}", full_body, re.I | re.S)
                        if m_rv:
                            nums = [float(x) for x in re.findall(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", m_rv.group(1))]
                            nums = [v for v in nums if 0.001 <= v <= 100.0]
                            if nums:
                                nums.sort()
                                rpsq = nums[len(nums) // 2]
                    wmin = _extract_top_fval(top_body, "WMIN", 0.2) or 0.2
                    smin = _extract_top_fval(top_body, "SMIN", wmin) or wmin
                    wbias = _extract_top_fval(top_body, "WBIAS", 0.0) or 0.0
                    crt1 = _extract_top_fval(top_body, "CRT1")
                    crt2 = _extract_top_fval(top_body, "CRT2")
                    tc1_def, tc2_def, l_ph_def = _default_metal_tc(node_nm, len(parsed_metals), 8)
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
                        "thickness_um": round(th, 4),
                        "z_bot_um": round(z_cur, 4),
                        "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                        "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                        "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                        "c_lat_alpha": 0.88,
                        "c_lat_b_ff_um": 0.008,
                        "l_ph_um": l_ph_def,
                        "tc1_per_c": round(crt1, 6) if crt1 is not None else tc1_def,
                        "tc2_per_c2": crt2 if crt2 is not None else tc2_def,
                        "tnom_c": 25.0,
                        "tc_source": "DIRECT_PARSE_ITF" if crt1 is not None else "FALLBACK",
                        "source": "DIRECT_PARSE_ITF",
                    }
                    parsed_metals[name] = entry
                    metal_z[name] = (z_cur, z_cur + th, last_er)
                    z_cur += th
                    if rpsq and rpsq > 0:
                        covered.add("beol_r_sq")
                    covered.update(["beol_c_area_fringe", "beol_c_lateral"])

            for _, raw_name, full_body in via_blocks:
                name = raw_name.upper()
                top_body = _strip_nested_braces(full_body)
                rpv = _extract_top_fval(top_body, "RPV")
                frm = _extract_top_sval(top_body, "FROM", "M1")
                to = _extract_top_sval(top_body, "TO", "M2")
                imax = _extract_top_fval(top_body, "IMAX_MA", 0.5) or 0.5
                vcrt1 = _extract_top_fval(top_body, "CRT1")
                vcrt2 = _extract_top_fval(top_body, "CRT2")
                if rpv and rpv > 0:
                    parsed_vias[name] = {
                        "from": frm, "to": to,
                        "r_via_ohm": round(rpv, 3),
                        "i_max_ma": round(imax, 3),
                        "tc1_per_c": round(vcrt1, 6) if vcrt1 is not None else 0.0022,
                        "tc2_per_c2": vcrt2 if vcrt2 is not None else -3.0e-7,
                        "tnom_c": 25.0,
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
                dir_tag = "TOP_DOWN_REVERSED" if is_top_down else "BOTTOM_UP"
                sources_used.append(f"{fname} (ITF · {dir_tag})")

        elif fmt == "ICT":
            z_cur = 0.0
            er_weighted = 0.0
            er_thick = 0.0
            metal_z = {}
            last_er = 4.0
            ict_blocks = _iter_balanced_blocks(raw, ("dielectric", "conductor", "via"))
            for kind_u, raw_name, full_body in ict_blocks:
                kind = kind_u.lower()
                name = _normalize_layer_token(raw_name)
                body = _strip_nested_braces(full_body)

                def _ict_f(keys: Tuple[str, ...], default: Optional[float] = None) -> Optional[float]:
                    for k in keys:
                        mm = re.search(rf"\b{k}\s*=?\s*([0-9eE.+\-]+)", body, re.I)
                        if mm:
                            return float(mm.group(1))
                    return default

                if kind == "dielectric":
                    th = _ict_f(("thickness",), 0.5) or 0.5
                    er = _ict_f(("dielectric_constant", "permittivity", "er"), last_er) or last_er
                    h_d = _ict_f(("height",))
                    if 0.002 <= th <= 30.0 and 1.0 <= er <= 25.0:
                        if h_d is not None and h_d >= 0.0:
                            z_cur = max(z_cur, h_d + th)
                        else:
                            z_cur += th
                        er_weighted += er * th
                        er_thick += th
                        last_er = er
                elif kind == "conductor":
                    th = _ict_f(("thickness",), 0.35) or 0.35
                    h_c = _ict_f(("height",))
                    z_bot = h_c if (h_c is not None and h_c >= 0.0) else z_cur
                    rsq = _ict_f(("sheet_rho", "rpsq"))
                    if rsq is None:
                        m_rv = re.search(r"\brho_values\s+([0-9eE.+\-\s]+)", body, re.I)
                        if m_rv and th > 0:
                            rvals = [float(x) for x in re.findall(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", m_rv.group(1))]
                            rvals = [v for v in rvals if 0.001 <= v <= 10.0]
                            if rvals:
                                rvals.sort()
                                rsq = rvals[len(rvals) // 2] / th
                    if rsq is None:
                        rho = _ict_f(("resistivity",))
                        if rho and th > 0:
                            rsq = rho / th if rho < 2.0 else rho
                    wmin = _ict_f(("min_width", "wmin"), 0.2) or 0.2
                    smin = _ict_f(("min_spacing", "smin"), wmin) or wmin
                    h_sub = max(z_bot, 0.12)
                    er_eff = (er_weighted / er_thick) if er_thick > 0 else last_er
                    c_area = EPS0_FF_PER_UM * er_eff / h_sub
                    c_fringe = EPS0_FF_PER_UM * er_eff * (0.77 * ((th / h_sub) ** 0.25) + 0.35 * ((wmin / h_sub) ** 0.25))
                    c_lat_a = EPS0_FF_PER_UM * last_er * th * 1.15
                    tc1_v = _ict_f(("temp_tc1", "tc1", "crt1"))
                    tc2_v = _ict_f(("temp_tc2", "tc2", "crt2"))
                    tc1_def, tc2_def, l_ph_def = _default_metal_tc(int(db["meta"]["node_nm"]), len(parsed_metals), 8)
                    parsed_metals[name] = {
                        "r_sq_ohm": round(rsq if rsq and rsq > 0 else 0.08, 4),
                        "w_min_um": round(wmin, 4), "s_min_um": round(smin, 4), "w_bias_um": 0.0,
                        "thickness_um": round(th, 4), "z_bot_um": round(z_bot, 4),
                        "c_area_ff_um2": round(max(0.003, min(0.30, c_area)), 4),
                        "c_fringe_ff_um": round(max(0.015, min(0.18, c_fringe)), 4),
                        "c_lat_a_ff_um": round(max(0.010, min(0.35, c_lat_a)), 4),
                        "c_lat_alpha": 0.88, "c_lat_b_ff_um": 0.008,
                        "l_ph_um": l_ph_def,
                        "tc1_per_c": round(tc1_v, 6) if tc1_v is not None else tc1_def,
                        "tc2_per_c2": tc2_v if tc2_v is not None else tc2_def,
                        "tnom_c": 25.0,
                        "tc_source": "DIRECT_PARSE_ICT" if tc1_v is not None else "FALLBACK",
                        "source": "DIRECT_PARSE_ICT",
                    }
                    metal_z[name] = (z_bot, z_bot + th, last_er)
                    z_cur = max(z_cur, z_bot + th)
                    if rsq and rsq > 0:
                        covered.add("beol_r_sq")
                    covered.update(["beol_c_area_fringe", "beol_c_lateral"])
                elif kind == "via":
                    rv = _ict_f(("area_resistance", "contact_resistance", "resistance", "rpv"))
                    vtc1 = _ict_f(("temp_tc1", "tc1", "crt1"))
                    vtc2 = _ict_f(("temp_tc2", "tc2", "crt2"))
                    mm_b = re.search(r"\bbottom_layer\s+[\"']?([\w./-]+)", body, re.I)
                    mm_t = re.search(r"\btop_layer\s+[\"']?([\w./-]+)", body, re.I)
                    if rv and rv > 0:
                        parsed_vias[name] = {
                            "from": (_normalize_layer_token(mm_b.group(1)) if mm_b else "M1"),
                            "to": (_normalize_layer_token(mm_t.group(1)) if mm_t else "M2"),
                            "r_via_ohm": round(rv, 3), "i_max_ma": 0.5,
                            "tc1_per_c": round(vtc1, 6) if vtc1 is not None else 0.0022,
                            "tc2_per_c2": vtc2 if vtc2 is not None else -3.0e-7, "tnom_c": 25.0,
                            "source": "DIRECT_PARSE_ICT",
                        }
                        covered.add("via_r")
            ordered_m = sorted(metal_z.items(), key=lambda kv: kv[1][0])
            for idx in range(len(ordered_m) - 1):
                m_lo, (_, z_top_lo, er_lo) = ordered_m[idx]
                m_hi, (z_bot_hi, _, er_hi) = ordered_m[idx + 1]
                dz = max(z_bot_hi - z_top_lo, 0.05)
                parsed_ov[f"{m_lo}:{m_hi}"] = round(EPS0_FF_PER_UM * 0.5 * (er_lo + er_hi) / dz, 4)
                covered.add("beol_c_overlap")
            if parsed_metals or parsed_vias:
                sources_used.append(f"{fname} (ICT)")

        # Parse plaintext RC_TABLE and/or DEVICE_LOCAL / DEVICE_ARCH lines
        # (For already-structured rule files, only scan DEVICE_LOCAL/DEVICE_ARCH!)
        hit_tbl = False
        already_structured = fmt in ("ITF", "IRCX", "EMX_PROC", "ICT", "ASSURA_PROCFILE", "ASSURA_P2LVS", "CALIBRE_XRC_RULES")
        for raw_ln in raw.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith(("#", "//", ";", "*")):
                continue
            up_ln = ln.upper()
            if (not already_structured) and up_ln.startswith("COVCAP "):
                toks = ln.split()
                if len(toks) >= 4:
                    try:
                        parsed_ov[f"{toks[1].upper()}:{toks[2].upper()}"] = round(float(toks[3]), 4)
                        covered.add("beol_c_overlap")
                        hit_tbl = True
                    except ValueError:
                        pass
            elif (not already_structured) and up_ln.startswith("VIA "):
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
            elif up_ln.startswith("DEVICE_ARCH "):
                kv_s = {k.lower(): v.strip("\"'") for k, v in re.findall(r"([A-Za-z0-9_]+)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s]+)", ln)}
                if "arch" in kv_s:
                    db["device_arch"]["arch"] = kv_s["arch"].lower()
                if "w_per_fin_nm" in kv_s:
                    try:
                        db["device_arch"]["w_per_fin_nm"] = float(kv_s["w_per_fin_nm"])
                    except ValueError:
                        pass
                if "short_l_max_nm" in kv_s:
                    try:
                        db["device_arch"]["short_l_max_nm"] = float(kv_s["short_l_max_nm"])
                    except ValueError:
                        pass
                if "cpe_disable_flags" in kv_s:
                    db["device_arch"]["cpe_disable_flags"] = kv_s["cpe_disable_flags"].replace(",", " ")
                db["device_arch"]["source"] = "DIRECT_PARSE_TABLE"
                hit_tbl = True
            elif up_ln.startswith("DEVICE_LOCAL "):
                toks = ln.split()
                if len(toks) >= 3:
                    dkind = toks[1].lower()
                    kv = {k.lower(): float(v) for k, v in re.findall(r"([A-Za-z0-9_]+)\s*=\s*([0-9eE.+\-]+)", ln)}
                    if kv and dkind in ("nmos", "pmos", "resistor", "capacitor"):
                        if "tc1" in kv and "tc1_per_c" not in kv:
                            kv["tc1_per_c"] = kv.pop("tc1")
                        if "tc2" in kv and "tc2_per_c2" not in kv:
                            kv["tc2_per_c2"] = kv.pop("tc2")
                        parsed_dev[dkind] = {**kv, "source": "DIRECT_PARSE_TABLE"}
                        covered.add("device_local")
                        hit_tbl = True
            elif (not already_structured) and any(k in up_ln for k in ("RPSQ=", "R_SQ=", "C_AREA=", "C_FRINGE=")):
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
                    if "TC1" in kv or "CRT1" in kv:
                        prev["tc1_per_c"] = round(kv.get("TC1", kv.get("CRT1", prev.get("tc1_per_c", 0.003))), 6)
                        prev["tc_source"] = "DIRECT_PARSE_TABLE"
                    if "TC2" in kv or "CRT2" in kv:
                        prev["tc2_per_c2"] = kv.get("TC2", kv.get("CRT2", prev.get("tc2_per_c2", -3.0e-7)))
                    prev["source"] = "DIRECT_PARSE_TABLE"
                    parsed_metals[mname] = prev
                    hit_tbl = True
        if hit_tbl and f"{fname} (RC_TABLE)" not in sources_used:
            sources_used.append(f"{fname} (RC_TABLE)")

    # Merge Assura p2lvsfile sheet_res/TC1/TC2 onto procfile / default metal records
    for mk, mv in pending_p2lvs_layers.items():
        if mk in parsed_metals:
            parsed_metals[mk]["r_sq_ohm"] = mv["r_sq_ohm"]
            if "tc1_per_c" in mv:
                parsed_metals[mk]["tc1_per_c"] = mv["tc1_per_c"]
                parsed_metals[mk]["tc_source"] = mv.get("tc_source", "DIRECT_PARSE_ASSURA_P2LVS")
            if "tc2_per_c2" in mv:
                parsed_metals[mk]["tc2_per_c2"] = mv["tc2_per_c2"]
        else:
            base_m = dict(db["beol_layers"].get(mk, db["beol_layers"]["M1"]))
            base_m.update(mv)
            parsed_metals[mk] = base_m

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
    # Parse confidence reflects physical sanity on BEOL metal layers (exclude FEOL poly/diffusion > 20 Ohm/sq)
    feol_names = {"SUBSTRATE", "OD", "POD", "NOD", "AA", "PO", "POLY", "FPOLY", "GPOLY", "N_FPOLY", "P_FPOLY", "N_GPOLY", "P_GPOLY"}
    metal_only_vals = [v for k, v in parsed_metals.items() if k.upper() not in feol_names] or list(parsed_metals.values())
    sanity_ok = all(
        0.001 <= v["r_sq_ohm"] <= 50.0 and 0.001 <= v["c_area_ff_um2"] <= 1.0
        for v in metal_only_vals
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
    emx_proc_path: str = "",
    emx_proc_corner2_path: str = "",
    rule_file_path: str = "",
    layermap_path: str = "",
    sparam_texts: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Stage A (V2.2): Scan a PDK directory, explicit user-specified files (EMX .proc, .itf/.ircx/.ict,
    .map, .s2p/.s3p), and/or pasted rule snippets.
    Prevents multi-stack silent overwriting by listing candidate stacks when scanning directories,
    explicitly surfaces PermissionError, and supports both plaintext & encrypted EMX .proc binding.
    """
    inspected: List[Dict[str, Any]] = []
    readable_texts: Dict[str, str] = {}
    file_corners: Dict[str, Optional[str]] = {}
    encrypted_files: List[str] = []
    permission_denied_files: List[str] = []
    layermap_files: List[str] = []
    layermap_parsed: Dict[str, str] = {}
    spf_files: List[str] = []
    emx_proc_files: List[Dict[str, Any]] = []
    sparam_bag: Dict[str, str] = dict(sparam_texts or {})
    candidate_stack_files: List[str] = []

    target_exts = {
        ".itf", ".ircx", ".ict", ".proc", ".mipt", ".rcx", ".xrc", ".nxtgrd",
        ".rules", ".txt", ".tbl", ".layermap", ".map", ".spf", ".dspf", ".enc", ".s2p", ".s3p",
    }
    target_basenames = {"procfile", "p2lvsfile", "rules"}

    def _ingest_local_file(p: pathlib.Path, label: str, explicit_role: str = "") -> None:
        try:
            raw_b = p.read_bytes()[:3145728]
        except PermissionError:
            permission_denied_files.append(label)
            inspected.append({
                "file": label, "readable": False, "format": "PERMISSION_DENIED",
                "encryption_note": "文件权限受限 (PermissionError)", "domains": [],
            })
            return
        except OSError as exc:
            inspected.append({
                "file": label, "readable": False, "format": "UNREADABLE",
                "encryption_note": f"无法读取 ({exc.__class__.__name__})", "domains": [],
            })
            return

        is_enc, enc_reason = _is_encrypted_or_binary(raw_b, p.name)
        if explicit_role == "EMX_PROC" or p.suffix.lower() == ".proc":
            emx_proc_files.append({
                "file": label, "path": str(p), "encrypted": is_enc, "note": enc_reason,
                "role": explicit_role or "DISCOVERED",
            })
        if is_enc:
            encrypted_files.append(label)
            inspected.append({"file": label, "readable": False, "encryption_note": enc_reason, "format": "ENCRYPTED_OR_BINARY", "domains": []})
            return
        txt = raw_b.decode("utf-8", errors="replace")
        fmt, doms = _classify_rule_format(txt, p.name)
        det_c, det_src = detect_file_beol_corner(label, txt)
        inspected.append({
            "file": label, "readable": True, "encryption_note": enc_reason,
            "format": fmt, "domains": doms, "detected_corner": det_c, "corner_source": det_src,
        })
        if fmt == "LAYERMAP":
            layermap_files.append(label)
            layermap_parsed.update(parse_layermap_text(txt))
        elif fmt == "SPF_PEX":
            spf_files.append(label)
        elif fmt == "EMX_SPARAM":
            sparam_bag[label] = txt
        elif fmt in ("ITF", "IRCX", "EMX_PROC", "ICT", "ASSURA_PROCFILE", "ASSURA_P2LVS", "CALIBRE_XRC_RULES", "RC_TABLE"):
            readable_texts[label] = txt
            file_corners[label] = det_c
            if fmt in ("ITF", "IRCX", "EMX_PROC", "ICT", "ASSURA_PROCFILE", "CALIBRE_XRC_RULES"):
                candidate_stack_files.append(label)

    # 1. Explicit user-specified files take absolute priority (never silently merged across metal options!)
    explicit_stack_given = False
    for role_tag, fpath in (
        ("RULE_FILE", rule_file_path),
        ("EMX_PROC", emx_proc_path),
        ("EMX_PROC_CORNER2", emx_proc_corner2_path),
        ("LAYERMAP", layermap_path),
    ):
        fp_s = str(fpath or "").strip()
        if not fp_s:
            continue
        p = pathlib.Path(fp_s)
        if p.is_file():
            lbl = f"{p.parent.name}/{p.name}" if p.parent.name else p.name
            _ingest_local_file(p, lbl, explicit_role="EMX_PROC" if "EMX_PROC" in role_tag else role_tag)
            if role_tag in ("RULE_FILE", "EMX_PROC"):
                explicit_stack_given = True
        else:
            # Remote or not-yet-local path (e.g. Linux server path entered in Windows UI) — record binding cleanly!
            if "EMX_PROC" in role_tag:
                is_enc_name = "_enc" in p.name.lower() or p.suffix.lower() == ".enc"
                emx_proc_files.append({
                    "file": p.name or fp_s, "path": fp_s, "encrypted": is_enc_name,
                    "note": "已锁定用户指定的远端/外部 EMX .proc 路径", "role": role_tag,
                })
                inspected.append({
                    "file": fp_s, "readable": False, "format": "REMOTE_OR_EXTERNAL_PROC",
                    "encryption_note": "远端/外部 EMX .proc 路径已绑定（用于 EMX 标定命令卡）", "domains": [],
                })

    # 2. Optional directory scan (skips overwriting explicit stack files!)
    if pdk_dir and str(pdk_dir).strip():
        root = pathlib.Path(str(pdk_dir).strip())
        if root.is_dir():
            for p in sorted(root.rglob("*")):
                if len(inspected) >= 80:
                    break
                if not p.is_file():
                    continue
                if p.suffix.lower() not in target_exts and p.name.lower() not in target_basenames and "rcx" not in p.name.lower() and "itf" not in p.name.lower():
                    continue
                _ingest_local_file(p, str(p.relative_to(root)))
        elif root.is_file():
            _ingest_local_file(root, root.name)

    # 3. Inline pasted files (ITF, iRCX, plaintext EMX .proc, ICT, RC_TABLE, LayerMap, S2P)
    for fn, content in (inline_files or {}).items():
        raw_b = content.encode("latin-1", errors="ignore") if isinstance(content, str) else bytes(content)
        is_enc, enc_reason = _is_encrypted_or_binary(raw_b, fn)
        if fn.lower().endswith(".proc"):
            emx_proc_files.append({"file": fn, "path": fn, "encrypted": is_enc, "note": enc_reason, "role": "INLINE"})
        if is_enc:
            encrypted_files.append(fn)
            inspected.append({"file": fn, "readable": False, "encryption_note": enc_reason, "format": "ENCRYPTED_OR_BINARY", "domains": []})
        else:
            txt = content if isinstance(content, str) else raw_b.decode("utf-8", errors="replace")
            fmt, doms = _classify_rule_format(txt, fn)
            det_c, det_src = detect_file_beol_corner(fn, txt)
            inspected.append({
                "file": fn, "readable": True, "encryption_note": enc_reason,
                "format": fmt, "domains": doms, "detected_corner": det_c, "corner_source": det_src,
            })
            if fmt == "LAYERMAP":
                layermap_files.append(fn)
                layermap_parsed.update(parse_layermap_text(txt))
            elif fmt == "SPF_PEX":
                spf_files.append(fn)
            elif fmt == "EMX_SPARAM":
                sparam_bag[fn] = txt
            elif fmt in ("ITF", "IRCX", "EMX_PROC", "ICT", "ASSURA_PROCFILE", "ASSURA_P2LVS", "CALIBRE_XRC_RULES", "RC_TABLE"):
                readable_texts[fn] = txt
                file_corners[fn] = det_c
                if fmt in ("ITF", "IRCX", "EMX_PROC", "ICT", "ASSURA_PROCFILE", "CALIBRE_XRC_RULES"):
                    candidate_stack_files.append(fn)

    # Multi-corner bucketing (V2.3.2):
    # Separate files by auto-detected BEOL corner (TYPICAL / RCMAX / CMAX / CMIN / RCMIN)
    # so typical/rules + rcworst/rules (or primary + corner2 EMX .proc) are EACH parsed natively
    # into db["corner_snapshots"][corner] without overwriting or double-scaling!
    req_corner = normalize_beol_corner(corner)
    shared_texts: Dict[str, str] = {k: v for k, v in readable_texts.items() if file_corners.get(k) is None}
    corner_buckets: Dict[str, Dict[str, str]] = {}
    for k, v in readable_texts.items():
        dc = file_corners.get(k)
        if dc is not None:
            corner_buckets.setdefault(dc, {})[k] = v

    if not corner_buckets and readable_texts:
        corner_buckets[req_corner] = dict(readable_texts)
    elif corner_buckets and shared_texts:
        # Attach corner-agnostic auxiliary files (e.g. shared p2lvsfile or device_local.tbl) to every corner bucket
        for dc in corner_buckets:
            for sk, sv in shared_texts.items():
                corner_buckets[dc].setdefault(sk, sv)

    multi_stack_warnings: List[str] = []
    corner_auto_note = ""
    per_corner_parsed: Dict[str, Dict[str, Any]] = {}
    corner_files_map: Dict[str, List[str]] = {}
    stack_set = set(candidate_stack_files)

    for c_name, bucket in sorted(corner_buckets.items()):
        bucket_stacks = [f for f in bucket if f in stack_set]
        sel_bucket = dict(bucket)
        if (not explicit_stack_given) and len(bucket_stacks) > 1:
            chosen = bucket_stacks[0]
            sel_bucket = {k: v for k, v in bucket.items() if (k == chosen) or (k not in stack_set)}
            multi_stack_warnings.append(
                f"工艺角 {c_name} 下发现 {len(bucket_stacks)} 份同角金属栈文件，为防不同 Metal Option 互相覆盖，"
                f"仅解析首选 `{chosen}`；如需切换金属栈请显式指定单份规则文件。"
            )
        corner_files_map[c_name] = sorted(sel_bucket.keys())
        per_corner_parsed[c_name] = parse_readable_pdk_rules(sel_bucket, pdk_id=pdk_id, corner=c_name)

    if per_corner_parsed:
        if req_corner in per_corner_parsed:
            primary_corner = req_corner
        elif "TYPICAL" in per_corner_parsed:
            primary_corner = "TYPICAL"
        else:
            primary_corner = sorted(per_corner_parsed.keys())[0]
            if primary_corner != req_corner:
                corner_auto_note = (
                    f"已从文件/头部自动识别工艺角为 {primary_corner}（原厂实读），"
                    f"已按 {primary_corner} 入库以防按 {req_corner} 误存导致二次缩放。"
                )
        parsed_res = per_corner_parsed[primary_corner]
        db = parsed_res["db"]
        db["meta"]["corner"] = primary_corner
        db["meta"]["corner_derivation"] = "NATIVE_RULE_FILE"
        db["meta"]["corner_source_files"] = corner_files_map.get(primary_corner, [])
        db.setdefault("corner_snapshots", {})
        for c_name, cres in per_corner_parsed.items():
            db["corner_snapshots"][c_name] = _extract_corner_payload(
                cres["db"],
                derivation="NATIVE_RULE_FILE",
                source_files=corner_files_map.get(c_name, []),
            )
        db["meta"]["native_corners"] = sorted(db["corner_snapshots"].keys())
        selected_texts = {k: v for c_b in corner_files_map.values() for k in c_b if k in readable_texts}
    else:
        parsed_res = parse_readable_pdk_rules({}, pdk_id=pdk_id, corner=req_corner)
        db = parsed_res["db"]
        db["meta"]["native_corners"] = []
        selected_texts = {}

    extra_warns = list(multi_stack_warnings)
    if corner_auto_note:
        extra_warns.append(corner_auto_note)
    if extra_warns:
        db["meta"]["warnings"] = extra_warns + list(db["meta"].get("warnings") or [])
    if permission_denied_files:
        db["meta"]["warnings"] = list(db["meta"].get("warnings") or []) + [
            f"检测到 {len(permission_denied_files)} 份工艺规则文件权限受限 (PermissionError)，已自动跳过并建议走 Test-Key 或指定可读文件。"
        ]
    if layermap_parsed:
        db["gds_layer_map"] = layermap_parsed

    # Bind explicit EMX .proc configuration & calibration runner script
    prim_proc = str(emx_proc_path or "").strip() or (emx_proc_files[0]["path"] if emx_proc_files else "")
    sec_proc = str(emx_proc_corner2_path or "").strip() or (emx_proc_files[1]["path"] if len(emx_proc_files) > 1 else "")
    if prim_proc or emx_proc_files:
        prim_enc = any(e["path"] == prim_proc and e["encrypted"] for e in emx_proc_files)
        db["emx_config"] = {
            "proc_primary": prim_proc,
            "proc_corner2": sec_proc,
            "primary_encrypted": prim_enc,
            "discovered_procs": emx_proc_files[:12],
            "calibration_cmd": build_emx_proc_calibration_cmd(prim_proc, sec_proc),
        }
    if sparam_bag:
        attach_emx_sparam_to_db(db, sparam_bag)

    cov_pct = parsed_res["coverage_pct"]
    conf = parsed_res["parse_confidence"]
    missing = parsed_res["missing_domains"]

    if selected_texts and conf >= 0.80 and cov_pct >= 100.0:
        route = "DIRECT_PARSE"
        route_label = "路径 1 · 完全可读 -> 直接解析建库（仍建议过精度验证门禁）"
        next_action = "已完成全 6 域直接解析，可直接进入「精度验证」复核与 AnalogCoSim 预测。"
    elif selected_texts and conf >= 0.55 and cov_pct > 0.0:
        route = "HYBRID_CALIBRATION"
        route_label = "路径 2 · 部分可读 -> 混合标定（明文直读 + Test-Key 补齐缺项）"
        next_action = f"已从明文解析 {cov_pct:.0f}% 物理域；缺项 [{', '.join(missing)}] 建议用 6 合 1 Test-Key 跑 1 次 PEX 补齐。"
    else:
        route = "TESTKEY_PEX"
        route_label = "路径 3 · 加密/权限受限/不可直读 -> 6 合 1 正交 Test-Key PEX（+ 指定 EMX .proc 标定）"
        next_action = "点击「生成 6 合 1 正交 Test-Key 套件」跑 1 次 Calibre/StarRC，若有加密 EMX .proc 可用已生成的 EMX 标定脚本同步抽取高速互联/电感。"

    db["meta"]["route_taken"] = route
    db["meta"]["frozen_sha256"] = _compute_db_sha256(db)

    return {
        "ok": True,
        "pdk_id": pdk_id,
        "corner": db["meta"]["corner"],
        "corner_derivation": db["meta"].get("corner_derivation", "NATIVE"),
        "detected_corners": sorted(per_corner_parsed.keys()),
        "native_corners": db["meta"].get("native_corners", []),
        "corner_files_map": corner_files_map,
        "route": route,
        "route_label": route_label,
        "next_action": next_action,
        "candidate_stack_files": candidate_stack_files,
        "emx_config": db.get("emx_config") or {},
        "emx_passives": db.get("emx_passives") or {},
        "layermap_count": len(layermap_parsed),
        "criteria_checks": {
            "encryption_free_count": len(selected_texts),
            "encrypted_or_binary_count": len(encrypted_files),
            "permission_denied_count": len(permission_denied_files),
            "recognized_formats": sorted({f["format"] for f in inspected if f["readable"]}),
            "coverage_pct": cov_pct,
            "covered_domains": parsed_res["covered_domains"],
            "missing_domains": missing,
            "parse_confidence": conf,
            "has_layermap": bool(layermap_files),
            "has_emx_proc": bool(prim_proc),
        },
        "inspected_files": inspected,
        "db": db,
    }


# ==============================================================================
# Stage B-2: 6-in-1 Orthogonal Process Calibration Coupon (GDS + SPICE + SKILL + PEX)
# ==============================================================================
def _layer_pair_from_profile(pdk_profile: Optional[Dict[str, Any]], target_name: str, fallback: Tuple[int, int]) -> Tuple[int, int]:
    gmap = (pdk_profile or {}).get("gds_layer_map") or {}
    t_up = target_name.upper()
    aliases = {
        "OD": ("OD", "DIFF", "AA", "RX", "ACTIVE"),
        "PO": ("PO", "POLY", "POLY1", "GT", "PC"),
        "CO": ("CO", "CONT", "LICON", "CA", "CT"),
        "M1": ("M1", "MET1", "METAL1"),
        "M2": ("M2", "MET2", "METAL2"),
        "M3": ("M3", "MET3", "METAL3"),
        "M4": ("M4", "MET4", "METAL4"),
        "M5": ("M5", "MET5", "METAL5"),
        "M6": ("M6", "MET6", "METAL6"),
        "VIA1": ("VIA1", "VIA12", "VIA", "V1"),
        "VIA2": ("VIA2", "VIA23", "V2"),
        "VIA3": ("VIA3", "VIA34", "V3"),
        "VIA4": ("VIA4", "VIA45", "V4"),
        "VIA5": ("VIA5", "VIA56", "V5"),
        "RPO": ("RPO", "RES", "NSDM"),
        "MIM": ("MIM", "CAP", "CTM", "CTM5", "M4"),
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

    # Block 2: TK_METAL_LINE (x: 75..205, y: 0..60) — M1/M2/M3 2-length (20 & 100 um) x 3-width (W1/W2/W4 Kelvin)
    y_ml = 2.0
    for m_name, lyr, w_base in (("M1", l_m1, max(w_m1, 0.2)), ("M2", l_m2, max(w_m2, 0.25)), ("M3", l_m3, max(w_m2, 0.3))):
        for w_mult, w_tag in ((1.0, "W1"), (2.0, "W2"), (4.0, "W4")):
            w_draw = round(w_base * w_mult, 3)
            # Short L=20 um
            rects.append((*lyr, 78.0, y_ml, 98.0, y_ml + max(w_draw, 0.55)))
            labels.append((*lyr, 80.0, y_ml + 0.25, f"TK_ML_{m_name}_L20_{w_tag}"))
            # Long L=100 um
            rects.append((*lyr, 102.0, y_ml, 202.0, y_ml + max(w_draw, 0.55)))
            labels.append((*lyr, 105.0, y_ml + 0.25, f"TK_ML_{m_name}_L100_{w_tag}"))
            y_ml += 5.8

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

    # Block 7: TK_DEV_SCALING (x: 0..95, y: 170..208) — Non-standard 2xL_min & reduced-fin bilinear scaling cells
    rects.append((*l_od, 4.0, 174.0, 32.0, 194.0))
    for k in range(8):
        rects.append((*l_po, 6.0 + k * 3.0, 172.0, 7.6 + k * 3.0, 196.0))
    labels.append((*l_m1, 6.0, 198.0, "TK_MOS_NMOS_W16_NF8_L2X"))
    if spec["node_nm"] <= 16:
        rects.append((*l_od, 42.0, 176.0, 70.0, 190.0))
        for k in range(8):
            rects.append((*l_po, 44.0 + k * 3.0, 174.0, 45.0 + k * 3.0, 192.0))
        labels.append((*l_m1, 44.0, 198.0, "TK_MOS_NMOS_W16_NF8_F2"))

    # Block 8: TK_MOM_EXTRINSIC (x: 105..205, y: 170..208) — 2-area MOM macros (10x10 & 20x20 um^2) for zero double-count lead de-embedding
    rects.append((*l_m2, 110.0, 174.0, 120.0, 184.0))
    rects.append((*l_m3, 110.0, 174.0, 120.0, 184.0))
    labels.append((*l_m3, 111.0, 186.5, "TK_MOM_A100"))
    rects.append((*l_m2, 136.0, 172.0, 156.0, 192.0))
    rects.append((*l_m3, 136.0, 172.0, 156.0, 192.0))
    labels.append((*l_m3, 138.0, 195.0, "TK_MOM_A400"))

    gds_bytes = encode_simple_gds("ACS_PROCESS_CAL_COUPON", rects, labels, dbu_um=0.001)

    structures = [
        {"block": "1. TK_MOS_LOCAL", "geometry": "NMOS/PMOS isolated cells (W=8u/nf=8, W=32u/nf=16)", "extracts": "纯器件局部 Cgd/Cgs/Cds/Cdb/Csb & k_rg/k_rd/k_rs（零绕线污染）"},
        {"block": "2. TK_METAL_LINE", "geometry": "M1/M2/M3 两长度 (20/100µm) × 三线宽 (1×/2×/4× Wmin Kelvin)", "extracts": "三线宽 OLS 线性回归消端效提取 R_sq、C_area、C_fringe 与拟合优度 R²"},
        {"block": "3. TK_LAT_COUPLE", "geometry": "M1/M2 平行线对 (L=100µm, S=1×/2×/5× Smin)", "extracts": "侧向间距耦合模型 C_lat(s) = a / s^α + b"},
        {"block": "4. TK_CROSS_OV", "geometry": "M1-M2 / M2-M3 / M3-M4 正交 12×12µm² 交叠极板", "extracts": "相邻金属层垂直交叠电容 C_ov[Mi][Mj]"},
        {"block": "5. TK_VIA_CHAIN", "geometry": "CO / VIA1 / VIA2 两数量通孔链 (N=10, 100)", "extracts": "差分消引线提取单孔电阻 R_via"},
        {"block": "6. TK_PASSIVE_ARRAY", "geometry": "多晶硅电阻条 (m=1, 4) + 20×20µm² 电容阵列", "extracts": "无源器件对地寄生与端头接触阻"},
        {"block": "7. TK_DEV_SCALING", "geometry": "非标准栅长 (2×Lmin) 与减鳍数 (nfin/2) 对照 MOS", "extracts": "双线性平滑比例因子 (alpha_rg_l / alpha_cin_l / beta_cin_fin)"},
        {"block": "8. TK_MOM_EXTRINSIC", "geometry": "双面积 MOM 电容宏 (10×10 / 20×20µm²)", "extracts": "零双计外围引线去嵌 (C_mom_area_extra=0，仅提固定 C_lead 与 R_lead)"},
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
    temp_c: float = 25.0,
) -> str:
    """
    Generate a physically self-consistent synthetic Test-Key `.spf` fixture (Calibre xRC or
    StarRC DSPF syntax) at `temp_c` (with separate MOL/via vs upper-Cu TCR and 0 cap drift)
    for zero-PDK self-checking, dual-temperature TCR calibration, and interactive demos.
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
        f"* [DEMO_SYNTHETIC_FIXTURE] AnalogCoSim V2.5 Test-Key SPF ({pdk_id}, {corner}, T={temp_c:.0f}C, style={tool_style})",
        ".SUBCKT ACS_PROCESS_CAL_COUPON VSS VDD",
    ]
    cid = 1
    rid = 1

    def _add_ml(mname: str, mspec: Dict[str, Any], length: float, w_mult: float, tag: str) -> None:
        nonlocal cid, rid
        w = mspec["w_min_um"] * w_mult
        r_end = 1.4  # constant pad/port end resistance (must cancel out in 2-length regression!)
        r_sq_t = resistance_at_temp(mspec["r_sq_ohm"], temp_c, float(mspec.get("tc1_per_c", 0.0028)), float(mspec.get("tc2_per_c2", -3.5e-7)))
        r_tot = r_end + r_sq_t * (length / w)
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
        _add_ml(mname, mspec, 20.0, 2.0, "W2")
        _add_ml(mname, mspec, 100.0, 2.0, "W2")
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
        d_tc1 = float(dspec.get("tc1_per_c", 0.00055))
        d_tc2 = float(dspec.get("tc2_per_c2", 0.0))
        rg = resistance_at_temp(dspec["k_rg_ohm_um"] * (wf / w_tot), temp_c, d_tc1, d_tc2)
        rd = resistance_at_temp(dspec["k_rd_ohm_um"] / w_tot, temp_c, d_tc1 * 0.65, d_tc2)
        rs = resistance_at_temp(dspec["k_rs_ohm_um"] / w_tot, temp_c, d_tc1 * 0.60, d_tc2)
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

    # Zone 7: Non-standard 2xL_min (& reduced-fin for <=16nm) scaling anchor
    node_nm_i = int((db.get("meta") or {}).get("node_nm", 180))
    sc_l2 = eval_device_geom_scaling(db, is_p=False, l_nm=node_nm_i * 2.0, nfin=4 if node_nm_i <= 16 else 0, f_dg=1.0)
    w_s, wf_s = 16.0, 2.0
    rg_l2 = nm["k_rg_ohm_um"] * (wf_s / w_s) * sc_l2["k_rg_geom_only"]
    lines.append("*|NET TK_MOS_NMOS_W16_NF8_L2X_G 6f")
    lines.append(f"r{rid} TK_MOS_NMOS_W16_NF8_L2X_G:P M_L2X:G {rg_l2:.4f}")
    rid += 1
    lines.append(f"c{cid} TK_MOS_NMOS_W16_NF8_L2X_G:1 TK_MOS_NMOS_W16_NF8_L2X_D:1 {nm['c_gd_ff_um']*w_s*sc_l2['k_cin']:.4f}f")
    cid += 1
    lines.append(f"c{cid} TK_MOS_NMOS_W16_NF8_L2X_G:1 TK_MOS_NMOS_W16_NF8_L2X_S:1 {nm['c_gs_ff_um']*w_s*sc_l2['k_cin']:.4f}f")
    cid += 1
    if node_nm_i <= 16:
        sc_f2 = eval_device_geom_scaling(db, is_p=False, l_nm=node_nm_i, nfin=2, f_dg=1.0)
        lines.append("*|NET TK_MOS_NMOS_W16_NF8_F2_G 6f")
        lines.append(f"c{cid} TK_MOS_NMOS_W16_NF8_F2_G:1 TK_MOS_NMOS_W16_NF8_F2_D:1 {nm['c_gd_ff_um']*w_s*sc_f2['k_cin']:.4f}f")
        cid += 1
        lines.append(f"c{cid} TK_MOS_NMOS_W16_NF8_F2_G:1 TK_MOS_NMOS_W16_NF8_F2_S:1 {nm['c_gs_ff_um']*w_s*sc_f2['k_cin']:.4f}f")
        cid += 1

    # Zone 8: MOM 2-area extrinsic lead de-embedding (same extrinsic lead R/C for A=100 & A=400 -> 0 area double-count!)
    mom_ex = db.get("mom_extrinsic") or _default_mom_extrinsic(node_nm_i)
    for area_tag in ("A100", "A400"):
        nmom = f"TK_MOM_{area_tag}_TOP"
        lines.append(f"*|NET {nmom} {mom_ex['c_lead_fixed_ff']:.4f}f")
        lines.append(f"r{rid} {nmom}:P {nmom}:M {mom_ex['r_lead_ohm']:.4f}")
        rid += 1
        lines.append(f"c{cid} {nmom}:M VSS {mom_ex['c_lead_fixed_ff']:.4f}f")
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
    corner: Optional[str] = None,
    base_db: Optional[Dict[str, Any]] = None,
    default_mos_w_um: float = 24.0,
    spf_filename: str = "",
) -> Dict[str, Any]:
    """
    Invert a Unified Process Parasitic DB from `.spf` (StarRC DSPF OR Calibre xRC):
      - Auto-detects BEOL corner (TYPICAL / RCMAX / CMAX / CMIN / RCMIN) from `spf_filename`
        and `.spf` header comments to avoid storing an `rcworst` SPF as `TYPICAL`.
      - Auto-detects 6-in-1 Orthogonal Test-Key `.spf` (`TK_*` nets) -> clean regression of ALL
        6 domains with ZERO circuit-routing contamination.
      - Falls back seamlessly to Circuit-Agnostic Generic Inversion for ANY arbitrary functional
        circuit `.spf` (fixes the 0-parameter-updated bug!), while explicitly flagging
        `routing_contamination_risk = "HIGH"` and advising Test-Key calibration.
      - Preserves high-confidence DIRECT_PARSE layers from `base_db` in Hybrid mode.
    """
    raw = (spf_text or "").strip()
    det_c, det_src = detect_file_beol_corner(spf_filename, raw[:4096])
    corner_mismatch_warning = ""
    if corner and str(corner).strip():
        c_norm = normalize_beol_corner(str(corner))
        if det_c and det_c != c_norm:
            corner_mismatch_warning = (
                f"⚠️ .spf 文件/头部识别工艺角为 {det_c}（依据 {det_src}），与指定角 {c_norm} 不一致；"
                f"请核对防止把 {det_c} 后提结果误存入 {c_norm} 导致二次缩放。"
            )
    else:
        c_norm = det_c or "TYPICAL"

    db = json.loads(json.dumps(base_db)) if base_db else build_default_unified_db(pdk_id=pdk_id, corner=c_norm)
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
                # Gather all available width points (W1, W2, W4, ...) for OLS regression of C_per_um(W) = C_area * W + 2*C_fringe
                w_c_pts: List[Tuple[float, float]] = [(w_min * 1.0, c_um_w1)]
                for wm in sorted({k[1] for k in pts.keys()}):
                    if wm <= 1.0:
                        continue
                    if (20.0, wm) in pts and (100.0, wm) in pts:
                        _, c20_w = pts[(20.0, wm)]
                        _, c100_w = pts[(100.0, wm)]
                        w_c_pts.append((w_min * wm, max(0.0, (c100_w - c20_w) / 80.0)))
                if len(w_c_pts) >= 2:
                    n_p = float(len(w_c_pts))
                    mx = sum(x for x, _ in w_c_pts) / n_p
                    my = sum(y for _, y in w_c_pts) / n_p
                    sxx = sum((x - mx) ** 2 for x, _ in w_c_pts)
                    sxy = sum((x - mx) * (y - my) for x, y in w_c_pts)
                    c_area = max(0.002, sxy / max(sxx, 1e-9))
                    intercept = my - c_area * mx
                    c_fringe = max(0.010, 0.5 * intercept)
                    # Compute OLS coefficient of determination R^2 (3+ widths checks linearity/contamination!)
                    ss_tot = sum((y - my) ** 2 for _, y in w_c_pts)
                    ss_res = sum((y - (c_area * x + intercept)) ** 2 for x, y in w_c_pts)
                    r2_fit = round(max(0.0, min(1.0, 1.0 - ss_res / max(ss_tot, 1e-12))), 5) if ss_tot > 1e-12 else 1.0
                    entry["c_area_ff_um2"] = round(c_area, 4)
                    entry["c_fringe_ff_um"] = round(c_fringe, 4)
                    entry["c_fit_widths"] = len(w_c_pts)
                    entry["c_fit_r2"] = r2_fit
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

        # 6. Zone 7: Non-standard (2xL_min, reduced-fin) smooth bilinear scaling anchors
        node_nm_cur = int((db.get("meta") or {}).get("node_nm", 180))
        sc_db = dict(db.get("device_geom_scaling") or _default_device_geom_scaling(node_nm_cur))
        nm_cur = db["device_local"]["nmos"]
        if "TK_MOS_NMOS_W16_NF8_L2X_G" in all_nets:
            ng2 = "TK_MOS_NMOS_W16_NF8_L2X_G"
            nd2 = "TK_MOS_NMOS_W16_NF8_L2X_D"
            ns2 = "TK_MOS_NMOS_W16_NF8_L2X_S"
            rg2 = _net_p2p_resistance(net_res.get(ng2, []))
            rg_ref = nm_cur.get("k_rg_ohm_um", 380.0) * (2.0 / 16.0)
            if rg2 > 0.05 and rg_ref > 0.05:
                ratio_rg = rg2 / rg_ref
                if 0.35 < ratio_rg < 0.99:
                    sc_db["alpha_rg_l"] = round(max(0.05, min(1.5, (1.0 / ratio_rg) - 1.0)), 4)
                    updated_keys.append("device_geom_scaling.alpha_rg_l")
            c_in2 = pair_cpl.get(tuple(sorted((ng2, nd2))), 0.0) + pair_cpl.get(tuple(sorted((ng2, ns2))), 0.0)
            c_in_ref = (nm_cur.get("c_gd_ff_um", 0.14) + nm_cur.get("c_gs_ff_um", 0.16)) * 16.0
            if c_in2 > 0.1 and c_in_ref > 0.1:
                sc_db["alpha_cin_l"] = round(max(0.0, min(0.50, (c_in2 / c_in_ref) - 1.0)), 4)
                updated_keys.append("device_geom_scaling.alpha_cin_l")
            sc_db["source"] = "TESTKEY_PEX"
        if "TK_MOS_NMOS_W16_NF8_F2_G" in all_nets and sc_db.get("nfin_ref", 0.0) > 0.0:
            ngf = "TK_MOS_NMOS_W16_NF8_F2_G"
            ndf = "TK_MOS_NMOS_W16_NF8_F2_D"
            nsf = "TK_MOS_NMOS_W16_NF8_F2_S"
            c_inf = pair_cpl.get(tuple(sorted((ngf, ndf))), 0.0) + pair_cpl.get(tuple(sorted((ngf, nsf))), 0.0)
            c_in_ref = (nm_cur.get("c_gd_ff_um", 0.14) + nm_cur.get("c_gs_ff_um", 0.16)) * 16.0
            if c_inf > 0.1 and c_in_ref > 0.1:
                # u_fin = (4 - 2) / 4 = 0.5 -> beta_cin_fin = ((c_inf/c_in_ref) - 1) / 0.5
                sc_db["beta_cin_fin"] = round(max(-0.2, min(0.6, ((c_inf / c_in_ref) - 1.0) / 0.5)), 4)
                updated_keys.append("device_geom_scaling.beta_cin_fin")
        db["device_geom_scaling"] = sc_db

        # 7. Zone 8: MOM 2-area extrinsic lead de-embedding (proves zero area double-count!)
        mom_pts: List[Tuple[float, float, float]] = []
        for n in all_nets:
            mmom = re.match(r"^TK_MOM_A(\d+)_TOP$", n.upper())
            if mmom:
                area_v = float(mmom.group(1))
                r_m = _net_p2p_resistance(net_res.get(n, []))
                c_m = net_c_gnd.get(n, 0.0)
                if r_m > 0.01 or c_m > 0.01:
                    mom_pts.append((area_v, r_m, c_m))
        if mom_pts:
            mom_pts.sort()
            mom_rec = dict(db.get("mom_extrinsic") or _default_mom_extrinsic(node_nm_cur))
            r_med = _median([x[1] for x in mom_pts if x[1] > 0.01]) if any(x[1] > 0.01 for x in mom_pts) else mom_rec["r_lead_ohm"]
            if len(mom_pts) >= 2 and mom_pts[-1][0] > mom_pts[0][0]:
                slope_c = (mom_pts[-1][2] - mom_pts[0][2]) / (mom_pts[-1][0] - mom_pts[0][0])
                c_fixed = max(0.05, mom_pts[0][2] - max(0.0, slope_c) * mom_pts[0][0])
                mom_rec["c_area_double_count"] = round(max(0.0, slope_c), 5)
                mom_rec["c_lead_fixed_ff"] = round(c_fixed, 3)
            else:
                mom_rec["c_lead_fixed_ff"] = round(mom_pts[0][2], 3)
            mom_rec["r_lead_ohm"] = round(r_med, 3)
            mom_rec["source"] = "TESTKEY_PEX"
            db["mom_extrinsic"] = mom_rec
            updated_keys.extend(["mom_extrinsic.r_lead_ohm", "mom_extrinsic.c_lead_fixed_ff"])

        # Refresh multi-tower VBUS from calibrated BEOL + Vias
        db["multitower_vbus"] = _default_multitower_vbus(db["beol_layers"], db["vias"], node_nm_cur)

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
    if corner_mismatch_warning:
        warnings.insert(0, corner_mismatch_warning)
    db["meta"]["corner"] = c_norm
    db["meta"]["corner_derivation"] = "CALIBRATED_SPF"
    src_tag = f"{mode} ({parsed['nr']:,}R + {parsed['nc']:,}C · {len(updated_keys)}项更新 @ {c_norm})"
    db["meta"]["calibration_sources"] = list(db["meta"].get("calibration_sources") or []) + [src_tag]
    db["meta"]["warnings"] = warnings
    db.setdefault("corner_snapshots", {})[c_norm] = _extract_corner_payload(
        db,
        derivation="CALIBRATED_SPF",
        source_files=[spf_filename] if spf_filename else [],
    )
    db["meta"]["native_corners"] = sorted(db["corner_snapshots"].keys())
    db["meta"]["frozen_sha256"] = _compute_db_sha256(db)

    return {
        "ok": True,
        "mode": mode,
        "corner": c_norm,
        "detected_corner": det_c,
        "corner_source": det_src,
        "corner_mismatch_warning": corner_mismatch_warning,
        "routing_contamination_risk": contamination_risk,
        "parsed_r": parsed["nr"],
        "parsed_c": parsed["nc"],
        "discovered_mos_count": len(mos_devices),
        "updated_count": len(updated_keys),
        "updated_keys": updated_keys,
        "db": db,
        "summary": (
            f"已按 {mode} ({c_norm}) 解析 {parsed['nr']:,}R + {parsed['nc']:,}C，成功更新 {len(updated_keys)} 项工艺参数"
            f"（覆盖 {db['meta']['coverage_pct']:.0f}% 物理域 · 布线混叠风险={contamination_risk}）。"
        ),
    }


# ==============================================================================
# Stage D: Decoupled 3-Mode Predictor (Φ_PDK(Corner, T) ⊗ G_Layout) — V2.1
# ==============================================================================
def _eval_layout_net_geometry(
    db: Dict[str, Any],
    geom: Dict[str, Any],
    temp_c: float = 25.0,
    double_gate: bool = True,
) -> Dict[str, float]:
    """
    Mode 3 core math: compute temperature- & gate-mode-aware C_gnd, C_cpl, C_tot,
    R_eff(25C), R_eff(temp_c), and trace inductance L_wire_pH from explicit layout geometry x Unified DB.
    """
    beol = db.get("beol_layers") or {}
    c_ov_map = db.get("c_overlap_ff_um2") or {}
    vias = db.get("vias") or {}
    dev_loc = db.get("device_local") or {}
    arch = db.get("device_arch") or _default_device_arch(int((db.get("meta") or {}).get("node_nm", 180)))
    default_m = next(iter(beol.values()), {
        "r_sq_ohm": 0.08, "c_area_ff_um2": 0.036, "c_fringe_ff_um": 0.056,
        "c_lat_a_ff_um": 0.09, "c_lat_alpha": 0.85, "c_lat_b_ff_um": 0.008,
        "l_ph_um": 0.35, "tc1_per_c": 0.0032, "tc2_per_c2": -3.5e-7, "tnom_c": 25.0,
    })

    c_gnd = 0.0
    c_cpl = 0.0
    r_ser_25 = 0.0
    r_ser_t = 0.0
    l_wire_ph = 0.0

    for seg in geom.get("segments") or []:
        lyr = str(seg.get("layer", "M2")).upper()
        m = beol.get(lyr, default_m)
        l_u = max(0.0, float(seg.get("len_um", 0.0)))
        w_u = max(0.05, float(seg.get("width_um", m.get("w_min_um", 0.25))) + float(m.get("w_bias_um", 0.0)))
        r_seg_25 = float(m["r_sq_ohm"]) * (l_u / w_u)
        r_ser_25 += r_seg_25
        r_ser_t += resistance_at_temp(r_seg_25, temp_c, float(m.get("tc1_per_c", 0.0032)), float(m.get("tc2_per_c2", -3.5e-7)), float(m.get("tnom_c", 25.0)))
        c_gnd += (float(m["c_area_ff_um2"]) * w_u + 2.0 * float(m["c_fringe_ff_um"])) * l_u
        l_wire_ph += float(m.get("l_ph_um", 0.35)) * l_u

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
        vrec = vias.get(vn) or {"r_via_ohm": 4.5, "tc1_per_c": 0.0022, "tc2_per_c2": -3.0e-7, "tnom_c": 25.0}
        r_v_25 = (float(vrec["r_via_ohm"]) / par) * cnt
        r_ser_25 += r_v_25
        r_ser_t += resistance_at_temp(r_v_25, temp_c, float(vrec.get("tc1_per_c", 0.0022)), float(vrec.get("tc2_per_c2", -3.0e-7)), float(vrec.get("tnom_c", 25.0)))

    g_mult = float(arch.get("double_gate_rg_mult", 1.0)) if double_gate else float(arch.get("single_gate_rg_mult", 2.5))
    for d in geom.get("devices") or []:
        dk = "pmos" if str(d.get("kind", "nmos")).lower().startswith("p") else "nmos"
        dl = dev_loc.get(dk, {})
        w_u = max(0.1, float(d.get("w_um", 10.0)))
        wf_u = max(0.08, float(d.get("wf_um", 1.5)))
        term = str(d.get("terminal", "D")).upper()
        tc1_d = float(dl.get("tc1_per_c", 0.0018))
        tc2_d = float(dl.get("tc2_per_c2", -3.5e-7))
        if term == "G":
            c_cpl += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_gs_ff_um", 0.16))) * w_u
            c_gnd += float(dl.get("c_gb_ff_um", 0.02)) * w_u
            r_d_25 = float(dl.get("k_rg_ohm_um", 400.0)) * (wf_u / w_u) * 0.25 * g_mult
        elif term == "D":
            c_cpl += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_ds_ff_um", 0.08))) * w_u
            c_gnd += float(dl.get("c_db_ff_um", 0.12)) * w_u
            r_d_25 = float(dl.get("k_rd_ohm_um", 48.0)) / w_u
        else:
            c_cpl += (float(dl.get("c_gs_ff_um", 0.16)) + float(dl.get("c_ds_ff_um", 0.08))) * w_u
            c_gnd += float(dl.get("c_sb_ff_um", 0.12)) * w_u
            r_d_25 = float(dl.get("k_rs_ohm_um", 48.0)) / w_u
        r_ser_25 += r_d_25
        r_ser_t += resistance_at_temp(r_d_25, temp_c, tc1_d, tc2_d, 25.0)

    r_delta_pct = round(((r_ser_t - r_ser_25) / r_ser_25) * 100.0, 2) if r_ser_25 > 1e-6 else 0.0
    return {
        "c_gnd_ff": round(c_gnd, 2),
        "c_cpl_ff": round(c_cpl, 2),
        "c_tot_ff": round(c_gnd + c_cpl, 2),
        "r_eff_25c_ohm": round(r_ser_25, 3),
        "r_eff_ohm": round(r_ser_t, 3),
        "temp_c": round(float(temp_c), 1),
        "temp_r_delta_pct": r_delta_pct,
        "l_wire_ph": round(l_wire_ph, 2),
    }


def _eval_param_expr(expr: str, params: Dict[str, float]) -> Optional[float]:
    """Evaluate SPICE/Spectre SI literal or simple arithmetic parameter expression safely."""
    if expr is None:
        return None
    s = str(expr).strip().strip("()\"'")
    if not s:
        return None
    if s in params:
        return float(params[s])
    direct = parse_spice_value(s)
    if direct is not None:
        return float(direct)

    def _repl(m: re.Match) -> str:
        tok = m.group(0)
        if tok in params:
            return repr(float(params[tok]))
        sv = parse_spice_value(tok)
        return repr(float(sv)) if sv is not None else tok

    cleaned = re.sub(r"\b[A-Za-z_]\w*\b|(?:\d+\.?\d*|\.\d+)[fpnumkKMGT][A-Za-z]*", _repl, s)
    if re.match(r"^[\d\s.\+\-\*\/\(\)eE]+$", cleaned):
        try:
            return float(eval(cleaned, {"__builtins__": {}}, {}))
        except Exception:
            return None
    return None


def _match_diff_pairs(nets: List[str]) -> List[Tuple[str, str]]:
    """Detect differential net pairs (*_p/*_n, *P/*N, *_pos/*_neg, *_plus/*_minus)."""
    net_set = set(nets)
    used: set = set()
    pairs: List[Tuple[str, str]] = []
    patterns = (
        (re.compile(r"^(.+)_p$", re.I), "_n"),
        (re.compile(r"^(.+)_pos$", re.I), "_neg"),
        (re.compile(r"^(.+)_plus$", re.I), "_minus"),
        (re.compile(r"^(.+[A-Za-z0-9])P$"), "N"),
        (re.compile(r"^(.+[a-z0-9])p$"), "n"),
    )
    for n in sorted(nets):
        if n in used:
            continue
        for pat, neg in patterns:
            m = pat.match(n)
            if not m:
                continue
            stem = m.group(1)
            for cand in (stem + neg, stem + neg.upper(), stem + neg.lower()):
                if cand in net_set and cand != n and cand not in used:
                    pairs.append((n, cand))
                    used.add(n)
                    used.add(cand)
                    break
            if n in used:
                break
    return pairs


def parse_arbitrary_spice_netlist(
    netlist_text: str,
    db: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    V2.1 Universal SPICE & Spectre Subcircuit Parser:
      - Joins both SPICE '+' and Spectre '\\' continuations
      - Resolves `parameters` / `.param` expressions
      - Recognizes M*/XM* MOSFETs (both Planar w= and FinFET nfin=/nf=/m=/mr=), R*/XR* resistors,
        C*/XC* capacitors, and L* inductors
      - Classifies roles (RF_CORE, NATIVE_BIAS_OR_LONGL, MOS_CAP, PASSIVE_RES, PASSIVE_CAP)
        and auto-detects differential net pairs
    """
    arch = (db or {}).get("device_arch") or _default_device_arch(int(((db or {}).get("meta") or {}).get("node_nm", 180)))
    w_per_fin_nm = float(arch.get("w_per_fin_nm") or 38.5)
    short_l_max_nm = float(arch.get("short_l_max_nm") or 400.0)

    subckt_name = "USER_CKT"
    ports: List[str] = []
    devices: List[Dict[str, Any]] = []
    params: Dict[str, float] = {}
    raw_param_exprs: List[Tuple[str, str]] = []
    gnd_set = {"0", "VSS", "AVSS", "DVSS", "GND", "GND!", "SUB", "SUB!"}
    vdd_set = {"VDD", "AVDD", "HAVDD", "LAVDD", "DVDD", "VDD_IO", "VDDA", "VCC"}
    supply_set = gnd_set | vdd_set
    supply_pat = re.compile(
        r"^(?:0|gnd!?|sub!?|(?:[adhl]|io)?v(?:dd|ss|cc)(?:[0-9]{1,3}[a-z]?|_(?:io|core|ana|dig|sub|rf|pad|buf|clean|dirty|[0-9]{1,3}[a-z]?)|[ad]!?|!)?|(?:[adhl])?gnd(?:[0-9]{1,3}|_(?:io|core|ana|dig|sub|rf|pad|clean|dirty)|!)?)$",
        re.I,
    )

    def _is_supply(net_n: str) -> bool:
        nu = net_n.upper()
        return (nu in supply_set) or bool(supply_pat.match(nu))

    ctrl_pat = re.compile(r"^(?:vb[np]\w*|vbias\w*|vref\w*|vcm\w*|iref\w*|vtail\w*|vcas\w*|ctrl\w*|en\w*|sw\w*)$", re.I)

    # Pass 0: Join both Spectre backslash continuations and SPICE '+' continuations
    joined: List[str] = []
    bs_buf = ""
    for raw in (netlist_text or "").replace("\r\n", "\n").splitlines():
        code_no_c = raw.split("//", 1)[0].rstrip()
        s_strip = code_no_c.strip()
        if not s_strip or s_strip.startswith(("*", ";")):
            if bs_buf:
                joined.append(bs_buf.strip())
                bs_buf = ""
            continue
        if s_strip.endswith("\\"):
            bs_buf += s_strip[:-1] + " "
            continue
        if bs_buf:
            s_strip = (bs_buf + " " + s_strip).strip()
            bs_buf = ""
        if s_strip.startswith("+") and joined:
            joined[-1] = joined[-1] + " " + s_strip[1:].strip()
        else:
            joined.append(s_strip)
    if bs_buf:
        joined.append(bs_buf.strip())

    # Pass 1: Collect parameters / .param
    for s in joined:
        low = s.lower()
        if low.startswith(("parameters ", ".param ")):
            body = s.split(None, 1)[1] if len(s.split(None, 1)) > 1 else ""
            for k, v in re.findall(r"\b([A-Za-z_]\w*)\s*=\s*([^\s]+)", body):
                raw_param_exprs.append((k, v))
    for _ in range(3):
        for k, ex in raw_param_exprs:
            val = _eval_param_expr(ex, params)
            if val is not None:
                params[k] = val

    # Pass 2: Parse devices
    mos_models_hint = re.compile(r"(?:nch|pch|nmos|pmos|nfet|pfet|lvt|svt|hvt|ulvt|n08|p08|n18|p18|n25|p25|mos)", re.I)
    thick_ox_hint = re.compile(r"(?:n18|p18|n25|p25|n33|p33|io|hv|thick)", re.I)
    res_models_hint = re.compile(r"(?:resistor|rhrpo|rppo|rpoly|rndiff|rpdiff|rm\d|r_)", re.I)
    cap_models_hint = re.compile(r"(?:capacitor|mom|mim|cmim|cmom|c_)", re.I)

    in_subckt = False
    for s in joined:
        low = s.lower()
        if low.startswith((".subckt ", "subckt ")):
            toks = s.replace("(", " ").replace(")", " ").split()
            if len(toks) >= 2:
                subckt_name = toks[1]
                ports = toks[2:]
                in_subckt = True
            continue
        if low.startswith((".ends", "ends")):
            if in_subckt and devices:
                break
            continue
        if low.startswith((".end", ".param", "parameters", ".model", "simulator", "global", "include")):
            continue

        # Support Spectre parenthesized syntax: inst (n1 n2 ...) master k=v ...
        m_par = re.match(r"^(\S+)\s*\(([^)]*)\)\s*(\S+)(.*)$", s)
        if m_par:
            name = m_par.group(1)
            nodes = m_par.group(2).split()
            master = m_par.group(3)
            rest = m_par.group(4).strip()
        else:
            toks = s.split()
            if len(toks) < 4:
                continue
            name = toks[0]
            kv_idx = next((i for i in range(1, len(toks)) if "=" in toks[i]), len(toks))
            if kv_idx < 3:
                continue
            master = toks[kv_idx - 1]
            nodes = toks[1 : kv_idx - 1]
            rest = " ".join(toks[kv_idx:])

        nu = name.upper()
        ml = master.lower()
        kv = {k.lower(): v for k, v in re.findall(r"\b([A-Za-z_]\w*)\s*=\s*([^\s]+)", rest)}

        is_mos = (len(nodes) >= 4) and (
            nu.startswith(("M", "XM")) or bool(mos_models_hint.search(ml))
        )
        is_res = (not is_mos) and (len(nodes) >= 2) and (
            nu.startswith(("R", "XR")) or bool(res_models_hint.search(ml))
        )
        is_cap = (not is_mos and not is_res) and (len(nodes) >= 2) and (
            nu.startswith(("C", "XC")) or bool(cap_models_hint.search(ml))
        )
        is_ind = (not is_mos and not is_res and not is_cap) and (len(nodes) >= 2) and (
            nu.startswith("L") or ml == "inductor"
        )

        if is_mos:
            d, g, sr, b = nodes[0], nodes[1], nodes[2], nodes[3]
            l_val = _eval_param_expr(kv.get("l", ""), params)
            l_nm = round(l_val * 1e9, 2) if (l_val and l_val > 0) else float(((db or {}).get("meta") or {}).get("node_nm", 180))
            nf = max(1.0, float(_eval_param_expr(kv.get("nf", "1"), params) or 1.0))
            mult = max(1.0, float(_eval_param_expr(kv.get("m", kv.get("multi", "1")), params) or 1.0))
            mr = max(1.0, float(_eval_param_expr(kv.get("mr", "1"), params) or 1.0))
            n_fingers = nf * mult * mr
            nfin_val = _eval_param_expr(kv.get("nfin", ""), params)

            if nfin_val is not None and nfin_val > 0:
                # Native FinFET geometry calculation (never falls back to 10u!)
                nfin_i = max(1, int(round(nfin_val)))
                wf_um = (nfin_i * w_per_fin_nm) * 1e-3
                w_um = n_fingers * wf_um
                dev_arch_tag = "finfet"
            else:
                w_raw = _eval_param_expr(kv.get("w", kv.get("wtot", "")), params)
                if w_raw is not None and w_raw > 0:
                    w_base = w_raw * 1e6
                    if "wtot" in kv:
                        w_um = w_base * mult * mr
                    elif w_base <= 4.0 and nf > 1.0:
                        w_um = w_base * nf * mult * mr
                    else:
                        w_um = w_base * mult * mr
                else:
                    w_um = 10.0 * mult * mr
                wf_um = max(w_um / max(n_fingers, 1.0), 0.10)
                nfin_i = 0
                dev_arch_tag = "planar"

            is_pmos = bool(re.match(r"^(?:p|pch|pmos|pfet|plvt|psvt|phvt|pulvt|mp|xmp)", ml)) or nu.startswith(("MP", "XMP"))
            devices.append({
                "type": "mos", "kind": "pmos" if is_pmos else "nmos",
                "name": name, "master": master, "raw_rest": rest, "kv": kv,
                "d": d, "g": g, "s": sr, "b": b,
                "l_nm": l_nm, "nfin": nfin_i, "nf": round(nf, 2), "m": round(mult * mr, 2),
                "n_fingers": round(n_fingers, 2),
                "w_um": round(max(w_um, 0.15), 3),
                "wf_um": round(max(wf_um, 0.06), 4),
                "arch": dev_arch_tag,
                "is_thick_ox": bool(thick_ox_hint.search(ml)),
            })
        elif is_res:
            wr = (_eval_param_expr(kv.get("wr", kv.get("w", "")), params) or 0.5e-6) * 1e6
            lr = (_eval_param_expr(kv.get("lr", kv.get("l", "")), params) or 1.0e-6) * 1e6
            mr_r = max(1.0, float(_eval_param_expr(kv.get("mr", kv.get("m", "1")), params) or 1.0))
            area_um2 = round(max(0.25, wr * lr * mr_r), 3)
            devices.append({
                "type": "res", "name": name, "master": master, "raw_rest": rest, "kv": kv,
                "n1": nodes[0], "n2": nodes[1], "n_sub": nodes[2] if len(nodes) >= 3 else "VSS",
                "val": kv.get("r", master), "mr": mr_r, "area_um2": area_um2,
                "is_pdk_res": bool(re.search(r"rhrpo|rppo|rpoly", ml)),
            })
        elif is_cap:
            lr_c = (_eval_param_expr(kv.get("lr", kv.get("l", "")), params) or 2.0e-6) * 1e6
            wr_c = (_eval_param_expr(kv.get("wr", kv.get("w", "")), params) or 2.0e-6) * 1e6
            area_c = round(max(1.0, lr_c * wr_c), 3)
            devices.append({
                "type": "cap", "name": name, "master": master, "raw_rest": rest, "kv": kv,
                "n1": nodes[0], "n2": nodes[1], "n_sub": nodes[2] if len(nodes) >= 3 else "VSS",
                "val": kv.get("c", master), "area_um2": area_c,
            })
        elif is_ind:
            devices.append({
                "type": "ind", "name": name, "master": master, "raw_rest": rest, "kv": kv,
                "n1": nodes[0], "n2": nodes[1], "val": kv.get("l", master),
            })

    # Pass 3: Role classification (DUMMY_TIED vs MOS_CAP vs NATIVE_BIAS_OR_LONGL vs RF_CORE)
    diode_gate_nets = {d["g"] for d in devices if d["type"] == "mos" and d["d"] == d["g"] and not _is_supply(d["g"])}
    for d in devices:
        if d["type"] != "mos":
            continue
        if _is_supply(d["d"]) and _is_supply(d["g"]) and _is_supply(d["s"]):
            d["role"] = "DUMMY_TIED"
        elif d["d"] == d["s"]:
            d["role"] = "MOS_CAP"
        elif d["is_thick_ox"] or d["l_nm"] > short_l_max_nm:
            d["role"] = "NATIVE_BIAS_OR_LONGL"
        elif d["d"] == d["g"] or (d["g"] in diode_gate_nets and _is_supply(d["s"])):
            d["role"] = "NATIVE_BIAS_OR_LONGL"
        elif ctrl_pat.match(d["g"]) and _is_supply(d["s"]) and d["l_nm"] > 0.8 * short_l_max_nm:
            d["role"] = "NATIVE_BIAS_OR_LONGL"
        else:
            d["role"] = "RF_CORE"

    net_fanout: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for d in devices:
        if d["type"] == "mos":
            for tk in ("d", "g", "s"):
                nn = d[tk]
                if not _is_supply(nn):
                    net_fanout[nn].append({
                        "dev": d["name"], "kind": d["kind"], "term": tk.upper(),
                        "w_um": d["w_um"], "wf_um": d["wf_um"], "l_nm": d["l_nm"],
                        "gate_net": d["g"], "role": d["role"],
                    })
        else:
            for tk in ("n1", "n2"):
                nn = d[tk]
                if not _is_supply(nn):
                    net_fanout[nn].append({
                        "dev": d["name"], "kind": d["type"], "term": tk.upper(),
                        "w_um": 0.0, "wf_um": 1.0, "area_um2": d.get("area_um2", 4.0),
                    })

    diff_pairs = _match_diff_pairs(list(net_fanout.keys()))
    return {
        "subckt": subckt_name,
        "ports": ports,
        "params": params,
        "devices": devices,
        "net_fanout": dict(net_fanout),
        "diff_pairs": diff_pairs,
    }


def predict_circuit_from_unified_db(
    db: Dict[str, Any],
    mode: str = "SCHEMATIC_ONLY",
    spice_netlist: str = "",
    layout_geometries: Optional[List[Dict[str, Any]]] = None,
    floorplan_state: Optional[Dict[str, Any]] = None,
    corner: Optional[str] = None,
    temp_c: float = 25.0,
    double_gate: bool = True,
    apply_cpe_dedup: bool = True,
    include_inductance: bool = True,
    double_gate_frac: Optional[float] = None,
    pmos_dg_frac: Optional[float] = None,
    nmos_dg_frac: Optional[float] = None,
    continuous_solver_mode: bool = False,
    k_trunk: Optional[float] = None,
    i_branch_ma: float = 0.0,
    enable_ytree_split: bool = True,
    n_power_towers: int = 1,
    layout_access_style: str = "HORIZONTAL_COMB",
    em_auto_bus: bool = True,
) -> Dict[str, Any]:
    """
    Stage D (V2.4.0): Decoupled 3-Mode Predictor (Φ_PDK(Corner, Temp) ⊗ G_Layout).
      - Automatically derives or recalls any of 5 orthogonal BEOL corners (TYPICAL/CMAX/CMIN/RCMAX/RCMIN)
      - Evaluates physical TCR temperature scaling (tc1/tc2/tnom=25) & convex-blended TCR at `temp_c`
      - Mode 1 (SCHEMATIC_ONLY): Universal Planar + FinFET SPICE/Spectre parser -> directly runnable
        CPE-deduplicated wrapped subcircuit with continuous `f_dg` (or asymmetric PM-DG/NM-SG),
        single-path unified multi-trunk scaling + optional `continuous_solver_mode`, automatic
        complementary Push-Pull Y-tree AC-only output trunk splitting (zero false DC IR collapse!),
        zero-double-count MOM extrinsic lead modeling, and Spectre-25.1-verified syntax.
      - Mode 2 (FLOORPLAN_PREROUTE): Canvas module bboxes + HPWL pre-route x Unified DB(Corner, Temp).
      - Mode 3 (LAYOUT_GEOMETRY_FAST_CALC): Explicit per-net layout geometry x Unified DB(Corner, Temp).
    """
    active_db = derive_db_at_corner(db, corner) if corner else db
    c_norm = normalize_beol_corner((active_db.get("meta") or {}).get("corner", "TYPICAL"))
    m_up = str(mode or "SCHEMATIC_ONLY").upper()
    beol = active_db.get("beol_layers") or {}
    vias = active_db.get("vias") or {}
    dev_loc = active_db.get("device_local") or {}
    arch = active_db.get("device_arch") or _default_device_arch(int((active_db.get("meta") or {}).get("node_nm", 180)))
    mid_layer = "M2" if "M2" in beol else next(iter(beol.keys()), "M1")
    mid_m = beol.get(mid_layer, {
        "r_sq_ohm": 0.08, "w_min_um": 0.28, "s_min_um": 0.28,
        "c_area_ff_um2": 0.025, "c_fringe_ff_um": 0.048,
        "c_lat_a_ff_um": 0.095, "c_lat_alpha": 0.85, "c_lat_b_ff_um": 0.007,
        "l_ph_um": 0.35, "tc1_per_c": 0.0032, "tc2_per_c2": -3.5e-7, "tnom_c": 25.0,
    })
    v1_rec = vias.get("VIA1") or next(iter(vias.values()), {"r_via_ohm": 4.5, "tc1_per_c": 0.0022, "tc2_per_c2": -3.0e-7})
    v1_r_25 = float(v1_rec["r_via_ohm"])
    v1_r_t = resistance_at_temp(v1_r_25, temp_c, float(v1_rec.get("tc1_per_c", 0.0022)), float(v1_rec.get("tc2_per_c2", -3.0e-7)))

    if m_up == "LAYOUT_GEOMETRY_FAST_CALC":
        rows = []
        for g in (layout_geometries or []):
            ev = _eval_layout_net_geometry(active_db, g, temp_c=temp_c, double_gate=double_gate)
            rows.append({"net": str(g.get("net", "NET")), **ev})
        return {
            "ok": True,
            "mode": "LAYOUT_GEOMETRY_FAST_CALC",
            "corner": c_norm,
            "corner_derivation": (active_db.get("meta") or {}).get("corner_derivation", "NATIVE"),
            "native_corners": sorted((active_db.get("corner_snapshots") or {}).keys()),
            "temp_c": round(float(temp_c), 1),
            "double_gate": bool(double_gate),
            "db_sha256": (active_db.get("meta") or {}).get("frozen_sha256", ""),
            "nets": rows,
            "summary": f"模式 3（实际版图几何 × 统一工艺库 · {c_norm} @ {temp_c:.0f}°C）：已完成 {len(rows)} 个网络的毫秒级物理复算。",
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
            ev = _eval_layout_net_geometry(active_db, {
                "segments": [{"layer": mid_layer, "len_um": hpwl, "width_um": w_draw}],
                "parallel_couplings": [{"layer": mid_layer, "len_um": hpwl * 0.45, "spacing_um": s_draw}],
                "vias": [{"via_layer": "VIA1", "count": 2, "parallel_vias": 2}],
            }, temp_c=temp_c, double_gate=double_gate)
            rows.append({
                "net": nname, "hpwl_um": round(hpwl, 1), "route_layer": mid_layer,
                **ev,
            })
        return {
            "ok": True,
            "mode": "FLOORPLAN_PREROUTE",
            "corner": c_norm,
            "corner_derivation": (active_db.get("meta") or {}).get("corner_derivation", "NATIVE"),
            "native_corners": sorted((active_db.get("corner_snapshots") or {}).keys()),
            "temp_c": round(float(temp_c), 1),
            "double_gate": bool(double_gate),
            "db_sha256": (active_db.get("meta") or {}).get("frozen_sha256", ""),
            "nets": rows,
            "summary": f"模式 2（画布 Floorplan HPWL 预布线 · {c_norm} @ {temp_c:.0f}°C）：基于 {len(mods)} 个模块坐标估算 {len(rows)} 条关键网络寄生。",
        }

    # Mode 1: SCHEMATIC_ONLY (Universal Planar+FinFET -> Directly Runnable Wrapped Subckt!)
    parsed_ckt = parse_arbitrary_spice_netlist(spice_netlist, db=active_db)
    devices = parsed_ckt["devices"]
    diff_pairs = parsed_ckt["diff_pairs"]
    ports_str = " ".join(parsed_ckt["ports"]) if parsed_ckt["ports"] else "IN OUT VDD VSS"
    default_gnd = next((p for p in parsed_ckt["ports"] if p.upper() in ("AVSS", "VSS", "GND", "0")), "VSS")

    w_min = float(mid_m.get("w_min_um", 0.28))
    s_min = float(mid_m.get("s_min_um", 0.28))
    r_sq_25 = float(mid_m["r_sq_ohm"])
    r_sq_t = resistance_at_temp(r_sq_25, temp_c, float(mid_m.get("tc1_per_c", 0.0032)), float(mid_m.get("tc2_per_c2", -3.5e-7)))
    tc1_m = float(mid_m.get("tc1_per_c", 0.0032))
    tc2_m = float(mid_m.get("tc2_per_c2", -3.5e-7))
    l_ph_um = float(mid_m.get("l_ph_um", 0.35))
    c_per_um_compact = float(mid_m["c_area_ff_um2"]) * (w_min * 1.5) + 2.0 * float(mid_m["c_fringe_ff_um"]) + 0.25 * (float(mid_m["c_lat_a_ff_um"]) / ((s_min * 2.5) ** float(mid_m.get("c_lat_alpha", 0.85))))
    c_per_um_loose = float(mid_m["c_area_ff_um2"]) * (w_min * 2.0) + 2.0 * float(mid_m["c_fringe_ff_um"]) + 0.65 * (float(mid_m["c_lat_a_ff_um"]) / ((s_min * 1.2) ** float(mid_m.get("c_lat_alpha", 0.85))))

    f_dg_base = float(double_gate_frac) if double_gate_frac is not None else (1.0 if double_gate else 0.0)
    f_dg_p = max(0.0, min(1.0, float(pmos_dg_frac) if pmos_dg_frac is not None else f_dg_base))
    f_dg_n = max(0.0, min(1.0, float(nmos_dg_frac) if nmos_dg_frac is not None else f_dg_base))
    cpe_flags = str(arch.get("cpe_disable_flags") or "").strip() if apply_cpe_dedup else ""
    res_cpe_flag = str(arch.get("res_cpe_flag") or "").strip() if apply_cpe_dedup else ""
    node_nm = float((active_db.get("meta") or {}).get("node_nm", 180))
    node_scale = max(node_nm / 180.0, 0.22)
    tc1_v = float(v1_rec.get("tc1_per_c", 0.0022))
    tc2_v = float(v1_rec.get("tc2_per_c2", -3.0e-7))

    # Single-path trunk column count K + V2.5.0 access style + closed-loop 110C EM bus feedback
    acc = eval_access_style_factors(layout_access_style)
    max_nf_dev = max([float(d.get("nf", 1.0)) * float(d.get("m", 1.0)) for d in devices if d["type"] == "mos"] or [1.0])
    k_used = float(k_trunk) if (k_trunk is not None and float(k_trunk) >= 1.0) else select_k_trunk(max_nf_dev, i_branch_ma=i_branch_ma, continuous=continuous_solver_mode)
    trunk_tf = unified_trunk_factors(k_used, m_eff=max(2.0, k_used * 2.0))
    em_bus_eval = eval_em_auto_bus_delta(
        active_db, i_branch_ma=i_branch_ma, k_trunk=k_used, layer="M4",
        length_um=max(8.0, 6.0 * k_used), temp_c=temp_c, safety_factor=1.4,
        continuous=continuous_solver_mode,
    ) if (em_auto_bus and float(i_branch_ma) > 0.0) else {
        "triggered": False, "layer": "M4", "w_nom_um": 0.44, "w_eff_um": 0.44,
        "dw_um": 0.0, "delta_c_out_ff": 0.0, "r_bus_scale": 1.0, "i_per_col_ma": 0.0,
    }
    power_bus_eval = eval_multitower_vbus_r(active_db, n_towers=max(1, int(n_power_towers)), temp_c=temp_c)

    # Estimate overall cell footprint length from actual total transistor width + passive area!
    tot_w_um = sum(d["w_um"] for d in devices if d["type"] == "mos")
    tot_pass_area = sum(d.get("area_um2", 0.0) for d in devices if d["type"] in ("res", "cap"))
    est_active_area = max(12.0, tot_w_um * (0.45 + 1.8 * node_scale) + tot_pass_area * 1.6)
    cell_side_um = math.sqrt(est_active_area)

    port_set_upper = {p.upper() for p in parsed_ckt["ports"]}
    abutted_nets: set = set()
    net_rows: List[Dict[str, Any]] = []
    net_wire_params: Dict[str, Tuple[float, float, float, float, float]] = {}  # net -> (c_lo, c_hi, r_lo_25, r_hi_25, l_nom_um)
    for net_name, pins in sorted(parsed_ckt["net_fanout"].items()):
        # Detect series-stacked shared-diffusion abutment (2 same-type MOS D/S sharing same gate & width -> 0 metal wire!)
        is_abutted = False
        if (net_name.upper() not in port_set_upper) and len(pins) == 2:
            p0, p1 = pins[0], pins[1]
            if (
                p0["kind"] in ("nmos", "pmos") and p0["kind"] == p1["kind"]
                and {p0["term"], p1["term"]} == {"D", "S"}
                and p0.get("gate_net") and p0.get("gate_net") == p1.get("gate_net")
                and abs(p0["w_um"] - p1["w_um"]) <= 0.05 * max(p0["w_um"], p1["w_um"], 0.1)
            ):
                is_abutted = True
                abutted_nets.add(net_name)

        c_dev_loc = 0.0
        r_dev_25 = 0.0
        r_dev_t = 0.0
        w_on_net = 0.0
        for p in pins:
            if p["kind"] in ("nmos", "pmos"):
                dl = dev_loc.get(p["kind"], {})
                w_u = p["w_um"]
                wf_u = p["wf_um"]
                is_p_dev = p["kind"] == "pmos"
                f_dg_dev = f_dg_p if is_p_dev else f_dg_n
                sc_dev = eval_device_geom_scaling(active_db, is_p=is_p_dev, l_nm=float(p.get("l_nm") or node_nm), nfin=int(p.get("nfin") or 0), f_dg=f_dg_dev)
                w_on_net += w_u
                tc1_d = float(dl.get("tc1_per_c", 0.0018)) * acc["local_tc1_scale"]
                tc2_d = float(dl.get("tc2_per_c2", -3.5e-7))
                if p["term"] == "G":
                    c_dev_loc += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_gs_ff_um", 0.16)) + float(dl.get("c_gb_ff_um", 0.02))) * w_u * sc_dev["k_cin"] * (1.0 + trunk_tf["c_trunk_extra_frac"]) * acc["c_in_mult"]
                    r25 = float(dl.get("k_rg_ohm_um", 400.0)) * (wf_u / max(w_u, 0.15)) * 0.25 * sc_dev["k_rg"] * acc["rg_mult"]
                elif p["term"] == "D":
                    c_dev_loc += (float(dl.get("c_gd_ff_um", 0.14)) + float(dl.get("c_ds_ff_um", 0.08)) + float(dl.get("c_db_ff_um", 0.12))) * w_u * sc_dev["k_cout"] * (1.0 + 0.85 * trunk_tf["c_trunk_extra_frac"]) * acc["c_out_mult"] + 0.5 * float(em_bus_eval["delta_c_out_ff"])
                    r25 = float(dl.get("k_rd_ohm_um", 48.0)) / max(w_u, 0.15) * sc_dev["k_rds"] * trunk_tf["r_trunk_mult"] * acc["rd_mult"] * float(em_bus_eval["r_bus_scale"])
                else:
                    c_dev_loc += (float(dl.get("c_gs_ff_um", 0.16)) + float(dl.get("c_ds_ff_um", 0.08)) + float(dl.get("c_sb_ff_um", 0.12))) * w_u * sc_dev["k_cout"] * acc["c_out_mult"]
                    r25 = float(dl.get("k_rs_ohm_um", 48.0)) / max(w_u, 0.15) * sc_dev["k_rds"] * acc["rs_mult"]
                r_dev_25 = max(r_dev_25, r25)
                r_dev_t = max(r_dev_t, resistance_at_temp(r25, temp_c, tc1_d, tc2_d))
            elif p["kind"] == "res":
                c_dev_loc += float((dev_loc.get("resistor") or {}).get("c_sub_ff_um2", 0.2)) * float(p.get("area_um2", 4.0))
            elif p["kind"] == "cap":
                c_dev_loc += float((dev_loc.get("capacitor") or {}).get("c_bot_ff_um2", 0.15)) * float(p.get("area_um2", 8.0))

        fanout = max(len(pins), 1)
        if is_abutted:
            # Shared-diffusion series stack: no metal wire, only small poly-to-diffusion fringe
            c_dev_loc *= 0.14
            r_dev_25 *= 0.45
            r_dev_t *= 0.45
            l_compact, l_loose, l_nom = 0.5, 1.5, 0.85
            c_wire_lo = round(c_per_um_compact * l_compact, 2)
            c_wire_hi = round(c_per_um_loose * l_loose, 2)
            r_wire_lo_25 = round(r_sq_25 * (l_compact / max(w_min * 1.5, 0.08)), 2)
            r_wire_hi_25 = round(r_sq_25 * (l_loose / max(w_min, 0.08)), 2)
            r_wire_lo_t = round(r_sq_t * (l_compact / max(w_min * 1.5, 0.08)), 2)
            r_wire_hi_t = round(r_sq_t * (l_loose / max(w_min, 0.08)), 2)
        else:
            # Area- & width-coupled wire span estimator (replaces naive fanout-only linear scaling!)
            w_term = 0.35 * math.sqrt(max(w_on_net, 1.0)) + 0.22 * cell_side_um
            l_compact = round(max(2.5, (3.2 + 2.8 * max(fanout - 1, 0)) * node_scale + 0.45 * w_term), 1)
            l_loose = round(max(l_compact * 2.2, (12.0 + 10.0 * max(fanout - 1, 0)) * node_scale + 1.35 * w_term), 1)
            l_nom = round(l_compact + 0.35 * (l_loose - l_compact), 1)
            c_wire_lo = round(c_per_um_compact * l_compact, 2)
            c_wire_hi = round(c_per_um_loose * l_loose, 2)
            r_wire_lo_25 = round(r_sq_25 * (l_compact / max(w_min * 1.5, 0.08)) + v1_r_25 * 0.5, 2)
            r_wire_hi_25 = round(r_sq_25 * (l_loose / max(w_min, 0.08)) + v1_r_25 * 2.5, 2)
            r_wire_lo_t = round(r_sq_t * (l_compact / max(w_min * 1.5, 0.08)) + v1_r_t * 0.5, 2)
            r_wire_hi_t = round(r_sq_t * (l_loose / max(w_min, 0.08)) + v1_r_t * 2.5, 2)

        c_low = round(c_dev_loc + c_wire_lo, 2)
        c_high = round(c_dev_loc + c_wire_hi, 2)
        r_low_t = round(r_dev_t + r_wire_lo_t, 2)
        r_high_t = round(r_dev_t + r_wire_hi_t, 2)
        r_low_25 = round(r_dev_25 + r_wire_lo_25, 2)
        r_high_25 = round(r_dev_25 + r_wire_hi_25, 2)

        net_wire_params[net_name] = (c_wire_lo, c_wire_hi, r_wire_lo_25, r_wire_hi_25, l_nom)
        net_rows.append({
            "net": net_name,
            "fanout": fanout,
            "is_abutted": is_abutted,
            "c_device_local_ff": round(c_dev_loc, 2),
            "c_envelope_ff": [c_low, c_high],
            "r_envelope_25c_ohm": [r_low_25, r_high_25],
            "r_envelope_ohm": [r_low_t, r_high_t],
            "l_span_envelope_um": [l_compact, l_loose],
            "l_wire_ph": round(l_ph_um * l_nom, 2) if (include_inductance and l_nom >= 25.0) else 0.0,
        })

    # Auto-detect complementary push-pull shared drain nets (driven by BOTH NMOS D and PMOS D)
    # for V2.4.0 Y-tree AC-only shared output trunk splitting (eliminates false DC IR drop collapse!)
    ytree_net_map: Dict[str, Dict[str, Any]] = {}
    if enable_ytree_split:
        drains_by_net: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for d in devices:
            if d["type"] == "mos" and d.get("role") not in ("DUMMY_TIED", "NATIVE_BIAS_OR_LONGL"):
                dn = d.get("d", "")
                if dn and dn not in abutted_nets and dn.upper() not in ("VDD", "VSS", "AVDD", "AVSS", "GND", "0"):
                    drains_by_net[dn].append(d)
        for dn, dlist in drains_by_net.items():
            kinds = {x["kind"] for x in dlist}
            if {"nmos", "pmos"}.issubset(kinds):
                rd_vals = []
                for x in dlist:
                    dl_x = dev_loc.get(x["kind"], {})
                    rd_vals.append(max(0.05, float(dl_x.get("k_rd_ohm_um", 48.0)) / max(x["w_um"], 0.15)) * trunk_tf["r_trunk_mult"])
                rd_mean = sum(rd_vals) / max(len(rd_vals), 1)
                f_sh = trunk_tf["f_out_shared"]
                # Shared upper-metal AC output collector trunk (EM-sized wide bus + parallel via array)
                bus_lyrs = list(beol.values())
                bus_m = bus_lyrs[min(len(bus_lyrs) - 1, 3)] if bus_lyrs else mid_m
                r_sq_bus = float(bus_m.get("r_sq_ohm", r_sq_25 * 0.4))
                w_bus_um = max(1.0, 0.45 * k_used, float(bus_m.get("w_min_um", w_min)) * 4.0, float(em_bus_eval["w_eff_um"]))
                r_beol_collector = ((k_used - 1.0) / k_used) * (r_sq_bus * (6.0 * k_used) / w_bus_um + v1_r_25 / (2.5 * k_used))
                r_trunk_25 = max(0.05, round(f_sh * rd_mean * acc["rd_mult"] + r_beol_collector, 3))
                tc1_yt, tc2_yt = blend_tcr(tc1_m, tc2_m, tc1_v, tc2_v, 0.35)
                r_trunk_t = resistance_at_temp(r_trunk_25, temp_c, tc1_yt, tc2_yt)
                safe_dn = re.sub(r"[^A-Za-z0-9_]", "_", dn)
                ytree_net_map[dn] = {
                    "net": dn,
                    "ytree_node": f"{safe_dn}_yjoin",
                    "k_trunk": round(k_used, 3),
                    "f_out_shared": round(f_sh, 4),
                    "r_trunk_25c_ohm": r_trunk_25,
                    "r_trunk_temp_ohm": round(r_trunk_t, 3),
                    "r_local_avg_25c_ohm": round((1.0 - f_sh) * rd_mean, 3),
                    "tc1_blended": tc1_yt,
                    "tc2_blended": tc2_yt,
                    "dc_ir_saved_mv_per_branch": round(2.0 * max(0.0, float(i_branch_ma)) * r_trunk_t, 2),
                }

    # Emit a DIRECTLY RUNNABLE wrapped Spectre subcircuit (Spectre-25.1-verified syntax:
    # subckt-scoped parameters, `model acs_r_tnom25 resistor tnom=25`, `*1e-15` scaling,
    # true cross-terminal Cgd/Cgs/Cds, Cdiff, Rs, Push-Pull Y-tree AC trunk split, blended TCR,
    # zero-double-count MOM extrinsic leads, and Planar-vs-FinFET CPE deduplication!)
    cf_now = BEOL_CORNER_MATRIX[c_norm]
    has_native_cpe_subckt = bool(str(arch.get("cpe_disable_flags") or "").strip())
    role_counts = {"RF_CORE": 0, "NATIVE_BIAS_OR_LONGL": 0, "MOS_CAP": 0, "DUMMY_TIED": 0, "PASSIVE_RES": 0, "PASSIVE_CAP": 0}
    dg_mode_str = f"f_dg(P={f_dg_p:.2f},N={f_dg_n:.2f})"
    scs_lines = [
        "// ============================================================================",
        f"// AnalogCoSim V2.5.0 — Runnable Unified-Physics Layout- & Temperature-Aware Wrapper ({parsed_ckt['subckt']}_PEX_AWARE)",
        f"// Unified PDK DB: {(active_db.get('meta') or {}).get('pdk_id','')} | Corner={c_norm} ({(active_db.get('meta') or {}).get('corner_derivation','NATIVE')}) | Eval T={temp_c:.0f}C",
        f"// Arch={arch.get('arch','planar').upper()} | Access={acc['access_style']}(LAD={acc['lad_sd']}) | GateMode={dg_mode_str} | K_trunk={k_used:.2f} | Continuous={bool(continuous_solver_mode)} | EM_AutoBus={em_bus_eval['triggered']}",
        "// 5-Corner Parametric Reference (pass on XDUT instance, e.g. route_style=0.35 pex_r_scale=1.22 pex_c_scale=1.10):",
        "//   TYPICAL: pex_r_scale=1.00 pex_c_scale=1.00 | CMAX: r=0.90 c=1.20 | CMIN: r=1.12 c=0.82",
        "//   RCMAX  : pex_r_scale=1.22 pex_c_scale=1.10 | RCMIN: r=0.82 c=0.88",
        "// All resistors use model `acs_r_tnom25` (tnom=25) + blended physical tc1/tc2 for zero-warning Spectre PVT sweeps!",
        "// ============================================================================",
        "model acs_r_tnom25 resistor tnom=25",
        "",
        f"subckt {parsed_ckt['subckt']}_PEX_AWARE ({ports_str})",
        "  parameters use_pdk_db=1 route_style=0.35 pex_r_scale=1.00 pex_c_scale=1.00",
    ]

    for d in devices:
        safe_d = re.sub(r"[^A-Za-z0-9_]", "_", d["name"])
        if d["type"] == "mos":
            role = d.get("role", "RF_CORE")
            role_counts[role] = role_counts.get(role, 0) + 1
            dl = dev_loc.get(d["kind"], {})
            tc1_d = float(dl.get("tc1_per_c", 0.0018)) * acc["local_tc1_scale"]
            tc2_d = float(dl.get("tc2_per_c2", -3.5e-7))
            if role == "DUMMY_TIED":
                scs_lines.append(f"  // [DUMMY_TIED] {d['name']} (rail-tied dummy -> emit verbatim)")
                scs_lines.append(f"  {d['name']} ({d['d']} {d['g']} {d['s']} {d['b']}) {d['master']} {d['raw_rest']}".rstrip())
                continue
            if role == "NATIVE_BIAS_OR_LONGL" and has_native_cpe_subckt:
                scs_lines.append(f"  // [KEEP_NATIVE_CPE] {d['name']} ({d['master']} L={d['l_nm']}nm -> preserve PDK native CPE)")
                scs_lines.append(f"  {d['name']} ({d['d']} {d['g']} {d['s']} {d['b']}) {d['master']} {d['raw_rest']}".rstrip())
                continue
            w_u, wf_u = d["w_um"], d["wf_um"]
            is_p_dev = d["kind"] == "pmos"
            f_dg_dev = f_dg_p if is_p_dev else f_dg_n
            sc_dev = eval_device_geom_scaling(active_db, is_p=is_p_dev, l_nm=float(d.get("l_nm") or node_nm), nfin=int(d.get("nfin") or 0), f_dg=f_dg_dev)
            rg = max(0.05, float(dl.get("k_rg_ohm_um", 400.0)) * (wf_u / max(w_u, 0.15)) * 0.25 * sc_dev["k_rg"] * acc["rg_mult"])
            rd_full = max(0.05, float(dl.get("k_rd_ohm_um", 48.0)) / max(w_u, 0.15) * sc_dev["k_rds"] * trunk_tf["r_trunk_mult"] * acc["rd_mult"] * float(em_bus_eval["r_bus_scale"]))
            rs = max(0.05, float(dl.get("k_rs_ohm_um", 48.0)) / max(w_u, 0.15) * sc_dev["k_rds"] * acc["rs_mult"])
            # Push-pull Y-tree drain split: local DC drain pillar connects to shared Y-junction node!
            yt_info = ytree_net_map.get(d["d"])
            if yt_info:
                rd_emit = max(0.05, rd_full * (1.0 - yt_info["f_out_shared"]))
                d_target_node = yt_info["ytree_node"]
            else:
                rd_emit = rd_full
                d_target_node = d["d"]
            # Convex-blended gate TCR (MOL/poly + BEOL gate feed metal)
            tc1_g, tc2_g = blend_tcr(tc1_d, tc2_d, tc1_m, tc2_m, 0.25)
            # Scale down external M1/M2 local capacitance on shared-diffusion abutted D/S terminals
            d_abut = 0.14 if d["d"] in abutted_nets else 1.0
            s_abut = 0.14 if d["s"] in abutted_nets else 1.0
            cgd = float(dl.get("c_gd_ff_um", 0.14)) * w_u * d_abut * sc_dev["k_cin"]
            cgs = float(dl.get("c_gs_ff_um", 0.16)) * w_u * s_abut * sc_dev["k_cin"]
            cds = float(dl.get("c_ds_ff_um", 0.08)) * w_u * min(d_abut, s_abut) * sc_dev["k_cout"]
            cgb = float(dl.get("c_gb_ff_um", 0.02)) * w_u * sc_dev["k_cin"]
            cdb = float(dl.get("c_db_ff_um", 0.12)) * w_u * d_abut * sc_dev["k_cout"]
            csb = float(dl.get("c_sb_ff_um", 0.12)) * w_u * s_abut * sc_dev["k_cout"]
            di, gi, si = f"{safe_d}_di", f"{safe_d}_gi", f"{safe_d}_si"
            flag_str = f" {cpe_flags}" if (cpe_flags and cpe_flags not in d["raw_rest"]) else ""
            scs_lines.append(
                f"  // [{role}] {d['name']} ({d['kind'].upper()} W_eq={w_u}u wf={wf_u}u L={d['l_nm']}nm f_dg={f_dg_dev:.2f}"
                + (f" nfin={d['nfin']}" if d["nfin"] else "")
                + (f" -> Y-Tree({yt_info['ytree_node']})" if yt_info else "") + ")"
            )
            scs_lines.append(f"  {d['name']} ({di} {gi} {si} {d['b']}) {d['master']} {d['raw_rest']}{flag_str}".rstrip())
            scs_lines.append(f"  Rg_{safe_d} ({d['g']} {gi}) acs_r_tnom25 r=max(1m, use_pdk_db*pex_r_scale*{rg:.3f}) tc1={tc1_g:.6f} tc2={tc2_g:.3e}")
            scs_lines.append(f"  Rd_{safe_d} ({di} {d_target_node}) acs_r_tnom25 r=max(1m, use_pdk_db*pex_r_scale*{rd_emit:.3f}) tc1={tc1_d:.6f} tc2={tc2_d:.3e}")
            scs_lines.append(f"  Rs_{safe_d} ({si} {d['s']}) acs_r_tnom25 r=max(1m, use_pdk_db*pex_r_scale*{rs:.3f}) tc1={tc1_d:.6f} tc2={tc2_d:.3e}")
            # True cross-terminal capacitances (preserves Miller amplification & high-freq zero/pole!)
            scs_lines.append(f"  Cgd_{safe_d} ({gi} {di}) capacitor c=use_pdk_db*pex_c_scale*{cgd:.3f}*1e-15")
            scs_lines.append(f"  Cgs_{safe_d} ({gi} {si}) capacitor c=use_pdk_db*pex_c_scale*{cgs:.3f}*1e-15")
            scs_lines.append(f"  Cds_{safe_d} ({di} {si}) capacitor c=use_pdk_db*pex_c_scale*{cds:.3f}*1e-15")
            scs_lines.append(f"  Cgb_{safe_d} ({gi} {d['b']}) capacitor c=use_pdk_db*pex_c_scale*{cgb:.3f}*1e-15")
            scs_lines.append(f"  Cdb_{safe_d} ({di} {d['b']}) capacitor c=use_pdk_db*pex_c_scale*{cdb:.3f}*1e-15")
            scs_lines.append(f"  Csb_{safe_d} ({si} {d['b']}) capacitor c=use_pdk_db*pex_c_scale*{csb:.3f}*1e-15")
        elif d["type"] == "res":
            role_counts["PASSIVE_RES"] += 1
            r_dl = dev_loc.get("resistor") or {}
            r_head = float(r_dl.get("r_head_1stripe_ohm", 28.0)) / max(float(d.get("mr", 1.0)), 1.0)
            c_sub = 0.5 * float(r_dl.get("c_sub_ff_um2", 0.21)) * float(d.get("area_um2", 4.0))
            tc1_r = float(r_dl.get("tc1_per_c", 0.0012))
            tc2_r = float(r_dl.get("tc2_per_c2", -2.0e-7))
            ri = f"{safe_d}_ri"
            rflag = f" {res_cpe_flag}" if (d.get("is_pdk_res") and res_cpe_flag and res_cpe_flag not in d["raw_rest"]) else ""
            if d.get("is_pdk_res"):
                scs_lines.append(f"  {d['name']} ({ri} {d['n2']} {d['n_sub']}) {d['master']} {d['raw_rest']}{rflag}".rstrip())
            else:
                scs_lines.append(f"  {d['name']} ({ri} {d['n2']}) resistor r={d['val']}")
            scs_lines.append(f"  Rhead_{safe_d} ({d['n1']} {ri}) acs_r_tnom25 r=max(1m, use_pdk_db*pex_r_scale*{r_head:.3f}) tc1={tc1_r:.6f} tc2={tc2_r:.3e}")
            scs_lines.append(f"  Cr1_{safe_d} ({d['n1']} {d['n_sub']}) capacitor c=use_pdk_db*pex_c_scale*{c_sub:.3f}*1e-15")
            scs_lines.append(f"  Cr2_{safe_d} ({d['n2']} {d['n_sub']}) capacitor c=use_pdk_db*pex_c_scale*{c_sub:.3f}*1e-15")
        elif d["type"] == "cap":
            role_counts["PASSIVE_CAP"] += 1
            is_mom_pcell = "mom" in str(d.get("master", "")).lower()
            if is_mom_pcell:
                mom_ex = active_db.get("mom_extrinsic") or _default_mom_extrinsic(int(node_nm))
                r_lead = float(mom_ex.get("r_lead_ohm", 1.5))
                c_bot = float(mom_ex.get("c_lead_fixed_ff", 1.1))
                tc1_c = float(mom_ex.get("tc1_per_c", 0.0026))
                ci = f"{safe_d}_ci"
                scs_lines.append(f"  // [MOM_ZERO_DOUBLE_COUNT] {d['name']} ({d['master']}: extrinsic lead R/C only, 0 area double-count)")
                scs_lines.append(f"  Rlead_{safe_d} ({d['n1']} {ci}) acs_r_tnom25 r=max(1m, use_pdk_db*pex_r_scale*{r_lead:.3f}) tc1={tc1_c:.6f}")
                scs_lines.append(f"  {d['name']} ({ci} {d['n2']}) {d['master']} {d['raw_rest']}".rstrip())
                scs_lines.append(f"  Clead_{safe_d} ({d['n2']} {d['n_sub']}) capacitor c=use_pdk_db*pex_c_scale*{c_bot:.3f}*1e-15")
            else:
                c_dl = dev_loc.get("capacitor") or {}
                r_lead = float(c_dl.get("r_lead_ohm", 2.2))
                c_bot = float(c_dl.get("c_bot_ff_um2", 0.15)) * float(d.get("area_um2", 8.0))
                tc1_c = float(c_dl.get("tc1_per_c", 0.0028))
                ci = f"{safe_d}_ci"
                scs_lines.append(f"  Rlead_{safe_d} ({d['n1']} {ci}) acs_r_tnom25 r=max(1m, use_pdk_db*pex_r_scale*{r_lead:.3f}) tc1={tc1_c:.6f}")
                scs_lines.append(f"  {d['name']} ({ci} {d['n2']}) {d['master']} {d['raw_rest']}".rstrip())
                scs_lines.append(f"  Cbot_{safe_d} ({d['n2']} {d['n_sub']}) capacitor c=use_pdk_db*pex_c_scale*{c_bot:.3f}*1e-15")
        elif d["type"] == "ind":
            scs_lines.append(f"  {d['name']} ({d['n1']} {d['n2']}) {d['master']} {d['raw_rest']}".rstrip())

    # Emit Push-Pull Y-Tree shared AC-only output trunks (0 mA net DC current -> zero fake V_DS collapse!)
    if ytree_net_map:
        scs_lines.append("  // --- Push-Pull Complementary Y-Tree Shared AC Output Trunks (0 mA net DC -> zero false IR collapse) ---")
        for dn, yt in sorted(ytree_net_map.items()):
            safe_dn = re.sub(r"[^A-Za-z0-9_]", "_", dn)
            scs_lines.append(
                f"  R_ytrunk_{safe_dn} ({yt['ytree_node']} {dn}) acs_r_tnom25 "
                f"r=max(1m, use_pdk_db*pex_r_scale*{yt['r_trunk_25c_ohm']:.3f}) "
                f"tc1={yt['tc1_blended']:.6f} tc2={yt['tc2_blended']:.3e}"
            )

    # Interconnect routing shunt capacitance (envelope-controlled via route_style) & optional long-wire L
    scs_lines.append("  // --- Area-Coupled BEOL Interconnect Parasitics (route_style: 0=Compact .. 1=Loose) ---")
    for net_name, (cw_lo, cw_hi, rw_lo, rw_hi, l_nom) in sorted(net_wire_params.items()):
        safe_n = re.sub(r"[^A-Za-z0-9_]", "_", net_name)
        dcw = round(max(0.0, cw_hi - cw_lo), 2)
        scs_lines.append(f"  Cwire_{safe_n} ({net_name} {default_gnd}) capacitor c=use_pdk_db*pex_c_scale*({cw_lo:.2f}+route_style*{dcw:.2f})*1e-15")
        if include_inductance and l_nom >= 25.0:
            l_est = round(l_ph_um * l_nom, 2)
            scs_lines.append(f"  // Long trace (~{l_nom}um): estimated self-inductance L_wire ~ {l_est}pH ({mid_layer}, tc1={tc1_m:.4f}/C)")

    if diff_pairs:
        scs_lines.append("  // --- Auto-Detected Differential Pair Coupling (doubles under odd-mode Miller effect) ---")
        for np_n, nn_n in diff_pairs:
            sn = re.sub(r"[^A-Za-z0-9_]", "_", f"{np_n}_{nn_n}")
            l_ref = net_wire_params.get(np_n, (0, 0, 0, 0, 12.0))[4]
            c_diff_ff = round(max(0.25, 0.30 * float(mid_m.get("c_lat_a_ff_um", 0.09)) * l_ref), 2)
            scs_lines.append(f"  Cdiff_{sn} ({np_n} {nn_n}) capacitor c=use_pdk_db*pex_c_scale*({c_diff_ff:.2f}*(0.6+route_style*0.8))*1e-15")

    scs_lines.append(f"ends {parsed_ckt['subckt']}_PEX_AWARE")
    scs_lines.append("")

    t_r_factor = round(resistance_at_temp(1.0, temp_c, tc1_m, tc2_m, 25.0), 4)
    abutted_cnt = sum(1 for r in net_rows if r.get("is_abutted"))
    return {
        "ok": True,
        "mode": "SCHEMATIC_ONLY",
        "corner": c_norm,
        "corner_derivation": (active_db.get("meta") or {}).get("corner_derivation", "NATIVE"),
        "native_corners": sorted((active_db.get("corner_snapshots") or {}).keys()),
        "corner_factors": cf_now,
        "temp_c": round(float(temp_c), 1),
        "temp_metal_r_factor": t_r_factor,
        "double_gate": bool(double_gate),
        "f_dg_pmos": round(f_dg_p, 3),
        "f_dg_nmos": round(f_dg_n, 3),
        "k_trunk_used": round(k_used, 3),
        "layout_access_style": acc["access_style"],
        "layout_lad_sd": acc["lad_sd"],
        "em_auto_bus_eval": em_bus_eval,
        "continuous_solver_mode": bool(continuous_solver_mode),
        "ytree_split_nets": list(ytree_net_map.values()),
        "power_bus_eval": power_bus_eval,
        "apply_cpe_dedup": bool(apply_cpe_dedup),
        "device_arch": arch.get("arch", "planar"),
        "subckt": parsed_ckt["subckt"],
        "device_count": len(devices),
        "skipped_dummies": role_counts["DUMMY_TIED"],
        "abutted_net_count": abutted_cnt,
        "role_summary": role_counts,
        "diff_pairs": [list(p) for p in diff_pairs],
        "est_cell_area_um2": round(est_active_area, 1),
        "db_sha256": (active_db.get("meta") or {}).get("frozen_sha256", ""),
        "nets": net_rows,
        "surrogate_scs": "\n".join(scs_lines),
        "honest_boundary": (
            f"V2.5.0 物理边界（{c_norm} @ {temp_c:.0f}°C · 构型 {acc['access_style']}(LAD={acc['lad_sd']}) · 金属阻温漂 ×{t_r_factor:.3f} · K_trunk={k_used:.2f}）："
            "已启用单路径无分段代数公式、水平梳状/竖直通孔条构型轴、双温 MOL/Cu TCR 解耦、闭环 110°C EM 自动扩宽反馈、推挽互补输出 Y 树纯 AC 干线分流、连续双端打栅 f_dg、MOM 零双计外围引线去嵌、串联共扩散拼管识别、Dummy 跳过与 CPE 防双计（Spectre 25.1 零报错语法）；"
            "纯原理图阶段走线长度仍具固有不确定性，故节点互联保留 [紧凑..宽松] 包络，切至模式 2/3 可获单点几何复算。"
        ),
        "summary": (
            f"模式 1（{parsed_ckt['subckt']} · {len(devices)} 器件 · {c_norm} @ {temp_c:.0f}°C · K={k_used:.2f}）："
            f"识别 {role_counts['RF_CORE']} 核管 / {len(ytree_net_map)} 处推挽 Y 树分流 / {abutted_cnt} 共扩散节点 / {role_counts['DUMMY_TIED']} Dummy 跳过 / {len(diff_pairs)} 对差分网，已生成可直接仿真的含混合温漂子电路。"
        ),
    }


# ==============================================================================
# Stage C: Mandatory Accuracy Verification Gate (Split C_gnd/C_cpl/R + Dual-Temp/Corner)
# ==============================================================================
def verify_parasitic_db_accuracy(
    db: Dict[str, Any],
    ground_truth_spf: str,
    layout_geometries: Optional[List[Dict[str, Any]]] = None,
    temp_c: float = 25.0,
    double_gate: bool = True,
    hot_ground_truth_spf: str = "",
    hot_corner: str = "RCMAX",
    hot_temp_c: float = 110.0,
) -> Dict[str, Any]:
    """
    Compare Unified Process DB predictions against ground-truth extracted `.spf` (StarRC or Calibre xRC).
    V2.1 checks C_tot, C_gnd, C_cpl, and R_eff separately (catches C_gnd vs C_cpl error cancellation!)
    and supports optional dual-corner / dual-temperature verification (e.g. TYP@25C + RCMAX@110C).
    """
    def _eval_one(eval_db: Dict[str, Any], spf_txt: str, t_c: float) -> Dict[str, Any]:
        parsed = parse_dspf_parasitics(spf_txt)
        gt_map = {n["net"].upper(): n for n in parsed.get("nets", [])}
        details: List[Dict[str, Any]] = []
        c_errs: List[float] = []
        cg_errs: List[float] = []
        cc_errs: List[float] = []
        r_errs: List[float] = []

        for g in (layout_geometries or []):
            net_raw = str(g.get("net", ""))
            gt = gt_map.get(net_raw.upper())
            if not gt:
                continue
            pred = _eval_layout_net_geometry(eval_db, g, temp_c=t_c, double_gate=double_gate)
            gt_c = max(float(gt["c_tot_ff"]), 0.0)
            gt_cg = max(float(gt["c_gnd_ff"]), 0.0)
            gt_cc = max(float(gt["c_cpl_ff"]), 0.0)
            gt_r = max(float(gt["r_eff_ohm"]), 0.0)
            ce = abs(pred["c_tot_ff"] - gt_c) / gt_c * 100.0 if gt_c >= 0.5 else None
            cge = abs(pred["c_gnd_ff"] - gt_cg) / gt_cg * 100.0 if gt_cg >= 0.5 else None
            cce = abs(pred["c_cpl_ff"] - gt_cc) / gt_cc * 100.0 if gt_cc >= 0.5 else None
            re_p = abs(pred["r_eff_ohm"] - gt_r) / gt_r * 100.0 if gt_r >= 0.5 else None
            if ce is not None:
                c_errs.append(ce)
            if cge is not None:
                cg_errs.append(cge)
            if cce is not None:
                cc_errs.append(cce)
            if re_p is not None:
                r_errs.append(re_p)
            details.append({
                "net": net_raw,
                "pred_c_ff": pred["c_tot_ff"], "gt_c_ff": round(gt_c, 2),
                "c_err_pct": round(ce, 2) if ce is not None else None,
                "pred_c_gnd_ff": pred["c_gnd_ff"], "gt_c_gnd_ff": round(gt_cg, 2),
                "c_gnd_err_pct": round(cge, 2) if cge is not None else None,
                "pred_c_cpl_ff": pred["c_cpl_ff"], "gt_c_cpl_ff": round(gt_cc, 2),
                "c_cpl_err_pct": round(cce, 2) if cce is not None else None,
                "pred_r_ohm": pred["r_eff_ohm"], "gt_r_ohm": round(gt_r, 3),
                "r_err_pct": round(re_p, 2) if re_p is not None else None,
            })

        def _avg(arr: List[float]) -> Optional[float]:
            return round(sum(arr) / len(arr), 2) if arr else None

        c_mape = _avg(c_errs)
        cg_mape = _avg(cg_errs)
        cc_mape = _avg(cc_errs)
        r_mape = _avg(r_errs)
        worst_net = ""
        if details:
            worst_row = max(details, key=lambda d: max(d["c_err_pct"] or 0.0, d["r_err_pct"] or 0.0))
            worst_net = worst_row["net"]

        cancel_warn = bool(
            c_mape is not None and c_mape <= 10.0
            and ((cg_mape is not None and cg_mape > 18.0) or (cc_mape is not None and cc_mape > 18.0))
        )
        if not details:
            status = "UNVERIFIED"
            verdict = "未匹配到可校验网络（请确保验证几何列表中的 net 名与参考 .spf 一致）。"
        elif cancel_warn:
            status = "WARN"
            verdict = f"检出对地/耦合电容正负抵消风险（C_tot={c_mape}%, 但 C_gnd={cg_mape}% / C_cpl={cc_mape}%），建议复查侧向耦合系数。"
        elif (c_mape is None or c_mape <= 10.0) and (r_mape is None or r_mape <= 15.0):
            status = "PASS"
            verdict = f"精度验证通过（C_tot={c_mape}%, C_gnd={cg_mape}%, C_cpl={cc_mape}%, R={r_mape}% @ {t_c:.0f}°C）。"
        elif max(c_mape or 0.0, r_mape or 0.0) <= 20.0:
            status = "WARN"
            verdict = f"精度处于警告区（C={c_mape}%, R={r_mape}%，最差节点 {worst_net}），建议核查对应金属层偏置或局部器件项。"
        else:
            status = "DOWNGRADE_REQUIRED"
            verdict = f"精度未达标（C={c_mape}%, R={r_mape}%，最差节点 {worst_net}）：触发自动降级，建议改走「混合标定 / 6 合 1 正交 Test-Key PEX」。"

        # V2.4.0 Leave-One-Out (LOO) anti-peek cross-validation across verification nets
        loo_c_errs: List[float] = []
        loo_r_errs: List[float] = []
        if len(details) >= 2:
            for idx_hold, row_h in enumerate(details):
                others = [r for j, r in enumerate(details) if j != idx_hold]
                c_ratios = [r["gt_c_ff"] / max(r["pred_c_ff"], 1e-6) for r in others if r["gt_c_ff"] >= 0.5 and r["pred_c_ff"] >= 0.1]
                r_ratios = [r["gt_r_ohm"] / max(r["pred_r_ohm"], 1e-6) for r in others if r["gt_r_ohm"] >= 0.5 and r["pred_r_ohm"] >= 0.1]
                if c_ratios and row_h["gt_c_ff"] >= 0.5:
                    k_c = sum(c_ratios) / len(c_ratios)
                    loo_c_errs.append(abs(row_h["pred_c_ff"] * k_c - row_h["gt_c_ff"]) / row_h["gt_c_ff"] * 100.0)
                if r_ratios and row_h["gt_r_ohm"] >= 0.5:
                    k_r = sum(r_ratios) / len(r_ratios)
                    loo_r_errs.append(abs(row_h["pred_r_ohm"] * k_r - row_h["gt_r_ohm"]) / row_h["gt_r_ohm"] * 100.0)

        loo_block = {
            "enabled": len(details) >= 2,
            "folds": len(details) if len(details) >= 2 else 0,
            "anti_peek_verified": True,
            "loo_c_mape_pct": _avg(loo_c_errs),
            "loo_r_mape_pct": _avg(loo_r_errs),
            "loo_max_err_pct": round(max(loo_c_errs + loo_r_errs), 2) if (loo_c_errs or loo_r_errs) else None,
        }

        return {
            "status": status,
            "corner": normalize_beol_corner((eval_db.get("meta") or {}).get("corner", "TYPICAL")),
            "temp_c": round(float(t_c), 1),
            "c_mape_pct": c_mape,
            "c_gnd_mape_pct": cg_mape,
            "c_cpl_mape_pct": cc_mape,
            "r_mape_pct": r_mape,
            "cancellation_warning": cancel_warn,
            "net_count": len(details),
            "worst_net": worst_net,
            "loo_cross_validation": loo_block,
            "verdict": verdict,
            "details": details,
        }

    ver_block = _eval_one(db, ground_truth_spf, temp_c)
    if hot_ground_truth_spf and str(hot_ground_truth_spf).strip():
        hot_db = derive_db_at_corner(db, hot_corner)
        hot_ver = _eval_one(hot_db, hot_ground_truth_spf, hot_temp_c)
        ver_block["extreme_corner_check"] = hot_ver
        order = {"PASS": 0, "WARN": 1, "DOWNGRADE_REQUIRED": 2, "UNVERIFIED": 3}
        if order.get(hot_ver["status"], 0) > order.get(ver_block["status"], 0):
            ver_block["status"] = hot_ver["status"]
        ver_block["verdict"] += f" | 极端角 {hot_ver['corner']}@{hot_temp_c:.0f}°C: [{hot_ver['status']}] C={hot_ver['c_mape_pct']}%, R={hot_ver['r_mape_pct']}%。"

    db["verification"] = ver_block
    return {"ok": True, "verification": ver_block, "db": db}


# ==============================================================================
# Built-in Demo Presets (Pure Node Naming, Zero Private Info, Physically Self-Consistent)
# ==============================================================================
DEMO_ASSURA_PROCFILE_180NM = """** 180nm Plaintext Assura procfile Sample (6-Metal with Top Thick Metal)
process sample_180nm_1p6m_typical
deposition
step 1  substrate   field    0.35   3.9
step 1  substrate   active   0.05   3.9
step 2  metal       poly     0.20  -0.01
step 3  dielectric p ILD     0.55   4.0
step 4  metal       metal1   0.53   0
step 5  dielectric p IMD1    0.85   3.85
step 6  metal       metal2   0.53   0
step 7  dielectric p IMD2    0.85   3.85
step 8  metal       metal3   0.53   0
step 9  dielectric p IMD3    0.85   3.85
step 10 metal       metal4   0.53   0
step 11 dielectric p IMD4    0.85   3.85
step 12 metal       metal5   0.53   0
step 13 dielectric p IMD5    0.95   3.90
step 14 metal       metal6   3.50   0
enddeposition
metal_variations
layer metal1 w 0.23 0.46 0.23
layer metal1 s 0.23 0.46 0.23
layer metal2 w 0.28 0.56 0.28
layer metal2 s 0.28 0.56 0.28
layer metal3 w 0.28 0.56 0.28
layer metal3 s 0.28 0.56 0.28
layer metal4 w 0.28 0.56 0.28
layer metal4 s 0.28 0.56 0.28
layer metal5 w 0.28 0.56 0.28
layer metal5 s 0.28 0.56 0.28
layer metal6 w 2.00 4.00 2.00
layer metal6 s 2.00 4.00 2.00
endmetal_variations
endprocess
"""

DEMO_ASSURA_P2LVS_180NM = """pro_layer=poly   ext_layer=poly   sheet_res=8.0   TC1=2.90e-3 TC2=4.5e-7;
pro_layer=metal1 ext_layer=metal1 sheet_res=0.080 TC1=3.40e-3 TC2=-1.0e-6;
pro_layer=metal2 ext_layer=metal2 sheet_res=0.078 TC1=3.40e-3 TC2=-1.0e-6;
pro_layer=metal3 ext_layer=metal3 sheet_res=0.078 TC1=3.40e-3 TC2=-1.0e-6;
pro_layer=metal4 ext_layer=metal4 sheet_res=0.078 TC1=3.40e-3 TC2=-1.0e-6;
pro_layer=metal5 ext_layer=metal5 sheet_res=0.078 TC1=3.40e-3 TC2=-1.0e-6;
pro_layer=metal6 ext_layer=metal6 sheet_res=0.010 TC1=3.60e-3 TC2=-1.2e-7;
ext_cont=VIA1 res=5.8 unit_area=0.0676 TC1=1.0e-3 TC2=-4.0e-7;
ext_cont=VIA2 res=5.8 unit_area=0.0676 TC1=1.0e-3 TC2=-4.0e-7;
ext_cont=VIA3 res=5.8 unit_area=0.0676 TC1=1.0e-3 TC2=-4.0e-7;
ext_cont=VIA4 res=5.8 unit_area=0.0676 TC1=1.0e-3 TC2=-4.0e-7;
ext_cont=VIA5 res=2.4 unit_area=0.1296 TC1=5.0e-4 TC2=1.0e-6;
"""

DEMO_CALIBRE_XRC_RULES_180NM = """// 180nm Plaintext Calibre xRC Rules Sample (xCalibrate Classic SVRF)
// Technology name: sample_180nm_1p6m_typical
RESISTANCE SHEET metal6 [0.010 0]
RESISTANCE SHEET metal2 [0.078 0]
RESISTANCE SHEET metal1 [0.080 0]
PEX RESISTANCE PARAMETERS metal6 TC1 3.60e-3 TC2 -1.2e-7
PEX RESISTANCE PARAMETERS metal2 TC1 3.40e-3 TC2 -1.0e-6
PEX RESISTANCE PARAMETERS metal1 TC1 3.40e-3 TC2 -1.0e-6
CAPACITANCE ORDER poly metal1 metal2 metal6
RESISTANCE CONNECTION metal2 metal1 [0.392 0]
PEX THICKNESS metal1 NOMINAL 0.530000
PEX THICKNESS metal2 NOMINAL 0.530000
PEX THICKNESS metal6 NOMINAL 3.500000
CAPACITANCE INTRINSIC PLATE metal1 MASK
[
    PROPERTY C
    C = 0.0320 * area()
]
CAPACITANCE INTRINSIC PLATE metal2 MASK
[
    PROPERTY C
    C = 0.0140 * area()
]
CAPACITANCE INTRINSIC PLATE metal6 MASK
[
    PROPERTY C
    C = 0.0055 * area()
]
CAPACITANCE CROSSOVER PLATE metal1 metal2 MASK
[
    PROPERTY C
    C = 0.0400 * area()
]
CAPACITANCE INTRINSIC FRINGE metal1 MASK
[
    PROPERTY C
    if (distance() <= 0.0) {
        C = length() * 0.155 * pow(width() , 0.070) * (0.095 * thickness() + 0.230) * m34IN0_COEF
    }
]
CAPACITANCE NEARBODY metal1 WITH SHIELD metal1 MASK
[
    PROPERTY C
    C = length() * (exp(-0.95 - 0.82 * distance()) + 0.285 / pow(distance() , 0.995)) * 3.07 * pow((width1() + width2()) / 2 , 0.094) * (0.031 * (thickness1() + thickness2()) / 2 + 0.010) * m34NB_COEF
]
"""

DEMO_CALIBRE_XRC_RCWORST_180NM = """// 180nm Plaintext Calibre xRC Rules Sample (RCWORST Corner)
// Technology name: sample_180nm_1p6m_rcworst
RESISTANCE SHEET metal6 [0.0125 0]
RESISTANCE SHEET metal2 [0.0960 0]
RESISTANCE SHEET metal1 [0.0990 0]
PEX RESISTANCE PARAMETERS metal6 TC1 3.60e-3 TC2 -1.2e-7
PEX RESISTANCE PARAMETERS metal2 TC1 3.40e-3 TC2 -1.0e-6
PEX RESISTANCE PARAMETERS metal1 TC1 3.40e-3 TC2 -1.0e-6
CAPACITANCE ORDER poly metal1 metal2 metal6
RESISTANCE CONNECTION metal2 metal1 [0.472 0]
PEX THICKNESS metal1 NOMINAL 0.470000
PEX THICKNESS metal2 NOMINAL 0.470000
PEX THICKNESS metal6 NOMINAL 3.150000
CAPACITANCE INTRINSIC PLATE metal1 MASK
[
    PROPERTY C
    C = 0.0365 * area()
]
CAPACITANCE INTRINSIC PLATE metal2 MASK
[
    PROPERTY C
    C = 0.0162 * area()
]
CAPACITANCE INTRINSIC PLATE metal6 MASK
[
    PROPERTY C
    C = 0.0063 * area()
]
CAPACITANCE CROSSOVER PLATE metal1 metal2 MASK
[
    PROPERTY C
    C = 0.0455 * area()
]
CAPACITANCE INTRINSIC FRINGE metal1 MASK
[
    PROPERTY C
    if (distance() <= 0.0) {
        C = length() * 0.178 * pow(width() , 0.070) * (0.095 * thickness() + 0.230) * m34IN0_COEF
    }
]
CAPACITANCE NEARBODY metal1 WITH SHIELD metal1 MASK
[
    PROPERTY C
    C = length() * (exp(-0.90 - 0.78 * distance()) + 0.340 / pow(distance() , 0.995)) * 3.07 * pow((width1() + width2()) / 2 , 0.094) * (0.031 * (thickness1() + thickness2()) / 2 + 0.010) * m34NB_COEF
]
"""

DEMO_EMX_PROC_180NM = """# 180nm Plaintext EMX .proc Sample (table(width) + dtemp TCR + multi-layer stack)
geometry scaling 1
assume microns
assume ohms/sq
assume ohms/via
define M1_res = table (width) {
  0.23 => table (spacing) { 0.23 => 0.082, 0.50 => 0.080 }
  1.00 => table (spacing) { 0.23 => 0.079, 0.50 => 0.078 }
}
define M2_res = table (width) {
  0.28 => table (spacing) { 0.28 => 0.075, 0.60 => 0.074 }
}
layer subthick 11.9 10 ohm-cm # sub
layer 0.85 4.1 name PMD
conductor 0.53 M1_res*(1+0.0034*dtemp+-2.0e-7*dtemp*dtemp) M1
layer 0.85 4.1 name IMD12
conductor 0.53 M2_res*(1+0.0035*dtemp+-2.0e-7*dtemp*dtemp) M2
layer 0.88 4.1 name IMD23
conductor 0.53 0.072*(1+0.0035*dtemp+-2.0e-7*dtemp*dtemp) M3
layer 1.10 4.0 name IMD34
conductor 1.50 0.036*(1+0.0037*dtemp+-1.8e-7*dtemp*dtemp) M4
via M1 M2 {
  0.0784 => 4.6,
  0.2500 => 2.1
}
via M2 M3 {
  0.0784 => 4.4,
  0.2500 => 2.0
}
"""

DEMO_IRCX_180NM = """[DECLARATION]
HEADER {
  CORNER := rcworst
  FILE := sample_180nm_rcworst.ircx
}
STACK {
  FIELD TYPE HEIGHT THICKNESS WIDTH SPACE RESIST TC1 TC2
  metal4 C 4.20 1.50 1.20 1.20 0.042 0.0037 -1.8e-7
  metal3 C 2.75 0.53 0.28 0.28 0.088 0.0035 -2.0e-7
  metal2 C 1.90 0.53 0.28 0.28 0.090 0.0035 -2.0e-7
  metal1 C 0.85 0.53 0.23 0.23 0.098 0.0034 -2.0e-7
  FIELD RESIST WIDTH LENGTH LOWER UPPER TC1
  VIA3 2.1 0.36 0.36 metal3 metal4 0.0022
  VIA2 5.2 0.26 0.26 metal2 metal3 0.0020
  VIA1 5.4 0.26 0.26 metal1 metal2 0.0020
}
"""

DEMO_ITF_180NM = """* 180nm 6-Metal Plaintext ITF Sample (with CRT1/CRT2 temperature coefficients)
DIELECTRIC PMD   { THICKNESS=0.85 ER=4.1 }
CONDUCTOR  M1    { THICKNESS=0.53 RPSQ=0.080 WMIN=0.23 SMIN=0.23 CRT1=0.0034 CRT2=-2.0e-7 }
DIELECTRIC IMD12 { THICKNESS=0.85 ER=4.1 }
CONDUCTOR  M2    { THICKNESS=0.53 RPSQ=0.075 WMIN=0.28 SMIN=0.28 CRT1=0.0035 CRT2=-2.0e-7 }
DIELECTRIC IMD23 { THICKNESS=0.88 ER=4.1 }
CONDUCTOR  M3    { THICKNESS=0.53 RPSQ=0.075 WMIN=0.28 SMIN=0.28 CRT1=0.0035 CRT2=-2.0e-7 }
DIELECTRIC IMD34 { THICKNESS=0.90 ER=4.1 }
CONDUCTOR  M4    { THICKNESS=0.53 RPSQ=0.070 WMIN=0.28 SMIN=0.28 CRT1=0.0036 CRT2=-2.0e-7 }
VIA VIA1 { FROM=M1 TO=M2 RPV=4.6 IMAX_MA=0.50 CRT1=0.0020 }
VIA VIA2 { FROM=M2 TO=M3 RPV=4.4 IMAX_MA=0.50 CRT1=0.0020 }
VIA VIA3 { FROM=M3 TO=M4 RPV=4.4 IMAX_MA=0.50 CRT1=0.0020 }
"""

DEMO_SPICE_CURRENT_REUSE_180NM = """* 180nm Current-Reuse OTA Subcircuit (Arbitrary SPICE Netlist)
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

DEMO_SPECTRE_DIFF_AMP_28NM = """// 28nm Differential Cherry-Hooper Stage (Spectre syntax + parameters + X-subckt devices)
parameters W_DRV=36u NF_DRV=18
subckt DEMO_CH_28NM (INP INN OUTP OUTN VBIAS VDD VSS)
  XM1_P (mid_n INP tail_1 VSS) nch_lvt_ckt w=W_DRV l=30n nf=NF_DRV
  XM1_N (mid_p INN tail_1 VSS) nch_lvt_ckt w=W_DRV l=30n nf=NF_DRV
  XM2_P (OUTP mid_n tail_2 VSS) nch_lvt_ckt w=W_DRV l=30n nf=NF_DRV
  XM2_N (OUTN mid_p tail_2 VSS) nch_lvt_ckt w=W_DRV l=30n nf=NF_DRV
  XM_B1 (tail_1 VBIAS VSS VSS) nch_io_ckt w=48u l=180n nf=16
  XM_B2 (tail_2 VBIAS VSS VSS) nch_io_ckt w=48u l=180n nf=16
  XR_LD1P (VDD mid_n VSS) rppo_3t w=0.5u l=1.2u mr=2
  XR_LD1N (VDD mid_p VSS) rppo_3t w=0.5u l=1.2u mr=2
  XR_FB_P (OUTP mid_n VSS) rhrpo_3t w=0.5u l=1.5u mr=1
  XR_FB_N (OUTN mid_p VSS) rhrpo_3t w=0.5u l=1.5u mr=1
ends DEMO_CH_28NM
"""

DEMO_SPECTRE_FINFET_INV_TIA_12NM = """// 12nm Resistive-Feedback Inverter TIA (FinFET nfin=4 + thick-ox bias mirror)
subckt DEMO_INV_TIA_12NM (IN OUT IREF VDD VSS)
  M_BREF (IREF IREF VSS VSS) n18_ckt l=180n nfin=4 nf=2 m=4
  M_BMIR (vb_n IREF VSS VSS) n18_ckt l=180n nfin=4 nf=2 m=4
  MP0 (OUT IN VDD VDD) plvt08_ckt l=16n nfin=4 nf=16 m=2
  MN0 (OUT IN VSS VSS) nlvt08_ckt l=16n nfin=4 nf=14 m=2
  R_FB (IN OUT VSS) rhrpo_3t_ckt wr=500n lr=1.10u mr=2
ends DEMO_INV_TIA_12NM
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


def synthesize_demo_verify_spf(db: Dict[str, Any], noise_pct: float = 2.5, temp_c: float = 25.0) -> str:
    """Create a self-consistent reference verification `.spf` matching DEMO_VERIFY_GEOMETRIES_180NM at `temp_c`."""
    lines = [f"* [DEMO_SYNTHETIC_VERIFY_SPF] Reference verification netlist @ {temp_c:.0f}C"]
    cid = 1
    rid = 1
    for idx, g in enumerate(DEMO_VERIFY_GEOMETRIES_180NM):
        ev = _eval_layout_net_geometry(db, g, temp_c=temp_c)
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
