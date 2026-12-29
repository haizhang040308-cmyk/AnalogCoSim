#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_v24_showcase.py — AnalogCoSim V2.4.0 Six-Case End-to-End Engineering Showcase.

Zero-PDK, 100% pure Python 3 stdlib reproducible benchmark exercising all 6 V2.4.0
unified-physics upgrades across 180nm, 28nm, and 12nm nodes:
  Case 1: 180nm Folded-Cascode OTA — Dual-Corner Native Rule Parsing (TYPICAL + RCMAX)
          + Orthogonal CMAX Derivation + Abutment & DUMMY_TIED Guards
  Case 2: 28nm 28mA High-Current Push-Pull Driver — K=3 Y-Tree AC-Only Trunk Splitting
          (Zero False DC IR Collapse) + Multi-Tower Power Bus Floor-Resistance Saturation
  Case 3: 12nm High-Speed Stage — 0 mW GBW tau_sum Geometry Advisor (R_drv Regime Flip:
          ALL_DG vs PM_DG_NM_SG vs ALL_SG, plus CMOS Complementary vs CML NMOS)
  Case 4: Continuous Solver Smoothness Audit — 169-Point Sweep (N=24..360) Comparing
          Discrete Integer-K Step Cliffs vs C^inf continuous_solver_mode
  Case 5: 110C EM / IR-Drop <-> Wire-Width <-> Capacitance Coupled Guardrail (22mA M3 vs M5)
  Case 6: 8-Zone Orthogonal Test-Key GDS -> SPF Inversion (3-Width OLS R^2, Non-Standard
          2xL_min & Reduced-Fin Bilinear Scaling, Zero-Double-Count MOM Extrinsics,
          LOO Anti-Peek Cross-Validation, 4-Temp Blended TCR, and Contamination Contrast)

Usage:
  python examples/run_v24_showcase.py          # formatted engineering report
  python examples/run_v24_showcase.py --json   # structured JSON payload
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict, List

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from backend.pdk_parasitic_db import (
        DEMO_CALIBRE_XRC_RCWORST_180NM,
        DEMO_CALIBRE_XRC_RULES_180NM,
        DEMO_VERIFY_GEOMETRIES_180NM,
        audit_continuity_and_zero_branch,
        audit_em_and_irdrop_110c,
        build_default_unified_db,
        derive_db_at_corner,
        eval_device_geom_scaling,
        eval_multitower_vbus_r,
        generate_orthogonal_testkey_coupon,
        invert_unified_db_from_spf,
        predict_circuit_from_unified_db,
        recommend_gbw_optimal_geometry,
        resistance_at_temp,
        scan_pdk_parasitic_sources,
        synthesize_demo_testkey_spf,
        synthesize_demo_verify_spf,
        verify_parasitic_db_accuracy,
    )
except ImportError:
    from core.pdk_parasitic_db import (
        DEMO_CALIBRE_XRC_RCWORST_180NM,
        DEMO_CALIBRE_XRC_RULES_180NM,
        DEMO_VERIFY_GEOMETRIES_180NM,
        audit_continuity_and_zero_branch,
        audit_em_and_irdrop_110c,
        build_default_unified_db,
        derive_db_at_corner,
        eval_device_geom_scaling,
        eval_multitower_vbus_r,
        generate_orthogonal_testkey_coupon,
        invert_unified_db_from_spf,
        predict_circuit_from_unified_db,
        recommend_gbw_optimal_geometry,
        resistance_at_temp,
        scan_pdk_parasitic_sources,
        synthesize_demo_testkey_spf,
        synthesize_demo_verify_spf,
        verify_parasitic_db_accuracy,
    )


FOLDED_CASCODE_180NM = """\
simulator lang=spectre
subckt AMP_FOLDED_180 (AVDD18 AVSS VINP VINN VOUT VBP VBN)
  M_DMY0 (AVSS AVSS AVSS AVSS) nch w=8u l=2u multi=2 nf=1
  M_INP  (N_FOLD_P VINP N_TAIL AVSS) nch w=24u l=0.5u nf=8
  M_INN  (N_FOLD_N VINN N_TAIL AVSS) nch w=24u l=0.5u nf=8
  M_TAIL (N_TAIL VBN AVSS AVSS) nch w=32u l=2u nf=8
  M_CASP (VOUT VBP N_FOLD_P AVDD18) pch w=16u l=1u nf=4
  M_LD_T (VOUT VBP N_STACK_MID AVDD18) pch w=8u l=4u multi=2 nf=1
  M_LD_B (N_STACK_MID VBP AVDD18 AVDD18) pch w=8u l=4u multi=2 nf=1
  C_COMP (VOUT N_FOLD_P) cap_mom c=180f
ends AMP_FOLDED_180
"""

PUSHPULL_DRIVER_28NM = """\
simulator lang=spectre
subckt DRV_PUSHPULL_28MA (VDD VSS INP INN OUTP OUTN)
  MN_P (OUTP INP VSS VSS) nch_lvt w=249.6u l=0.03u nf=312
  MP_P (OUTP INP VDD VDD) pch_lvt w=249.6u l=0.03u nf=312
  MN_N (OUTN INN VSS VSS) nch_lvt w=249.6u l=0.03u nf=312
  MP_N (OUTN INN VDD VDD) pch_lvt w=249.6u l=0.03u nf=312
  C_AC_P (OUTP VDD) cap_mom c=420f
ends DRV_PUSHPULL_28MA
"""

UNAUTH_CIRCUIT_SPF_180NM = """\
* Functional circuit SPF (contaminated by random routing coupling)
*|NET VIN_P 8.2f
r_1 VIN_P:1 XCOMP/MN1:G 14.5
*|NET OUT_CMP 15.0f
r_2 OUT_CMP:1 XCOMP/MN1:D 6.2
*|NET TAIL_N 12.0f
r_3 TAIL_N:1 XCOMP/MN1:S 4.8
c_1 VIN_P:1 OUT_CMP:1 3.16e-15
c_2 VIN_P:1 TAIL_N:1 1.69e-15
c_3 OUT_CMP:1 TAIL_N:1 19.01e-15
c_4 OUT_CMP:1 VSS 9.5f
M1 OUT_CMP VIN_P TAIL_N VSS nch w=24u l=0.18u nf=12
"""


def run_all_six_cases() -> Dict[str, Any]:
    # ------------------------------------------------------------------
    # Case 1: 180nm Dual-Corner Native Rule Parsing + Folded-Cascode OTA
    # ------------------------------------------------------------------
    scan_dual = scan_pdk_parasitic_sources(
        inline_files={
            "typical/rules": DEMO_CALIBRE_XRC_RULES_180NM,
            "rcworst/rules": DEMO_CALIBRE_XRC_RCWORST_180NM,
        },
        pdk_id="180nm",
    )
    db_180 = scan_dual["db"]
    c1_corners = {}
    for cname, t_c in (("TYPICAL", 25.0), ("RCMAX", 110.0), ("CMAX", 25.0)):
        sub_db = derive_db_at_corner(db_180, cname)
        pred = predict_circuit_from_unified_db(
            sub_db, mode="SCHEMATIC_ONLY", spice_netlist=FOLDED_CASCODE_180NM, temp_c=t_c,
        )
        vout_row = next(n for n in pred["nets"] if n["net"] == "VOUT")
        mid_row = next(n for n in pred["nets"] if n["net"] == "N_STACK_MID")
        c1_corners[cname] = {
            "temp_c": t_c,
            "derivation": pred["corner_derivation"],
            "m1_r_sq_ohm": sub_db["beol_layers"]["M1"]["r_sq_ohm"],
            "m1_c_area_ff_um2": sub_db["beol_layers"]["M1"]["c_area_ff_um2"],
            "vout_c_env_ff": vout_row["c_envelope_ff"],
            "vout_r_env_ohm": vout_row["r_envelope_ohm"],
            "stack_mid_abutted": mid_row["is_abutted"],
            "stack_mid_c_env_ff": mid_row["c_envelope_ff"],
            "skipped_dummies": pred["skipped_dummies"],
            "avdd18_excluded": "AVDD18" not in [n["net"] for n in pred["nets"]],
            "mom_zero_double_count": "[MOM_ZERO_DOUBLE_COUNT]" in pred["surrogate_scs"],
        }

    # ------------------------------------------------------------------
    # Case 2: 28nm 28 mA High-Current Push-Pull Driver (Y-Tree + Multi-Tower)
    # ------------------------------------------------------------------
    db_28 = build_default_unified_db("28nm", corner="RCMAX")
    pred_yt = predict_circuit_from_unified_db(
        db_28, mode="SCHEMATIC_ONLY", spice_netlist=PUSHPULL_DRIVER_28NM,
        corner="RCMAX", temp_c=110.0, i_branch_ma=28.0, enable_ytree_split=True, n_power_towers=4,
    )
    pred_no_yt = predict_circuit_from_unified_db(
        db_28, mode="SCHEMATIC_ONLY", spice_netlist=PUSHPULL_DRIVER_28NM,
        corner="RCMAX", temp_c=110.0, i_branch_ma=28.0, enable_ytree_split=False, n_power_towers=1,
    )
    towers_sweep = [eval_multitower_vbus_r(db_28, n_towers=nt, temp_c=110.0) for nt in (1, 2, 3, 4, 8)]
    case2 = {
        "k_trunk_used": pred_yt["k_trunk_used"],
        "ytree_split_nets": pred_yt["ytree_split_nets"],
        "has_r_ytrunk_in_scs": "R_ytrunk_OUTP" in pred_yt["surrogate_scs"],
        "no_ytree_split_count": len(pred_no_yt["ytree_split_nets"]),
        "mom_zero_double_count": "[MOM_ZERO_DOUBLE_COUNT]" in pred_yt["surrogate_scs"],
        "multitower_vbus_110c": towers_sweep,
    }

    # ------------------------------------------------------------------
    # Case 3: 12nm GBW tau_sum Geometry Advisor (0 mW Extra Power)
    # ------------------------------------------------------------------
    db_12 = build_default_unified_db("12nm", corner="RCMAX")
    gbw_regimes = {}
    for label, r_drv, topo in (
        ("low_rdrv_5ohm_cmos", 5.0, "cmos_comp"),
        ("mid_rdrv_28ohm_cmos", 28.0, "cmos_comp"),
        ("high_rdrv_120ohm_cmos", 120.0, "cmos_comp"),
        ("mid_rdrv_45ohm_cml", 45.0, "cml_nmos"),
    ):
        adv = recommend_gbw_optimal_geometry(
            db_12, n_fingers_per_dev=96, wf_um=0.4,
            r_drv_ohm=r_drv, r_load_ohm=55.0, av_mag=2.2,
            i_branch_ma=10.0, topology=topo, temp_c=110.0, corner="RCMAX",
        )
        gbw_regimes[label] = {
            "r_drv_ohm": r_drv,
            "topology": topo,
            "best": adv["best_candidate"],
            "baseline_k1_all_dg": adv["baseline_k1_all_dg"],
            "bw_gain_vs_baseline_pct": adv["bw_gain_vs_baseline_pct"],
            "insight": adv["regime_insight"],
        }

    # ------------------------------------------------------------------
    # Case 4: Continuous Optimizer Smoothness Sweep (169 Points, N=24..360)
    # ------------------------------------------------------------------
    cont_audit = audit_continuity_and_zero_branch(db_12, n_start=24, n_stop=360, n_step=2, wf_um=0.4, temp_c=110.0)

    # ------------------------------------------------------------------
    # Case 5: 110C EM / IR-Drop <-> Wire-Width <-> Capacitance Guardrail
    # ------------------------------------------------------------------
    em_m3 = audit_em_and_irdrop_110c(db_12, i_dc_ma=22.0, width_um=0.88, layer="M3", length_um=30.0, temp_c=110.0, safety_factor=1.5, corner="RCMAX")
    em_m5 = audit_em_and_irdrop_110c(db_12, i_dc_ma=22.0, width_um=2.00, layer="M5", length_um=30.0, temp_c=110.0, safety_factor=1.5, corner="RCMAX")
    top_lyr = list(db_12["beol_layers"].keys())[-1]
    em_top = audit_em_and_irdrop_110c(db_12, i_dc_ma=22.0, width_um=2.50, layer=top_lyr, length_um=30.0, temp_c=110.0, safety_factor=1.5, corner="RCMAX")
    case5 = {"m3_narrow_22ma": em_m3, "m5_mid_22ma": em_m5, "top_metal_22ma": em_top}

    # ------------------------------------------------------------------
    # Case 6: 8-Zone Orthogonal Test-Key Inversion + LOO + 4-Temp + Contamination Contrast
    # ------------------------------------------------------------------
    tk_coupon = generate_orthogonal_testkey_coupon(pdk_id="12nm", include_gds_b64=False)
    tk_spf_12 = synthesize_demo_testkey_spf(pdk_id="12nm", corner="RCMAX", tool_style="STARRC")
    inv_tk = invert_unified_db_from_spf(tk_spf_12, pdk_id="12nm", corner="RCMAX")
    db_12_cal = inv_tk["db"]
    # LOO verification on calibrated 180nm DB (with realistic verification geometries)
    tk_spf_180 = synthesize_demo_testkey_spf(pdk_id="180nm", corner="TYPICAL", tool_style="CALIBRE_XRC")
    inv_180 = invert_unified_db_from_spf(tk_spf_180, pdk_id="180nm", corner="TYPICAL")
    gt_25 = synthesize_demo_verify_spf(inv_180["db"], noise_pct=2.2, temp_c=25.0)
    gt_110 = synthesize_demo_verify_spf(derive_db_at_corner(inv_180["db"], "RCMAX"), noise_pct=2.5, temp_c=110.0)
    ver_180 = verify_parasitic_db_accuracy(
        inv_180["db"], gt_25, layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM,
        temp_c=25.0, hot_ground_truth_spf=gt_110, hot_corner="RCMAX", hot_temp_c=110.0,
    )["verification"]
    # Contrast with functional circuit SPF (routing contamination risk = HIGH)
    inv_bad = invert_unified_db_from_spf(UNAUTH_CIRCUIT_SPF_180NM, pdk_id="180nm", corner="TYPICAL")
    # 4-temperature resistance sweep (0 / 25 / 85 / 110 C) on calibrated M1 & multi-tower VBUS
    m1_cal = db_12_cal["beol_layers"]["M1"]
    four_temp = []
    for t_c in (0.0, 25.0, 85.0, 110.0):
        vb_t = eval_multitower_vbus_r(db_12_cal, n_towers=4, temp_c=t_c)
        four_temp.append({
            "temp_c": t_c,
            "m1_r_sq_ohm": round(resistance_at_temp(m1_cal["r_sq_ohm"], t_c, m1_cal["tc1_per_c"], m1_cal["tc2_per_c2"]), 4),
            "vbus_4tow_ohm": vb_t["r_vbus_temp_ohm"],
            "vbus_tc1_blended": vb_t["tc1_eff"],
        })

    case6 = {
        "coupon_zones": len(tk_coupon["structures"]),
        "coupon_gds_bytes": tk_coupon["gds_size_bytes"],
        "updated_param_count": inv_tk["updated_count"],
        "routing_contamination_risk_testkey": inv_tk["routing_contamination_risk"],
        "m1_3width_ols_r2": db_12_cal["beol_layers"]["M1"].get("c_fit_r2"),
        "m1_3width_count": db_12_cal["beol_layers"]["M1"].get("c_fit_widths"),
        "device_geom_scaling": db_12_cal["device_geom_scaling"],
        "scaling_nominal_check": eval_device_geom_scaling(db_12_cal, is_p=False, l_nm=12.0, nfin=4, f_dg=1.0),
        "scaling_2xL_nfin2_check": eval_device_geom_scaling(db_12_cal, is_p=False, l_nm=24.0, nfin=2, f_dg=0.0),
        "mom_extrinsic": db_12_cal["mom_extrinsic"],
        "loo_verification_180nm": {
            "status": ver_180["status"],
            "c_mape_pct": ver_180["c_mape_pct"],
            "r_mape_pct": ver_180["r_mape_pct"],
            "loo": ver_180["loo_cross_validation"],
            "hot_110c_status": ver_180["extreme_corner_check"]["status"],
        },
        "four_temp_drift_12nm": four_temp,
        "functional_circuit_contrast": {
            "mode": inv_bad["mode"],
            "routing_contamination_risk": inv_bad["routing_contamination_risk"],
            "updated_count": inv_bad["updated_count"],
            "inflated_c_ds_ff_um": inv_bad["db"]["device_local"]["nmos"]["c_ds_ff_um"],
        },
    }

    return {
        "ok": True,
        "version": "2.4.0",
        "case1_180nm_dual_corner_ota": c1_corners,
        "case2_28nm_pushpull_ytree_and_towers": case2,
        "case3_12nm_gbw_tau_advisor": gbw_regimes,
        "case4_12nm_continuous_solver_audit": {
            k: v for k, v in cont_audit.items() if k != "curve_preview"
        },
        "case5_12nm_em_irdrop_cap_tradeoff": case5,
        "case6_8zone_testkey_loo_4temp": case6,
    }


def _print_report(res: Dict[str, Any]) -> None:
    print("=" * 84)
    print("AnalogCoSim V2.4.0 — Six-Case End-to-End Unified-Physics Engineering Showcase")
    print("=" * 84)

    print("\n[Case 1] 180nm Folded-Cascode OTA — Dual-Corner Native Parse + Abutment + Dummy Guard")
    for cn, d in res["case1_180nm_dual_corner_ota"].items():
        print(
            f"  - {cn:7s} @ {d['temp_c']:5.1f}C | {d['derivation']:20s} | "
            f"M1 Rsq={d['m1_r_sq_ohm']:.4f} C_area={d['m1_c_area_ff_um2']:.4f} | "
            f"VOUT C={d['vout_c_env_ff']} fF, R={d['vout_r_env_ohm']} Ohm | "
            f"STACK_MID abutted={d['stack_mid_abutted']} ({d['stack_mid_c_env_ff']} fF) | "
            f"DummySkipped={d['skipped_dummies']} MOM_0DC={d['mom_zero_double_count']}"
        )

    c2 = res["case2_28nm_pushpull_ytree_and_towers"]
    print("\n[Case 2] 28nm 28mA High-Current Push-Pull Driver — Y-Tree AC Trunk Split & Multi-Tower VBUS")
    print(f"  - Auto K_trunk = {c2['k_trunk_used']} | R_ytrunk emitted = {c2['has_r_ytrunk_in_scs']} | MOM 0-Double-Count = {c2['mom_zero_double_count']}")
    for yt in c2["ytree_split_nets"]:
        print(
            f"    * Net {yt['net']}: f_out_shared={yt['f_out_shared']:.3f}, "
            f"R_trunk(110C)={yt['r_trunk_temp_ohm']:.3f} Ohm (tc1={yt['tc1_blended']:.5f}), "
            f"False DC IR avoided = {yt['dc_ir_saved_mv_per_branch']:.2f} mV/branch"
        )
    tow_str = " | ".join(
        f"N={t['n_towers']:.0f}: {t['r_vbus_temp_ohm']:.2f} Ohm (floor {t['floor_saturation_pct']}%)"
        for t in c2["multitower_vbus_110c"]
    )
    print(f"  - Multi-Tower VBUS @ 110C: {tow_str}")

    print("\n[Case 3] 12nm GBW tau_sum Geometry Advisor (0 mW Extra Power, RCMAX @ 110C)")
    for lbl, r in res["case3_12nm_gbw_tau_advisor"].items():
        b = r["best"]
        print(
            f"  - {lbl:22s} | Best: K={b['k_trunk']} m={b['m_col']} {b['scheme']:11s} | "
            f"C_IN={b['c_in_ff']:5.2f}fF Rg={b['r_g_eff_ohm']:5.2f}Ohm | "
            f"tau={b['tau_sum_ps']:5.3f}ps -> BW={b['est_bw_ghz']:5.2f}GHz ({r['bw_gain_vs_baseline_pct']:+.2f}% vs K=1 ALL_DG)"
        )

    c4 = res["case4_12nm_continuous_solver_audit"]
    print("\n[Case 4] 12nm Continuous Optimizer Smoothness Sweep (169 pts, N=24..360)")
    print(
        f"  - Discrete N=132->134 cliff : dRd={c4['boundary_132_134_rd_disc_pct']:.2f}%, "
        f"dC_IN={c4['boundary_132_134_cin_disc_pct']:.2f}% (Max jump: dRd={c4['discrete_max_rd_jump_pct']:.2f}% @ N={c4['discrete_max_rd_jump_at_n']})"
    )
    print(
        f"  - Continuous solver mode    : dRd={c4['boundary_132_134_rd_cont_pct']:.2f}%, "
        f"dC_IN={c4['boundary_132_134_cin_cont_pct']:.2f}% (K_eff: {c4['k_eff_cont_range'][0]:.3f} -> {c4['k_eff_cont_range'][1]:.3f}, PASS={c4['pass_continuity']})"
    )

    print("\n[Case 5] 12nm 110C EM / IR-Drop <-> Wire-Width <-> Capacitance Guardrail (I_dc = 22 mA, L = 30 um)")
    for lbl, e in res["case5_12nm_em_irdrop_cap_tradeoff"].items():
        print(
            f"  - {e['layer']:4s} W={e['width_cur_um']:.2f}um -> [{e['status']:4s}] Margin={e['em_margin_x']:.2f}x | "
            f"W_rec={e['width_rec_um']:.2f}um (Vias>={e['min_parallel_vias']}) | "
            f"IR: {e['ir_drop_cur_mv']:.1f}->{e['ir_drop_rec_mv']:.1f}mV | dC_gnd=+{e['delta_c_gnd_ff']:.2f}fF"
        )

    c6 = res["case6_8zone_testkey_loo_4temp"]
    print("\n[Case 6] 8-Zone Orthogonal Test-Key + LOO Anti-Peek + 4-Temp Drift + Contamination Contrast")
    print(
        f"  - Test-Key: {c6['coupon_zones']} zones ({c6['coupon_gds_bytes']} B GDS) -> {c6['updated_param_count']} params inverted | "
        f"M1 {c6['m1_3width_count']}-width OLS R^2={c6['m1_3width_ols_r2']} | Risk={c6['routing_contamination_risk_testkey']}"
    )
    print(
        f"  - Non-Standard (L, nfin, f_dg) scaling: Nominal={c6['scaling_nominal_check']['k_rg']}/{c6['scaling_nominal_check']['k_cin']} | "
        f"2xL+nfin2+SG={c6['scaling_2xL_nfin2_check']['k_rg']}/{c6['scaling_2xL_nfin2_check']['k_cin']}"
    )
    print(
        f"  - MOM Zero-Double-Count: c_area_extra={c6['mom_extrinsic']['c_area_double_count']}, "
        f"C_lead={c6['mom_extrinsic']['c_lead_fixed_ff']} fF, R_lead={c6['mom_extrinsic']['r_lead_ohm']} Ohm"
    )
    v180 = c6["loo_verification_180nm"]
    print(
        f"  - 180nm Dual-Temp + LOO Gate: [{v180['status']}] C={v180['c_mape_pct']}% R={v180['r_mape_pct']}% | "
        f"LOO(anti-peek={v180['loo']['anti_peek_verified']}): C={v180['loo']['loo_c_mape_pct']}% R={v180['loo']['loo_r_mape_pct']}% | 110C={v180['hot_110c_status']}"
    )
    t4 = " | ".join(f"{x['temp_c']:.0f}C: M1={x['m1_r_sq_ohm']} VBUS={x['vbus_4tow_ohm']}Ohm" for x in c6["four_temp_drift_12nm"])
    print(f"  - 4-Temp Drift (12nm RCMAX): {t4}")
    bad = c6["functional_circuit_contrast"]
    print(
        f"  - Anti-Pattern Contrast (Functional Circuit SPF): Risk={bad['routing_contamination_risk']} | "
        f"Inflated C_ds={bad['inflated_c_ds_ff_um']} fF/um (routing coupling leaked into device basis!)"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="AnalogCoSim V2.4.0 Six-Case Engineering Showcase")
    ap.add_argument("--json", action="store_true", help="Output structured JSON")
    args = ap.parse_args()
    res = run_all_six_cases()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_report(res)


if __name__ == "__main__":
    main()
