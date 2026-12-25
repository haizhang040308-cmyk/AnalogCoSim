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
        self.assertEqual(len(names), 9)
        self.assertIn("acs_parse_spf_and_ablate", names)
        self.assertIn("acs_predict_presim_parasitics", names)

        # Subprocess real stdio round-trip (NDJSON)
        reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "acs_selfcheck", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "acs_optimize_gsgsg_tcoil", "arguments": {"gsgsg_pitch_um": 100.0}}}),
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "acs_parse_gds_summary", "arguments": {"gds_path": str(CASE1_DIR / "wb_tia_fe_130nm.gds")}}}),
            json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "acs_check_safety_fence", "arguments": {"tool_name": "bash", "args": {"command": "rm -f layout.oa.cdslck"}}}}),
            json.dumps({"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "acs_predict_presim_parasitics", "arguments": {"net_name": "MID_P", "wire_len_um": 86.0, "neighbor_spacing_um": 0.45, "calibrate_spf_path": str(CASE1_DIR / "wb_tia_fe_130nm_rcmax.spf")}}}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "backend" / "acs_mcp_server.py")],
            input=reqs, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        resps = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(resps), 5)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
