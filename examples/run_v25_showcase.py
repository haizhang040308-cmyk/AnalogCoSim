#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_v25_showcase.py — AnalogCoSim V2.5.0 Eight-Case Unified-Physics Engineering Showcase.

Zero-PDK, 100% pure Python 3 stdlib reproducible benchmark combining Cases 1-6 (V2.4.0)
plus two new V2.5.0 physical breakthroughs:
  Case 7: 12nm Access-Style Axis (HORIZONTAL_COMB LAD=0.72 vs VERTICAL_BAR_VIA LAD=0.93)
          + Dual-Temp (25C -> 110C) MOL-vs-Cu TCR Decoupling + Closed-Loop EM Auto-Bus
          + Center Virtual-Ground Differential Load (RLOAD_VG_DIFF)
  Case 8: 12nm Asymmetric P/N Multi-nfin (2, 4, 6, 8) 0 mW GBW Sweep (Complementary CMOS
          locks nfin=4 due to PMOS Rg surge vs Pure-NMOS CML wins at nfin=6)
          + PoisonLegacyDict Fail-Closed Purity Guard

Usage:
  python examples/run_v25_showcase.py          # formatted engineering report
  python examples/run_v25_showcase.py --json   # structured JSON payload
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from examples.run_v24_showcase import PUSHPULL_DRIVER_28NM, run_all_six_cases

try:
    from backend.pdk_parasitic_db import (
        PoisonLegacyDict,
        build_default_unified_db,
        calibrate_dual_temp_tcr_from_spfs,
        eval_em_auto_bus_delta,
        eval_vg_diff_load_parasitics,
        predict_circuit_from_unified_db,
        recommend_gbw_optimal_geometry,
        synthesize_demo_testkey_spf,
    )
except ImportError:
    from core.pdk_parasitic_db import (
        PoisonLegacyDict,
        build_default_unified_db,
        calibrate_dual_temp_tcr_from_spfs,
        eval_em_auto_bus_delta,
        eval_vg_diff_load_parasitics,
        predict_circuit_from_unified_db,
        recommend_gbw_optimal_geometry,
        synthesize_demo_testkey_spf,
    )


def run_all_eight_cases() -> Dict[str, Any]:
    base = run_all_six_cases()
    db_12 = build_default_unified_db("12nm", corner="RCMAX")

    # ------------------------------------------------------------------
    # Case 7: Access-Style Axis + Dual-Temp MOL-vs-Cu TCR + EM Auto-Bus + RLOAD_VG_DIFF
    # ------------------------------------------------------------------
    adv_comb = recommend_gbw_optimal_geometry(
        db_12, n_fingers_per_dev=96, wf_um=0.4, r_drv_ohm=18.0, r_load_ohm=55.0,
        av_mag=2.2, i_branch_ma=14.0, topology="cmos_comp", temp_c=110.0, corner="RCMAX",
        layout_access_style="HORIZONTAL_COMB",
    )
    adv_bar = recommend_gbw_optimal_geometry(
        db_12, n_fingers_per_dev=96, wf_um=0.4, r_drv_ohm=18.0, r_load_ohm=55.0,
        av_mag=2.2, i_branch_ma=14.0, topology="cmos_comp", temp_c=110.0, corner="RCMAX",
        layout_access_style="VERTICAL_BAR_VIA",
    )
    bw_bar_gain_pct = round(
        (adv_bar["best_candidate"]["est_bw_ghz"] - adv_comb["best_candidate"]["est_bw_ghz"])
        / max(adv_comb["best_candidate"]["est_bw_ghz"], 1e-6) * 100.0, 2,
    )

    # Dual-Temp (25C + 110C) Test-Key TCR Decoupling
    spf_t25 = synthesize_demo_testkey_spf(pdk_id="12nm", corner="RCMAX", tool_style="STARRC", temp_c=25.0)
    spf_t110 = synthesize_demo_testkey_spf(pdk_id="12nm", corner="RCMAX", tool_style="STARRC", temp_c=110.0)
    tcr_cal = calibrate_dual_temp_tcr_from_spfs(db_12, spf_t25, spf_t110, temp_cold_c=25.0, temp_hot_c=110.0)

    # Closed-Loop EM Auto-Bus Feedback (4 mA nominal untouched vs 28 mA auto-widened on M6, discrete & continuous)
    em_4ma = eval_em_auto_bus_delta(db_12, i_branch_ma=4.0, k_trunk=2.0, layer="M6", length_um=14.0, temp_c=110.0, continuous=False)
    em_28ma = eval_em_auto_bus_delta(db_12, i_branch_ma=28.0, k_trunk=2.0, layer="M6", length_um=14.0, temp_c=110.0, continuous=False)
    em_28ma_c = eval_em_auto_bus_delta(db_12, i_branch_ma=28.0, k_trunk=2.0, layer="M6", length_um=14.0, temp_c=110.0, continuous=True)

    # Differential Center Virtual-Ground Load (RLOAD_VG_DIFF) vs Conventional RF-Node Switch
    vg_load = eval_vg_diff_load_parasitics(
        db_12, r_base_stripes=6, zq_stripes=(8, 4, 2, 1), sw_total_w_um=24.0,
        s_diff_um=1.20, n_towers=2, temp_c=110.0, corner="RCMAX",
    )

    # Netlist wrapper check under VERTICAL_BAR_VIA
    db_28 = build_default_unified_db("28nm", corner="RCMAX")
    pred_bar = predict_circuit_from_unified_db(
        db_28, mode="SCHEMATIC_ONLY", spice_netlist=PUSHPULL_DRIVER_28NM,
        corner="RCMAX", temp_c=110.0, i_branch_ma=28.0,
        layout_access_style="VERTICAL_BAR_VIA", em_auto_bus=True,
    )

    case7 = {
        "access_style_compare": {
            "horizontal_comb_best": adv_comb["best_candidate"],
            "vertical_bar_via_best": adv_bar["best_candidate"],
            "bar_via_bw_gain_pct": bw_bar_gain_pct,
            "bar_via_wrapper_lad_sd": pred_bar["layout_lad_sd"],
            "bar_via_em_auto_bus_triggered": pred_bar["em_auto_bus_eval"]["triggered"],
        },
        "dual_temp_tcr_decoupling": {
            "local_mol_tc1_avg": tcr_cal["local_mol_tc1_avg"],
            "beol_metal_tc1_avg": tcr_cal["beol_metal_tc1_avg"],
            "beol_to_local_tcr_ratio": tcr_cal["beol_to_local_tcr_ratio"],
            "tc1_cap_measured": tcr_cal["measured_tc1"]["tc1_cap_measured"],
            "summary": tcr_cal["summary"],
        },
        "closed_loop_em_auto_bus": {
            "at_4ma_k2": em_4ma,
            "at_28ma_k2_discrete": em_28ma,
            "at_28ma_k2_continuous": em_28ma_c,
        },
        "vg_diff_load": vg_load,
    }

    # ------------------------------------------------------------------
    # Case 8: Asymmetric P/N Multi-nfin (2/4/6/8) 0 mW Selection + PoisonLegacyDict Guard
    # ------------------------------------------------------------------
    nfin_cmos = recommend_gbw_optimal_geometry(
        db_12, n_fingers_per_dev=96, wf_um=0.4, r_drv_ohm=8.0, r_load_ohm=55.0,
        av_mag=2.0, i_branch_ma=12.0, topology="cmos_comp", temp_c=110.0, corner="RCMAX",
        layout_access_style="VERTICAL_BAR_VIA", sweep_nfin=True, nfin_candidates=[2, 4, 6, 8], top_n=12,
    )
    nfin_cml = recommend_gbw_optimal_geometry(
        db_12, n_fingers_per_dev=96, wf_um=0.4, r_drv_ohm=32.0, r_load_ohm=55.0,
        av_mag=2.0, i_branch_ma=16.0, topology="cml_nmos", temp_c=110.0, corner="RCMAX",
        layout_access_style="VERTICAL_BAR_VIA", sweep_nfin=True, nfin_candidates=[2, 4, 6, 8], top_n=12,
    )

    # Extract best candidate per nfin for clean side-by-side table
    def _best_by_nfin(topo: str, r_drv: float, i_br: float) -> Dict[str, Any]:
        out = {}
        for nf_h in (2, 4, 6, 8):
            r = recommend_gbw_optimal_geometry(
                db_12, n_fingers_per_dev=96, wf_um=0.4, r_drv_ohm=r_drv, r_load_ohm=55.0,
                av_mag=2.0, i_branch_ma=i_br, topology=topo, temp_c=110.0, corner="RCMAX",
                layout_access_style="VERTICAL_BAR_VIA", sweep_nfin=True, nfin_candidates=[nf_h], top_n=1,
            )
            b = r["best_candidate"]
            out[f"nfin_{nf_h}"] = {
                "nfin": nf_h, "nf_eff": b["nf_eff"], "scheme": b["scheme"],
                "c_in_ff": b["c_in_ff"], "r_g_eff_ohm": b["r_g_eff_ohm"],
                "tau_sum_ps": b["tau_sum_ps"], "est_bw_ghz": b["est_bw_ghz"],
            }
        return out

    # PoisonLegacyDict fail-closed verification
    guard = PoisonLegacyDict(allowed_values={"c_board_decap_pf": 15.0}, label="LEGACY_COEFF_TABLE")
    allowed_ok = (guard["c_board_decap_pf"] == 15.0)
    blocked_ok = False
    blocked_msg = ""
    try:
        _ = guard["c_in_fixed_legacy"]
    except RuntimeError as exc:
        blocked_ok = True
        blocked_msg = str(exc)

    case8 = {
        "cmos_comp_best_nfin": nfin_cmos["best_candidate"]["nfin"],
        "cmos_comp_best": nfin_cmos["best_candidate"],
        "cmos_comp_by_nfin": _best_by_nfin("cmos_comp", 8.0, 12.0),
        "cml_nmos_best_nfin": nfin_cml["best_candidate"]["nfin"],
        "cml_nmos_best": nfin_cml["best_candidate"],
        "cml_nmos_by_nfin": _best_by_nfin("cml_nmos", 32.0, 16.0),
        "poison_legacy_guard": {
            "allowed_key_ok": allowed_ok,
            "stale_key_blocked": blocked_ok,
            "guard_message": blocked_msg,
        },
    }

    return {
        **base,
        "version": "2.5.0",
        "case7_barvia_dualtemp_em_autobus_vgload": case7,
        "case8_asymmetric_nfin_and_purity_guard": case8,
    }


def _print_report(res: Dict[str, Any]) -> None:
    print("=" * 86)
    print("AnalogCoSim V2.5.0 — Eight-Case Unified-Physics Engineering Showcase (Cases 7-8 Focus)")
    print("=" * 86)

    c7 = res["case7_barvia_dualtemp_em_autobus_vgload"]
    ac = c7["access_style_compare"]
    hc, vb = ac["horizontal_comb_best"], ac["vertical_bar_via_best"]
    print("\n[Case 7A] 12nm Access-Style Axis: HORIZONTAL_COMB (LAD=0.72) vs VERTICAL_BAR_VIA (LAD=0.93)")
    print(f"  - HORIZONTAL_COMB  : Rg={hc['r_g_eff_ohm']} Ohm, Rd={hc['r_d_eff_ohm']} Ohm, C_IN={hc['c_in_ff']} fF, C_OUT={hc['c_out_ff']} fF -> BW={hc['est_bw_ghz']} GHz")
    print(f"  - VERTICAL_BAR_VIA : Rg={vb['r_g_eff_ohm']} Ohm, Rd={vb['r_d_eff_ohm']} Ohm, C_IN={vb['c_in_ff']} fF, C_OUT={vb['c_out_ff']} fF -> BW={vb['est_bw_ghz']} GHz ({ac['bar_via_bw_gain_pct']:+.2f}%)")

    tc = c7["dual_temp_tcr_decoupling"]
    print("\n[Case 7B] Dual-Temp (25C -> 110C) MOL/Via vs Upper-Cu TCR Decoupling")
    print(f"  - {tc['summary']}")

    eb = c7["closed_loop_em_auto_bus"]
    print("\n[Case 7C] Closed-Loop 110C EM Auto-Bus Feedback (M6, K=2)")
    print(f"  -  4 mA : triggered={eb['at_4ma_k2']['triggered']} (w={eb['at_4ma_k2']['w_eff_um']} um, dC=+{eb['at_4ma_k2']['delta_c_out_ff']} fF)")
    print(f"  - 28 mA : triggered={eb['at_28ma_k2_discrete']['triggered']} (w={eb['at_28ma_k2_discrete']['w_nom_um']}->{eb['at_28ma_k2_discrete']['w_eff_um']} um, r_scale={eb['at_28ma_k2_discrete']['r_bus_scale']}, dC=+{eb['at_28ma_k2_discrete']['delta_c_out_ff']} fF)")

    vg = c7["vg_diff_load"]
    print("\n[Case 7D] Differential Center Virtual-Ground Load (RLOAD_VG_DIFF)")
    print(f"  - {vg['summary']}")

    c8 = res["case8_asymmetric_nfin_and_purity_guard"]
    print("\n[Case 8] 12nm Asymmetric P/N Multi-nfin (2/4/6/8) 0 mW Sweep + PoisonLegacyDict Guard")
    print(f"  - Complementary CMOS (R_drv=8 Ohm) -> Best nfin = {c8['cmos_comp_best_nfin']} (PMOS Rg surge blocks nfin=6/8!):")
    for k, v in c8["cmos_comp_by_nfin"].items():
        print(f"      nfin={v['nfin']} (nf={v['nf_eff']:3d}) | C_IN={v['c_in_ff']:5.2f}fF Rg={v['r_g_eff_ohm']:5.2f}Ohm | tau={v['tau_sum_ps']:5.3f}ps -> BW={v['est_bw_ghz']:5.2f}GHz")
    print(f"  - Pure-NMOS CML (R_drv=32 Ohm)     -> Best nfin = {c8['cml_nmos_best_nfin']} (NMOS -15% C beats flat Rg!):")
    for k, v in c8["cml_nmos_by_nfin"].items():
        print(f"      nfin={v['nfin']} (nf={v['nf_eff']:3d}) | C_IN={v['c_in_ff']:5.2f}fF Rg={v['r_g_eff_ohm']:5.2f}Ohm | tau={v['tau_sum_ps']:5.3f}ps -> BW={v['est_bw_ghz']:5.2f}GHz")
    pg = c8["poison_legacy_guard"]
    print(f"  - PoisonLegacyDict Guard: allowed={pg['allowed_key_ok']}, stale_blocked={pg['stale_key_blocked']} -> {pg['guard_message']}")


def main() -> None:
    ap = argparse.ArgumentParser(description="AnalogCoSim V2.5.0 Eight-Case Unified-Physics Showcase")
    ap.add_argument("--json", action="store_true", help="Output structured JSON")
    args = ap.parse_args()
    res = run_all_eight_cases()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_report(res)


if __name__ == "__main__":
    main()
