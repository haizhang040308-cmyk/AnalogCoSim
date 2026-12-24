#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
export_standalone_html.py — Export a zero-server, 100% interactive HiDPI offline
HTML snapshot of the AnalogCoSim visual review dashboard.
"""
import argparse
import json
import pathlib
import sys

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.auto_ind_gen_v4 import check_fullchip_coupling
from backend.bus_supervisor import ProjectBusClient, build_three_part_briefing, detect_state_drift
from backend.pdk_manager import NEW_PDK_INTAKE_CHECKLIST, PROFILES_DIR, list_pdk_profiles, load_pdk_profile
from backend.pdk_rules_engine import run_selectable_audit


def build_standalone_html(
    state_path: pathlib.Path,
    template_path: pathlib.Path,
    out_path: pathlib.Path,
    exclude_nda: bool = False,
) -> pathlib.Path:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    profiles_meta = list_pdk_profiles(PROFILES_DIR)
    if exclude_nda:
        profiles_meta = [p for p in profiles_meta if "nda_foundry_pdk" not in p["pdk_id"].lower()]
    full_profiles = {p["pdk_id"]: load_pdk_profile(p["pdk_id"], PROFILES_DIR) for p in profiles_meta}
    fallback_id = "tsmc28hpc_1p9m_template" if exclude_nda else "sky130_1p5m_open"
    active_id = state.get("active_pdk_id", fallback_id)
    if exclude_nda and "nda_foundry_pdk" in str(active_id).lower():
        active_id = fallback_id
    active_pdk = full_profiles.get(active_id) or next(iter(full_profiles.values()), {})
    state["active_pdk"] = active_pdk
    audit = run_selectable_audit(state, pdk_profile=active_pdk)
    couple = check_fullchip_coupling(state.get("inductors", []), min_ratio_od=2.5)
    bus = ProjectBusClient(local_bus_dir=state_path.parent / "project_bus_cache")
    bus_snap = bus.read_bus_snapshot()
    drifts = detect_state_drift(state, bus_snap)
    briefing = build_three_part_briefing(state, bus_snap, drifts=drifts)
    bundle = {
        "state": state,
        "audit": audit,
        "couple": couple,
        "supervisor": {
            "platform_name": "模拟芯片设计联合AI仿真平台",
            "bus": {k: bus_snap[k] for k in ("local_bus_dir", "remote_bus_dir", "files_present", "lock_warnings", "current_state_md", "locked_params", "window_locks_md", "changelog_md")},
            "gate_status": bus_snap["gate_status"],
            "role_contracts": bus_snap.get("role_contracts") or {},
            "drifts": drifts,
            "briefing": briefing,
            "watcher_running": False,
        },
        "pdks": {
            "active_pdk": active_pdk,
            "profiles": profiles_meta,
            "full_profiles": full_profiles,
            "intake_checklist": NEW_PDK_INTAKE_CHECKLIST,
        },
    }
    # Escape </script> safely to avoid closing the inline script tag
    safe_json = json.dumps(bundle, ensure_ascii=False).replace("</", "<\\/")
    inject = f"<script>window.__COLAYOUT_OFFLINE_BUNDLE__ = {safe_json};</script>"

    tpl = template_path.read_text(encoding="utf-8")
    marker = "<!-- __OFFLINE_BUNDLE_SLOT__ -->"
    if marker not in tpl:
        raise ValueError(f"Template missing offline bundle slot marker: {marker}")
    final_html = tpl.replace(marker, inject, 1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_html, encoding="utf-8")
    return out_path


def main():
    parser = argparse.ArgumentParser(description="Export AnalogCoSim standalone interactive HTML snapshot")
    parser.add_argument("--state", default=str(ROOT_DIR / "data" / "v19_project_state.json"))
    parser.add_argument("--template", default=str(ROOT_DIR / "web" / "index.html"))
    parser.add_argument("--out", default=str(ROOT_DIR / "AnalogCoSim_Dashboard_Snapshot.html"))
    args = parser.parse_args()
    out = build_standalone_html(pathlib.Path(args.state), pathlib.Path(args.template), pathlib.Path(args.out))
    print(f"[AnalogCoSim] Exported standalone interactive snapshot -> {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
