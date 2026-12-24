#!/usr/bin/env python3
"""Reproduce Case 2: Independent D-Supervisor Anti-Fake-PostSim + 2-Round Circuit Breaker + GSGSG T-Coil."""
import json, pathlib, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from backend.bus_supervisor import (
    ProjectBusClient, audit_block_b_emx, audit_block_c_topsim,
    evaluate_stage_gate, resolve_escalation, build_three_part_briefing,
)
from backend.auto_ind_gen_v4 import optimize_gsgsg_tcoil
from backend.pdk_manager import PROFILES_DIR, load_pdk_profile

CASE1 = ROOT / "examples" / "case1_sky130_wideband_pex_ablation"

def main():
    with tempfile.TemporaryDirectory(prefix="acs_case2_") as td:
        bus = ProjectBusClient(local_bus_dir=pathlib.Path(td))
        # Round 1: Builder submits fake post-sim (schematic view + relaxed reltol + cherry-picked gain code) -> REJECT
        a1 = audit_block_c_topsim({
            "config_view": "schematic",
            "netlist_header_text": 'include "old_pre.scs"',
            "spectre_log_text": "reltol = 1e-2\ndcOp succeeded",
            "required_gain_codes": ["G0", "G7", "G13"],
            "simulated_gain_codes": ["G0", "G7"],
            "required_corners": ["TT", "FF_110C", "SS_85C"],
            "simulated_corners": ["TT"],
            "eye_rows": [{"code": "G0", "zt": 58.0, "mineh": 110.0}],
        })
        r1_c = evaluate_stage_gate(bus, "C_TOP_POSTSIM", a1)["block"]
        # Round 2: Fixed config view, but still omitted worst-case corner SS_85C -> triggers 2-Round Circuit Breaker!
        a2 = audit_block_c_topsim({
            "config_view": "calibre_extracted_rcmax",
            "netlist_header_text": 'include "sky130_wb_tia_fe_rcmax.spf"',
            "spectre_log_text": "reltol = 1e-3\ngmin = 1e-12\ndcOp converged",
            "required_gain_codes": ["G0", "G7", "G13"],
            "simulated_gain_codes": ["G0", "G7", "G13"],
            "required_corners": ["TT", "FF_110C", "SS_85C"],
            "simulated_corners": ["TT", "FF_110C"],
        })
        r2_c = evaluate_stage_gate(bus, "C_TOP_POSTSIM", a2)["block"]
        briefing = build_three_part_briefing({"project": {"top_core": "SKY130_WB_TIA_FE"}}, bus.read_bus_snapshot())
        # Human reviews 3-part briefing and resets gate for clean rebuild
        resolve_escalation(bus, "C_TOP_POSTSIM", decision="RETRY_RESET", comment="Run full PVT incl. SS_85C & full eye columns")
        # Round 3: Verified clean post-sim + passive RCMAX EMX -> SIGNED_OFF!
        a3 = audit_block_c_topsim({
            "config_view": "starrc_extracted_rcmax",
            "netlist_header_text": 'include "sky130_wb_tia_fe_rcmax.spf"',
            "spectre_log_text": "reltol = 1e-3\ngmin = 1e-12\ndcOp converged",
            "required_gain_codes": ["G0", "G7", "G13"],
            "simulated_gain_codes": ["G0", "G7", "G13"],
            "required_corners": ["TT", "FF_110C", "SS_85C"],
            "simulated_corners": ["TT", "FF_110C", "SS_85C"],
            "eye_rows": [
                {"code": "G0", "zt": 58.0, "vpp": 480.0, "mineh": 118.0, "ew": 0.72, "rlm": 0.96, "os": 4.2},
                {"code": "G13", "zt": 34.0, "vpp": 465.0, "mineh": 106.0, "ew": 0.68, "rlm": 0.94, "os": 5.1},
            ],
            "pre_metrics": {"bw_ghz": 12.25, "power_mw": 28.4},
            "post_metrics": {"bw_ghz": 10.75, "power_mw": 28.6},
        })
        r3_c = evaluate_stage_gate(bus, "C_TOP_POSTSIM", a3)["block"]
        emx_audit = audit_block_b_emx({
            "snp_text": (CASE1 / "ind_pk_rcmax.s2p").read_text(encoding="utf-8"),
            "corner": "RCMAX_ccworst",
            "ref_ground": "AVSS_RING",
            "has_ff_typical": True,
            "min_real_z_ohm": 2.3,
        })
        r_emx = evaluate_stage_gate(bus, "B_EMX_PASSIVE", emx_audit)["block"]
        pdk = load_pdk_profile("sky130_1p5m_open", PROFILES_DIR)
        tcoil = optimize_gsgsg_tcoil(gsgsg_pitch_um=100.0, role="RX_IN", c_pad_ff=30.0, c_esd_ff=50.0, c_load_ff=40.0, pdk_profile=pdk)
        brief_str = str(briefing.get("text") or briefing.get("markdown") or briefing)
        out = {
            "round1_fake_postsim": {"state": r1_c["state"], "verdict": r1_c["last_verdict"], "finding_ids": [f["id"] for f in r1_c["findings"]]},
            "round2_circuit_breaker": {"state": r2_c["state"], "verdict": r2_c["last_verdict"], "round": r2_c["audit_round"], "briefing_chars": len(brief_str)},
            "round3_clean_signoff": {"state": r3_c["state"], "verdict": r3_c["last_verdict"], "findings": len(r3_c["findings"])},
            "emx_dual_corner_signoff": {"state": r_emx["state"], "verdict": r_emx["last_verdict"], "max_sv": r_emx["metrics"].get("max_sv_bound"), "passive_violations": r_emx["metrics"].get("passive_violations")},
            "gsgsg_tcoil_sky130": {
                "bw_no_tcoil_ghz": tcoil["tcoil_target"]["bw_no_tcoil_ghz"],
                "bw_with_tcoil_ghz": tcoil["tcoil_target"]["bw_with_tcoil_ghz"],
                "l1_ph": tcoil["tcoil_target"]["l1_coil_ph"],
                "l2_ph": tcoil["tcoil_target"]["l2_coil_ph"],
                "km": tcoil["tcoil_target"]["km_target"],
                "trace_width_um": tcoil["pdk_coil_layout"]["trace_width_um"],
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        assert r1_c["state"] == "AUDIT_REJECT"
        assert r2_c["state"] == "ESCALATED_TO_USER" and r2_c["last_verdict"] == "CIRCUIT_BREAKER_TRIPPED"
        assert r3_c["state"] == "SIGNED_OFF"
        assert r_emx["state"] == "SIGNED_OFF"

if __name__ == "__main__":
    main()
