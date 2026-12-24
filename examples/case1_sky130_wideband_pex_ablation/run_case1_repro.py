#!/usr/bin/env python3
"""Reproduce Case 1: Sky130 GDSII Binary Parse + StarRC SPF Ablation + ERC 4-Way Audit."""
import json, math, pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from backend.pdk_manager import PROFILES_DIR, load_pdk_profile
from backend.signoff_manager import parse_gds_bytes_to_colayout_state
from backend.pex_emx_co_inspector import parse_dspf_parasitics, generate_ablation_spf, parse_touchstone_file
from backend.presim_parasitic_predictor import predict_node_parasitics, generate_pex_surrogate_netlist, calibrate_predictor_from_spf
from backend.bus_supervisor import classify_erc_findings

HERE = pathlib.Path(__file__).resolve().parent

def _bw3db_ghz(s2p_path):
    freqs, mags = [], []
    for line in s2p_path.read_text(encoding="utf-8").splitlines():
        s = line.split("!")[0].strip()
        if not s or s.startswith("#"):
            continue
        toks = [float(x) for x in s.split()]
        if len(toks) >= 5:
            freqs.append(toks[0])
            mags.append(math.hypot(toks[3], toks[4]))
    ref = mags[0]
    for f, m in zip(freqs, mags):
        if 20.0 * math.log10(max(m, 1e-12) / ref) <= -3.0:
            return f
    return freqs[-1]

def main():
    pdk = load_pdk_profile("sky130_1p5m_open", PROFILES_DIR)
    gds = parse_gds_bytes_to_colayout_state((HERE / "sky130_wb_tia_fe.gds").read_bytes(), active_pdk=pdk)
    spf_raw = (HERE / "sky130_wb_tia_fe_rcmax.spf").read_text(encoding="utf-8")
    spf = parse_dspf_parasitics(spf_raw)
    c_only_spf = generate_ablation_spf(spf_raw, mode="C_ONLY")
    r_only_spf = generate_ablation_spf(spf_raw, mode="R_ONLY")
    ind_typ = parse_touchstone_file(HERE / "ind_pk_typical.s2p", f0_ghz=10.0)
    ind_rcmax = parse_touchstone_file(HERE / "ind_pk_rcmax.s2p", f0_ghz=10.0)
    erc_before = classify_erc_findings((HERE / "calibre_before.lvs.report").read_text(encoding="utf-8"))
    erc_after = classify_erc_findings((HERE / "calibre_after.lvs.report").read_text(encoding="utf-8"))
    # Pre-sim Layout-Aware Parasitic Foresight + Real-SPF Calibration Loop!
    pre_pred = predict_node_parasitics(
        net_name="MID_P", pdk_id="sky130_1p5m_open",
        wire_len_um=86.0, wire_width_um=1.6, neighbor_spacing_um=0.45, overlap_len_um=48.0,
        r_load_ohm=180.0, c_intrinsic_ff=110.0, l_peak_ph=1150.0,
    )
    surrogate_scs = generate_pex_surrogate_netlist([pre_pred], corner="rcmax")
    cal_loop = calibrate_predictor_from_spf(pre_pred, spf_raw, corner="rcmax")
    bws = {
        "PRE_IDEAL": _bw3db_ghz(HERE / "track_pre_ideal.s2p"),
        "POST_R_ONLY": _bw3db_ghz(HERE / "track_post_r_only.s2p"),
        "POST_C_ONLY": _bw3db_ghz(HERE / "track_post_c_only.s2p"),
        "POST_RC_FULL": _bw3db_ghz(HERE / "track_post_rc_full.s2p"),
        "POST_FIXED": _bw3db_ghz(HERE / "track_post_fixed.s2p"),
    }
    total_drop = max(bws["PRE_IDEAL"] - bws["POST_RC_FULL"], 1e-6)
    c_share_pct = round((bws["PRE_IDEAL"] - bws["POST_C_ONLY"]) / total_drop * 100.0, 1)
    r_share_pct = round((bws["PRE_IDEAL"] - bws["POST_R_ONLY"]) / total_drop * 100.0, 1)
    summary = {
        "gds_shapes": len(gds["oa_shapes"]),
        "gds_labels": len(gds["oa_labels"]),
        "presim_foresight_mid_p": {
            "pred_rcmax_c_tot_ff": pre_pred["rcmax"]["c_tot_ff"],
            "pred_rcmax_bw_ghz": pre_pred["rcmax"]["bw_3db_ghz"],
            "surrogate_scs_bytes": len(surrogate_scs),
            "spf_calibration": cal_loop["updated_calibration"],
            "c_tot_error_pct": cal_loop["c_tot_error_pct"],
            "best_iso_width_split": pre_pred["gate_split_tradeoff"]["recommended_sweet_spot"],
        },
        "top_parasitic_net": spf["nets"][0] if spf["nets"] else {},
        "ablation_netlists_bytes": {"C_ONLY": len(c_only_spf), "R_ONLY": len(r_only_spf)},
        "bw_3db_ghz": bws,
        "attribution_pct": {"C_dominance_pct": c_share_pct, "R_dominance_pct": r_share_pct},
        "inductor_dual_corner_10ghz": {"TYPICAL": ind_typ["at_f0"], "RCMAX": ind_rcmax["at_f0"]},
        "erc_before_real_hazards": erc_before["real_hazard_count"],
        "erc_after_real_hazards": erc_after["real_hazard_count"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    assert summary["gds_shapes"] >= 30
    assert summary["top_parasitic_net"]["net"] == "MID_P"
    assert c_share_pct > 70.0 and r_share_pct < 25.0
    assert erc_before["real_hazard_count"] == 1 and erc_after["real_hazard_count"] == 0

if __name__ == "__main__":
    main()
