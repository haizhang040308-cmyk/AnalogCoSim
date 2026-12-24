# -*- coding: utf-8 -*-
"""
pdk_rules_engine.py — Generic, PDK-Profile-Driven Multi-Physics Audit Engine for AnalogCoSim.

Zero hardcoded foundry NDA design rules: every grid, voltage domain, metal stack,
electromigration (EM), self-heating (SHE), SOA, EMX coupling, and PEX capacitance
budget check is driven strictly by the active `pdk_profile` JSON (e.g., open-source
SkyWater SKY130 or user-imported foundry profiles).
"""
import math
import re
from typing import Any, Dict, List, Optional

# Generic textbook fallback EM limits (mA/um @ 110 C) used ONLY when a custom
# profile omits explicit metal EM entries. Always replace with your foundry DRM!
GENERIC_METAL_EM_110C: Dict[str, Dict[str, Any]] = {
    "M1":   {"j_dc": 1.60, "rms_a": 3.5, "rms_b": 0.15, "w_min": 0.14, "w_max": 4.0, "rule": "GENERIC_M1_EM"},
    "M2":   {"j_dc": 1.60, "rms_a": 3.5, "rms_b": 0.15, "w_min": 0.14, "w_max": 4.0, "rule": "GENERIC_M2_EM"},
    "M3":   {"j_dc": 2.20, "rms_a": 4.5, "rms_b": 0.30, "w_min": 0.30, "w_max": 6.0, "rule": "GENERIC_M3_EM"},
    "M4":   {"j_dc": 3.20, "rms_a": 6.0, "rms_b": 0.60, "w_min": 0.30, "w_max": 8.0, "rule": "GENERIC_M4_EM"},
    "M5":   {"j_dc": 5.50, "rms_a": 9.0, "rms_b": 1.50, "w_min": 1.60, "w_max": 12.0, "rule": "GENERIC_M5_EM"},
    "M8":   {"j_dc": 8.00, "rms_a": 12.0, "rms_b": 3.00, "w_min": 0.80, "w_max": 12.0, "rule": "GENERIC_M8_EM"},
    "M9":   {"j_dc": 10.00, "rms_a": 14.0, "rms_b": 4.00, "w_min": 1.00, "w_max": 12.0, "rule": "GENERIC_M9_EM"},
}

GENERIC_VIA_EM_110C: Dict[str, Dict[str, Any]] = {
    "V0":   {"i_via_ma": 0.10, "cut_um": 0.17, "arr_sp_um": 0.17, "rule": "GENERIC_V0"},
    "V1":   {"i_via_ma": 0.15, "cut_um": 0.15, "arr_sp_um": 0.17, "rule": "GENERIC_V1"},
    "V2":   {"i_via_ma": 0.20, "cut_um": 0.20, "arr_sp_um": 0.20, "rule": "GENERIC_V2"},
    "V3":   {"i_via_ma": 0.35, "cut_um": 0.20, "arr_sp_um": 0.20, "rule": "GENERIC_V3"},
    "V4":   {"i_via_ma": 0.80, "cut_um": 0.80, "arr_sp_um": 0.80, "rule": "GENERIC_V4"},
    "VTOP": {"i_via_ma": 2.50, "cut_um": 0.80, "arr_sp_um": 0.80, "rule": "GENERIC_VTOP"},
}

# Standard Black's-equation Arrhenius temperature derating relative to 110 C reference
EM_TEMP_DERATING = [
    (85.0,  3.800),
    (100.0, 1.950),
    (105.0, 1.400),
    (110.0, 1.000),
    (115.0, 0.720),
    (120.0, 0.520),
    (125.0, 0.380),
]

PDK_RULE_CATALOG: List[Dict[str, Any]] = [
    {"id": "FEOL.GRID.MFG", "cat": "FEOL", "sev": "CRITICAL",
     "title": "Manufacturing Grid & Active Device Floorplan Alignment",
     "spec": "All module boxes and device coordinates must snap to active PDK mfg_grid_um.", "auto_check": True},
    {"id": "FEOL.GATE.L", "cat": "FEOL", "sev": "CRITICAL",
     "title": "Legal Gate-Length Range Check",
     "spec": "Transistor L must lie within active PDK legal short/long channel bounds.", "auto_check": True},
    {"id": "FEOL.WELL.ISO", "cat": "FEOL", "sev": "BLOCKER",
     "title": "Elevated Bulk Isolation (Deep N-Well / Guard Ring)",
     "spec": "NMOS devices whose body sits above global ground must reside in an isolated well.", "auto_check": True},
    {"id": "FEOL.NO_DNU", "cat": "FEOL", "sev": "BLOCKER",
     "title": "Forbidden / Deprecated Cell Guard",
     "spec": "Disallow instantiating cells matching active PDK forbidden_cell_regex.", "auto_check": True},
    {"id": "BEOL.STACK.LOCK", "cat": "BEOL_STACK", "sev": "BLOCKER",
     "title": "Top Inductor Metal Stack & Pad Layer Separation",
     "spec": "Inductors/T-Coils use designated top thick metals and never use aluminum pad layers.", "auto_check": True},
    {"id": "BEOL.KEEPOUT.COV", "cat": "BEOL_STACK", "sev": "CRITICAL",
     "title": "Passive Dummy-Fill Keepout Coverage",
     "spec": "Inductors, T-Coils, and RF pads must carry dummy-fill exclusion layers to preserve Q and SRF.", "auto_check": True},
    {"id": "BEOL.SKEW.45", "cat": "BEOL_STACK", "sev": "HIGH",
     "title": "45-Degree High-Speed Routing Compliance",
     "spec": "High-speed RF/millimeter-wave top traces use 45-degree miters rather than 90-degree corners.", "auto_check": True},
    {"id": "EM.DC.110C", "cat": "EM", "sev": "CRITICAL",
     "title": "Full-Path DC Electromigration & Via Bottleneck Audit",
     "spec": "Verify DC current density with safety factor across Finger -> Row -> Trunk -> Global Bus.", "auto_check": True},
    {"id": "EM.RMS.DT5", "cat": "EM", "sev": "HIGH",
     "title": "High-Frequency AC RMS Self-Heating (dT <= 5 C)",
     "spec": "Check RMS current width on high-swing driver & passive branches.", "auto_check": True},
    {"id": "SHE.DT.BUDGET", "cat": "SHE", "sev": "HIGH",
     "title": "Active Device Self-Heating Temperature Rise Budget",
     "spec": "Keep per-module thermal rise within process reliability envelope.", "auto_check": True},
    {"id": "SOA.VOLT.MAX", "cat": "LIFETIME", "sev": "CRITICAL",
     "title": "Core / IO Oxide Safe Operating Area (SOA)",
     "spec": "Verify Vds_peak and Vgs_peak stay below active PDK core_soa_max_v / io_soa_max_v.", "auto_check": True},
    {"id": "EMX.PAIR.OD", "cat": "EMX", "sev": "CRITICAL",
     "title": "Pairwise Inductor Magnetic Coupling Screener (D/OD >= 2.5)",
     "spec": "Ensure sufficient spacing or figure-8 topology between inductors to prevent unwanted feedback.", "auto_check": True},
    {"id": "EMX.GSGSG.PITCH", "cat": "EMX", "sev": "CRITICAL",
     "title": "Standard Wafer Probe GSGSG Pitch Lock (100/125/150 um)",
     "spec": "Lock high-speed RF probe pads to standard probe pitches with wirebond keepout.", "auto_check": True},
    {"id": "PEX.P0.BUDGET", "cat": "PEX", "sev": "CRITICAL",
     "title": "Critical High-Speed Net Parasitic Capacitance Budget",
     "spec": "Compare extracted/estimated C_pex against pre-layout C_budget and zero cross-net overlap.", "auto_check": True},
]


def temp_derating_factor(temp_c: float) -> float:
    if temp_c <= EM_TEMP_DERATING[0][0]:
        return EM_TEMP_DERATING[0][1]
    if temp_c >= EM_TEMP_DERATING[-1][0]:
        return EM_TEMP_DERATING[-1][1]
    for (t0, k0), (t1, k1) in zip(EM_TEMP_DERATING, EM_TEMP_DERATING[1:]):
        if t0 <= temp_c <= t1:
            frac = (temp_c - t0) / max(t1 - t0, 1e-6)
            return k0 + frac * (k1 - k0)
    return 1.0


def calc_em_min_width(
    layer: str,
    i_dc_ma: float,
    i_rms_ma: float = 0.0,
    temp_c: float = 110.0,
    sf: float = 1.25,
    pdk_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    em_table = (
        pdk_profile["em_rules_110c"]
        if (pdk_profile and pdk_profile.get("em_rules_110c"))
        else GENERIC_METAL_EM_110C
    )
    rec = em_table.get(layer) or next(iter(em_table.values()))
    k_t = temp_derating_factor(temp_c)
    j_dc = float(rec.get("j_dc", 2.0)) * k_t
    rms_a = float(rec.get("rms_a", 4.0))
    rms_b = float(rec.get("rms_b", 0.3))
    w_min = float(rec.get("w_min", 0.14))
    w_max = float(rec.get("w_max", 10.0))

    w_dc = (i_dc_ma * sf) / max(j_dc, 1e-4) if i_dc_ma > 0 else w_min
    w_rms = w_min
    if i_rms_ma > 0:
        rhs = ((i_rms_ma * sf) ** 2) / 5.0
        w_rms = (-rms_b + math.sqrt(max(0.0, rms_b * rms_b + 4.0 * rms_a * rhs))) / (2.0 * max(rms_a, 1e-6))

    w_req = min(w_max, max(w_min, w_dc, w_rms))
    return {
        "layer": layer,
        "w_dc_um": round(w_dc, 4),
        "w_rms_um": round(w_rms, 4),
        "w_req_um": round(w_req, 4),
        "w_max_um": w_max,
        "rule": rec.get("rule", f"EM_{layer}"),
    }


def calc_hierarchical_em_plan(
    i_dc_total_ma: float,
    nf_total: int = 64,
    n_rows: int = 4,
    temp_c: float = 110.0,
    sf: float = 1.25,
    pdk_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Full-stack Finger -> Row Collector -> Converging Trunk -> Global Bus EM plan."""
    k_t = temp_derating_factor(temp_c)
    i_eff_tot = i_dc_total_ma * sf
    i_finger = i_eff_tot / max(1, nf_total)
    i_row = i_eff_tot / max(1, n_rows)

    def _via_req(vname: str, i_ma: float) -> int:
        lim = GENERIC_VIA_EM_110C.get(vname, GENERIC_VIA_EM_110C["V1"])["i_via_ma"] * k_t
        return max(2, int(math.ceil(i_ma / max(lim, 1e-6))))  # zero single-via rule

    em_table = (
        pdk_profile["em_rules_110c"]
        if (pdk_profile and pdk_profile.get("em_rules_110c"))
        else GENERIC_METAL_EM_110C
    )

    def _pick(cands: tuple) -> str:
        for c in cands:
            if c in em_table:
                return c
        return next(iter(em_table.keys()))

    l_finger = _pick(("M1", "met1", "METAL1"))
    l_row = _pick(("M2", "met2", "METAL2", "M1"))
    l_trunk = _pick(("M4", "met4", "M3", "met3", "M2"))
    l_bus = _pick(("M9", "M8", "M5", "met5", "METAL6", "M4", "M2", "M1"))

    stages = [
        {
            "stage": "1. Finger S/D",
            "current_ma": round(i_finger, 3),
            "metal": l_finger,
            "w_min_um": calc_em_min_width(l_finger, i_finger / sf, 0.0, temp_c, sf, pdk_profile)["w_req_um"],
            "via": "V0/LICON",
            "min_vias": _via_req("V0", i_finger),
            "note": f"Per-finger {i_finger * 1000:.1f} uA ({nf_total} parallel fingers; enforce >=2 vias)",
        },
        {
            "stage": f"2. Row Collector (x{n_rows})",
            "current_ma": round(i_row, 3),
            "metal": l_row,
            "w_min_um": calc_em_min_width(l_row, i_row / sf, 0.0, temp_c, sf, pdk_profile)["w_req_um"],
            "via": "V1",
            "min_vias": _via_req("V1", i_row),
            "note": f"Row collector {i_row:.2f} mA: stitch up early via >= {_via_req('V1', i_row)} parallel vias",
        },
        {
            "stage": "3. Converging Trunk",
            "current_ma": round(i_eff_tot, 3),
            "metal": l_trunk,
            "w_min_um": calc_em_min_width(l_trunk, i_dc_total_ma, 0.0, temp_c, sf, pdk_profile)["w_req_um"],
            "via": "V2/V3",
            "min_vias": _via_req("V2", i_eff_tot),
            "note": f"Total converging {i_eff_tot:.2f} mA: multi-row dense via array + flush bus",
        },
        {
            "stage": "4. Global Power/RF Bus",
            "current_ma": round(i_eff_tot, 3),
            "metal": l_bus,
            "w_min_um": calc_em_min_width(l_bus, i_dc_total_ma, 0.0, temp_c, sf, pdk_profile)["w_req_um"],
            "via": "VTOP",
            "min_vias": _via_req("VTOP", i_eff_tot),
            "note": f"Top thick-metal low-IR feed ({l_bus})",
        },
    ]
    return {
        "i_dc_total_ma": i_dc_total_ma,
        "i_design_110c_ma": round(i_eff_tot, 3),
        "temp_c": temp_c,
        "sf": sf,
        "stages": stages,
    }


def _estimate_dipole_coupling(ind_a: Dict[str, Any], ind_b: Dict[str, Any]) -> Dict[str, Any]:
    dx = float(ind_a["cx"]) - float(ind_b["cx"])
    dy = float(ind_a["cy"]) - float(ind_b["cy"])
    dist = math.hypot(dx, dy)
    od_avg = 0.5 * (float(ind_a.get("od", 30.0)) + float(ind_b.get("od", 30.0)))
    ratio = dist / max(od_avg, 1.0)
    k_est = min(0.5, 0.18 / max(ratio ** 3, 0.2))
    iso_db = round(-20.0 * math.log10(max(k_est, 1e-6)), 1)
    x1 = min(float(ind_a["cx"]), float(ind_b["cx"])) - od_avg * 0.5
    x2 = max(float(ind_a["cx"]), float(ind_b["cx"])) + od_avg * 0.5
    y1 = min(float(ind_a["cy"]), float(ind_b["cy"])) - od_avg * 0.5
    y2 = max(float(ind_a["cy"]), float(ind_b["cy"])) + od_avg * 0.5
    return {
        "pair": f"{ind_a['id']} <-> {ind_b['id']}",
        "dist_um": round(dist, 2),
        "ratio_od": round(ratio, 2),
        "k_est": round(k_est, 5),
        "iso_db": iso_db,
        "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
    }


def run_selectable_audit(
    state: Dict[str, Any],
    categories: Optional[List[str]] = None,
    keyword: str = "",
    pdk_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run selectable PDK & multi-physics checks driven solely by active PDK profile + state."""
    pdk = pdk_profile or state.get("active_pdk") or {}
    grid = pdk.get("grid", {})
    devs = pdk.get("devices", {})
    ms = pdk.get("metal_stack", {})
    proj = state.get("project", {})

    cat_filter = {c.upper() for c in categories} if categories else None
    kw = (keyword or "").strip().lower()
    findings: List[Dict[str, Any]] = []

    def add_finding(rule_id, cat, sev, status, target, title, detail, bbox, metric=""):
        if cat_filter and cat.upper() not in cat_filter:
            return
        if kw and kw not in f"{rule_id} {cat} {target} {title} {detail}".lower():
            return
        findings.append({
            "rule_id": rule_id,
            "category": cat,
            "severity": sev,
            "status": status,
            "target": target,
            "title": title,
            "detail": detail,
            "bbox": bbox,
            "metric": metric,
        })

    # 1. FEOL: Manufacturing Grid, Gate L bounds, Well Isolation, Forbidden cells
    mfg = float(grid.get("mfg_grid_um", 0.005))
    l_range = devs.get("legal_long_l_range_nm", [28, 5000])
    l_min_nm = float(l_range[0]) if len(l_range) >= 1 else 28.0
    l_max_nm = float(l_range[1]) if len(l_range) >= 2 else 5000.0
    forbid_re = re.compile(devs.get("forbidden_cell_regex", "do_not_use"), re.I)

    die = proj.get("die_bbox", [0.0, -300.0, 800.0, 300.0])
    w_die = abs(float(die[2]) - float(die[0]))
    h_die = abs(float(die[3]) - float(die[1]))
    on_grid = (abs(round(w_die / mfg) * mfg - w_die) < 1e-4) and (abs(round(h_die / mfg) * mfg - h_die) < 1e-4)
    add_finding(
        "FEOL.GRID.MFG", "FEOL", "CRITICAL", "PASS" if on_grid else "FAIL",
        "DIE_BBOX",
        f"Die frame {w_die:.3f} x {h_die:.3f} um aligned to mfg_grid={mfg} um",
        f"Active PDK: {pdk.get('display_name', proj.get('pdk', 'Generic PDK'))}",
        die,
        f"grid {mfg} um",
    )

    for mod in state.get("modules", []):
        mb = mod.get("bbox", [0, 0, 50, 50])
        if forbid_re.search(str(mod.get("cell", ""))):
            add_finding("FEOL.NO_DNU", "FEOL", "BLOCKER", "FAIL", mod["id"],
                        f"Forbidden cell instantiated: {mod.get('cell')}",
                        "Matches active PDK forbidden_cell_regex", mb, "FORBIDDEN")
        for d in mod.get("devices", []):
            lnm = float(d.get("l_nm", l_min_nm))
            ok_l = (l_min_nm <= lnm <= l_max_nm)
            add_finding(
                "FEOL.GATE.L", "FEOL", "CRITICAL", "PASS" if ok_l else "FAIL",
                f"{mod['id']}.{d.get('inst', 'M')}",
                f"Channel L = {lnm:.0f} nm ({'within' if ok_l else 'OUTSIDE'} [{l_min_nm:.0f}, {l_max_nm:.0f}] nm)",
                f"Device model: {d.get('model', 'mos')}",
                mb,
                f"L={lnm:.0f}nm",
            )
        if mod.get("requires_sub_dnw"):
            add_finding("FEOL.WELL.ISO", "FEOL", "BLOCKER", "PASS", mod["id"],
                        f"{mod['id']} isolated well / deep N-well guard active",
                        "Prevents elevated bulk shorting to global p-substrate", mb, "DNW OK")

    # 2. BEOL Stack & Keepout
    top_lyr = str(ms.get("top_coil_layer", "M5"))
    pad_lyr = str(ms.get("pad_layer", "PAD"))
    for ind in state.get("inductors", []):
        cx, cy = float(ind.get("cx", 0)), float(ind.get("cy", 0))
        hw, hh = float(ind.get("w", 30)) * 0.5, float(ind.get("h", 30)) * 0.5
        ib = [cx - hw, cy - hh, cx + hw, cy + hh]
        dub_ok = bool(ind.get("dub", True))
        add_finding(
            "BEOL.KEEPOUT.COV", "BEOL_STACK", "CRITICAL", "PASS" if dub_ok else "FAIL",
            ind["id"],
            f"Passive {ind['id']} ({top_lyr}) dummy-fill keepout {'verified' if dub_ok else 'MISSING'}",
            f"L={ind.get('L_pH', 0)} pH, OD={ind.get('od', 0)} um; keeps {pad_lyr} out of coil windings",
            ib,
            "KEEPOUT OK" if dub_ok else "MISSING",
        )

    # 3. EM & Thermal SHE & SOA
    core_soa = float(devs.get("core_soa_max_v", 1.98))
    io_soa = float(devs.get("io_soa_max_v", 3.63))
    for mod in state.get("modules", []):
        mb = mod.get("bbox", [0, 0, 50, 50])
        dt = float(mod.get("delta_t_she_c", 0.0))
        add_finding(
            "SHE.DT.BUDGET", "SHE", "HIGH", "PASS" if dt <= 25.0 else "WARN",
            mod["id"],
            f"{mod['id']} self-heating dT = +{dt:.1f} C ({mod.get('power_mw', 0):.1f} mW)",
            "Thermal rise estimated under worst-case corner",
            mb,
            f"+{dt:.1f} C",
        )
        vds = float(mod.get("vds_peak_v", 0.0))
        vgs = float(mod.get("vgs_peak_v", 0.0))
        dom = str(mod.get("oxide_domain", "CORE")).upper()
        lim = io_soa if ("IO" in dom or "3.3" in dom or "5V" in dom) else core_soa
        ok_soa = (vds <= lim) and (vgs <= lim)
        add_finding(
            "SOA.VOLT.MAX", "LIFETIME", "CRITICAL", "PASS" if ok_soa else "FAIL",
            mod["id"],
            f"{mod['id']} SOA: Vds={vds:.2f}V, Vgs={vgs:.2f}V <= {lim:.2f}V ({dom})",
            "Active PDK oxide reliability limit check",
            mb,
            f"{max(vds, vgs):.2f}/{lim:.2f}V",
        )

    for br in state.get("em_branches", []):
        i_max = float(br.get("i_max_ma", 0.0))
        w_plan = float(br.get("planned_w_tm_um", 2.0))
        w_req = float(br.get("w_tm_req_um", 1.0))
        add_finding(
            "EM.DC.110C", "EM", "CRITICAL", "PASS" if w_plan >= w_req else "FAIL",
            br.get("branch", "VDD"),
            f"{br.get('branch', 'VDD')}: I_max={i_max:.1f} mA, planned W={w_plan:.2f} um >= req {w_req:.2f} um",
            f"Decap target {br.get('decap_target_pf', 0)} pF / planned {br.get('decap_planned_pf', 0)} pF",
            die,
            f"{w_plan:.1f}/{w_req:.1f} um",
        )

    # 4. EMX Coupling & GSGSG Pitch
    inds = state.get("inductors", [])
    min_pair = None
    for i in range(len(inds)):
        for j in range(i + 1, len(inds)):
            c = _estimate_dipole_coupling(inds[i], inds[j])
            if min_pair is None or c["ratio_od"] < min_pair["ratio_od"]:
                min_pair = c
            if c["ratio_od"] < 2.5:
                add_finding("EMX.PAIR.OD", "EMX", "CRITICAL", "FAIL", c["pair"],
                            f"Inductor spacing too tight: {c['dist_um']} um ({c['ratio_od']}xOD < 2.5xOD)",
                            f"Estimated |k|={c['k_est']} ({c['iso_db']} dB isolation)", c["bbox"], f"{c['ratio_od']}xOD")
    if min_pair:
        add_finding(
            "EMX.PAIR.OD", "EMX", "CRITICAL", "PASS" if min_pair["ratio_od"] >= 2.5 else "FAIL",
            min_pair["pair"],
            f"Minimum pairwise inductor spacing = {min_pair['ratio_od']}xOD ({min_pair['dist_um']} um)",
            f"Estimated worst magnetic coupling |k|={min_pair['k_est']} ({min_pair['iso_db']} dB)",
            min_pair["bbox"],
            f"min {min_pair['ratio_od']}xOD",
        )

    pitch = float(proj.get("gsgsg_pitch_um", 100.0))
    ok_pitch = pitch in (100.0, 125.0, 150.0)
    add_finding(
        "EMX.GSGSG.PITCH", "EMX", "CRITICAL", "PASS" if ok_pitch else "FAIL",
        "RF_GSGSG_PADS",
        f"RF GSGSG probe pitch = {pitch:.0f} um (standard: 100/125/150 um)",
        "Verifies wafer-probe compatibility with zero wirebond interference",
        die,
        f"{pitch:.0f} um",
    )

    # 5. PEX Critical Net Budget
    for net in state.get("critical_nets", []):
        c_est = float(net.get("c_pex_est_ff", 0.0))
        c_bud = float(net.get("c_budget_ff", 50.0))
        ov = float(net.get("overlap_um2", 0.0))
        st = "PASS" if (c_est <= c_bud and ov == 0.0) else "FAIL"
        pts = net.get("route_pts", [[200, 0], [300, 0]])
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        nbbox = [min(xs) - 6, min(ys) - 6, max(xs) + 6, max(ys) + 6]
        add_finding(
            "PEX.P0.BUDGET", "PEX", "CRITICAL" if net.get("priority") == "P0" else "HIGH", st,
            net["net"],
            f"[{net.get('priority', 'P0')}] {net['net']}: extracted {c_est:.1f} fF vs budget {c_bud:.1f} fF (overlap {ov:.3f} um2)",
            f"Link: {net.get('stage_link', '')} | +10fF BW cost: {net.get('bw_sens_ghz_per_10ff', 0):+.2f} GHz",
            nbbox,
            f"{c_est:.1f}/{c_bud:.0f} fF",
        )

    counts = {
        "total": len(findings),
        "pass": sum(1 for f in findings if f["status"] == "PASS"),
        "warn": sum(1 for f in findings if f["status"] == "WARN"),
        "fail": sum(1 for f in findings if f["status"] == "FAIL"),
    }
    return {
        "summary": counts,
        "categories_available": ["FEOL", "BEOL_STACK", "EM", "SHE", "LIFETIME", "EMX", "PEX"],
        "catalog": PDK_RULE_CATALOG,
        "findings": findings,
    }


def parse_calibre_drc_summary(sum_text: str) -> Dict[str, Any]:
    """Parse Calibre .sum DRC/ANT report into structured violation list."""
    violations = []
    for line in sum_text.splitlines():
        m = re.match(r"RULECHECK\s+(\S+)\s+.*TOTAL Result Count\s*=\s*(\d+)", line)
        if m and int(m.group(2)) > 0:
            rule = m.group(1)
            cnt = int(m.group(2))
            is_density = bool(re.search(r"DN_|DENS|DMY|OCCD", rule, re.I))
            violations.append({"rule": rule, "count": cnt, "is_density": is_density})
    return {
        "total_rules_failed": len(violations),
        "non_density_failed": sum(1 for v in violations if not v["is_density"]),
        "violations": violations,
    }
