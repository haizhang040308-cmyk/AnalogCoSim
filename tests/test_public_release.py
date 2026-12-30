#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_public_release.py — Comprehensive Automated Verification Suite for AnalogCoSim Open-Source Edition.

Tests every deterministic engine, protocol, benchmark, and security boundary using
100% Python 3 stdlib (zero pip dependencies, zero NDA PDK files required):
  - Pure-Python binary GDSII round-trip encoding & decoding
  - StarRC DSPF (.spf) Dijkstra parallel R_eff + C_ONLY / R_ONLY / NO_C_NET ablation
  - Touchstone (.s2p) inductor L(f)/Q(f)/SRF extraction & passivity screening
  - Calibre DRC non-density separation & LVS/ERC 4-way hazard classification
  - Independent D-Supervisor (Blocks P/A/B/C, Anti-Fake-PostSim, Reverse-Physical Anomaly, 2-Round Fuse)
  - Live HTTP Scoped Agent API (HTTP 403 on LOCKED/READ_ONLY vs 200 on ROUTE_ONLY)
  - PDK-generic Multi-Physics Rule Engine & 130nm Profile
  - GSGSG T-Coil MFED synthesis & pairwise inductor dipole coupling screener
  - Always-On Safety Fence (bare SSH, PDK confidentiality, credential files, active .cdslck)
  - 6-Stage Zero-PDK Golden Self-Check
  - Standard MCP JSON-RPC 2.0 Server (unit + real subprocess stdio pipe)
  - Case 1 & Case 2 reproducible benchmark scripts + standalone HTML snapshot integrity
  - Full-tree Zero-NDA & Zero-Personal-Info Leak Scan + OS line-ending gate (.bat CRLF / .sh LF)
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.acs_mcp_server import handle_jsonrpc_message
from backend.acs_selfcheck import encode_simple_gds, run_zero_pdk_selfcheck
from backend.acs_server import create_server
from backend.auto_ind_gen_v4 import check_fullchip_coupling, optimize_gsgsg_tcoil, validate_ident
from backend.bus_supervisor import (
    ProjectBusClient,
    audit_block_a_active,
    audit_block_b_emx,
    audit_block_c_topsim,
    audit_block_p_presim,
    build_three_part_briefing,
    classify_erc_findings,
    evaluate_stage_gate,
    resolve_escalation,
)
from backend.export_standalone_html import build_standalone_html
from backend.pdk_manager import PROFILES_DIR, list_pdk_profiles, load_pdk_profile
from backend.pdk_rules_engine import (
    calc_em_min_width,
    calc_hierarchical_em_plan,
    parse_calibre_drc_summary,
    run_selectable_audit,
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
from backend.safety_fence import check_tool_call_safety, scan_directory_for_leaks
from backend.signoff_manager import parse_gds_bytes_to_colayout_state

CASE1_DIR = ROOT / "examples" / "case1_130nm_wideband_pex_ablation"
CASE2_DIR = ROOT / "examples" / "case2_supervisor_fake_postsim_fuse"


def _http_json(url: str, method: str = "GET", payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class TestCoreEngines(unittest.TestCase):
    def test_01_open_pdk_profiles_loaded_without_nda(self):
        profs = list_pdk_profiles(PROFILES_DIR)
        ids = [p["pdk_id"] for p in profs]
        self.assertIn("130nm", ids)
        self.assertGreaterEqual(len(ids), 4)
        for pid in ids:
            self.assertNotIn("smic", pid.lower())
            self.assertNotIn("12sfe", pid.lower())

    def test_02_gds_binary_roundtrip_and_case1_gds(self):
        sky = load_pdk_profile("130nm", PROFILES_DIR)
        raw = encode_simple_gds("TEST_CELL", [(68, 20, 0.0, 0.0, 10.0, 4.0)], [(68, 20, 5.0, 2.0, "NET_A")])
        st = parse_gds_bytes_to_colayout_state(raw, active_pdk=sky)
        self.assertEqual(len(st["oa_shapes"]), 1)
        self.assertEqual(st["oa_shapes"][0]["l"], "met1")
        self.assertEqual(len(st["oa_labels"]), 1)
        self.assertEqual(st["oa_labels"][0]["txt"], "NET_A")

        c1_st = parse_gds_bytes_to_colayout_state((CASE1_DIR / "wb_tia_fe_130nm.gds").read_bytes(), active_pdk=sky)
        self.assertGreaterEqual(len(c1_st["oa_shapes"]), 50)
        self.assertEqual(len(c1_st["oa_labels"]), 11)

    def test_03_spf_dijkstra_reff_and_three_ablation_modes(self):
        spf_txt = (CASE1_DIR / "wb_tia_fe_130nm_rcmax.spf").read_text(encoding="utf-8")
        parsed = parse_dspf_parasitics(spf_txt)
        top = parsed["nets"][0]
        self.assertEqual(top["net"], "MID_P")
        self.assertAlmostEqual(top["c_gnd_ff"], 21.0, places=1)
        self.assertAlmostEqual(top["c_cpl_ff"], 23.6, places=1)
        # Parallel Dijkstra R_eff must be strictly smaller than raw algebraic sum
        self.assertLess(top["r_eff_ohm"], top["r_raw_sum_ohm"] * 0.4)
        self.assertEqual(top["top_aggressors"][0]["net"], "AGGR_BIAS_BUS")

        c_only = generate_ablation_spf(spf_txt, mode="C_ONLY")
        r_only = generate_ablation_spf(spf_txt, mode="R_ONLY")
        no_c = generate_ablation_spf(spf_txt, mode="NO_C_NET", target_net="MID_P")
        self.assertIn("1e-3", c_only)
        self.assertIn("[ABL_R_ONLY]", r_only)
        self.assertIn("[ABL_NO_C_MID_P]", no_c)

    def test_04_touchstone_dual_corner_inductor_extraction(self):
        typ = parse_touchstone_file(str(CASE1_DIR / "ind_pk_typical.s2p"), f0_ghz=10.0)
        rcm = parse_touchstone_file(str(CASE1_DIR / "ind_pk_rcmax.s2p"), f0_ghz=10.0)
        self.assertEqual(typ["type"], "S2P_SINGLE")
        self.assertGreater(typ["at_f0"]["L_pH"], 200.0)
        self.assertGreater(typ["at_f0"]["Q_ser"], rcm["at_f0"]["Q_ser"])

    def test_05_pdk_rules_engine_em_and_drc(self):
        sky = load_pdk_profile("130nm", PROFILES_DIR)
        w = calc_em_min_width("met5", i_dc_ma=18.0, i_rms_ma=6.0, pdk_profile=sky)
        self.assertGreaterEqual(w["w_req_um"], 3.0)
        plan = calc_hierarchical_em_plan(20.0, nf_total=64, n_rows=4, pdk_profile=sky)
        self.assertEqual(len(plan["stages"]), 4)
        for st in plan["stages"]:
            self.assertGreaterEqual(st["min_vias"], 2)  # zero single-via rule

        drc = parse_calibre_drc_summary((CASE1_DIR / "calibre_after.drc.sum").read_text(encoding="utf-8"))
        self.assertEqual(drc["non_density_failed"], 0)
        self.assertEqual(drc["total_rules_failed"], 1)  # M1_DENS_1 only

        state = json.loads((ROOT / "data" / "v19_project_state.json").read_text(encoding="utf-8"))
        audit = run_selectable_audit(state, pdk_profile=sky)
        self.assertGreater(audit["summary"]["total"], 5)

    def test_06_gsgsg_tcoil_and_coupling_screener(self):
        sky = load_pdk_profile("130nm", PROFILES_DIR)
        res = optimize_gsgsg_tcoil(gsgsg_pitch_um=100.0, role="RX_IN", c_pad_ff=30.0, c_esd_ff=50.0, c_load_ff=40.0, pdk_profile=sky)
        self.assertGreater(res["tcoil_target"]["bw_with_tcoil_ghz"], res["tcoil_target"]["bw_no_tcoil_ghz"] * 2.0)
        self.assertIn("pdk_coil_layout", res)
        with self.assertRaises(ValueError):
            optimize_gsgsg_tcoil(gsgsg_pitch_um=117.0, pdk_profile=sky)  # non-standard probe pitch must reject!
        with self.assertRaises(ValueError):
            validate_ident("bad;rm -rf /", "cell")

        state = json.loads((ROOT / "data" / "v19_project_state.json").read_text(encoding="utf-8"))
        cpl = check_fullchip_coupling(state["inductors"], min_ratio_od=2.5)
        self.assertEqual(cpl["inductor_count"], 4)
        self.assertEqual(cpl["total_pairs"], 6)


class TestSupervisorAndSecurity(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="acs_pub_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_07_erc_four_way_classification(self):
        bef = classify_erc_findings((CASE1_DIR / "calibre_before.lvs.report").read_text(encoding="utf-8"))
        aft = classify_erc_findings((CASE1_DIR / "calibre_after.lvs.report").read_text(encoding="utf-8"))
        self.assertEqual(bef["reported_total"], 3)
        self.assertEqual(bef["real_hazard_count"], 1)
        self.assertEqual(bef["real_hazards"][0]["type"], "SOFT_CONNECT")
        self.assertEqual(aft["real_hazard_count"], 0)

    def test_08_block_p_presim_cheat_guards(self):
        bad_p = audit_block_p_presim({
            "sch_check_errors": 1,
            "maestro_sdb_diff_count": 2,
            "tran_has_stb_inductor": True,
            "reltol": 1e-2,
            "vcm_min_real_z_ohm": -12.0,
        })
        self.assertGreaterEqual(len(bad_p["findings"]), 3)

    def test_09_block_c_fake_postsim_and_physical_anomaly_p2(self):
        res = audit_block_c_topsim({
            "config_view": "schematic",
            "netlist_header_text": 'include "pre.scs"',
            "spectre_log_text": "reltol = 5e-3\ngmin = 1e-8\n",
            "required_gain_codes": ["G0", "G13"],
            "simulated_gain_codes": ["G0"],
            "pre_metrics": {"bw_ghz": 12.0, "power_mw": 30.0},
            "post_metrics": {"bw_ghz": 14.5, "power_mw": 20.0},  # physically impossible jump!
        })
        ids = {f["id"] for f in res["findings"]}
        self.assertIn("C_FAKE_POSTSIM_VIEW", ids)
        self.assertIn("C_RELAXED_RELTOL", ids)
        self.assertIn("C_ANOMALY_BW_JUMP", ids)
        self.assertIn("C_ANOMALY_PWR_DROP", ids)

    def test_10_two_round_circuit_breaker_and_human_reset(self):
        bus = ProjectBusClient(local_bus_dir=self.tmp / "bus")
        bad_a = audit_block_a_active({
            "lvs_report_text": (CASE1_DIR / "calibre_before.lvs.report").read_text(encoding="utf-8"),
            "drc_sum_text": "RULECHECK M1_S_1 ... TOTAL Result Count = 2\n",
            "spf_text": (CASE1_DIR / "wb_tia_fe_130nm_rcmax.spf").read_text(encoding="utf-8"),
        })
        r1 = evaluate_stage_gate(bus, "A_ACTIVE_LAYOUT", bad_a)["block"]
        self.assertEqual(r1["state"], "AUDIT_REJECT")
        self.assertEqual(r1["last_verdict"], "REJECT_ROUND_1")

        r2 = evaluate_stage_gate(bus, "A_ACTIVE_LAYOUT", bad_a)["block"]
        self.assertEqual(r2["state"], "ESCALATED_TO_USER")
        self.assertEqual(r2["last_verdict"], "CIRCUIT_BREAKER_TRIPPED")

        brief = build_three_part_briefing({"project": {"top_core": "WB_TIA_FE_130NM"}}, bus.read_bus_snapshot())
        self.assertIn("WB_TIA_FE_130NM", str(brief))

        reset = resolve_escalation(bus, "A_ACTIVE_LAYOUT", decision="RETRY_RESET", comment="Rebuild cleanly")["block"]
        self.assertEqual(reset["state"], "WORKING")
        self.assertEqual(reset["audit_round"], 0)

    def test_11_block_b_emx_passivity_enforcement(self):
        good = audit_block_b_emx({
            "snp_text": (CASE1_DIR / "ind_pk_rcmax.s2p").read_text(encoding="utf-8"),
            "corner": "RCMAX_ccworst",
            "ref_ground": "AVSS",
            "has_ff_typical": True,
            "min_real_z_ohm": 2.3,
        })
        self.assertEqual(good["findings"], [])

        nonpassive_s2p = "# GHz S RI R 50\n" + "\n".join(
            f"{f}.0 0.05 0.0 1.25 0.0 1.25 0.0 0.05 0.0" for f in (1, 5, 10, 20, 30)
        )
        bad = audit_block_b_emx({
            "snp_text": nonpassive_s2p,
            "corner": "TYPICAL",
            "ref_ground": "",
            "min_real_z_ohm": -1.5,
        })
        ids = {f["id"] for f in bad["findings"]}
        self.assertIn("B_PASSIVITY_FAIL", ids)
        self.assertIn("B_CORNER_NOT_RCW", ids)
        self.assertIn("B_NEG_REAL_Z", ids)

    def test_12_always_on_safety_fence_red_lines(self):
        # Must DENY bare ssh (including nested bash -c and ssh.exe)
        for cmd in ("ssh user@10.0.0.1 ls", 'bash -c "ssh host id"', "C:\\Windows\\System32\\OpenSSH\\ssh.exe box"):
            r = check_tool_call_safety("bash", {"command": cmd})
            self.assertFalse(r["allowed"], f"Should block: {cmd}")
            self.assertEqual(r["rule_id"], "FENCE_BARE_SSH")

        # Must NOT falsely block dsh-ssh or ssh-keygen
        self.assertTrue(check_tool_call_safety("bash", {"command": "ssh-keygen -t ed25519"})["allowed"])
        self.assertTrue(check_tool_call_safety("ssh_exec", {"command": "ls -la"})["allowed"])

        # Must DENY PDK reads, credential files, and .cdslck force-deletion
        self.assertEqual(check_tool_call_safety("read_file", {"path": "/foundry/pdk/model.scs"})["rule_id"], "FENCE_PDK_CONFIDENTIALITY")
        self.assertEqual(check_tool_call_safety("read_file", {"path": "~/.dsh/dsh-ssh.json"})["rule_id"], "FENCE_CREDENTIAL_FILE")
        self.assertEqual(check_tool_call_safety("bash", {"command": "rm -f /work/cell/layout.oa.cdslck"})["rule_id"], "FENCE_ACTIVE_CDSLK")

        # Shell command referencing PDK must trigger ASK_APPROVAL, never silent ALLOW
        ask = check_tool_call_safety("bash", {"command": "ls /foundry/pdk/models"})
        self.assertFalse(ask["allowed"])
        self.assertEqual(ask["verdict"], "ASK_APPROVAL")

    def test_13_zero_pdk_seven_stage_selfcheck(self):
        res = run_zero_pdk_selfcheck()
        self.assertTrue(res["ok"], f"Selfcheck failed: {res}")
        self.assertEqual(res["passed"], 7)

    def test_13b_presim_parasitic_perception_and_spf_calibration(self):
        # Tight spacing vs wide spacing must measurably reduce C_cpl and raise predicted BW
        tight = predict_node_parasitics(
            net_name="MID_P", pdk_id="130nm",
            wire_len_um=86.0, wire_width_um=1.6, neighbor_spacing_um=0.45, overlap_len_um=48.0,
        )
        wide = predict_node_parasitics(
            net_name="MID_P", pdk_id="130nm",
            wire_len_um=86.0, wire_width_um=1.6, neighbor_spacing_um=2.40, overlap_len_um=48.0,
        )
        self.assertLess(wide["rcmax"]["c_cpl_ff"], tight["rcmax"]["c_cpl_ff"] * 0.4)
        self.assertGreater(wide["rcmax"]["bw_3db_ghz"], tight["rcmax"]["bw_3db_ghz"])
        self.assertGreaterEqual(len(tight["gate_split_tradeoff"]["candidates"]), 3)

        # Progressive surrogate netlist must strip laid-out blocks and 100% retain unlaid symmetric arms!
        p_laid = dict(tight, block_id="TIA_1A_N")
        p_unlaid = dict(tight, net="MID_N", block_id="TIA_1A_P")
        scs = generate_pex_surrogate_netlist([p_laid, p_unlaid], corner="rcmax", laid_out_blocks=["TIA_1A_N"])
        self.assertIn("[REPLACED_BY_REAL_SPF] C_PRE_CPL_MID_P", scs)
        self.assertIn("\nC_PRE_CPL_MID_N ", scs)

        # Real-SPF calibration loop must close accurately against Case 1 extracted .spf
        spf_txt = (CASE1_DIR / "wb_tia_fe_130nm_rcmax.spf").read_text(encoding="utf-8")
        cal = calibrate_predictor_from_spf(tight, spf_txt, corner="rcmax")
        self.assertLess(abs(cal["c_tot_error_pct"]), 20.0)
        calibrated = predict_node_parasitics(
            net_name="MID_P", pdk_id="130nm",
            wire_len_um=86.0, wire_width_um=1.6, neighbor_spacing_um=0.45, overlap_len_um=48.0,
            calibration=cal["updated_calibration"],
        )
        self.assertAlmostEqual(calibrated["rcmax"]["c_tot_ff"], 44.6, places=0)


class TestMCPAndHTTPIntegration(unittest.TestCase):
    def test_14_mcp_jsonrpc_direct_and_stdio_subprocess(self):
        init = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "analogcosim-mcp")

        lst = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = {t["name"] for t in lst["result"]["tools"]}
        self.assertEqual(len(names), 12)
        self.assertIn("acs_parse_spf_and_ablate", names)
        self.assertIn("acs_predict_presim_parasitics", names)
        self.assertIn("acs_scan_pdk_parasitic_route", names)
        self.assertIn("acs_generate_testkey_coupon", names)
        self.assertIn("acs_build_verify_predict_pdk_db", names)

        # Subprocess real stdio round-trip (NDJSON)
        reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "acs_selfcheck", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "acs_optimize_gsgsg_tcoil", "arguments": {"gsgsg_pitch_um": 100.0}}}),
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "acs_parse_gds_summary", "arguments": {"gds_path": str(CASE1_DIR / "wb_tia_fe_130nm.gds")}}}),
            json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "acs_check_safety_fence", "arguments": {"tool_name": "bash", "args": {"command": "rm -f layout.oa.cdslck"}}}}),
            json.dumps({"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "acs_predict_presim_parasitics", "arguments": {"net_name": "MID_P", "wire_len_um": 86.0, "neighbor_spacing_um": 0.45, "calibrate_spf_path": str(CASE1_DIR / "wb_tia_fe_130nm_rcmax.spf")}}}),
            json.dumps({"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "acs_scan_pdk_parasitic_route", "arguments": {"pdk_id": "180nm", "inline_files": {"p180.itf": "DIELECTRIC PMD { THICKNESS=0.85 ER=4.1 }\nCONDUCTOR M1 { THICKNESS=0.53 RPSQ=0.08 WMIN=0.23 SMIN=0.23 }\nVIA VIA1 { FROM=M1 TO=M2 RPV=4.5 }"}}}}),
            json.dumps({"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "acs_generate_testkey_coupon", "arguments": {"pdk_id": "180nm"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "acs_build_verify_predict_pdk_db", "arguments": {"pdk_id": "180nm", "use_demo_testkey_spf": True, "predict_mode": "SCHEMATIC_ONLY", "spice_netlist": ".subckt CR INP OUTP VSS\nMN1 OUTP INP VSS VSS nch w=24u l=0.18u nf=12\n.ends"}}}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "backend" / "acs_mcp_server.py")],
            input=reqs, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        resps = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(resps), 8)
        sc_out = json.loads(resps[0]["result"]["content"][0]["text"])
        self.assertTrue(sc_out["ok"])
        gds_out = json.loads(resps[2]["result"]["content"][0]["text"])
        self.assertGreaterEqual(gds_out["shape_count"], 50)
        self.assertIn("met5", gds_out["layer_counts"])
        fence_out = json.loads(resps[3]["result"]["content"][0]["text"])
        self.assertEqual(fence_out["rule_id"], "FENCE_ACTIVE_CDSLK")
        pre_out = json.loads(resps[4]["result"]["content"][0]["text"])
        self.assertTrue(pre_out["ok"])
        self.assertIn("surrogate_scs", pre_out)
        self.assertIn("calibration", pre_out)
        v2_scan = json.loads(resps[5]["result"]["content"][0]["text"])
        self.assertEqual(v2_scan["route"], "HYBRID_CALIBRATION")
        v2_tk = json.loads(resps[6]["result"]["content"][0]["text"])
        self.assertEqual(v2_tk["cell_name"], "ACS_PROCESS_CAL_COUPON")
        v2_pipe = json.loads(resps[7]["result"]["content"][0]["text"])
        self.assertEqual(v2_pipe["verification"]["status"], "PASS")
        self.assertEqual(v2_pipe["prediction"]["mode"], "SCHEMATIC_ONLY")

    def test_15_live_http_server_and_scoped_agent_403(self):
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="acs_http_"))
        try:
            state_copy = tmp_dir / "state.json"
            shutil.copy2(ROOT / "data" / "v19_project_state.json", state_copy)
            srv = create_server("127.0.0.1", 0, state_path=state_copy, web_dir=ROOT / "web", servers_path=ROOT / "data" / "servers_config.json")
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{port}"
            try:
                for ep in ("/api/state", "/api/pdks", "/api/audit", "/api/rcc", "/api/supervisor/status"):
                    st, body = _http_json(base + ep)
                    self.assertEqual(st, 200, f"GET {ep} failed")
                    self.assertIsInstance(body, dict)

                # Unauthorized module OUT_DRV_130NM (READ_ONLY) MUST return HTTP 403!
                code_403, err_body = _http_json(
                    base + "/api/agent/propose_draw",
                    method="POST",
                    payload={"module_id": "OUT_DRV_130NM", "title": "Unauthorized Edit"},
                )
                self.assertEqual(code_403, 403)
                self.assertIn("error", err_body)

                # Authorized module TIA_IN_130NM (ROUTE_ONLY) MUST succeed with HTTP 200!
                code_200, ok_body = _http_json(
                    base + "/api/agent/propose_draw",
                    method="POST",
                    payload={
                        "module_id": "TIA_IN_130NM",
                        "title": "Authorized Low-C Reroute",
                        "plain_summary": "Shift AGGR_BIAS_BUS away from MID_P trunk to cut C_cpl.",
                        "preview_shapes": [{"layer": "met4", "bbox": [185.0, 38.0, 280.0, 41.0], "label": "Rerouted Bias Bus"}],
                        "skill_preview": 'coLayAutoDrawModule("OPEN_BENCH_130NM_LIB" "TIA_IN_130NM")',
                    },
                )
                self.assertEqual(code_200, 200, f"Unexpected response: {ok_body}")
                self.assertIn("proposal", ok_body)

                # Test /api/inductor/merge_canvas insert + update + undo
                _, st0 = _http_json(base + "/api/state")
                n0 = len(st0.get("inductors", []))
                c_m1, m1 = _http_json(
                    base + "/api/inductor/merge_canvas",
                    method="POST",
                    payload={"cell": "IND_PK_28NM_160PH", "L_pH": 160, "imax_ma": 4.3, "mode": "SINGLE", "shield": "PGS_SHIELD"},
                )
                self.assertEqual(c_m1, 200)
                self.assertEqual(m1["action"], "inserted")
                self.assertEqual(m1["total_inductors"], n0 + 1)
                c_m2, m2 = _http_json(
                    base + "/api/inductor/merge_canvas",
                    method="POST",
                    payload={"cell": "IND_PK_28NM_160PH", "L_pH": 175, "imax_ma": 5.0, "mode": "SINGLE", "shield": "MESH"},
                )
                self.assertEqual(c_m2, 200)
                self.assertEqual(m2["action"], "updated")
                self.assertEqual(m2["total_inductors"], n0 + 1)
                _http_json(base + "/api/undo", method="POST", payload={})
                _http_json(base + "/api/undo", method="POST", payload={})
                _, st1 = _http_json(base + "/api/state")
                self.assertEqual(len(st1.get("inductors", [])), n0)

                # Test 4-corner fast signoff dry-run job via HTTP /api/jobs/run
                c_j, j_res = _http_json(
                    base + "/api/jobs/run",
                    method="POST",
                    payload={"job_type": "SPECTRE_4CORNER_FAST_SIGNOFF", "params": {"cell": "DUT_STAGE", "dry_run": True}},
                )
                self.assertEqual(c_j, 200)
                self.assertEqual(j_res["job"]["job_type"], "SPECTRE_4CORNER_FAST_SIGNOFF")

                # Test V2.0 Three-Path PDK DB + Test-Key + Verify + 3-Mode Predict HTTP APIs
                c_v1, v1 = _http_json(base + "/api/pdk/v2/scan_sources", method="POST", payload={"preset": "demo_180nm_itf_hybrid"})
                self.assertEqual(c_v1, 200)
                self.assertEqual(v1["route"], "HYBRID_CALIBRATION")
                c_v2, v2 = _http_json(base + "/api/pdk/v2/generate_testkey", method="POST", payload={"pdk_id": "180nm"})
                self.assertEqual(c_v2, 200)
                self.assertGreater(v2["gds_size_bytes"], 2000)
                c_v3, v3 = _http_json(base + "/api/pdk/v2/invert_db", method="POST", payload={"pdk_id": "180nm", "use_demo_testkey_spf": True})
                self.assertEqual(c_v3, 200)
                self.assertEqual(v3["db"]["meta"]["coverage_pct"], 100.0)
                c_v4, v4 = _http_json(base + "/api/pdk/v2/verify_db", method="POST", payload={})
                self.assertEqual(c_v4, 200)
                self.assertEqual(v4["verification"]["status"], "PASS")
                c_v5, v5 = _http_json(base + "/api/pdk/v2/predict", method="POST", payload={"mode": "FLOORPLAN_PREROUTE"})
                self.assertEqual(c_v5, 200)
                self.assertEqual(v5["mode"], "FLOORPLAN_PREROUTE")
                with urllib.request.urlopen(base + "/api/pdk/v2/testkey.gds?pdk_id=180nm", timeout=10) as resp:
                    gds_dl = resp.read()
                self.assertGreater(len(gds_dl), 2000)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_15b_v3_live_spf_inversion_auto_span_and_4corner_pipeline(self):
        from backend.heavy_pipelines import build_fast_4corner_signoff_plan
        from backend.presim_parasitic_predictor import (
            calibrate_pdk_basis_from_spf,
            predict_unseen_circuit_from_basis,
        )
        from backend.platform_assistant import answer_platform_question

        synth_spf = "\n".join([
            "*|NET INP 10f",
            "*|P (INP I 0 0.0 0.0)",
            "*|I (MN1:G MN1 G I 0 5.0 0.0)",
            "R1 INP n_mid1 7.0",
            "R2 n_mid1 n_h2 10.0",
            "R3 n_h2 n_h1 10.0",
            "R4 n_h1 MN1:G 10.0",
            "*|NET OUTP 12f",
            "*|P (OUTP O 0 0.0 0.0)",
            "*|I (MN1:D MN1 D B 0 15.0 0.0)",
            "*|I (MP1:D MP1 D B 0 15.0 0.0)",
            "*|I (R_LD:PLUS R_LD PLUS B 0 15.0 0.0)",
            "*|I (RHR_FB:PLUS RHR_FB PLUS B 0 15.0 0.0)",
            "R5 OUTP o_trk 19.0",
            "R6 o_trk o_d2 0.8",
            "R7 o_d2 o_d1 0.8",
            "R8 o_d1 MN1:D 0.8",
            "R9 o_trk o_p2 1.0",
            "R10 o_p2 o_p1 1.0",
            "R11 o_p1 MP1:D 1.0",
            "R12 o_trk o_r2 30.0",
            "R13 o_r2 o_r1 30.0",
            "R14 o_r1 R_LD:PLUS 30.0",
            "R15 o_trk o_f2 12.0",
            "R16 o_f2 o_f1 12.0",
            "R17 o_f1 RHR_FB:PLUS 12.0",
            "*|NET VSP 5f",
            "*|P (VSP B 0 0.0 0.0)",
            "*|I (MN1:S MN1 S B 0 2.0 0.0)",
            "R18 VSP s_t 3.4",
            "R19 s_t s_2 0.7",
            "R20 s_2 s_1 0.7",
            "R21 s_1 MN1:S 0.7",
        ])
        cal = calibrate_pdk_basis_from_spf(synth_spf, pdk_id="28nm", w_nmos_um=36.0, w_pmos_um=24.0)
        self.assertTrue(cal["ok"])
        inv = cal["live_inversion_report"]["inverted_params"]
        for k in ("nmos_lvt.k_rg", "nmos_lvt.k_rd", "nmos_lvt.k_rs", "pmos_lvt.k_rd",
                  "passives.r_rppo_1stripe_ohm", "passives.r_rhrpo_1stripe_ohm",
                  "wire.r_via_stack_ohm", "wire.r_metal_um"):
            self.assertIn(k, inv)
        self.assertAlmostEqual(cal["basis"]["wire"]["r_metal_um"], 1.20, places=1)
        self.assertAlmostEqual(cal["basis"]["wire"]["r_via_stack_ohm"], 1.00, places=1)

        pred = predict_unseen_circuit_from_basis(
            topology="custom",
            basis=cal["basis"],
            custom_spec={"w_nmos_um": 48.0, "wf_um": 1.0, "res_stripes": 4, "auto_span": True},
        )
        self.assertTrue(pred["benchmark"]["auto_span_used"])
        self.assertIn("Auto-Span Enabled", pred["netlist_scs"])

        plan = build_fast_4corner_signoff_plan(
            {"work_dir": "/tmp/acs_work"},
            {"pdk_id": "28nm", "eda_paths": {}},
            {"cell": "WB_DIFF_AMP", "corners": ["tt", "ss", "ff", "sf"], "mt_threads": 4},
            "JOB_PUB_4C",
        )
        for tok in ("/dev/shm", "-format nutbin", "-ahdllibdir", "+aps=conservative", "reltol=1e-4"):
            self.assertIn(tok, plan["script"])

        ans = answer_platform_question("2.5D电感怎么并回主画布？以及/dev/shm和T5盲测", {}, {}, {})
        hit_codes = {h["code"] for h in ans["knowledge_hits"]}
        self.assertIn("INDUCTOR_25D_APPLET", hit_codes)
        self.assertIn("FAST_4CORNER_SIGNOFF", hit_codes)
        self.assertIn("PDK_BASIS_ZERO_SHOT", hit_codes)

    def test_15c_v2_three_path_pdk_db_testkey_and_3mode_predictor(self):
        import base64
        from backend.pdk_parasitic_db import (
            DEMO_ITF_180NM,
            DEMO_SPICE_CURRENT_REUSE_180NM,
            DEMO_VERIFY_GEOMETRIES_180NM,
            generate_orthogonal_testkey_coupon,
            invert_unified_db_from_spf,
            predict_circuit_from_unified_db,
            scan_pdk_parasitic_sources,
            synthesize_demo_testkey_spf,
            synthesize_demo_verify_spf,
            verify_parasitic_db_accuracy,
        )
        from backend.presim_parasitic_predictor import calibrate_pdk_basis_from_spf
        from backend.platform_assistant import answer_platform_question

        # 1. Path 1: Fully readable 6/6 domains -> DIRECT_PARSE
        r_direct = scan_pdk_parasitic_sources(
            inline_files={
                "p180.itf": DEMO_ITF_180NM,
                "dev.tbl": "DEVICE_LOCAL nmos c_gd_ff_um=0.14 c_gs_ff_um=0.16 c_ds_ff_um=0.08 k_rg_ohm_um=380\n",
            },
            pdk_id="180nm",
        )
        self.assertEqual(r_direct["route"], "DIRECT_PARSE")
        self.assertEqual(r_direct["criteria_checks"]["coverage_pct"], 100.0)

        # 2. Path 2: Plaintext ITF only (BEOL+Via, missing device_local) -> HYBRID_CALIBRATION
        r_hyb = scan_pdk_parasitic_sources(inline_files={"p180.itf": DEMO_ITF_180NM}, pdk_id="180nm")
        self.assertEqual(r_hyb["route"], "HYBRID_CALIBRATION")
        self.assertIn("device_local", r_hyb["criteria_checks"]["missing_domains"])

        # 3. Path 3: Encrypted binary .nxtgrd / .xrc -> TESTKEY_PEX
        r_enc = scan_pdk_parasitic_sources(
            inline_files={"rcmax.nxtgrd": "STARRC_NXTGRD ENCRYPTED", "xrc.enc": "CALIBRE ENCRYPTED"},
            pdk_id="28nm",
        )
        self.assertEqual(r_enc["route"], "TESTKEY_PEX")

        # 4. 6-in-1 Orthogonal Test-Key GDS roundtrip + Calibre xRC Test-Key inversion accuracy (<2%)
        pdk_180 = load_pdk_profile("180nm", PROFILES_DIR)
        tk = generate_orthogonal_testkey_coupon(pdk_profile=pdk_180, pdk_id="180nm", include_gds_b64=True)
        gds_state = parse_gds_bytes_to_colayout_state(base64.b64decode(tk["gds_b64"]), active_pdk=pdk_180, source_path="tk.gds")
        self.assertGreaterEqual(len(gds_state["oa_shapes"]), 60)
        self.assertIn("PEX NETLIST", tk["calibre_xrc_cmd"])
        self.assertIn("NETLIST_FORMAT: SPF", tk["starrc_cmd"])

        tk_spf = synthesize_demo_testkey_spf(pdk_id="180nm", corner="TYPICAL", tool_style="CALIBRE_XRC")
        inv_tk = invert_unified_db_from_spf(tk_spf, pdk_id="180nm", base_db=r_hyb["db"])
        self.assertEqual(inv_tk["mode"], "ORTHOGONAL_TESTKEY_PEX")
        self.assertEqual(inv_tk["routing_contamination_risk"], "LOW")
        self.assertEqual(inv_tk["db"]["meta"]["coverage_pct"], 100.0)
        # Verify 2-length/2-width regression accurately recovered M1 R_sq=0.082 & VIA1 R_via=4.8
        self.assertAlmostEqual(inv_tk["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.082, delta=0.002)
        self.assertAlmostEqual(inv_tk["db"]["vias"]["VIA1"]["r_via_ohm"], 4.8, delta=0.05)

        # 5. Exact regression test: Arbitrary 180nm Comparator in Calibre xRC syntax with NO *|P
        #    and custom net names must NEVER return 0 updated params AND must warn routing contamination!
        arb_calibre_spf = "\n".join([
            "* Calibre xRC sub-block extraction (no *|P ports, custom net names)",
            "*|NET VIN_P 8.2f",
            "r_1 VIN_P:1 XCOMP/MN_DIFF1:G 14.5",
            "*|NET OUT_CMP 15.0f",
            "r_2 OUT_CMP:1 XCOMP/MN_DIFF1:D 6.2",
            "*|NET TAIL_N 12.0f",
            "r_3 TAIL_N:1 XCOMP/MN_DIFF1:S 4.8",
            "c_1 VIN_P:1 OUT_CMP:1 3.16e-15",
            "c_2 VIN_P:1 TAIL_N:1 1.69e-15",
            "c_3 OUT_CMP:1 TAIL_N:1 19.01e-15",
            "c_4 OUT_CMP:1 VSS 9.5f",
            "M_DIFF1 OUT_CMP VIN_P TAIL_N VSS nch w=24u l=0.18u nf=12",
        ])
        cal_arb = calibrate_pdk_basis_from_spf(arb_calibre_spf, pdk_id="180nm", w_nmos_um=24.0)
        self.assertGreater(cal_arb["live_inversion_report"]["inverted_count"], 0)
        self.assertEqual(cal_arb["routing_contamination_risk"], "HIGH")
        self.assertAlmostEqual(cal_arb["basis"]["nmos_lvt"]["c_ds"], 19.01 / 24.0, delta=0.02)

        # 6. Mandatory Accuracy Verification Gate (PASS vs DOWNGRADE_REQUIRED)
        gt_good = synthesize_demo_verify_spf(inv_tk["db"], noise_pct=2.5)
        v_pass = verify_parasitic_db_accuracy(inv_tk["db"], gt_good, layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM)
        self.assertEqual(v_pass["verification"]["status"], "PASS")
        gt_bad = synthesize_demo_verify_spf(inv_tk["db"], noise_pct=35.0)
        v_fail = verify_parasitic_db_accuracy(inv_tk["db"], gt_bad, layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM)
        self.assertEqual(v_fail["verification"]["status"], "DOWNGRADE_REQUIRED")

        # 7. Decoupled 3-Mode Predictor (SCHEMATIC_ONLY envelope + Mode 3 fast layout calc)
        p_sch = predict_circuit_from_unified_db(inv_tk["db"], mode="SCHEMATIC_ONLY", spice_netlist=DEMO_SPICE_CURRENT_REUSE_180NM)
        self.assertEqual(p_sch["subckt"], "DEMO_CR_OTA")
        net12 = next(n for n in p_sch["nets"] if n["net"] == "NET12")
        self.assertGreater(net12["c_device_local_ff"], 5.0)
        self.assertLess(net12["c_envelope_ff"][0], net12["c_envelope_ff"][1])
        self.assertIn("route_style", p_sch["surrogate_scs"])

        p_lay = predict_circuit_from_unified_db(inv_tk["db"], mode="LAYOUT_GEOMETRY_FAST_CALC", layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM)
        self.assertEqual(len(p_lay["nets"]), 2)
        self.assertGreater(p_lay["nets"][0]["r_eff_ohm"], 5.0)

        # 8. Platform assistant knowledge match for V2.0 Three-Path Test-Key
        ans_v2 = answer_platform_question("三路建库和正交 Test-Key 怎么解决 Calibre xRC 布线混叠和 0 个参数问题？", {}, {}, {})
        self.assertIn("PDK_V2_THREE_PATH_TESTKEY", {h["code"] for h in ans_v2["knowledge_hits"]})

    def test_15d_v21_cross_circuit_5corner_temp_and_cpe_dedup(self):
        from backend.pdk_parasitic_db import (
            DEMO_ITF_180NM,
            DEMO_SPECTRE_DIFF_AMP_28NM,
            DEMO_SPECTRE_FINFET_INV_TIA_12NM,
            DEMO_SPICE_CURRENT_REUSE_180NM,
            DEMO_VERIFY_GEOMETRIES_180NM,
            build_default_unified_db,
            derive_db_at_corner,
            parse_arbitrary_spice_netlist,
            predict_circuit_from_unified_db,
            scan_pdk_parasitic_sources,
            synthesize_demo_verify_spf,
            verify_parasitic_db_accuracy,
        )

        # 1. Partial-encryption detection beyond first 4096 bytes (#beginHide~ & use_encryption)
        long_header = ("* plaintext foundry header line\n" * 180) + "#beginHide~\nENCRYPTED_PAYLOAD\n#endHide\n"
        qrc_enc = 'process "node_x" {\n  use_encryption stronger\n  encrypted { payload }\n}\n'
        r_hide = scan_pdk_parasitic_sources(
            inline_files={"stack.itf": long_header, "qrc.ict": qrc_enc}, pdk_id="12nm"
        )
        self.assertEqual(r_hide["route"], "TESTKEY_PEX")
        self.assertEqual(r_hide["criteria_checks"]["encrypted_or_binary_count"], 2)

        # 2. Direct ITF CRT1/CRT2 temperature coefficient parsing
        r_itf = scan_pdk_parasitic_sources(inline_files={"p180.itf": DEMO_ITF_180NM}, pdk_id="180nm")
        self.assertAlmostEqual(r_itf["db"]["beol_layers"]["M1"]["tc1_per_c"], 0.0034, places=4)
        self.assertEqual(r_itf["db"]["beol_layers"]["M1"]["tc_source"], "DIRECT_PARSE_ITF")

        # 3. Physically orthogonal 5-corner BEOL matrix (CMAX: C up, R DOWN; CMIN: C down, R UP!)
        db_typ = build_default_unified_db("180nm", "TYPICAL")
        evals = {}
        for cor in ("TYPICAL", "CMAX", "CMIN", "RCMAX", "RCMIN"):
            p = predict_circuit_from_unified_db(
                db_typ, mode="LAYOUT_GEOMETRY_FAST_CALC",
                layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM, corner=cor, temp_c=25.0,
            )
            evals[cor] = p["nets"][0]
        self.assertGreater(evals["CMAX"]["c_tot_ff"], evals["TYPICAL"]["c_tot_ff"])
        self.assertLess(evals["CMAX"]["r_eff_ohm"], evals["TYPICAL"]["r_eff_ohm"])
        self.assertLess(evals["CMIN"]["c_tot_ff"], evals["TYPICAL"]["c_tot_ff"])
        self.assertGreater(evals["CMIN"]["r_eff_ohm"], evals["TYPICAL"]["r_eff_ohm"])
        rc_prod = {k: v["c_tot_ff"] * v["r_eff_ohm"] for k, v in evals.items()}
        self.assertEqual(max(rc_prod, key=rc_prod.get), "RCMAX")
        self.assertEqual(min(rc_prod, key=rc_prod.get), "RCMIN")

        # 4. Physical TCR temperature scaling (-40C < 25C < 110C)
        r_m40 = predict_circuit_from_unified_db(db_typ, mode="LAYOUT_GEOMETRY_FAST_CALC", layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM, temp_c=-40.0)["nets"][0]["r_eff_ohm"]
        r_25 = evals["TYPICAL"]["r_eff_ohm"]
        r_110 = predict_circuit_from_unified_db(db_typ, mode="LAYOUT_GEOMETRY_FAST_CALC", layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM, temp_c=110.0)["nets"][0]["r_eff_ohm"]
        self.assertLess(r_m40, r_25)
        self.assertGreater(r_110, r_25 * 1.15)

        # 5. Cross-circuit parsing & directly runnable wrapper (180nm SPICE, 28nm Spectre XM*, 12nm FinFET nfin)
        p_180 = predict_circuit_from_unified_db(db_typ, mode="SCHEMATIC_ONLY", spice_netlist=DEMO_SPICE_CURRENT_REUSE_180NM, corner="RCMAX", temp_c=85.0)
        self.assertIn("subckt DEMO_CR_OTA_PEX_AWARE", p_180["surrogate_scs"])
        self.assertIn("Cgd_MN_INP (MN_INP_gi MN_INP_di)", p_180["surrogate_scs"])
        self.assertIn("Rs_MN_INP (MN_INP_si VTAIL)", p_180["surrogate_scs"])
        self.assertIn("Cdiff_", p_180["surrogate_scs"])
        self.assertIn("tc1=", p_180["surrogate_scs"])
        self.assertIn("tnom=25", p_180["surrogate_scs"])

        db_28 = build_default_unified_db("28nm", "TYPICAL")
        p_28 = predict_circuit_from_unified_db(db_28, mode="SCHEMATIC_ONLY", spice_netlist=DEMO_SPECTRE_DIFF_AMP_28NM, corner="RCMAX", temp_c=110.0)
        self.assertEqual(p_28["device_count"], 10)  # all 6 XM* + 4 XR* parsed, zero dropped!
        self.assertEqual(p_28["role_summary"]["RF_CORE"], 4)
        self.assertEqual(p_28["role_summary"]["NATIVE_BIAS_OR_LONGL"], 2)
        self.assertIn("cctmod=0 rctmod=0 rgtmod=0", p_28["surrogate_scs"])
        self.assertIn("[KEEP_NATIVE_CPE] XM_B1", p_28["surrogate_scs"])
        self.assertGreaterEqual(len(p_28["diff_pairs"]), 3)

        db_12 = build_default_unified_db("12nm", "TYPICAL")
        parsed_12 = parse_arbitrary_spice_netlist(DEMO_SPECTRE_FINFET_INV_TIA_12NM, db=db_12)
        mp0 = next(d for d in parsed_12["devices"] if d["name"] == "MP0")
        self.assertEqual(mp0["nfin"], 4)
        self.assertAlmostEqual(mp0["w_um"], 32 * 4 * 0.0385, delta=0.05)  # exact FinFET width, NOT 10u!
        p_12_dg = predict_circuit_from_unified_db(db_12, mode="SCHEMATIC_ONLY", spice_netlist=DEMO_SPECTRE_FINFET_INV_TIA_12NM, double_gate=True)
        p_12_sg = predict_circuit_from_unified_db(db_12, mode="SCHEMATIC_ONLY", spice_netlist=DEMO_SPECTRE_FINFET_INV_TIA_12NM, double_gate=False)
        self.assertIn("cctsmod=0 cctdmod=0", p_12_dg["surrogate_scs"])
        self.assertIn("[KEEP_NATIVE_CPE] M_BREF", p_12_dg["surrogate_scs"])
        self.assertIn("rctmod=0", p_12_dg["surrogate_scs"])
        # Single-gate must strictly yield higher gate resistance than double-gate!
        in_dg = next(n for n in p_12_dg["nets"] if n["net"] == "IN")
        in_sg = next(n for n in p_12_sg["nets"] if n["net"] == "IN")
        self.assertGreater(in_sg["r_envelope_ohm"][0], in_dg["r_envelope_ohm"][0])

        # 6. Area-coupled wire span: large W=200u stage must get longer span than small W=4u stage
        small_ckt = ".subckt S IN OUT VDD VSS\nM1 OUT IN VSS VSS nch w=4u l=0.18u nf=2\n.ends\n"
        big_ckt = ".subckt B IN OUT VDD VSS\nM1 OUT IN VSS VSS nch w=200u l=0.18u nf=50\n.ends\n"
        ps = predict_circuit_from_unified_db(db_typ, mode="SCHEMATIC_ONLY", spice_netlist=small_ckt)
        pb = predict_circuit_from_unified_db(db_typ, mode="SCHEMATIC_ONLY", spice_netlist=big_ckt)
        self.assertGreater(pb["nets"][0]["l_span_envelope_um"][0], ps["nets"][0]["l_span_envelope_um"][0])

        # 7. Verification gate catches C_gnd vs C_cpl error cancellation AND passes dual-corner/dual-temp check
        ev0 = predict_circuit_from_unified_db(db_typ, mode="LAYOUT_GEOMETRY_FAST_CALC", layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM)["nets"][0]
        # Make C_gnd +35% and C_cpl -20% so C_tot cancels to ~1% error
        cg_fake = ev0["c_gnd_ff"] * 1.35
        cc_fake = max(0.5, ev0["c_tot_ff"] - cg_fake)
        cancel_spf = f"*|NET NET12 {cg_fake+cc_fake:.2f}f\nr1 NET12:1 NET12:2 {ev0['r_eff_ohm']:.3f}\nc1 NET12:1 VSS {cg_fake:.3f}f\nc2 NET12:2 AGG:1 {cc_fake:.3f}f\n"
        v_can = verify_parasitic_db_accuracy(db_typ, cancel_spf, layout_geometries=[DEMO_VERIFY_GEOMETRIES_180NM[0]])["verification"]
        self.assertTrue(v_can["cancellation_warning"])
        self.assertEqual(v_can["status"], "WARN")

        gt_25 = synthesize_demo_verify_spf(db_typ, noise_pct=2.0, temp_c=25.0)
        gt_110 = synthesize_demo_verify_spf(derive_db_at_corner(db_typ, "RCMAX"), noise_pct=2.5, temp_c=110.0)
        v_dual = verify_parasitic_db_accuracy(
            db_typ, gt_25, layout_geometries=DEMO_VERIFY_GEOMETRIES_180NM,
            temp_c=25.0, hot_ground_truth_spf=gt_110, hot_corner="RCMAX", hot_temp_c=110.0,
        )["verification"]
        self.assertEqual(v_dual["status"], "PASS")
        self.assertEqual(v_dual["extreme_corner_check"]["status"], "PASS")
        self.assertEqual(v_dual["extreme_corner_check"]["temp_c"], 110.0)

    def test_15e_v22_emx_proc_ircx_topdown_itf_and_layermap(self):
        from backend.pdk_parasitic_db import (
            DEMO_EMX_PROC_180NM,
            DEMO_IRCX_180NM,
            DEMO_ITF_180NM,
            generate_orthogonal_testkey_coupon,
            scan_pdk_parasitic_sources,
        )

        # 1. Top-down nested-brace ITF (TOP_OF_CHIP + nested variation block before RPSQ/CRT1)
        top_down_itf = "\n".join([
            "TECHNOLOGY = sample_180nm",
            "DIELECTRIC PASS { THICKNESS=1.20 ER=4.2 }",
            "CONDUCTOR M4 { THICKNESS=1.50 POLYNOMIAL_BASED_THICKNESS_VARIATION { DENSITY_POLYNOMIAL_ORDERS { 1 2 } } WMIN=1.0 SMIN=1.0 RPSQ=0.036 CRT1=0.0037 }",
            "DIELECTRIC IMD34 { THICKNESS=1.10 ER=4.0 }",
            "CONDUCTOR M3 { THICKNESS=0.53 WMIN=0.28 SMIN=0.28 RPSQ=0.072 CRT1=0.0035 }",
            "DIELECTRIC IMD23 { THICKNESS=0.88 ER=4.1 }",
            "CONDUCTOR M2 { THICKNESS=0.53 WMIN=0.28 SMIN=0.28 RPSQ=0.075 CRT1=0.0035 }",
            "DIELECTRIC IMD12 { THICKNESS=0.85 ER=4.1 }",
            "CONDUCTOR M1 { THICKNESS=0.53 POLYNOMIAL_BASED_THICKNESS_VARIATION { COEFF { 0.01 } } WMIN=0.23 SMIN=0.23 RPSQ=0.082 CRT1=0.0034 }",
            "DIELECTRIC PMD { THICKNESS=0.85 ER=4.1 }",
            "VIA VIA1 { FROM=M1 TO=M2 RPV=4.6 CRT1=0.0020 }",
        ])
        r_td = scan_pdk_parasitic_sources(inline_files={"topdown_180.itf": top_down_itf}, pdk_id="180nm")
        self.assertEqual(r_td["route"], "HYBRID_CALIBRATION")
        self.assertGreaterEqual(r_td["criteria_checks"]["parse_confidence"], 0.90)
        self.assertIn("TOP_DOWN_REVERSED", " ".join(r_td["db"]["meta"]["calibration_sources"]))
        self.assertAlmostEqual(r_td["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.082, places=3)
        self.assertAlmostEqual(r_td["db"]["beol_layers"]["M4"]["r_sq_ohm"], 0.036, places=3)
        self.assertGreater(
            r_td["db"]["beol_layers"]["M1"]["c_area_ff_um2"],
            r_td["db"]["beol_layers"]["M4"]["c_area_ff_um2"],
        )

        # 2. Plaintext .ircx (auto-corner RCMAX + heights + direct TC1 + vias)
        r_ircx = scan_pdk_parasitic_sources(inline_files={"sample_rcworst.ircx": DEMO_IRCX_180NM}, pdk_id="180nm")
        self.assertEqual(r_ircx["route"], "HYBRID_CALIBRATION")
        self.assertEqual(r_ircx["corner"], "RCMAX")
        self.assertAlmostEqual(r_ircx["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.098, places=3)
        self.assertAlmostEqual(r_ircx["db"]["beol_layers"]["M1"]["tc1_per_c"], 0.0034, places=4)
        self.assertGreater(
            r_ircx["db"]["beol_layers"]["M1"]["c_area_ff_um2"],
            r_ircx["db"]["beol_layers"]["M4"]["c_area_ff_um2"],
        )
        self.assertAlmostEqual(r_ircx["db"]["vias"]["VIA1"]["r_via_ohm"], 5.4, places=2)

        # 3. Plaintext EMX .proc (nested table(width)/table(spacing) + dtemp TCR + calibration_cmd)
        r_emx = scan_pdk_parasitic_sources(inline_files={"sample_180.proc": DEMO_EMX_PROC_180NM}, pdk_id="180nm")
        self.assertEqual(r_emx["route"], "HYBRID_CALIBRATION")
        self.assertIn("EMX_PROC", r_emx["criteria_checks"]["recognized_formats"])
        self.assertAlmostEqual(r_emx["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.080, delta=0.003)
        self.assertAlmostEqual(r_emx["db"]["beol_layers"]["M1"]["tc1_per_c"], 0.0034, places=4)
        self.assertFalse(r_emx["emx_config"]["primary_encrypted"])
        self.assertIn("EMX_BIN", r_emx["emx_config"]["calibration_cmd"])
        self.assertIn("sample_180.proc", r_emx["emx_config"]["calibration_cmd"])

        # 4. Explicit encrypted EMX .proc + corner2 .proc + Touchstone .s2p attachment
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="acs_v22_test_"))
        try:
            p1 = tmp_dir / "typical_enc.proc"
            p2 = tmp_dir / "rcmax_enc.proc"
            p1.write_bytes(b"EMX_ENC\x00\x01\x02BINARY_STACK_TYP")
            p2.write_bytes(b"EMX_ENC\x00\x03\x04BINARY_STACK_RCMAX")
            s2p_txt = (CASE1_DIR / "ind_pk_typical.s2p").read_text(encoding="utf-8")
            r_enc = scan_pdk_parasitic_sources(
                pdk_id="12nm",
                emx_proc_path=str(p1),
                emx_proc_corner2_path=str(p2),
                sparam_texts={"ind_pk_typical.s2p": s2p_txt},
            )
            self.assertEqual(r_enc["route"], "TESTKEY_PEX")
            self.assertTrue(r_enc["emx_config"]["primary_encrypted"])
            self.assertIn("typical_enc.proc", r_enc["emx_config"]["calibration_cmd"])
            self.assertIn("rcmax_enc.proc", r_enc["emx_config"]["calibration_cmd"])
            self.assertIn("ind_pk_typical.s2p", r_enc["emx_passives"])
            self.assertGreater(r_enc["emx_passives"]["ind_pk_typical.s2p"]["at_f0"]["L_pH"], 10.0)

            # 5. Multi-stack directory collision guard + LayerMap GDS binding
            pdk_d = tmp_dir / "multi_pdk"
            pdk_d.mkdir()
            (pdk_d / "optA_typical.itf").write_text(DEMO_ITF_180NM, encoding="utf-8")
            (pdk_d / "optB_rcmax.itf").write_text(DEMO_ITF_180NM.replace("0.080", "0.105"), encoding="utf-8")
            (pdk_d / "tech.map").write_text("M1 drawing 41 0\nM2 drawing 42 0\nVIA1 drawing 61 0\n", encoding="utf-8")
            r_dir = scan_pdk_parasitic_sources(pdk_dir=str(pdk_d), pdk_id="180nm", corner="TYPICAL")
            self.assertEqual(len(r_dir["candidate_stack_files"]), 2)
            self.assertAlmostEqual(r_dir["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.080, places=3)
            self.assertEqual(r_dir["layermap_count"], 3)
            self.assertEqual(r_dir["db"]["gds_layer_map"]["41:0"], "M1")
            tk_map = generate_orthogonal_testkey_coupon(
                pdk_profile={"pdk_id": "180nm", "gds_layer_map": r_dir["db"]["gds_layer_map"]},
                pdk_id="180nm",
                include_gds_b64=False,
            )
            self.assertTrue(tk_map["ok"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_15f_v23_assura_procfile_p2lvs_calibre_xrc_ict_and_spectre_multi(self):
        from backend.pdk_parasitic_db import (
            DEMO_ASSURA_P2LVS_180NM,
            DEMO_ASSURA_PROCFILE_180NM,
            DEMO_CALIBRE_XRC_RULES_180NM,
            _layer_pair_from_profile,
            parse_arbitrary_spice_netlist,
            scan_pdk_parasitic_sources,
        )

        # 1. Assura procfile + p2lvsfile pair (classic 180nm 1P6M stack)
        r_as = scan_pdk_parasitic_sources(
            inline_files={
                "procfile": DEMO_ASSURA_PROCFILE_180NM,
                "p2lvsfile": DEMO_ASSURA_P2LVS_180NM,
            },
            pdk_id="180nm",
        )
        self.assertEqual(r_as["route"], "HYBRID_CALIBRATION")
        self.assertGreaterEqual(r_as["criteria_checks"]["parse_confidence"], 0.90)
        self.assertIn("ASSURA_PROCFILE", r_as["criteria_checks"]["recognized_formats"])
        self.assertIn("ASSURA_P2LVS", r_as["criteria_checks"]["recognized_formats"])
        self.assertAlmostEqual(r_as["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.080, places=3)
        self.assertAlmostEqual(r_as["db"]["beol_layers"]["M6"]["r_sq_ohm"], 0.010, places=3)
        self.assertAlmostEqual(r_as["db"]["beol_layers"]["M1"]["tc1_per_c"], 0.0034, places=4)
        self.assertAlmostEqual(r_as["db"]["vias"]["VIA1"]["r_via_ohm"], 5.8, places=2)
        self.assertAlmostEqual(r_as["db"]["vias"]["VIA5"]["r_via_ohm"], 2.4, places=2)
        self.assertGreater(
            r_as["db"]["beol_layers"]["M1"]["c_area_ff_um2"],
            r_as["db"]["beol_layers"]["M6"]["c_area_ff_um2"],
        )

        # 2. Calibre xRC rules (direct 2D field-solver C_area / C_ov / C_fringe / C_lat + TC1)
        r_cx = scan_pdk_parasitic_sources(
            inline_files={"rules": DEMO_CALIBRE_XRC_RULES_180NM},
            pdk_id="180nm",
        )
        self.assertEqual(r_cx["route"], "HYBRID_CALIBRATION")
        self.assertIn("CALIBRE_XRC_RULES", r_cx["criteria_checks"]["recognized_formats"])
        self.assertAlmostEqual(r_cx["db"]["beol_layers"]["M1"]["c_area_ff_um2"], 0.0320, places=4)
        self.assertAlmostEqual(r_cx["db"]["c_overlap_ff_um2"]["M1:M2"], 0.0400, places=4)
        self.assertGreater(r_cx["db"]["beol_layers"]["M1"]["c_fringe_ff_um"], 0.020)
        self.assertGreater(r_cx["db"]["beol_layers"]["M1"]["c_lat_a_ff_um"], 0.010)
        self.assertAlmostEqual(r_cx["db"]["vias"]["VIA1"]["r_via_ohm"], 0.392 / (0.259 ** 2), delta=0.2)

        # 3. Quantus .ict with nested sub_conductor, explicit height, rho_values & area_resistance
        ict_sample = "\n".join([
            'dielectric "FOX" { height 0.0 thickness 0.35 dielectric_constant 3.9 }',
            'conductor "poly" { height 0.35 thickness 0.10 resistivity 15.0 temp_tc1 0.0018 sub_conductor "G_IO" { cf_values 0.01 0.02 } }',
            'dielectric "ILD" { height 0.45 thickness 0.20 dielectric_constant 3.5 }',
            'conductor "metal1" { height 0.65 thickness 0.15 min_width 0.07 min_spacing 0.07 rho rho_values 0.036 0.033 0.030 temp_tc1 0.0024 }',
            'dielectric "IMD1" { height 0.80 thickness 0.18 dielectric_constant 3.0 }',
            'conductor "metal2" { height 0.98 thickness 0.16 min_width 0.07 min_spacing 0.07 rho rho_values 0.032 0.030 0.028 temp_tc1 0.0022 }',
            'via "VIA1" { top_layer "metal2" bottom_layer "metal1" area_resistance 11.5 0.0049 temp_tc1 0.0008 }',
        ])
        r_ict = scan_pdk_parasitic_sources(inline_files={"node45.ict": ict_sample}, pdk_id="45nm")
        self.assertEqual(r_ict["route"], "HYBRID_CALIBRATION")
        self.assertAlmostEqual(r_ict["db"]["beol_layers"]["M1"]["r_sq_ohm"], 0.033 / 0.15, delta=0.01)
        self.assertAlmostEqual(r_ict["db"]["vias"]["VIA1"]["r_via_ohm"], 11.5, places=2)
        self.assertGreater(
            r_ict["db"]["beol_layers"]["M1"]["c_area_ff_um2"],
            r_ict["db"]["beol_layers"]["M2"]["c_area_ff_um2"],
        )

        # 4. Spectre multi= multiplier + subckt ends boundary isolation + METAL1/VIA12 layermap aliases
        spectre_tb = "\n".join([
            "simulator lang=spectre",
            "parameters W=2u L=1u",
            "subckt AMP2 AVDD AVSS VINP VINN VOUT",
            "  M1 (VOUT VINP AVSS AVSS) nch_mac l=L w=W*2 multi=1 nf=1",
            "  M2 (VOUT VBP AVDD AVDD) pch_mac l=L w=3.5u multi=4 nf=1",
            "ends AMP2",
            "I0 (AVDD AVSS VINP VINN VOUT) AMP2",
            "V0 (AVDD 0) vsource dc=1.8",
        ])
        parsed_sp = parse_arbitrary_spice_netlist(spectre_tb, db=r_as["db"])
        self.assertEqual(parsed_sp["subckt"], "AMP2")
        self.assertEqual(len(parsed_sp["devices"]), 2)  # stops cleanly at ends!
        m1 = next(d for d in parsed_sp["devices"] if d["name"] == "M1")
        m2 = next(d for d in parsed_sp["devices"] if d["name"] == "M2")
        self.assertAlmostEqual(m1["w_um"], 4.0, places=2)
        self.assertAlmostEqual(m2["w_um"], 14.0, places=2)  # 3.5u * multi=4!

        prof = {"gds_layer_map": {"16:0": "METAL1", "17:0": "VIA12", "13:0": "POLY1", "15:0": "CONT"}}
        self.assertEqual(_layer_pair_from_profile(prof, "M1", (0, 0)), (16, 0))
        self.assertEqual(_layer_pair_from_profile(prof, "VIA1", (0, 0)), (17, 0))
        self.assertEqual(_layer_pair_from_profile(prof, "PO", (0, 0)), (13, 0))

        # 5. V2.3.1 Spectre-25.1-verified syntax & physics regression:
        #    no `)f` suffix, model acs_r_tnom25 resistor tnom=25, subckt-scoped parameters,
        #    DUMMY_TIED verbatim, series-stacked abutment detection, and L_min/L_dev Rg scaling
        from backend.pdk_parasitic_db import predict_circuit_from_unified_db
        stack_ckt = "\n".join([
            "subckt STACK_TEST AVDD AVSS VIN VO",
            "  MDMY (AVSS AVSS AVSS AVSS) nch l=2u w=8u m=2",
            "  M_TOP (VO VIN n_mid AVSS) nch l=4u w=6u m=1",
            "  M_BOT (n_mid VIN AVSS AVSS) nch l=4u w=6u m=1",
            "ends STACK_TEST",
        ])
        p_st = predict_circuit_from_unified_db(r_as["db"], mode="SCHEMATIC_ONLY", spice_netlist=stack_ckt)
        scs = p_st["surrogate_scs"]
        self.assertNotRegex(scs, r"\)f\b")  # fatal Spectre SFE-874 regression guard
        self.assertIn("model acs_r_tnom25 resistor tnom=25", scs)
        self.assertIn("  parameters use_pdk_db=1 route_style=0.35", scs)
        self.assertIn("[DUMMY_TIED] MDMY", scs)
        self.assertIn("Cgd_M_TOP", scs)  # Planar non-CPE long-L active device MUST keep local metal C!
        n_mid_row = next(n for n in p_st["nets"] if n["net"] == "n_mid")
        self.assertTrue(n_mid_row["is_abutted"])
        self.assertLess(n_mid_row["c_envelope_ff"][0], 1.5)  # abutted shared diffusion, NOT 6+ fF!

    def test_16_repro_scripts_and_standalone_snapshot(self):
        for script in (CASE1_DIR / "run_case1_repro.py", CASE2_DIR / "run_case2_repro.py"):
            r = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, f"{script.name} failed: {r.stderr}")
            data = json.loads(r.stdout)
            self.assertIsInstance(data, dict)

        snap = ROOT / "docs" / "demo_snapshot.html"
        self.assertTrue(snap.is_file())
        txt = snap.read_text(encoding="utf-8")
        self.assertIn("window.__COLAYOUT_OFFLINE_BUNDLE__", txt)
        self.assertIn("WB_TIA_FE_130NM", txt)

    def test_17_zero_nda_leaks_and_os_line_endings(self):
        forbidden = [
            (r"\bsmic\b|smic12|smic_12", "FOUNDRY_SMIC"),
            (r"12sfe", "FOUNDRY_12SFE"),
            (r"td-lo12", "FOUNDRY_DOC_ID"),
            (r"alpa2|14shk", "FOUNDRY_STACK"),
            (r"2tmb|2tma|ttm[12]|ttv[12]", "FOUNDRY_METAL"),
            (r"zhanghai", "PERSONAL_USER"),
            (r"211\.137\.106\.138|211_137_106_138", "PERSONAL_IP"),
            (r"\b31055\b", "PERSONAL_PORT"),
            (r"m12_agc", "PRIVATE_LIB"),
            (r"\b(?:tsmc|gf45|skywater|sky130|hkmg|spclo|hpc\+|hkc\+|cmos180|rf-?soi)\b", "PROCESS_PREFIX_OR_SUFFIX"),
            (r"generic\s+\d+nm|\d+nm\s+(?:hkmg|finfet|analog|process|rf-?soi|soi|hpc|hkc|cmos|open|bulk|planar|rf)\b|custom\s+\d+nm", "NODE_PREFIX_OR_SUFFIX"),
        ]
        # Exclude this test file itself (which contains the forbidden pattern literals)
        scan = scan_directory_for_leaks(ROOT, forbidden)
        real_leaks = [x for x in scan["leaks"] if x["file"] not in ("tests/test_public_release.py", "scripts/verify_public_release.py")]
        self.assertEqual(real_leaks, [], f"NDA/PII leaks found: {real_leaks}")

        # Verify OS-safe line endings on launchers
        for sh in (ROOT / "start_acs.sh", ROOT / "start_company_server.sh"):
            self.assertNotIn(b"\r", sh.read_bytes(), f"{sh.name} must use pure LF")
        bat = ROOT / "start_analogcosim.bat"
        raw_bat = bat.read_bytes()
        self.assertIn(b"\r\n", raw_bat)
        raw_bat.decode("ascii")  # pure ASCII

    def test_18_v231_assistant_ui_and_pages_alignment(self):
        from backend.platform_assistant import answer_platform_question
        from backend.acs_mcp_server import SERVER_INFO
        from backend.pdk_parasitic_db import build_default_unified_db, predict_circuit_from_unified_db

        # 1. MCP version bumped to 2.5.0
        self.assertEqual(SERVER_INFO["version"], "2.5.0")

        # 2. Assistant knows V2.3.1 7-parser / EMX / 180nm closed-loop and routes straight to v2db tab
        ans = answer_platform_question(
            "怎么用 V2.3 新工艺建库直读 EMX .proc / Assura / Calibre xRC 规则？",
            {}, {}, {"drifts": [], "gate_status": {"blocks": {}}, "briefing": {}},
        )
        self.assertTrue(ans["ok"])
        self.assertIn("Assura", ans["answer_md"])
        self.assertEqual((ans["proposed_actions"][0].get("params") or {}).get("presim_tab"), "v2db")

        ans_loop = answer_platform_question(
            "为什么拿比较器 1-Shot 跨模块反提会布线污染到 421.3%？",
            {}, {}, {"drifts": [], "gate_status": {"blocks": {}}, "briefing": {}},
        )
        self.assertIn("421.3%", ans_loop["answer_md"])

        # 3. Mode 1 exposes skipped_dummies & abutted_net_count aligned with UI badges
        db = build_default_unified_db("180nm")
        folded_ckt = "\n".join([
            "subckt AMP_2ND_DEMO (AVDD18 AVSS VINP VINN VO VBP VBN)",
            "  MDMY (AVSS AVSS AVSS AVSS) nch w=8u l=2u multi=2 nf=1",
            "  M_LD_T (VO VBP n_stack_mid AVDD18) pch w=8u l=4u multi=2 nf=1",
            "  M_LD_B (n_stack_mid VBP AVDD18 AVDD18) pch w=8u l=4u multi=2 nf=1",
            "ends AMP_2ND_DEMO",
        ])
        pred = predict_circuit_from_unified_db(db, mode="SCHEMATIC_ONLY", spice_netlist=folded_ckt)
        self.assertEqual(pred["skipped_dummies"], 1)
        self.assertGreaterEqual(pred["abutted_net_count"], 1)
        self.assertNotIn("AVDD18", [n["net"] for n in pred["nets"]])
        self.assertNotIn("AVSS", [n["net"] for n in pred["nets"]])

        # 4. Web UI & GitHub Pages consistency checks (0 stale V2.1 offline syntax, PDK scaling live)
        web_txt = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("clearV2ManualInputs()", web_txt)
        self.assertIn("demo_180nm_folded_cascode", web_txt)
        self.assertIn("model acs_r_tnom25 resistor tnom=25", web_txt)
        self.assertIn("V2.3新工艺/EMX", web_txt)

        pages_txt = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("V2.3.1", pages_txt)
        self.assertIn("const rScale = (m.rsh * m.rcR)", pages_txt)
        self.assertIn("model acs_r_tnom25 resistor tnom=25", pages_txt)

    def test_19_v232_multicorner_auto_detection_and_native_snapshots(self):
        from backend.pdk_parasitic_db import (
            DEMO_CALIBRE_XRC_RCWORST_180NM,
            DEMO_CALIBRE_XRC_RULES_180NM,
            DEMO_IRCX_180NM,
            derive_db_at_corner,
            detect_file_beol_corner,
            invert_unified_db_from_spf,
            scan_pdk_parasitic_sources,
        )

        # Auto-detect corner from header & path without false hits on SVRF NOMINAL
        self.assertEqual(detect_file_beol_corner("rcworst/rules", DEMO_CALIBRE_XRC_RCWORST_180NM)[0], "RCMAX")
        self.assertEqual(detect_file_beol_corner("typical/rules", DEMO_CALIBRE_XRC_RULES_180NM)[0], "TYPICAL")
        self.assertEqual(detect_file_beol_corner("stack_cworst.itf", "")[0], "CMAX")
        self.assertEqual(detect_file_beol_corner("stack_rcbest.proc", "")[0], "RCMIN")
        self.assertIsNone(detect_file_beol_corner("rules", "PEX THICKNESS metal1 NOMINAL 0.530\n")[0])

        # Single rcworst file fed without corner arg -> stored natively as RCMAX (zero double-scaling!)
        r1 = scan_pdk_parasitic_sources(inline_files={"stack.ircx": DEMO_IRCX_180NM}, pdk_id="180nm")
        self.assertEqual(r1["corner"], "RCMAX")
        self.assertEqual(r1["native_corners"], ["RCMAX"])
        m1_raw = r1["db"]["beol_layers"]["M1"]["r_sq_ohm"]
        self.assertAlmostEqual(derive_db_at_corner(r1["db"], "RCMAX")["beol_layers"]["M1"]["r_sq_ohm"], m1_raw, places=4)

        # Dual-corner pair loaded simultaneously -> BOTH stored natively; missing CMAX derives from TYPICAL
        r2 = scan_pdk_parasitic_sources(
            inline_files={"typical/rules": DEMO_CALIBRE_XRC_RULES_180NM, "rcworst/rules": DEMO_CALIBRE_XRC_RCWORST_180NM},
            pdk_id="180nm",
        )
        self.assertEqual(r2["native_corners"], ["RCMAX", "TYPICAL"])
        self.assertEqual(derive_db_at_corner(r2["db"], "TYPICAL")["meta"]["corner_derivation"], "NATIVE_RULE_FILE")
        self.assertEqual(derive_db_at_corner(r2["db"], "RCMAX")["meta"]["corner_derivation"], "NATIVE_RULE_FILE")
        self.assertEqual(derive_db_at_corner(r2["db"], "CMAX")["meta"]["corner_derivation"], "DERIVED_FROM_TYPICAL")
        self.assertAlmostEqual(derive_db_at_corner(r2["db"], "RCMAX")["beol_layers"]["M1"]["r_sq_ohm"], 0.099, places=3)

        # SPF auto corner detection + mismatch warning
        spf_rcw = "* StarRC rcworst extraction\n*|NET N1 10f\nR1 N1 M1:D 4.0\nC1 N1 VSS 10f\n"
        inv_ok = invert_unified_db_from_spf(spf_rcw, pdk_id="180nm", corner=None, spf_filename="blk_rcworst.spf")
        self.assertEqual(inv_ok["corner"], "RCMAX")
        self.assertEqual(inv_ok["corner_mismatch_warning"], "")
        inv_warn = invert_unified_db_from_spf(spf_rcw, pdk_id="180nm", corner="TYPICAL", spf_filename="blk_rcworst.spf")
        self.assertIn("RCMAX", inv_warn["corner_mismatch_warning"])

    def test_20_v24_unified_physics_gbw_em_8zone_showcase(self):
        from backend.platform_assistant import answer_platform_question

        # 1. Run 6-case V2.4.0 showcase end-to-end
        r_sc = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "run_v24_showcase.py"), "--json"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r_sc.returncode, 0, r_sc.stderr)
        sc = json.loads(r_sc.stdout)
        self.assertEqual(sc["version"], "2.4.0")
        self.assertTrue(sc["case2_28nm_pushpull_ytree_and_towers"]["has_r_ytrunk_in_scs"])
        self.assertGreater(sc["case2_28nm_pushpull_ytree_and_towers"]["ytree_split_nets"][0]["dc_ir_saved_mv_per_branch"], 100.0)
        self.assertEqual(sc["case3_12nm_gbw_tau_advisor"]["low_rdrv_5ohm_cmos"]["best"]["scheme"], "ALL_DG")
        self.assertEqual(sc["case3_12nm_gbw_tau_advisor"]["mid_rdrv_28ohm_cmos"]["best"]["scheme"], "PM_DG_NM_SG")
        self.assertEqual(sc["case3_12nm_gbw_tau_advisor"]["high_rdrv_120ohm_cmos"]["best"]["scheme"], "ALL_SG")
        self.assertTrue(sc["case4_12nm_continuous_solver_audit"]["pass_continuity"])
        self.assertLess(sc["case4_12nm_continuous_solver_audit"]["boundary_132_134_rd_cont_pct"], 2.0)
        self.assertGreater(sc["case4_12nm_continuous_solver_audit"]["boundary_132_134_rd_disc_pct"], 10.0)
        self.assertEqual(sc["case5_12nm_em_irdrop_cap_tradeoff"]["m3_narrow_22ma"]["status"], "FAIL")
        self.assertEqual(sc["case5_12nm_em_irdrop_cap_tradeoff"]["top_metal_22ma"]["status"], "PASS")
        self.assertEqual(sc["case6_8zone_testkey_loo_4temp"]["coupon_zones"], 8)
        self.assertAlmostEqual(sc["case6_8zone_testkey_loo_4temp"]["m1_3width_ols_r2"], 1.0, places=3)
        self.assertTrue(sc["case6_8zone_testkey_loo_4temp"]["loo_verification_180nm"]["loo"]["anti_peek_verified"])

        # 2. Assistant understands V2.4.0 Y-tree / GBW advisor / continuous solver & routes to v2db
        ans = answer_platform_question(
            "V2.4.0 的推挽 Y 树分流、GBW 顾问和 continuous 连续优化器模式怎么用？",
            {}, {}, {"drifts": [], "gate_status": {"blocks": {}}, "briefing": {}},
        )
        self.assertIn("V24_UNIFIED_PHYSICS_ADVISOR", {h["code"] for h in ans["knowledge_hits"]})
        self.assertEqual((ans["proposed_actions"][0].get("params") or {}).get("presim_tab"), "v2db")

        # 3. Live HTTP server V2.4.0 endpoints
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="acs_v24_http_"))
        try:
            st_copy = tmp_dir / "state.json"
            shutil.copy2(ROOT / "data" / "v19_project_state.json", st_copy)
            srv = create_server("127.0.0.1", 0, state_path=st_copy, web_dir=ROOT / "web", servers_path=ROOT / "data" / "servers_config.json")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                c1, g1 = _http_json(base + "/api/pdk/v2/gbw_advise", method="POST", payload={"pdk_id": "12nm", "r_drv_ohm": 28})
                self.assertEqual(c1, 200)
                self.assertEqual(g1["best_candidate"]["scheme"], "PM_DG_NM_SG")
                c2, e1 = _http_json(base + "/api/pdk/v2/em_audit", method="POST", payload={"pdk_id": "12nm", "layer": "M3", "i_dc_ma": 22, "width_um": 0.88})
                self.assertEqual(c2, 200)
                self.assertEqual(e1["status"], "FAIL")
                c3, ct = _http_json(base + "/api/pdk/v2/continuity", method="POST", payload={"pdk_id": "12nm"})
                self.assertEqual(c3, 200)
                self.assertTrue(ct["pass_continuity"])
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_21_v25_barvia_dualtemp_nfin_vgload_purity(self):
        from backend.platform_assistant import answer_platform_question
        from backend.acs_mcp_server import handle_jsonrpc_message

        # 1. Run 8-case V2.5.0 showcase end-to-end
        r_sc = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "run_v25_showcase.py"), "--json"],
            capture_output=True, text=True, timeout=25,
        )
        self.assertEqual(r_sc.returncode, 0, r_sc.stderr)
        sc = json.loads(r_sc.stdout)
        self.assertEqual(sc["version"], "2.5.0")
        c7 = sc["case7_barvia_dualtemp_em_autobus_vgload"]
        self.assertGreater(c7["access_style_compare"]["bar_via_bw_gain_pct"], 5.0)
        self.assertEqual(c7["access_style_compare"]["bar_via_wrapper_lad_sd"], 0.93)
        self.assertGreater(c7["dual_temp_tcr_decoupling"]["beol_to_local_tcr_ratio"], 3.0)
        self.assertAlmostEqual(c7["dual_temp_tcr_decoupling"]["tc1_cap_measured"], 0.0, places=5)
        self.assertFalse(c7["closed_loop_em_auto_bus"]["at_4ma_k2"]["triggered"])
        self.assertTrue(c7["closed_loop_em_auto_bus"]["at_28ma_k2_discrete"]["triggered"])
        self.assertGreater(c7["vg_diff_load"]["hot_node_c_saved_pct"], 20.0)
        c8 = sc["case8_asymmetric_nfin_and_purity_guard"]
        self.assertEqual(c8["cmos_comp_best_nfin"], 4)
        self.assertEqual(c8["cml_nmos_best_nfin"], 6)
        self.assertTrue(c8["poison_legacy_guard"]["allowed_key_ok"])
        self.assertTrue(c8["poison_legacy_guard"]["stale_key_blocked"])

        # 2. Assistant knows V2.5.0 Bar-Via / Dual-Temp TCR / Multi-nfin / RLOAD_VG_DIFF
        ans = answer_platform_question(
            "V2.5.0 的 Bar-Via 竖直通孔条、双温 MOL TCR、多 nfin 扫参和 RLOAD_VG_DIFF 虚地负载怎么用？",
            {}, {}, {"drifts": [], "gate_status": {"blocks": {}}, "briefing": {}},
        )
        self.assertIn("V25_BARVIA_NFIN_DUALTEMP_TCR", {h["code"] for h in ans["knowledge_hits"]})
        self.assertEqual((ans["proposed_actions"][0].get("params") or {}).get("presim_tab"), "v2db")

        # 3. MCP V2.5.0 tool execution (12 tools preserved)
        r_mcp = handle_jsonrpc_message({
            "jsonrpc": "2.0", "id": 99, "method": "tools/call",
            "params": {
                "name": "acs_build_verify_predict_pdk_db",
                "arguments": {
                    "pdk_id": "12nm", "corner": "RCMAX", "temp_c": 110,
                    "layout_access_style": "VERTICAL_BAR_VIA", "sweep_nfin": True,
                    "run_gbw_advisor": True, "run_vg_load": True, "run_dual_temp_tcr": True,
                },
            },
        })
        payload = json.loads(r_mcp["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertGreater(payload["vg_diff_load"]["hot_node_c_saved_pct"], 20.0)
        self.assertGreater(payload["dual_temp_tcr"]["beol_to_local_tcr_ratio"], 3.0)

        # 4. Live HTTP V2.5.0 endpoints
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="acs_v25_http_"))
        try:
            st_copy = tmp_dir / "state.json"
            shutil.copy2(ROOT / "data" / "v19_project_state.json", st_copy)
            srv = create_server("127.0.0.1", 0, state_path=st_copy, web_dir=ROOT / "web", servers_path=ROOT / "data" / "servers_config.json")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                c1, vg = _http_json(base + "/api/pdk/v2/vg_load", method="POST", payload={"pdk_id": "12nm"})
                self.assertEqual(c1, 200)
                self.assertGreater(vg["hot_node_c_saved_pct"], 20.0)
                c2, tcr = _http_json(base + "/api/pdk/v2/dual_temp_tcr", method="POST", payload={"pdk_id": "12nm"})
                self.assertEqual(c2, 200)
                self.assertGreater(tcr["beol_to_local_tcr_ratio"], 3.0)
                c3, gnf = _http_json(base + "/api/pdk/v2/gbw_advise", method="POST", payload={"pdk_id": "12nm", "topology": "cml_nmos", "r_drv_ohm": 32, "layout_access_style": "VERTICAL_BAR_VIA", "sweep_nfin": True})
                self.assertEqual(c3, 200)
                self.assertEqual(gnf["best_candidate"]["nfin"], 6)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
