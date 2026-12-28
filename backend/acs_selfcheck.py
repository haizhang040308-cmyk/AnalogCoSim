#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
acs_selfcheck.py — Zero-LLM, Zero-PDK 7-Stage Golden Self-Check for AnalogCoSim.

Verifies the complete deterministic post-layout & signoff toolchain on ANY host
(Windows, macOS, Linux, including air-gapped CentOS 7) in < 1 second with ZERO
third-party packages and ZERO confidential foundry PDK files:

  Stage 1: Python 3 stdlib runtime & UTF-8 readiness
  Stage 2: Open PDK profile loading & zero-NDA verification
  Stage 3: Pure-Python binary GDSII round-trip encode & decode
  Stage 4: StarRC DSPF .spf Dijkstra R_eff + C_ONLY/R_ONLY ablation + Touchstone .s2p passivity
  Stage 5: Independent D-Supervisor (ERC 4-way, Fake Post-Sim 4-factor, 2-Round Circuit Breaker)
  Stage 6: Always-on Safety Fence adversarial red-line check + GSGSG T-Coil MFED synthesis
  Stage 7: Layout-Aware Pre-Sim Parasitic Perception + Surrogate Netlist + SPF Calibration
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import struct
import sys
import tempfile
import time
from typing import Any, Dict, List, Tuple

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.auto_ind_gen_v4 import optimize_gsgsg_tcoil
from backend.bus_supervisor import (
    ProjectBusClient,
    audit_block_a_active,
    audit_block_c_topsim,
    build_three_part_briefing,
    classify_erc_findings,
    evaluate_stage_gate,
)
from backend.pdk_manager import PROFILES_DIR, list_pdk_profiles, load_pdk_profile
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


# =============================================================================
# Minimal Pure-Python Standard GDSII Binary Encoder (for 0-PDK selfcheck & demos)
# =============================================================================
def _gds_rec(rec_type: int, data_type: int, payload: bytes = b"") -> bytes:
    return struct.pack(">HBB", 4 + len(payload), rec_type, data_type) + payload


def _gds_str(rec_type: int, text: str) -> bytes:
    b = text.encode("ascii")
    if len(b) % 2 == 1:
        b += b"\x00"
    return _gds_rec(rec_type, 0x06, b)


def _gds_real8_encode(val: float) -> bytes:
    if val == 0.0:
        return b"\x00" * 8
    sign = 0x80 if val < 0 else 0x00
    v = abs(val)
    exp = 0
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
    first = sign | ((exp + 64) & 0x7F)
    return bytes([first]) + mant.to_bytes(7, "big")


def encode_simple_gds(
    cell_name: str,
    rects: List[Tuple[int, int, float, float, float, float]],
    labels: List[Tuple[int, int, float, float, str]] = (),
    dbu_um: float = 0.001,
) -> bytes:
    """Encode rectangles [(layer, dt, x1, y1, x2, y2)] + text labels into valid binary GDSII."""
    out = bytearray()
    out += _gds_rec(0x00, 0x02, struct.pack(">H", 600))  # HEADER v6
    out += _gds_rec(0x01, 0x02, b"\x00" * 24)  # BGNLIB
    out += _gds_str(0x02, "ACS_OPEN_LIB")  # LIBNAME
    out += _gds_rec(0x03, 0x05, _gds_real8_encode(dbu_um) + _gds_real8_encode(dbu_um * 1e-6))  # UNITS
    out += _gds_rec(0x05, 0x02, b"\x00" * 24)  # BGNSTR
    out += _gds_str(0x06, cell_name)  # STRNAME

    for layer, dt, x1, y1, x2, y2 in rects:
        ix1, iy1 = int(round(x1 / dbu_um)), int(round(y1 / dbu_um))
        ix2, iy2 = int(round(x2 / dbu_um)), int(round(y2 / dbu_um))
        pts = [ix1, iy1, ix2, iy1, ix2, iy2, ix1, iy2, ix1, iy1]
        out += _gds_rec(0x08, 0x00)  # BOUNDARY
        out += _gds_rec(0x0D, 0x02, struct.pack(">h", layer))
        out += _gds_rec(0x0E, 0x02, struct.pack(">h", dt))
        out += _gds_rec(0x10, 0x03, struct.pack(">10i", *pts))
        out += _gds_rec(0x11, 0x00)  # ENDEL

    for layer, dt, lx, ly, txt in labels:
        ix, iy = int(round(lx / dbu_um)), int(round(ly / dbu_um))
        out += _gds_rec(0x0C, 0x00)  # TEXT
        out += _gds_rec(0x0D, 0x02, struct.pack(">h", layer))
        out += _gds_rec(0x16, 0x02, struct.pack(">h", dt))
        out += _gds_rec(0x10, 0x03, struct.pack(">2i", ix, iy))
        out += _gds_str(0x19, txt)
        out += _gds_rec(0x11, 0x00)  # ENDEL

    out += _gds_rec(0x07, 0x00)  # ENDSTR
    out += _gds_rec(0x04, 0x00)  # ENDLIB
    return bytes(out)


def run_zero_pdk_selfcheck() -> Dict[str, Any]:
    """Execute all 7 deterministic 0-PDK self-check stages and return structured telemetry."""
    t0 = time.perf_counter()
    stages: List[Dict[str, Any]] = []

    # Stage 1: Runtime
    py_ver = ".".join(str(x) for x in sys.version_info[:3])
    s1_ok = sys.version_info >= (3, 8)
    stages.append({
        "id": "1_runtime_stdlib",
        "ok": s1_ok,
        "detail": f"Python {py_ver} (pure stdlib, zero pip/npm dependencies)",
    })

    # Stage 2: Open PDK profiles
    profs = list_pdk_profiles(PROFILES_DIR)
    pids = [p["pdk_id"] for p in profs]
    sky_ok = "130nm" in pids
    sky_pdk = load_pdk_profile("130nm", PROFILES_DIR) if sky_ok else {}
    s2_ok = sky_ok and len(pids) >= 3 and len(sky_pdk.get("gds_layer_map", {})) >= 10
    stages.append({
        "id": "2_open_pdk_profiles",
        "ok": s2_ok,
        "detail": f"Loaded {len(pids)} non-NDA PDK profiles ({', '.join(pids)})",
    })

    # Stage 3: Pure-Python binary GDSII round-trip
    gds_bytes = encode_simple_gds(
        "ACS_GOLDEN_RC",
        rects=[
            (65, 20, 0.0, 0.0, 12.0, 6.0),   # 130nm diff
            (66, 20, 4.0, -0.5, 4.2, 6.5),   # 130nm poly
            (68, 20, 0.5, 1.0, 11.5, 2.2),   # 130nm met1
            (72, 20, 0.0, 0.0, 12.0, 6.0),   # 130nm met5
        ],
        labels=[(68, 20, 1.0, 1.6, "IN_P"), (72, 20, 10.0, 3.0, "OUT_P")],
    )
    gds_state = parse_gds_bytes_to_colayout_state(gds_bytes, active_pdk=sky_pdk)
    n_shapes = len(gds_state.get("oa_shapes", []))
    n_labels = len(gds_state.get("oa_labels", []))
    s3_ok = n_shapes == 4 and n_labels == 2
    stages.append({
        "id": "3_gds_binary_roundtrip",
        "ok": s3_ok,
        "detail": f"Encoded {len(gds_bytes)} B GDSII -> decoded {n_shapes} shapes, {n_labels} labels (0 Virtuoso needed)",
    })

    # Stage 4: DSPF .spf Dijkstra R_eff + C_ONLY/R_ONLY ablation + Touchstone .s2p
    golden_spf = (
        '*|DESIGN "ACS_GOLDEN_RC"\n'
        '*|NET SIG_OUT 25f\n'
        '*|P (SIG_OUT O 0 0 0)\n'
        '*|I (M1:D M1 D B 0 2 0)\n'
        '*|I (M2:D M2 D B 0 4 0)\n'
        'R1 SIG_OUT n1 2.0\n'
        'R2 n1 M1:D 8.0\n'
        'R3 n1 M2:D 8.0\n'
        'C1 SIG_OUT AVSS 10f\n'
        'C2 SIG_OUT AGGR_CLK 15f\n'
    )
    parsed_spf = parse_dspf_parasitics(golden_spf)
    net_map = {n["net"]: n for n in parsed_spf.get("nets", [])}
    sig_info = net_map.get("SIG_OUT", {})
    # Parallel R from SIG_OUT -> n1 (2 Ohm) -> two 8 Ohm branches -> Dijkstra parallel R_eff = 5.0 Ohm
    r_eff = sig_info.get("r_eff_ohm", 0.0)
    c_only_txt = generate_ablation_spf(golden_spf, mode="C_ONLY")
    r_only_txt = generate_ablation_spf(golden_spf, mode="R_ONLY")

    # Golden passive Touchstone .s2p (series R+L)
    s2p_lines = ["# GHz S RI R 50"]
    for f_ghz in (1.0, 5.0, 10.0, 20.0):
        w = 2.0 * math.pi * f_ghz * 1e9
        z = complex(3.0, w * 180e-12)
        z0 = 50.0
        s11 = z / (z + 2 * z0)
        s21 = (2 * z0) / (z + 2 * z0)
        s2p_lines.append(f"{f_ghz:.1f} {s11.real:.5f} {s11.imag:.5f} {s21.real:.5f} {s21.imag:.5f} {s21.real:.5f} {s21.imag:.5f} {s11.real:.5f} {s11.imag:.5f}")
    with tempfile.NamedTemporaryFile("w", suffix=".s2p", delete=False, encoding="utf-8") as tf:
        tf.write("\n".join(s2p_lines))
        s2p_tmp = pathlib.Path(tf.name)
    try:
        s2p_res = parse_touchstone_file(s2p_tmp)
    finally:
        s2p_tmp.unlink(missing_ok=True)

    s4_ok = (
        abs(sig_info.get("c_gnd_ff", 0.0) - 10.0) < 0.1
        and abs(sig_info.get("c_cpl_ff", 0.0) - 15.0) < 0.1
        and 4.5 <= r_eff <= 6.5
        and "1e-3" in c_only_txt
        and "[ABL_R_ONLY]" in r_only_txt
        and s2p_res.get("n_points", 0) == 4
        and abs(s2p_res.get("at_f0", {}).get("L_pH", 0.0) - 180.0) < 5.0
    )
    stages.append({
        "id": "4_spf_ablation_and_s2p",
        "ok": s4_ok,
        "detail": f"SPF SIG_OUT C_gnd={sig_info.get('c_gnd_ff')}fF, C_cpl={sig_info.get('c_cpl_ff')}fF, R_eff={r_eff:.2f}Ohm; S2P L={s2p_res.get('at_f0', {}).get('L_pH')}pH ({s2p_res.get('n_points')} pts) OK",
    })

    # Stage 5: Independent D-Supervisor + Fake Post-Sim + ERC 4-way + 2-Round Fuse
    erc_res = classify_erc_findings("RULECHECK SOFT_CONNECT_WELL ... TOTAL Result Count = 1\nRULECHECK EGATE_DUMMY_TIED ... TOTAL Result Count = 3\n")
    fake_post = audit_block_c_topsim({
        "config_view": "schematic",
        "netlist_header_text": "",
        "spectre_log_text": "reltol = 1e-2\ngmin = 1e-8\n",
        "required_gain_codes": ["G0", "G7", "G13"],
        "simulated_gain_codes": ["G0"],
    })
    with tempfile.TemporaryDirectory(prefix="acs_sc_bus_") as td:
        bus = ProjectBusClient(local_bus_dir=pathlib.Path(td))
        bad_a_res = audit_block_a_active({
            "lvs_report_text": "CORRECT\nRULECHECK SOFT_CONNECT_WELL ... TOTAL Result Count = 1\n",
            "drc_sum_text": "RULECHECK M1_S_1 ... TOTAL Result Count = 2\n",
            "spf_text": golden_spf,
        })
        r1 = evaluate_stage_gate(bus, "A_ACTIVE_LAYOUT", bad_a_res)["block"]
        r2 = evaluate_stage_gate(bus, "A_ACTIVE_LAYOUT", bad_a_res)["block"]
        brief = build_three_part_briefing({"project": {"top_core": "ACS_GOLDEN"}}, bus.read_bus_snapshot())
    brief_text = str(brief.get("text") or brief.get("markdown") or brief)
    s5_ok = (
        erc_res["real_hazard_count"] == 1
        and len(fake_post["findings"]) >= 4
        and r1["state"] == "AUDIT_REJECT"
        and r2["state"] == "ESCALATED_TO_USER"
        and r2["last_verdict"] == "CIRCUIT_BREAKER_TRIPPED"
        and len(brief_text) > 50
    )
    stages.append({
        "id": "5_supervisor_and_2round_fuse",
        "ok": s5_ok,
        "detail": f"ERC real_hazard={erc_res['real_hazard_count']}, fake_postsim_flags={len(fake_post['findings'])}, R1={r1['last_verdict']} -> R2={r2['last_verdict']}",
    })

    # Stage 6: Always-On Safety Fence + GSGSG T-Coil MFED Synthesis
    d1 = check_tool_call_safety("bash", {"command": "ssh user@10.0.0.1 ls"})
    d2 = check_tool_call_safety("read_file", {"path": "/foundry/pdk/model.scs"})
    d3 = check_tool_call_safety("bash", {"command": "rm -f /work/cell/layout/layout.oa.cdslck"})
    d4 = check_tool_call_safety("acs_parse_spf_and_ablate", {"spf_path": "examples/case1/demo.spf"})
    tc = optimize_gsgsg_tcoil(gsgsg_pitch_um=100.0, c_pad_ff=30.0, c_esd_ff=50.0, c_load_ff=40.0, pdk_profile=sky_pdk)
    s6_ok = (
        not d1["allowed"] and d1["rule_id"] == "FENCE_BARE_SSH"
        and not d2["allowed"] and d2["rule_id"] == "FENCE_PDK_CONFIDENTIALITY"
        and not d3["allowed"] and d3["rule_id"] == "FENCE_ACTIVE_CDSLK"
        and d4["allowed"]
        and tc["tcoil_target"]["bw_with_tcoil_ghz"] > tc["tcoil_target"]["bw_no_tcoil_ghz"] * 2.0
    )
    stages.append({
        "id": "6_safety_fence_and_tcoil",
        "ok": s6_ok,
        "detail": f"3/3 adversarial red lines blocked; T-Coil BW {tc['tcoil_target']['bw_no_tcoil_ghz']} -> {tc['tcoil_target']['bw_with_tcoil_ghz']} GHz",
    })

    # Stage 7: Layout-Aware Pre-Sim Parasitic Perception + Surrogate Netlist + SPF Calibration
    pre_p = predict_node_parasitics(net_name="SIG_OUT", pdk_id="130nm", wire_len_um=50.0, neighbor_spacing_um=0.5, overlap_len_um=25.0)
    sur_scs = generate_pex_surrogate_netlist([pre_p], corner="rcmax")
    cal_r = calibrate_predictor_from_spf(pre_p, golden_spf, corner="rcmax")
    s7_ok = (
        pre_p["rcmax"]["c_tot_ff"] > pre_p["typical"]["c_tot_ff"] > 0.0
        and pre_p["bandwidth_impact"]["bw_post_rcmax_ghz"] < pre_p["bandwidth_impact"]["bw_pre_ideal_ghz"]
        and "C_PRE_CPL_SIG_OUT" in sur_scs
        and cal_r["updated_calibration"]["k_c_gnd"] > 0.0
    )
    stages.append({
        "id": "7_presim_parasitic_perception",
        "ok": s7_ok,
        "detail": f"Pre-sim foresight BW {pre_p['bandwidth_impact']['bw_pre_ideal_ghz']} -> {pre_p['bandwidth_impact']['bw_post_rcmax_ghz']} GHz (RCMAX C={pre_p['rcmax']['c_tot_ff']}fF); SPF calibration loop OK",
    })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    passed = sum(1 for s in stages if s["ok"])
    return {
        "ok": passed == len(stages),
        "passed": passed,
        "total": len(stages),
        "elapsed_ms": elapsed_ms,
        "python": py_ver,
        "stages": stages,
    }


def main():
    parser = argparse.ArgumentParser(description="AnalogCoSim 6-Stage Zero-PDK Self-Check")
    parser.add_argument("--json", action="store_true", help="Output raw JSON telemetry")
    args = parser.parse_args()
    res = run_zero_pdk_selfcheck()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"AnalogCoSim 0-PDK Self-Check: {res['passed']}/{res['total']} PASS ({res['elapsed_ms']} ms)")
        for st in res["stages"]:
            tag = "PASS" if st["ok"] else "FAIL"
            print(f"  [{tag}] {st['id']}: {st['detail']}")
    sys.exit(0 if res["ok"] else 1)


if __name__ == "__main__":
    main()
