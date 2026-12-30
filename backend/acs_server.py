#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
acs_server.py — AnalogCoSim (模拟芯片设计联合AI仿真平台) Local-First Server
================================================================================
Inspired by zyc649/CoLayout (local-first workspace + scoped Agent API + Virtuoso
bridge), upgraded for Multi-PDK RF/Analog high-speed analog/RF tapeout:
  - AI Agent directly proposes/draws layouts via Scoped Agent API (/api/agent/*)
    ONLY on modules where the human explicitly granted ROUTE_ONLY or FULL_EDIT.
  - Human inspects visual geometry diff + Before/After RCC/DRC/LVS on a HiDPI
    2D CAD canvas and clicks Approve or Reject (with plain-Chinese feedback).
  - Real-time selectable PDK & Multi-Physics Scanner (FEOL/Top-Coil/EM/SHE/SOA/EMX/PEX).
  - Embedded All-RCC (R + C_gnd + C_cpl) Visual X-Ray overlay (Top-N / All / Selected)
    with live StarRC .spf projection onto the layout canvas.
  - GSGSG-aware T-Coil v4.0 optimizer + 16-inductor EMX coupling screener.

Zero third-party dependencies (100% Python 3 stdlib). Safe loopback binding by default.
================================================================================
"""
import argparse
import datetime
import json
import mimetypes
import os
import pathlib
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.auto_ind_gen_v4 import (
    check_fullchip_coupling,
    optimize_gsgsg_tcoil,
    validate_ident,
)
from backend.pdk_manager import (
    NEW_PDK_INTAKE_CHECKLIST,
    PROFILES_DIR,
    auto_extract_pdk_from_text,
    auto_import_server_pdk,
    list_pdk_profiles,
    load_pdk_profile,
    save_pdk_profile,
    scan_server_for_pdks,
)
from backend.pdk_rules_engine import (
    parse_calibre_drc_summary,
    run_selectable_audit,
)
from backend.pdk_parasitic_db import (
    DEMO_ASSURA_P2LVS_180NM,
    DEMO_ASSURA_PROCFILE_180NM,
    DEMO_CALIBRE_XRC_RCWORST_180NM,
    DEMO_CALIBRE_XRC_RULES_180NM,
    DEMO_EMX_PROC_180NM,
    DEMO_IRCX_180NM,
    DEMO_ITF_180NM,
    DEMO_SPECTRE_DIFF_AMP_28NM,
    DEMO_SPECTRE_FINFET_INV_TIA_12NM,
    DEMO_SPICE_CURRENT_REUSE_180NM,
    DEMO_VERIFY_GEOMETRIES_180NM,
    audit_continuity_and_zero_branch,
    audit_em_and_irdrop_110c,
    build_default_unified_db,
    calibrate_dual_temp_tcr_from_spfs,
    derive_db_at_corner,
    eval_multitower_vbus_r,
    eval_vg_diff_load_parasitics,
    generate_orthogonal_testkey_coupon,
    invert_unified_db_from_spf,
    normalize_beol_corner,
    predict_circuit_from_unified_db,
    recommend_gbw_optimal_geometry,
    scan_pdk_parasitic_sources,
    synthesize_demo_testkey_spf,
    synthesize_demo_verify_spf,
    verify_parasitic_db_accuracy,
)
from backend.pex_emx_co_inspector import (
    cross_probe,
    generate_ablation_spf,
    parse_dspf_rcc_spatial,
    parse_touchstone_file,
    query_rcc_overlay,
)
from backend.remote_connector import (
    DeterministicJobRunner,
    bootstrap_remote_worker,
    browse_remote_files,
    build_key_setup_hint,
    discover_local_ssh_config,
    pull_remote_text_file,
    test_server_connection,
    validate_server_record,
)
from backend.signoff_manager import (
    auto_discover_signoff_decks,
    fetch_gds_from_server,
    get_cached_spf_text,
    inspect_selected_signoff_files,
    list_signoff_cells,
    load_signoff_cdl_schematic,
    load_signoff_cell_bundle,
    organize_signoff_files,
    parse_gds_bytes_to_colayout_state,
    save_signoff_manifest_approval,
    scan_signoff_candidates,
)
from backend.supervisor_dispatcher import SupervisorManager
from backend.platform_assistant import answer_platform_question, execute_assistant_actions
from backend.presim_parasitic_predictor import (
    auto_tighten_floorplan_state,
    calibrate_pdk_basis_from_spf,
    calibrate_predictor_from_spf,
    generate_pex_surrogate_netlist,
    predict_node_parasitics,
    predict_unseen_circuit_from_basis,
    synthesize_compact_surrogate_from_spf,
)
from backend.virtuoso_lib_browser import (
    browse_workdir_dirs,
    convert_oa_snapshot_to_colayout_state,
    list_cells_in_library,
    list_libraries,
    list_views_in_cell,
    load_oa_design_readonly,
)
from backend.auto_sync_watcher import AutoSyncWatcher

STATE_LOCK = threading.RLock()
MAX_BODY_BYTES = 24 * 1024 * 1024  # 24 MB limit for .gds / .spf / .sum upload
VALID_PERMISSIONS = {"LOCKED", "READ_ONLY", "ROUTE_ONLY", "FULL_EDIT"}
VALID_STATUSES = {
    "FLOORPLAN_LOCKED",
    "AI_DRAWING",
    "PENDING_HUMAN_REVIEW",
    "DRC_LVS_CLEAN",
    "PEX_SIGNED_OFF",
}
VALID_PROPOSAL_ACTIONS = {"APPROVE", "REJECT"}


class ProjectStore:
    """Thread-safe, atomic JSON state manager for AnalogCoSim."""

    def __init__(self, state_path: pathlib.Path, sparam_dir: Optional[pathlib.Path] = None,
                 profiles_dir: pathlib.Path = PROFILES_DIR,
                 servers_path: Optional[pathlib.Path] = None,
                 browse_root: Optional[pathlib.Path] = None):
        self.state_path = state_path.resolve()
        self.sparam_dir = sparam_dir.resolve() if sparam_dir else None
        self.profiles_dir = profiles_dir.resolve()
        self.servers_path = (servers_path or (self.state_path.parent / "servers_config.json")).resolve()
        # Confined root directory for server-local simulation file browser (defaults to user home)
        self.browse_root = (browse_root or pathlib.Path.home()).resolve()
        self._state: Dict[str, Any] = {}
        self._base_state: Dict[str, Any] = {}
        self._servers_cfg: Dict[str, Any] = {}
        self._undo_stack: List[Tuple[str, Dict[str, Any]]] = []
        self._redo_stack: List[Tuple[str, Dict[str, Any]]] = []
        self.job_runner = DeterministicJobRunner()
        self.supervisor = SupervisorManager(
            get_state_fn=self.get_snapshot,
            get_active_server_fn=lambda: self.get_servers_info()["active_server"],
            on_task_created_fn=lambda target, source, inst: self.create_agent_task({
                "target": target,
                "source": source,
                "instruction": inst,
            }),
            bus_dir=self.state_path.parent / "project_bus_cache",
        )
        self.reload()
        self.auto_sync = AutoSyncWatcher(self, interval_s=90)

    def reload(self) -> None:
        with STATE_LOCK:
            raw = self.state_path.read_text(encoding="utf-8")
            self._state = json.loads(raw)
            self._state.setdefault("active_pdk_id", "130nm")
            self._state.setdefault("agent_proposals", [])
            self._state.setdefault("agent_tasks", [])
            self._state.setdefault("rcc_nodes", [])
            self._state.setdefault("rcc_couplings", [])
            self._state.setdefault("review_log", [])
            self._base_state = json.loads(json.dumps(self._state))
            if self.servers_path.is_file():
                self._servers_cfg = json.loads(self.servers_path.read_text(encoding="utf-8"))
            else:
                self._servers_cfg = {
                    "active_server_id": "local_only",
                    "operation_mode": "AI_COLLAB",
                    "servers": [{
                        "id": "local_only", "name": "💻 纯本地模式（不连服务器）",
                        "mode": "LOCAL", "ssh_alias": "", "host": "127.0.0.1", "port": 22,
                        "user": "", "work_dir": "", "sparam_dir": "", "oa_lib": "", "default_pdk": "", "notes": "",
                    }],
                }

    def _atomic_save_servers(self) -> None:
        parent = self.servers_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".srv_", suffix=".tmp", dir=str(parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._servers_cfg, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self.servers_path)
        except Exception:
            if os.path.exists(tmp_name):
                try: os.unlink(tmp_name)
                except OSError: pass
            raise

    def get_servers_info(self) -> Dict[str, Any]:
        with STATE_LOCK:
            act_id = self._servers_cfg.get("active_server_id", "local_only")
            srvs = self._servers_cfg.get("servers", [])
            act = next((s for s in srvs if s["id"] == act_id), srvs[0] if srvs else {"id": "local_only", "mode": "LOCAL"})
            return {
                "active_server_id": act["id"],
                "active_server": act,
                "operation_mode": self._servers_cfg.get("operation_mode", "AI_COLLAB"),
                "servers": srvs,
                "ssh_config_discovered": discover_local_ssh_config(),
            }

    def select_server(self, server_id: str) -> Dict[str, Any]:
        with STATE_LOCK:
            srvs = self._servers_cfg.get("servers", [])
            target = next((s for s in srvs if s["id"] == server_id), None)
            if not target:
                raise KeyError(f"Server not found: {server_id}")
            self._servers_cfg["active_server_id"] = target["id"]
            self._atomic_save_servers()
            # Auto-switch PDK if the server specifies a default_pdk that exists
            dpdk = target.get("default_pdk", "")
            if dpdk:
                try:
                    self.select_pdk(dpdk)
                except Exception:
                    pass
            return {"ok": True, "active_server": target, "servers_info": self.get_servers_info()}

    def save_server(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with STATE_LOCK:
            rec = validate_server_record(payload)
            srvs = self._servers_cfg.setdefault("servers", [])
            srvs = [s for s in srvs if s["id"] != rec["id"]]
            srvs.append(rec)
            self._servers_cfg["servers"] = srvs
            self._servers_cfg["active_server_id"] = rec["id"]
            self._atomic_save_servers()
            return {"ok": True, "server": rec, "key_hint": build_key_setup_hint(rec), "servers_info": self.get_servers_info()}

    def delete_server(self, server_id: str) -> Dict[str, Any]:
        with STATE_LOCK:
            if server_id == "local_only":
                raise ValueError("Cannot delete built-in local_only profile")
            srvs = self._servers_cfg.get("servers", [])
            self._servers_cfg["servers"] = [s for s in srvs if s["id"] != server_id]
            if self._servers_cfg.get("active_server_id") == server_id:
                self._servers_cfg["active_server_id"] = "local_only"
            self._atomic_save_servers()
            return {"ok": True, "servers_info": self.get_servers_info()}

    def set_operation_mode(self, mode: str) -> Dict[str, Any]:
        with STATE_LOCK:
            m = str(mode or "").upper()
            if m not in ("AI_COLLAB", "NO_AI_AUTO"):
                raise ValueError("operation_mode must be AI_COLLAB or NO_AI_AUTO")
            self._servers_cfg["operation_mode"] = m
            self._atomic_save_servers()
            return {"ok": True, "operation_mode": m}

    def set_active_workdir(self, new_wd: str) -> Dict[str, Any]:
        """Update active server's work_dir cleanly (for switching project directories & cds.lib)."""
        with STATE_LOCK:
            act_id = self._servers_cfg.get("active_server_id", "local_only")
            srvs = self._servers_cfg.get("servers", [])
            act = next((s for s in srvs if s["id"] == act_id), None)
            if not act:
                raise KeyError("Active server not found")
            wd = str(new_wd or "").strip()
            if act.get("mode") == "SSH":
                if not wd.startswith("/") or ".." in wd:
                    raise ValueError("SSH work_dir must be a clean absolute Unix path (e.g. /home/user/proj)")
            act["work_dir"] = wd
            self._atomic_save_servers()
            return {"ok": True, "work_dir": wd, "servers_info": self.get_servers_info()}

    def _push_undo(self, label: str) -> None:
        """Save a deep snapshot before mutating state so Ctrl+Z can revert cleanly (up to 30 steps)."""
        self._undo_stack.append((label[:80], json.loads(json.dumps(self._state))))
        if len(self._undo_stack) > 30:
            self._undo_stack = self._undo_stack[-30:]
        self._redo_stack.clear()

    def get_history_info(self) -> Dict[str, Any]:
        with STATE_LOCK:
            return {
                "can_undo": len(self._undo_stack) > 0,
                "can_redo": len(self._redo_stack) > 0,
                "undo_count": len(self._undo_stack),
                "redo_count": len(self._redo_stack),
                "last_undo_label": self._undo_stack[-1][0] if self._undo_stack else "",
                "last_redo_label": self._redo_stack[-1][0] if self._redo_stack else "",
            }

    def undo(self) -> Dict[str, Any]:
        with STATE_LOCK:
            if not self._undo_stack:
                return {"ok": False, "message": "当前没有可撤销的操作", "history": self.get_history_info()}
            label, prev_state = self._undo_stack.pop()
            self._redo_stack.append((label, json.loads(json.dumps(self._state))))
            self._state = prev_state
            self._atomic_save()
            return {"ok": True, "undone_action": label, "history": self.get_history_info(), "progress": self.compute_progress()}

    def redo(self) -> Dict[str, Any]:
        with STATE_LOCK:
            if not self._redo_stack:
                return {"ok": False, "message": "当前没有可重做的操作", "history": self.get_history_info()}
            label, next_state = self._redo_stack.pop()
            self._undo_stack.append((label, json.loads(json.dumps(self._state))))
            self._state = next_state
            self._atomic_save()
            return {"ok": True, "redone_action": label, "history": self.get_history_info(), "progress": self.compute_progress()}

    def set_live_oa_design(self, oa_state: Dict[str, Any]) -> Dict[str, Any]:
        """Switch active in-memory canvas state to a read-only Virtuoso OA design (without overwriting V19 JSON on disk)."""
        with STATE_LOCK:
            self._push_undo(f"加载 OA 单元 {oa_state.get('project', {}).get('top_core', '')}")
            self._state = oa_state
            return {"ok": True, "project": oa_state["project"], "oa_audit": oa_state.get("oa_audit_summary", {})}

    def restore_base_project(self) -> Dict[str, Any]:
        """Switch back from an inspected OA cell to the main project state."""
        with STATE_LOCK:
            self._push_undo("切回主工程")
            self._state = json.loads(json.dumps(self._base_state))
            return {"ok": True, "project": self._state["project"]}

    def sync_floorplan_from_oa_bboxes(
        self,
        lib: str,
        cell_bboxes: Dict[str, List[float]],
        oa_layouts: Dict[str, float],
    ) -> bool:
        """Auto-update Top-Level Floorplan module dimensions/status from real OA layout bboxes."""
        changed = False
        with STATE_LOCK:
            mods = self._base_state.get("modules") or []
            for m in mods:
                cn = str(m.get("cell") or m.get("id") or "").strip()
                if cn not in cell_bboxes:
                    continue
                bb = cell_bboxes[cn]
                w = round(abs(bb[2] - bb[0]), 2)
                h = round(abs(bb[3] - bb[1]), 2)
                area = round(w * h, 1)
                if w < 1.0 or h < 1.0:
                    continue
                # Preserve floorplan anchor (right-aligned for P on West, left-aligned for N on East)
                cur_bb = m.get("bbox")
                if isinstance(cur_bb, list) and len(cur_bb) == 4:
                    x1, y1, x2, y2 = [float(v) for v in cur_bb]
                    if abs((x2 - x1) - w) > 0.25 or abs((y2 - y1) - h) > 0.25:
                        if x2 <= 0:
                            new_bb = [round(x2 - w, 3), round(y1, 3), round(x2, 3), round(y1 + h, 3)]
                        elif x1 >= 0:
                            new_bb = [round(x1, 3), round(y1, 3), round(x1 + w, 3), round(y1 + h, 3)]
                        else:
                            cx = 0.5 * (x1 + x2)
                            new_bb = [round(cx - 0.5 * w, 3), round(y1, 3), round(cx + 0.5 * w, 3), round(y1 + h, 3)]
                        m["bbox"] = new_bb
                        changed = True
                old_stat = str(m.get("status") or "")
                if old_stat not in ("PEX_SIGNED_OFF", "DRC_LVS_CLEAN"):
                    m["status"] = "PEX_SIGNED_OFF"
                    changed = True
                ts_lbl = ""
                if cn in oa_layouts:
                    ts_lbl = datetime.datetime.fromtimestamp(oa_layouts[cn]).strftime("%m-%d %H:%M")
                tag = f"[OA实时同步 {ts_lbl}: {w:.2f}×{h:.2f}={area:.1f}µm² · 已入库 {lib}]"
                cur_notes = str(m.get("notes") or "")
                if tag not in cur_notes:
                    cleaned = re.sub(r"^\[OA实时同步[^\]]*\]\s*", "", cur_notes)
                    m["notes"] = f"{tag} {cleaned}".strip()
                    changed = True
            if changed:
                # Update live state too if currently showing main top-level floorplan
                if not self._state.get("loaded_from_oa"):
                    self._state["modules"] = json.loads(json.dumps(self._base_state["modules"]))
                # Atomically persist updated base state to disk
                parent = self.state_path.parent
                parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".acs_sync_", suffix=".tmp", dir=str(parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(self._base_state, fh, ensure_ascii=False, indent=2)
                    os.replace(tmp_name, self.state_path)
                except Exception:
                    if os.path.exists(tmp_name):
                        try: os.unlink(tmp_name)
                        except OSError: pass
        return changed

    def get_active_pdk(self) -> Dict[str, Any]:
        with STATE_LOCK:
            pid = self._state.get("active_pdk_id", "130nm")
            try:
                return load_pdk_profile(pid, self.profiles_dir)
            except Exception:
                profs = list_pdk_profiles(self.profiles_dir)
                if profs:
                    return load_pdk_profile(profs[0]["pdk_id"], self.profiles_dir)
                return {}

    def select_pdk(self, pdk_id: str) -> Dict[str, Any]:
        with STATE_LOCK:
            prof = load_pdk_profile(pdk_id, self.profiles_dir)
            self._push_undo(f"切换 PDK -> {prof['pdk_id']}")
            self._state["active_pdk_id"] = prof["pdk_id"]
            self._state["review_log"].insert(0, {
                "timestamp": self._now_str(),
                "author": "PDK Manager",
                "target": prof["pdk_id"],
                "severity": "INFO",
                "message": f"切换当前工艺包 -> {prof['display_name']} (顶层电感: {prof['metal_stack']['top_coil_layer']}/{prof['metal_stack']['second_coil_layer']})",
            })
            self._atomic_save()
            return {"ok": True, "active_pdk": prof}

    def reset_demo_proposals(self) -> Dict[str, Any]:
        """Reset PROP_DEMO_001 back to PENDING_REVIEW so user can test approval repeatedly."""
        with STATE_LOCK:
            self._push_undo("重置示例提案 PROP_DEMO_001")
            for p in self._state.get("agent_proposals", []):
                if p.get("id") == "PROP_DEMO_001":
                    p["status"] = "PENDING_REVIEW"
                    p.pop("review_comment", None)
                    p.pop("reviewed_at", None)
            self._atomic_save()
            return {"ok": True, "progress": self.compute_progress()}

    def delete_proposal(self, proposal_id: str) -> Dict[str, Any]:
        """Delete a specific proposal or clear all reviewed/demo proposals (Ctrl+Z reversible)."""
        with STATE_LOCK:
            pid = str(proposal_id or "").strip()
            props = self._state.get("agent_proposals", [])
            if pid == "__CLEAR_REVIEWED__":
                self._push_undo("清空已审/已打回提案")
                before = len(props)
                self._state["agent_proposals"] = [p for p in props if p.get("status") == "PENDING_REVIEW"]
                removed = before - len(self._state["agent_proposals"])
            else:
                self._push_undo(f"删除提案 {pid}")
                before = len(props)
                self._state["agent_proposals"] = [p for p in props if p.get("id") != pid]
                removed = before - len(self._state["agent_proposals"])
            self._atomic_save()
            return {"ok": True, "removed": removed, "progress": self.compute_progress()}

    def delete_agent_task(self, task_id: str) -> Dict[str, Any]:
        """Delete a specific AI task or clear all tasks (Ctrl+Z reversible)."""
        with STATE_LOCK:
            tid = str(task_id or "").strip()
            tasks = self._state.get("agent_tasks", [])
            if tid == "__CLEAR_ALL__":
                self._push_undo("清空所有 AI 待办任务")
                removed = len(tasks)
                self._state["agent_tasks"] = []
            else:
                self._push_undo(f"删除任务 {tid}")
                before = len(tasks)
                self._state["agent_tasks"] = [t for t in tasks if t.get("id") != tid]
                removed = before - len(self._state["agent_tasks"])
            self._atomic_save()
            return {"ok": True, "removed": removed, "progress": self.compute_progress()}

    def build_markdown_report(self) -> str:
        """Generate a clean Markdown review & AI task summary ready for sharing or archival."""
        with STATE_LOCK:
            snap = self._state
            pdk = self.get_active_pdk()
            audit = run_selectable_audit(snap, pdk_profile=pdk)
            prog = self.compute_progress()
            lines = [
                f"# AnalogCoSim 模拟芯片设计联合AI仿真平台审查报告 ({self._now_str()})",
                "",
                f"- **工程**：{snap['project']['name']}",
                f"- **当前 PDK 工艺包**：`{pdk.get('pdk_id')}` — {pdk.get('display_name')}",
                f"- **人工验收进度**：{prog['human_approved_modules']}/{prog['total_modules']} ({prog['approval_pct']}%)",
                f"- **PDK/多物理场扫描**：通过 {audit['summary']['pass']} | 警示 {audit['summary']['warn']} | 阻断/失败 {audit['summary']['fail']}",
                "",
                "## 1. 待办 AI 修改任务单",
            ]
            tasks = snap.get("agent_tasks", [])
            if not tasks:
                lines.append("- （当前无待办任务）")
            else:
                for t in tasks:
                    lines.append(f"- **[{t['id']}] `{t['target']}`** ({t['status']}): {t['instruction']}")
            lines.append("")
            lines.append("## 2. AI 绘版提案审批记录")
            for p in snap.get("agent_proposals", []):
                lines.append(f"- **[{p['id']}] `{p['module_id']}`** — `{p['status']}`: {p['title']} | 意见: {p.get('review_comment', '待审')}")
            lines.append("")
            lines.append("## 3. 非 PASS 项 PDK/物理场告警")
            for f in audit["findings"]:
                if f["status"] != "PASS":
                    lines.append(f"- **[{f['status']}] `{f['rule_id']}` ({f['target']})**: {f['summary']}")
            sup_status = self.supervisor.get_status()
            brief_txt = ((sup_status.get("briefing") or {}).get("text_report") or "").strip()
            if brief_txt:
                lines.append("")
                lines.append("## 4. 独立第三方监理《三段式审计简报》")
                lines.append("```text")
                lines.append(brief_txt)
                lines.append("```")
            return "\n".join(lines) + "\n"

    def get_snapshot(self) -> Dict[str, Any]:
        with STATE_LOCK:
            return json.loads(json.dumps(self._state))

    def _atomic_save(self) -> None:
        """Write JSON atomically via temp file; NEVER overwrite main project JSON while inspecting a temporary OA cell!"""
        if self._state.get("loaded_from_oa"):
            return
        parent = self.state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".state_", suffix=".tmp", dir=str(parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self.state_path)
        except Exception:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise

    def _now_str(self) -> str:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def compute_progress(self) -> Dict[str, Any]:
        with STATE_LOCK:
            mods = self._state.get("modules", [])
            total = len(mods)
            approved = sum(1 for m in mods if m.get("human_approved"))
            editable = sum(1 for m in mods if m.get("agent_permission") in ("ROUTE_ONLY", "FULL_EDIT"))
            pending_props = sum(
                1 for p in self._state.get("agent_proposals", [])
                if p.get("status") == "PENDING_REVIEW"
            )
            open_tasks = sum(
                1 for t in self._state.get("agent_tasks", [])
                if t.get("status") == "OPEN"
            )
            stage_counts: Dict[str, int] = {}
            for m in mods:
                st = m.get("status", "FLOORPLAN_LOCKED")
                stage_counts[st] = stage_counts.get(st, 0) + 1
            return {
                "total_modules": total,
                "human_approved_modules": approved,
                "agent_authorized_modules": editable,
                "pending_proposals": pending_props,
                "open_agent_tasks": open_tasks,
                "approval_pct": round((approved / max(total, 1)) * 100.0, 1),
                "stage_counts": stage_counts,
            }

    def update_module(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with STATE_LOCK:
            actor = str(payload.get("actor", "human")).lower()
            mod_id = str(payload.get("module_id", "")).strip()
            mod = next((m for m in self._state["modules"] if m["id"] == mod_id), None)
            if not mod:
                raise KeyError(f"Module not found: {mod_id}")

            # STRICT CO-LAYOUT SECURITY GATE: AI agent cannot modify LOCKED/READ_ONLY modules
            # and CANNOT self-elevate permissions or self-approve!
            if actor == "agent":
                if "agent_permission" in payload or "human_approved" in payload:
                    raise PermissionError("Agent is forbidden from changing permissions or self-approving!")
                if mod.get("agent_permission") not in ("ROUTE_ONLY", "FULL_EDIT"):
                    raise PermissionError(
                        f"Module {mod_id} has permission={mod.get('agent_permission')}. "
                        f"Human must grant ROUTE_ONLY or FULL_EDIT first!"
                    )

            # Save undo point right before applying validated module update
            self._push_undo(f"修改模块 {mod_id}")

            if "agent_permission" in payload:
                perm = str(payload["agent_permission"]).upper()
                if perm not in VALID_PERMISSIONS:
                    raise ValueError(f"Invalid agent_permission: {perm}")
                mod["agent_permission"] = perm

            if "status" in payload:
                st = str(payload["status"]).upper()
                if st not in VALID_STATUSES:
                    raise ValueError(f"Invalid module status: {st}")
                mod["status"] = st

            if "human_approved" in payload and actor != "agent":
                mod["human_approved"] = bool(payload["human_approved"])

            comment = str(payload.get("comment", "")).strip()
            if comment:
                self._state["review_log"].insert(0, {
                    "timestamp": self._now_str(),
                    "author": "Human Reviewer" if actor != "agent" else "AI Layout Agent",
                    "target": mod_id,
                    "severity": "INFO",
                    "message": comment[:500],
                })
                self._state["review_log"] = self._state["review_log"][:100]

            self._atomic_save()
            return {"ok": True, "module": mod, "progress": self.compute_progress()}

    def propose_agent_draw(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Scoped Agent API: AI submits a concrete layout drawing proposal (shapes + SKILL +
        Before/After RCC/DRC/LVS metrics) for human visual inspection & one-click approval.
        """
        with STATE_LOCK:
            mod_id = str(payload.get("module_id", "")).strip()
            mod = next((m for m in self._state["modules"] if m["id"] == mod_id), None)
            if not mod:
                raise KeyError(f"Module not found: {mod_id}")

            perm = mod.get("agent_permission", "READ_ONLY")
            is_sandbox_demo = bool(payload.get("sandbox_demo", False))
            if not is_sandbox_demo and perm not in ("ROUTE_ONLY", "FULL_EDIT"):
                raise PermissionError(
                    f"Scoped Agent API BLOCKED: module '{mod_id}' permission is '{perm}'. "
                    f"Human reviewer must authorize ROUTE_ONLY or FULL_EDIT first!"
                )

            shapes = payload.get("preview_shapes", [])
            if not isinstance(shapes, list) or len(shapes) == 0:
                raise ValueError("preview_shapes must be a non-empty list of {layer, bbox, label}")
            clean_shapes = []
            for sh in shapes[:64]:
                bbox = sh.get("bbox")
                if not (isinstance(bbox, list) and len(bbox) == 4):
                    raise ValueError("Each shape requires bbox=[x1, y1, x2, y2]")
                clean_shapes.append({
                    "layer": str(sh.get("layer", "M6_RF"))[:32],
                    "bbox": [float(v) for v in bbox],
                    "label": str(sh.get("label", ""))[:80],
                })

            prop_id = f"PROP_{len(self._state['agent_proposals']) + 1:03d}"
            self._push_undo(f"提交绘版提案 {prop_id} ({mod_id})")
            proposal = {
                "id": prop_id,
                "module_id": mod_id,
                "title": str(payload.get("title", f"AI Layout Proposal for {mod_id}"))[:160],
                "status": "PENDING_REVIEW",
                "created_at": self._now_str(),
                "author": "Antigravity Layout Agent (Sandbox Demo)" if is_sandbox_demo else "Antigravity Layout Agent",
                "plain_summary": str(payload.get("plain_summary", ""))[:600],
                "metrics_before": payload.get("metrics_before", {}),
                "metrics_after": payload.get("metrics_after", {}),
                "preview_shapes": clean_shapes,
                "skill_preview": str(payload.get("skill_preview", ""))[:400],
                "sandbox_demo": is_sandbox_demo,
            }
            self._state["agent_proposals"].insert(0, proposal)
            if not is_sandbox_demo:
                mod["status"] = "PENDING_HUMAN_REVIEW"
            self._state["review_log"].insert(0, {
                "timestamp": self._now_str(),
                "author": proposal["author"],
                "target": mod_id,
                "severity": "INFO",
                "message": f"提交可视化绘版提案 {prop_id}: {proposal['title']}",
            })
            self._atomic_save()
            return {"ok": True, "proposal": proposal, "progress": self.compute_progress()}

    def review_proposal(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Human clicks Approve or Reject on an AI drawing proposal."""
        with STATE_LOCK:
            prop_id = str(payload.get("proposal_id", "")).strip()
            action = str(payload.get("action", "")).upper()
            comment = str(payload.get("comment", "")).strip()
            if action not in VALID_PROPOSAL_ACTIONS:
                raise ValueError(f"action must be one of {VALID_PROPOSAL_ACTIONS}")
            prop = next((p for p in self._state["agent_proposals"] if p["id"] == prop_id), None)
            if not prop:
                raise KeyError(f"Proposal not found: {prop_id}")

            self._push_undo(f"{'批准' if action == 'APPROVE' else '打回'}提案 {prop_id}")
            mod = next((m for m in self._state["modules"] if m["id"] == prop["module_id"]), None)
            if action == "APPROVE":
                prop["status"] = "APPROVED"
                prop["reviewed_at"] = self._now_str()
                prop["review_comment"] = comment or "人工目检通过，批准锁定。"
                if mod:
                    mod["human_approved"] = True
                    mod["status"] = "DRC_LVS_CLEAN"
                # Reflect improved RCC metrics in sandbox view if VINP2/N2 demo
                if prop["module_id"] == "GM_CORE_VGA" and prop.get("metrics_after", {}).get("c_tot_ff"):
                    after_c = float(prop["metrics_after"]["c_tot_ff"])
                    after_cpl = float(prop["metrics_after"].get("c_cpl_ff", 9.8))
                    after_r = float(prop["metrics_after"].get("r_tot_ohm", 1.65))
                    for rn in self._state.get("rcc_nodes", []):
                        if rn["net"] in ("VINP2", "VINN2"):
                            rn["c_tot_ff"] = after_c
                            rn["c_cpl_ff"] = after_cpl
                            rn["c_gnd_ff"] = round(max(1.0, after_c - after_cpl), 2)
                            rn["r_tot_ohm"] = after_r
                            rn["rc_delay_ps"] = round(after_r * after_c * 1e-3, 4)
            else:
                prop["status"] = "REJECTED"
                prop["reviewed_at"] = self._now_str()
                prop["review_comment"] = comment or "人工打回，请按意见重绘。"
                if mod:
                    mod["status"] = "AI_DRAWING"
                # Automatically file a clean-slate full-redraw revision task for the AI Agent (never patch old wires!)
                base_inst = comment or f"清空 {prop['module_id']} 旧版图从零完整重画并重新提交可视化审批。"
                if "从零" not in base_inst and "重画" not in base_inst:
                    base_inst += " 【硬规则：严禁在旧版图基础上打补丁，必须以 mode='w' 清空画布从零完整重画规整模拟版图！】"
                self._state["agent_tasks"].insert(0, {
                    "id": f"TASK_{len(self._state['agent_tasks']) + 1:03d}",
                    "created_at": self._now_str(),
                    "target": prop["module_id"],
                    "source": f"Rejected {prop_id}",
                    "status": "OPEN",
                    "clean_slate_redraw": True,
                    "instruction": base_inst[:600],
                })

            self._state["review_log"].insert(0, {
                "timestamp": self._now_str(),
                "author": "Human Reviewer",
                "target": prop["module_id"],
                "severity": "INFO" if action == "APPROVE" else "WARN",
                "message": f"{'✅ 批准' if action == 'APPROVE' else '❌ 打回'}提案 {prop_id}: {prop['review_comment']}",
            })
            self._atomic_save()
            return {"ok": True, "proposal": prop, "progress": self.compute_progress()}

    def create_agent_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Human clicks 'One-Click Ask AI to Fix' on any RCC hotspot or PDK violation."""
        with STATE_LOCK:
            target = str(payload.get("target", "")).strip()
            instruction = str(payload.get("instruction", "")).strip()
            source = str(payload.get("source", "Manual")).strip()
            if not target or not instruction:
                raise ValueError("Both target and instruction are required")
            if "从零" not in instruction and "重画" not in instruction:
                instruction = f"{instruction} 【硬规则：严禁在旧版图基础上增量打补丁，必须以 mode='w' 清空画布从零完整重画规整对称版图！】"
            intent = self._ensure_design_intent()
            intent_tag = self._format_intent_tag(intent)
            if intent_tag and "【设计师意图" not in instruction:
                instruction = f"{instruction} {intent_tag}"
            self._push_undo(f"下发 AI 任务 ({target[:24]})")
            task = {
                "id": f"TASK_{len(self._state['agent_tasks']) + 1:03d}",
                "created_at": self._now_str(),
                "target": target[:80],
                "source": source[:80],
                "status": "OPEN",
                "clean_slate_redraw": True,
                "design_intent_snapshot": json.loads(json.dumps(intent)),
                "instruction": instruction[:900],
            }
            self._state["agent_tasks"].insert(0, task)
            self._state["review_log"].insert(0, {
                "timestamp": self._now_str(),
                "author": "Human Reviewer",
                "target": task["target"],
                "severity": "INFO",
                "message": f"📌 下发 AI 优化任务 {task['id']}: {task['instruction']}",
            })
            self._atomic_save()
            return {"ok": True, "task": task, "progress": self.compute_progress()}

    def apply_live_spf(self, spf_text: str, source_name: str = "") -> Dict[str, Any]:
        """Parse uploaded/pasted .spf and optionally project its All-RCC data onto live canvas."""
        with STATE_LOCK:
            self._last_live_spf_text = spf_text
            res = parse_dspf_rcc_spatial(spf_text, self._state)
            src_label = source_name.strip() or "自定义粘贴 .spf"
            res["spf_source_name"] = src_label
            if res["net_count"] > 0:
                self._state["live_spf_overlay"] = {
                    "updated_at": self._now_str(),
                    "spf_source_name": src_label,
                    "rcc_nodes": res["rcc_nodes"],
                    "rcc_couplings": res["rcc_couplings"],
                }
            return res

    def _ensure_design_intent(self) -> Dict[str, Any]:
        default_intent = {
            "goals": {
                "high_bw": True,
                "preserve_gm": True,
                "flat_gd": True,
                "lock_wl_zero_mw": True,
            },
            "physical_bottomlines": {
                "brick_wall_square": True,
                "four_side_ports": True,
                "double_guard_ring_dummy": True,
                "split_dirty_clean_vss": True,
                "zero_single_via_em": True,
            },
            "sim_precision": "APS_CONSERVATIVE",
            "allow_wf_shrink": False,
            "diff_topology": "AXIS_MIRROR_1D",
            "notes": "",
            "updated_at": "",
        }
        cur = self._state.get("design_intent")
        if not isinstance(cur, dict):
            self._state["design_intent"] = default_intent
            return default_intent
        for sec in ("goals", "physical_bottomlines"):
            if not isinstance(cur.get(sec), dict):
                cur[sec] = dict(default_intent[sec])
            else:
                for k, v in default_intent[sec].items():
                    cur[sec].setdefault(k, v)
        for k in ("sim_precision", "allow_wf_shrink", "diff_topology", "notes", "updated_at"):
            cur.setdefault(k, default_intent[k])
        return cur

    @staticmethod
    def _format_intent_tag(intent: Dict[str, Any]) -> str:
        g = intent.get("goals") or {}
        b = intent.get("physical_bottomlines") or {}
        g_labels = []
        if g.get("high_bw"): g_labels.append("高-3dB带宽")
        if g.get("preserve_gm"): g_labels.append("保有效gm/增益")
        if g.get("flat_gd"): g_labels.append("压平通带ΔGD")
        if g.get("lock_wl_zero_mw"): g_labels.append("锁死总W/L(0mW增量)")
        b_cnt = sum(1 for v in b.values() if v)
        prec = str(intent.get("sim_precision") or "APS_CONSERVATIVE")
        return f"【设计师意图: {'+'.join(g_labels) or '默认'} | 物理底线 {b_cnt}/5 全开 | 精度锁: {prec}】"

    def get_design_intent(self) -> Dict[str, Any]:
        with STATE_LOCK:
            return json.loads(json.dumps(self._ensure_design_intent()))

    def update_design_intent(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with STATE_LOCK:
            self._push_undo("更新设计师电路偏好与物理底线")
            intent = self._ensure_design_intent()
            if isinstance(payload.get("goals"), dict):
                for k in list(intent["goals"].keys()):
                    if k in payload["goals"]:
                        intent["goals"][k] = bool(payload["goals"][k])
            if isinstance(payload.get("physical_bottomlines"), dict):
                for k in list(intent["physical_bottomlines"].keys()):
                    if k in payload["physical_bottomlines"]:
                        intent["physical_bottomlines"][k] = bool(payload["physical_bottomlines"][k])
            if "sim_precision" in payload:
                sp = str(payload["sim_precision"]).strip().upper()
                if sp in ("APS_CONSERVATIVE", "SPECTRE_CONSERVATIVE"):
                    intent["sim_precision"] = sp
            if "allow_wf_shrink" in payload:
                intent["allow_wf_shrink"] = bool(payload["allow_wf_shrink"])
            if "diff_topology" in payload:
                dt = str(payload["diff_topology"]).strip().upper()
                if dt in ("AXIS_MIRROR_1D", "COMMON_CENTROID_2D"):
                    intent["diff_topology"] = dt
            if "notes" in payload:
                intent["notes"] = str(payload["notes"] or "")[:300]
            intent["updated_at"] = self._now_str()
            self._state["design_intent"] = intent
            self._base_state = json.loads(json.dumps(self._state))
            self._state["review_log"].insert(0, {
                "timestamp": self._now_str(),
                "author": "Human Designer",
                "target": "DESIGN_INTENT",
                "severity": "INFO",
                "message": f"🎯 已锁定设计师电路意图：{self._format_intent_tag(intent)}",
            })
            try:
                bus_dir = getattr(self.supervisor, "local_bus_dir", None)
                if bus_dir and pathlib.Path(bus_dir).exists():
                    (pathlib.Path(bus_dir) / "06_DESIGN_INTENT.json").write_text(
                        json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
            except Exception:
                pass
            self._atomic_save()
            return {"ok": True, "design_intent": intent, "tag": self._format_intent_tag(intent)}

    def auto_tighten_floorplan(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        with STATE_LOCK:
            min_gap = float(payload.get("min_gap_um", 4.0))
            keep_sym = bool(payload.get("keep_symmetry", True))
            pdk_id = str(payload.get("pdk_id") or self.get_active_pdk().get("pdk_id", "28nm"))
            self._push_undo("Auto 收紧布局并折算前仿等效 RC")
            res = auto_tighten_floorplan_state(
                self._state, pdk_id=pdk_id, min_gap_um=min_gap, keep_symmetry=keep_sym
            )
            self._state["last_auto_tighten"] = {
                "updated_at": self._now_str(),
                "before": res["before"],
                "after": res["after"],
                "area_saved_pct": res["area_saved_pct"],
                "est_wire_len_um": res.get("est_wire_len_um", 0.0),
                "summary": res["summary"],
            }
            self._base_state = json.loads(json.dumps(self._state))
            self._state["review_log"].insert(0, {
                "timestamp": self._now_str(),
                "author": "AnalogCoSim Engine",
                "target": "FLOORPLAN",
                "severity": "INFO",
                "message": f"🧲 {res['summary']}",
            })
            self._atomic_save()
            return res

    def backannotate_compact_surrogate(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        with STATE_LOCK:
            spf_txt = str(payload.get("spf_text", "") or "").strip()
            if not spf_txt:
                spf_txt = str(getattr(self, "_last_live_spf_text", "") or "").strip()
            pdk_id = str(payload.get("pdk_id") or self.get_active_pdk().get("pdk_id", "28nm"))
            corner = str(payload.get("corner", "rcmax") or "rcmax")
            proj = self._state.get("project") or {}
            cell = str(payload.get("subckt_name") or proj.get("top_core") or "DUT_CELL")
            rcc_nodes = (self._state.get("live_spf_overlay") or {}).get("rcc_nodes") or self._state.get("rcc_nodes") or []
            res = synthesize_compact_surrogate_from_spf(
                spf_text=spf_txt, rcc_nodes=rcc_nodes, pdk_id=pdk_id, corner=corner, subckt_name=cell
            )
            self._state["last_surrogate_export"] = {
                "updated_at": self._now_str(),
                "source_mode": res["source_mode"],
                "compact_element_count": res["compact_element_count"],
                "original_counts": res["original_counts"],
                "compression_ratio_x": res["compression_ratio_x"],
                "summary": res["summary"],
            }
            self._atomic_save()
            return res

    def move_floorplan_item(self, kind: str, item_id: str, dx: float, dy: float) -> Dict[str, Any]:
        """Directly move a Floorplan module or inductor (persisted + Ctrl+Z undoable!)."""
        with STATE_LOCK:
            self._push_undo(f"Move {kind} {item_id} ({dx:+.1f}, {dy:+.1f} um)")
            if kind == "inductor":
                for ind in self._state.get("inductors", []):
                    if ind.get("id") == item_id:
                        ind["cx"] = round(float(ind["cx"]) + dx, 2)
                        ind["cy"] = round(float(ind["cy"]) + dy, 2)
                        self._base_state = json.loads(json.dumps(self._state))
                        self._atomic_save()
                        return {"ok": True, "kind": kind, "id": item_id, "cx": ind["cx"], "cy": ind["cy"]}
                raise KeyError(f"Inductor not found: {item_id}")
            for m in self._state.get("modules", []):
                if m.get("id") == item_id:
                    bb = m["bbox"]
                    m["bbox"] = [round(bb[0] + dx, 2), round(bb[1] + dy, 2), round(bb[2] + dx, 2), round(bb[3] + dy, 2)]
                    self._base_state = json.loads(json.dumps(self._state))
                    self._atomic_save()
                    return {"ok": True, "kind": kind, "id": item_id, "bbox": m["bbox"]}
            raise KeyError(f"Module not found: {item_id}")

    def merge_inductor_to_canvas(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Insert or update an AutoIndGen inductor/T-Coil onto the live floorplan canvas (Ctrl+Z undoable)."""
        with STATE_LOCK:
            pdk = self.get_active_pdk() or {}
            mstack = pdk.get("metal_stack") or {}
            top_l = str(mstack.get("top_coil_layer") or "M9")
            sec_l = str(mstack.get("second_coil_layer") or "M8")

            L_pH = max(10.0, min(5000.0, float(payload.get("L_pH", 160.0))))
            L2_pH = max(10.0, min(5000.0, float(payload.get("L2_pH", L_pH))))
            freq_ghz = max(1.0, min(200.0, float(payload.get("freq_ghz", 25.0))))
            imax_ma = max(0.1, min(500.0, float(payload.get("imax_ma", 6.0))))
            mode = str(payload.get("mode", "SINGLE")).upper()
            if mode not in ("SINGLE", "TCOIL"):
                mode = "SINGLE"
            shield = str(payload.get("shield", "PGS_SHIELD")).upper()[:32]
            arch = str(payload.get("arch", "AUTO")).upper()[:24]

            raw_cell = str(payload.get("cell") or payload.get("id") or f"IND_PK_{int(round(L_pH))}PH").strip()
            cell = re.sub(r"[^A-Za-z0-9_]", "_", raw_cell)[:48] or f"IND_{int(round(L_pH))}PH"
            raw_id = str(payload.get("id") or cell).strip()
            ind_id = re.sub(r"[^A-Za-z0-9_]", "_", raw_id)[:32] or cell

            od_default = round(max(18.0, min(92.0, 16.5 + 0.14 * (L_pH ** 0.92))), 1)
            od = round(max(14.0, min(120.0, float(payload.get("od", od_default)))), 1)
            box_w = round(max(od + 4.0, float(payload.get("w", od + 6.0))), 1)
            box_h = round(max(od + 4.0, float(payload.get("h", od + 6.0))), 1)

            inds = self._state.setdefault("inductors", [])
            existing = next((x for x in inds if x.get("id") == ind_id), None)

            die_bb = (self._state.get("project") or {}).get("die_bbox") or [-200.0, -200.0, 200.0, 200.0]
            if payload.get("cx") is not None and payload.get("cy") is not None:
                cx = round(float(payload["cx"]), 2)
                cy = round(float(payload["cy"]), 2)
            elif existing:
                cx = round(float(existing.get("cx", 0.0)), 2)
                cy = round(float(existing.get("cy", 0.0)), 2)
            else:
                # Choose a clean non-overlapping coordinate inside die_bbox with >= 2.6x OD margin from existing coils
                dx1, dy1, dx2, dy2 = [float(v) for v in die_bb]
                margin = max(24.0, 0.5 * box_w + 14.0)
                x_lo, x_hi = dx1 + margin, dx2 - margin
                y_lo, y_hi = dy1 + margin, dy2 - margin
                if x_lo >= x_hi:
                    x_lo, x_hi = -100.0, 100.0
                if y_lo >= y_hi:
                    y_lo, y_hi = -100.0, 100.0
                best_pt = (round(0.5 * (x_lo + x_hi), 1), round(0.5 * (y_lo + y_hi), 1))
                best_score = -1.0
                for gy_i in range(7):
                    cy_c = y_hi - gy_i * ((y_hi - y_lo) / 6.0)
                    for gx_i in range(7):
                        cx_c = x_lo + gx_i * ((x_hi - x_lo) / 6.0)
                        if inds:
                            min_r = min(
                                ((cx_c - float(o.get("cx", 0))) ** 2 + (cy_c - float(o.get("cy", 0))) ** 2) ** 0.5
                                / max(od, float(o.get("od", 30.0)), 1.0)
                                for o in inds
                            )
                        else:
                            min_r = 9.9
                        if min_r > best_score:
                            best_score = min_r
                            best_pt = (round(cx_c, 1), round(cy_c, 1))
                cx, cy = best_pt

            self._push_undo(f"并回电感 {ind_id} ({L_pH:g} pH)")
            role_txt = (
                f"AutoIndGen {mode} ({L_pH:g} pH"
                + (f"/{L2_pH:g} pH" if mode == "TCOIL" else "")
                + f" @ {freq_ghz:g} GHz, {imax_ma:g} mA, {shield})"
            )
            rec: Dict[str, Any] = {
                "id": ind_id,
                "cell": cell,
                "cx": cx,
                "cy": cy,
                "w": box_w,
                "h": box_h,
                "od": od,
                "L_pH": round(L_pH, 1),
                "role": role_txt,
                "is_series": (mode == "TCOIL"),
                "stack": f"{top_l}/{sec_l}",
                "shield": shield,
                "arch": arch,
                "freq_ghz": freq_ghz,
                "imax_ma": imax_ma,
                "dub": True,
                "layout_exists": True,
                "merged_from_applet": True,
                "sfile": f"{cell}.{'s3p' if mode == 'TCOIL' else 's2p'}",
            }
            if existing:
                existing.update(rec)
                action = "updated"
                out_rec = existing
            else:
                inds.append(rec)
                action = "inserted"
                out_rec = rec

            self._state.setdefault("review_log", []).insert(0, {
                "timestamp": self._now_str(),
                "author": "AutoIndGen Applet",
                "target": ind_id,
                "severity": "INFO",
                "message": f"将 2.5D 综合电感 {ind_id} ({L_pH:g} pH, OD={od}µm, {shield}) 并回主画布 ({cx}, {cy}) µm",
            })
            self._base_state = json.loads(json.dumps(self._state))
            self._atomic_save()
            coupling = check_fullchip_coupling(self._state.get("inductors", []))
            return {
                "ok": True,
                "action": action,
                "inductor": out_rec,
                "total_inductors": len(inds),
                "coupling": coupling,
                "history": self.get_history_info(),
            }

    def clear_live_spf(self) -> None:
        with STATE_LOCK:
            self._state.pop("live_spf_overlay", None)


def make_handler(store: ProjectStore, web_dir: pathlib.Path):
    web_root = web_dir.resolve()

    class CoLayoutHandler(BaseHTTPRequestHandler):
        server_version = "AnalogCoSim/2.0"

        def log_message(self, fmt: str, *args) -> None:
            # Keep stdout clean unless COLAYOUT_VERBOSE=1
            if os.environ.get("COLAYOUT_VERBOSE") == "1":
                super().log_message(fmt, *args)

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ValueError("Invalid Content-Length")
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError(f"Payload too large (max {MAX_BODY_BYTES} bytes)")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise ValueError(f"Malformed JSON: {exc}")
            if not isinstance(data, dict):
                raise ValueError("JSON root must be an object")
            return data

        def _serve_static(self, rel_path: str) -> None:
            # Strict path traversal prevention!
            cleaned = urllib.parse.unquote(rel_path).lstrip("/")
            if not cleaned:
                cleaned = "index.html"
            if ".." in pathlib.PurePosixPath(cleaned).parts or "\\" in cleaned:
                self._send_json({"error": "Path traversal blocked"}, status=403)
                return
            candidate = (web_root / cleaned).resolve()
            try:
                candidate.relative_to(web_root)
            except ValueError:
                self._send_json({"error": "Path outside web root blocked"}, status=403)
                return
            if not candidate.is_file():
                self._send_json({"error": "Not found"}, status=404)
                return
            ctype, _ = mimetypes.guess_type(str(candidate))
            ctype = ctype or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml"):
                ctype += "; charset=utf-8"
            data = candidate.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._send_json({
                        "ok": True,
                        "service": "AnalogCoSim",
                        "platform_name": "模拟芯片设计联合AI仿真平台",
                        "version": "2.0",
                    })
                    return

                if path == "/api/supervisor/status":
                    self._send_json(store.supervisor.get_status())
                    return

                if path == "/api/state":
                    snap = store.get_snapshot()
                    snap["progress"] = store.compute_progress()
                    snap["active_pdk"] = store.get_active_pdk()
                    snap["history"] = store.get_history_info()
                    snap["design_intent"] = store.get_design_intent()
                    self._send_json(snap)
                    return

                if path == "/api/design_intent":
                    self._send_json({"ok": True, "design_intent": store.get_design_intent()})
                    return

                if path == "/api/history":
                    self._send_json(store.get_history_info())
                    return

                if path == "/api/pdks":
                    self._send_json({
                        "active_pdk": store.get_active_pdk(),
                        "profiles": list_pdk_profiles(store.profiles_dir),
                        "intake_checklist": NEW_PDK_INTAKE_CHECKLIST,
                    })
                    return

                if path == "/api/pdk/v2/status":
                    pdk_id = store.get_active_pdk().get("pdk_id", "180nm")
                    db = getattr(store, "_unified_pdk_db", None) or build_default_unified_db(pdk_id=pdk_id)
                    store._unified_pdk_db = db
                    self._send_json({
                        "ok": True,
                        "db": db,
                        "demo_itf_180nm": DEMO_ITF_180NM,
                        "demo_spice_netlist": DEMO_SPICE_CURRENT_REUSE_180NM,
                        "demo_verify_geometries": DEMO_VERIFY_GEOMETRIES_180NM,
                    })
                    return

                if path == "/api/pdk/v2/testkey.gds":
                    import base64 as _b64
                    pdk_id = qs.get("pdk_id", [store.get_active_pdk().get("pdk_id", "180nm")])[0]
                    try:
                        pdk_prof = load_pdk_profile(pdk_id, store.profiles_dir)
                    except Exception:
                        pdk_prof = store.get_active_pdk()
                    res_tk = generate_orthogonal_testkey_coupon(pdk_profile=pdk_prof, pdk_id=pdk_id, include_gds_b64=True)
                    gds_raw = _b64.b64decode(res_tk["gds_b64"])
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", f'attachment; filename="ACS_PROCESS_CAL_COUPON_{pdk_id}.gds"')
                    self.send_header("Content-Length", str(len(gds_raw)))
                    self.end_headers()
                    self.wfile.write(gds_raw)
                    return

                if path == "/api/servers":
                    self._send_json(store.get_servers_info())
                    return

                if path == "/api/server/browse":
                    srv = store.get_servers_info()["active_server"]
                    kind = qs.get("kind", ["spf"])[0]
                    self._send_json(browse_remote_files(srv, kind=kind))
                    return

                if path == "/api/jobs":
                    self._send_json({"jobs": store.job_runner.list_jobs()})
                    return

                if path == "/api/libmgr/browse_dirs":
                    srv = store.get_servers_info()["active_server"]
                    td = qs.get("dir", [""])[0]
                    self._send_json(browse_workdir_dirs(srv, target_dir=td, local_browse_root=store.browse_root))
                    return

                if path == "/api/libmgr/libs":
                    srv = store.get_servers_info()["active_server"]
                    wd = qs.get("work_dir", [""])[0].strip()
                    self._send_json(list_libraries(srv, work_dir_override=wd, local_browse_root=store.browse_root))
                    return

                if path == "/api/libmgr/cells":
                    srv = store.get_servers_info()["active_server"]
                    lp = qs.get("lib_path", [""])[0].strip()
                    self._send_json(list_cells_in_library(srv, lp, local_browse_root=store.browse_root))
                    return

                if path == "/api/libmgr/views":
                    srv = store.get_servers_info()["active_server"]
                    lp = qs.get("lib_path", [""])[0].strip()
                    cn = qs.get("cell", [""])[0].strip()
                    self._send_json(list_views_in_cell(srv, lp, cn, local_browse_root=store.browse_root))
                    return

                if path == "/api/local/browse":
                    # Company-server / local mode: browse simulation files strictly inside store.browse_root
                    req_dir = qs.get("dir", [""])[0].strip()
                    kind = qs.get("kind", ["all"])[0].lower()
                    target_dir = pathlib.Path(req_dir).resolve() if req_dir else store.browse_root
                    try:
                        target_dir.relative_to(store.browse_root)
                    except ValueError:
                        self._send_json({"error": f"Path outside allowed browse root ({store.browse_root}) blocked"}, status=403)
                        return
                    if not target_dir.is_dir():
                        self._send_json({"error": f"Directory not found: {target_dir}"}, status=404)
                        return
                    ext_map = {
                        "spf": {".spf", ".dspf"},
                        "sum": {".sum", ".rep", ".summary"},
                        "sparam": {".s2p", ".s3p", ".s4p"},
                        "pdk": {".map", ".tf", ".drc", ".proc", ".json"},
                        "cds": {".lib"},
                    }
                    allowed_exts = set().union(*ext_map.values()) if kind == "all" else ext_map.get(kind, set().union(*ext_map.values()))
                    dirs_out, files_out = [], []
                    for entry in sorted(target_dir.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                        if entry.name.startswith("."):
                            continue
                        if entry.is_dir():
                            dirs_out.append({"name": entry.name, "path": str(entry)})
                        elif entry.is_file() and (entry.suffix.lower() in allowed_exts or (kind in ("all", "cds") and entry.name == "cds.lib")):
                            files_out.append({
                                "name": entry.name,
                                "path": str(entry),
                                "ext": entry.suffix.lower() or entry.name,
                                "size_kb": round(entry.stat().st_size / 1024.0, 1),
                            })
                    parent_dir = str(target_dir.parent) if target_dir != store.browse_root else ""
                    self._send_json({
                        "ok": True,
                        "browse_root": str(store.browse_root),
                        "current_dir": str(target_dir),
                        "parent_dir": parent_dir,
                        "dirs": dirs_out[:80],
                        "files": files_out[:120],
                    })
                    return

                if path == "/api/export_report":
                    md = store.build_markdown_report()
                    self._send_json({"ok": True, "filename": "AnalogCoSim_Review_Report.md", "markdown": md})
                    return

                if path == "/api/signoff/cells":
                    srv = store.get_servers_info()["active_server"]
                    wd = qs.get("work_dir", [""])[0].strip()
                    force_ref = qs.get("refresh", ["0"])[0].lower() in ("1", "true", "yes")
                    self._send_json(list_signoff_cells(srv, store.get_active_pdk(), work_dir=wd, force_refresh=force_ref))
                    return

                if path == "/api/signoff/bundle":
                    srv = store.get_servers_info()["active_server"]
                    cell = qs.get("cell", [""])[0].strip()
                    wd = qs.get("work_dir", [""])[0].strip()
                    force_ref = qs.get("refresh", ["0"])[0].lower() in ("1", "true", "yes")
                    self._send_json(load_signoff_cell_bundle(srv, store.get_active_pdk(), cell, work_dir=wd, force_refresh=force_ref))
                    return

                if path == "/api/audit":
                    snap = store.get_snapshot()
                    pdk = store.get_active_pdk()
                    cats_raw = qs.get("cats", [""])[0].strip()
                    cats = [c.strip() for c in cats_raw.split(",") if c.strip()] if cats_raw else None
                    kw = qs.get("q", [""])[0]
                    res = run_selectable_audit(snap, categories=cats, keyword=kw, pdk_profile=pdk)
                    res["active_pdk_id"] = pdk.get("pdk_id")
                    self._send_json(res)
                    return

                if path == "/api/rcc":
                    snap = store.get_snapshot()
                    use_spf = qs.get("source", [""])[0].lower() == "spf"
                    using_live_spf = bool(use_spf and "live_spf_overlay" in snap)
                    if using_live_spf:
                        rcc_state = snap["live_spf_overlay"]
                    else:
                        rcc_state = snap
                    mode = qs.get("mode", ["top"])[0]
                    metric = qs.get("metric", ["c_tot"])[0]
                    top_n = int(qs.get("top_n", ["5"])[0])
                    nets_raw = qs.get("nets", [""])[0]
                    sel_nets = [x.strip() for x in nets_raw.split(",") if x.strip()]
                    sel_mod = qs.get("module", [""])[0]
                    excl_pwr = qs.get("exclude_power", ["1"])[0] != "0"
                    res = query_rcc_overlay(
                        rcc_state, mode=mode, metric=metric, top_n=top_n,
                        selected_nets=sel_nets, selected_module=sel_mod,
                        exclude_power_decap=excl_pwr,
                    )
                    res["has_live_spf"] = "live_spf_overlay" in snap
                    res["data_source"] = "LIVE_DSPF" if using_live_spf else "FLOORPLAN_EST"
                    res["spf_source_name"] = (
                        snap["live_spf_overlay"].get("spf_source_name", "StarRC .spf")
                        if using_live_spf else ""
                    )
                    self._send_json(res)
                    return

                if path == "/api/crossprobe":
                    snap = store.get_snapshot()
                    t_type = qs.get("type", ["net"])[0]
                    t_id = qs.get("id", [""])[0]
                    self._send_json(cross_probe(snap, t_type, t_id))
                    return

                if path == "/api/emx_couple":
                    snap = store.get_snapshot()
                    thr = float(qs.get("min_ratio", ["2.5"])[0])
                    self._send_json(check_fullchip_coupling(snap.get("inductors", []), min_ratio_od=thr))
                    return

                if path == "/api/autosync/status":
                    self._send_json(store.auto_sync.get_status())
                    return

                if path == "/api/touchstone":
                    fname = qs.get("file", [""])[0].strip()
                    f0 = float(qs.get("f0_ghz", ["28.0"])[0])
                    if not fname or "/" in fname or "\\" in fname or ".." in fname:
                        self._send_json({"error": "Invalid touchstone filename"}, status=400)
                        return
                    if not (fname.endswith(".s2p") or fname.endswith(".s3p")):
                        self._send_json({"error": "Only .s2p/.s3p allowed"}, status=400)
                        return
                    if store.sparam_dir and (store.sparam_dir / fname).is_file():
                        target = (store.sparam_dir / fname).resolve()
                        target.relative_to(store.sparam_dir)
                        self._send_json(parse_touchstone_file(str(target), f0_ghz=f0))
                        return
                    self._send_json({
                        "file": fname, "type": "OFFLINE_ESTIMATE", "f0_ghz": f0,
                        "note": "Local offline preview (connect on eda-new with --sparam-dir for live Touchstone curves)",
                        "curve": [],
                    })
                    return

                if path.startswith("/api/"):
                    self._send_json({"error": f"Unknown API endpoint: {path}"}, status=404)
                    return

                self._serve_static(path)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self._send_json({"error": f"Internal server error: {exc}"}, status=500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()

                if path == "/api/module_update":
                    self._send_json(store.update_module(body))
                    return

                if path == "/api/agent/propose_draw":
                    self._send_json(store.propose_agent_draw(body))
                    return

                if path == "/api/demo_agent_draw":
                    # Non-destructive sandbox demo so user can test AI-draw + Human-Approve immediately!
                    mod_id = str(body.get("module_id", "TIA_1A_P")).strip()
                    snap = store.get_snapshot()
                    mod = next((m for m in snap["modules"] if m["id"] == mod_id), snap["modules"][0])
                    x1, y1, x2, y2 = mod["bbox"]
                    demo_payload = {
                        "module_id": mod["id"],
                        "sandbox_demo": True,
                        "title": f"[沙箱演示] AI 自动生成 {mod['id']} 低寄生双端 PolyStrap + 保护环版图草案",
                        "plain_summary": (
                            f"AI 演示在 {mod['id']} 内部绘制双端栅极连接、低阻阶梯过孔栈和外围双保护环。"
                            f"您可以直接在右侧点击「✅ 批准通过」或「❌ 打回重画」体验协作审批（完全不改动远程真实 OA 库）。"
                        ),
                        "metrics_before": {"c_tot_ff": 24.8, "c_cpl_ff": 10.6, "r_tot_ohm": 3.85, "drc_err": 0, "lvs_err": 0},
                        "metrics_after":  {"c_tot_ff": 20.9, "c_cpl_ff": 7.1,  "r_tot_ohm": 2.05, "drc_err": 0, "lvs_err": 0},
                        "preview_shapes": [
                            {"layer": "DNW_RING", "bbox": [x1 - 2.0, y1 - 2.0, x2 + 2.0, y2 + 2.0], "label": f"{mod['id']} Guard/Sub-DNW"},
                            {"layer": "M6_RF",    "bbox": [x1 + 3.0, y1 + 4.0, x2 - 3.0, y1 + 8.0], "label": "Low-Rg Double PolyStrap"},
                            {"layer": "M5_RF",  "bbox": [x1 + 8.0, y2 - 6.0, x2 - 8.0, y2 - 2.0], "label": "M4/M5 Staircase Via Bus"},
                        ],
                        "skill_preview": f'coLayAutoDrawModule("DEMO_RF_LIB" "{mod["id"]}" ?doublePolyStrap t ?stairVia t)',
                    }
                    self._send_json(store.propose_agent_draw(demo_payload))
                    return

                if path == "/api/proposal/review":
                    self._send_json(store.review_proposal(body))
                    return

                if path == "/api/agent/task":
                    self._send_json(store.create_agent_task(body))
                    return

                if path == "/api/pdk/select":
                    pid = str(body.get("pdk_id", "")).strip()
                    self._send_json(store.select_pdk(pid))
                    return

                if path == "/api/pdk/import_json":
                    prof = body.get("profile")
                    if not isinstance(prof, dict):
                        raise ValueError("Missing 'profile' JSON object")
                    save_pdk_profile(prof, store.profiles_dir)
                    res = store.select_pdk(prof["pdk_id"])
                    res["profiles"] = list_pdk_profiles(store.profiles_dir)
                    self._send_json(res)
                    return

                if path == "/api/pdk/scan_server":
                    srv = store.get_servers_info()["active_server"]
                    raw_roots = str(body.get("search_roots", "")).strip()
                    roots = [x.strip() for x in raw_roots.split(",") if x.strip()] if raw_roots else None
                    self._send_json(scan_server_for_pdks(srv, search_roots=roots))
                    return

                if path == "/api/pdk/import_from_server":
                    srv = store.get_servers_info()["active_server"]
                    prof = auto_import_server_pdk(
                        srv=srv,
                        pdk_id=str(body.get("pdk_id", "auto_pdk")).strip(),
                        display_name=str(body.get("display_name", "")).strip(),
                        layermap_path=str(body.get("layermap", "")).strip(),
                        drc_deck=str(body.get("drc_deck", "")).strip(),
                        ant_deck=str(body.get("ant_deck", "")).strip(),
                        lvs_deck=str(body.get("lvs_deck", "")).strip(),
                        starrc_nxtgrd=str(body.get("starrc_nxtgrd", "")).strip(),
                        starrc_tran_map=str(body.get("starrc_tran_map", "")).strip(),
                        emx_proc=str(body.get("emx_proc", "")).strip(),
                    )
                    save_pdk_profile(prof, store.profiles_dir)
                    res = store.select_pdk(prof["pdk_id"])
                    res["profiles"] = list_pdk_profiles(store.profiles_dir)
                    res["layer_count"] = len(prof.get("layer_palette", []))
                    res["gds_map_count"] = len(prof.get("gds_layer_map", {}))
                    self._send_json(res)
                    return

                if path == "/api/pdk/add_layer":
                    pdk = dict(store.get_active_pdk())
                    lname = str(body.get("name", "")).strip()
                    if not lname or len(lname) > 32:
                        raise ValueError("图层名不能为空且不超过 32 字符")
                    label = str(body.get("label", lname)).strip()[:48] or lname
                    group = str(body.get("group", "metal")).strip()
                    color = str(body.get("color", "#38bdf8")).strip()
                    pattern = str(body.get("pattern", "hatch45")).strip()
                    gds_pair = str(body.get("gds_pair", "")).strip()
                    pal = list(pdk.get("layer_palette") or [])
                    pal = [x for x in pal if x.get("name") != lname]
                    pal.append({
                        "name": lname, "label": label, "group": group,
                        "color": color, "alpha": 0.78, "pattern": pattern,
                        "z": int(body.get("z", len(pal) + 1)),
                    })
                    pdk["layer_palette"] = pal
                    if gds_pair and ":" in gds_pair:
                        gm = dict(pdk.get("gds_layer_map") or {})
                        gm[gds_pair] = lname
                        pdk["gds_layer_map"] = gm
                    save_pdk_profile(pdk, store.profiles_dir)
                    res = store.select_pdk(pdk["pdk_id"])
                    res["profiles"] = list_pdk_profiles(store.profiles_dir)
                    res["added_layer"] = lname
                    self._send_json(res)
                    return

                if path == "/api/pdk/auto_extract":
                    prof = auto_extract_pdk_from_text(
                        pdk_id=str(body.get("pdk_id", "custom_pdk")),
                        display_name=str(body.get("display_name", "")),
                        layer_map_text=str(body.get("layer_map_text", "")),
                        drc_or_em_text=str(body.get("drc_or_em_text", "")),
                        node_nm=int(body.get("node_nm", 28)),
                        transistor_arch=str(body.get("transistor_arch", "Planar_Bulk")),
                        core_vdd_v=float(body.get("core_vdd_v", 0.9)),
                        io_vdd_v=float(body.get("io_vdd_v", 1.8)),
                    )
                    save_pdk_profile(prof, store.profiles_dir)
                    res = store.select_pdk(prof["pdk_id"])
                    res["profiles"] = list_pdk_profiles(store.profiles_dir)
                    self._send_json(res)
                    return

                if path == "/api/proposal/reset_demo":
                    self._send_json(store.reset_demo_proposals())
                    return

                if path == "/api/proposal/delete":
                    self._send_json(store.delete_proposal(str(body.get("proposal_id", ""))))
                    return

                if path == "/api/agent_task/delete":
                    self._send_json(store.delete_agent_task(str(body.get("task_id", ""))))
                    return

                if path == "/api/undo":
                    self._send_json(store.undo())
                    return

                if path == "/api/redo":
                    self._send_json(store.redo())
                    return

                if path == "/api/server/select":
                    self._send_json(store.select_server(str(body.get("server_id", "")).strip()))
                    return

                if path == "/api/server/save":
                    self._send_json(store.save_server(body))
                    return

                if path == "/api/server/delete":
                    self._send_json(store.delete_server(str(body.get("server_id", "")).strip()))
                    return

                if path == "/api/server/test":
                    srv = store.get_servers_info()["active_server"]
                    if body.get("server"):
                        srv = validate_server_record(body["server"])
                    self._send_json(test_server_connection(srv))
                    return

                if path == "/api/server/bootstrap":
                    srv = store.get_servers_info()["active_server"]
                    self._send_json(bootstrap_remote_worker(srv))
                    return

                if path == "/api/server/pull_spf":
                    srv = store.get_servers_info()["active_server"]
                    rp = str(body.get("remote_path", "")).strip()
                    txt = pull_remote_text_file(srv, rp)
                    res = store.apply_live_spf(txt)
                    res["remote_path"] = rp
                    self._send_json(res)
                    return

                if path == "/api/mode/set":
                    self._send_json(store.set_operation_mode(str(body.get("operation_mode", "AI_COLLAB"))))
                    return

                if path == "/api/jobs/run":
                    srv = store.get_servers_info()["active_server"]
                    job_type = str(body.get("job_type", "")).strip()
                    params = body.get("params") or {}
                    job = store.job_runner.start_job(
                        job_type=job_type, srv=srv, params=params,
                        state_snapshot=store.get_snapshot(), pdk_profile=store.get_active_pdk(),
                    )
                    self._send_json({"ok": True, "job": job})
                    return

                if path == "/api/jobs/cancel":
                    jid = str(body.get("job_id", "")).strip()
                    self._send_json(store.job_runner.cancel_job(jid))
                    return

                if path == "/api/workdir/set":
                    self._send_json(store.set_active_workdir(str(body.get("work_dir", ""))))
                    return

                if path == "/api/module/move":
                    res = store.move_floorplan_item(
                        kind=str(body.get("kind", "module")),
                        item_id=str(body.get("id", "")).strip(),
                        dx=float(body.get("dx", 0.0)),
                        dy=float(body.get("dy", 0.0)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/inductor/merge_canvas":
                    self._send_json(store.merge_inductor_to_canvas(body))
                    return

                if path == "/api/design_intent":
                    self._send_json(store.update_design_intent(body))
                    return

                if path == "/api/floorplan/auto_tighten":
                    self._send_json(store.auto_tighten_floorplan(body))
                    return

                if path == "/api/presim/predict":
                    pdk_id = str(body.get("pdk_id") or store.get_active_pdk().get("pdk_id", "28nm"))
                    pred = predict_node_parasitics(
                        net_name=str(body.get("net_name", "OUTP")),
                        pdk_id=pdk_id,
                        wire_len_um=float(body.get("wire_len_um", 24.0)),
                        wire_width_um=float(body.get("wire_width_um", 0.8)),
                        neighbor_spacing_um=float(body.get("neighbor_spacing_um", 0.45)),
                        overlap_len_um=float(body.get("overlap_len_um", 14.0)),
                        r_load_ohm=float(body.get("r_load_ohm", 180.0)),
                        c_intrinsic_ff=float(body.get("c_intrinsic_ff", 45.0)),
                        l_peak_ph=float(body.get("l_peak_ph", 0.0)),
                        m_mult=int(body.get("m_mult", 4)),
                        nf_fingers=int(body.get("nf_fingers", 12)),
                        w_finger_um=float(body.get("w_finger_um", 1.0)),
                        l_gate_um=float(body.get("l_gate_um", 0.03)),
                        dual_gate_strap=bool(body.get("dual_gate_strap", True)),
                    )
                    pred["surrogate_scs"] = generate_pex_surrogate_netlist([pred], corner=str(body.get("corner", "rcmax")))
                    self._send_json({"ok": True, "prediction": pred})
                    return

                if path == "/api/spf/backannotate_surrogate":
                    self._send_json(store.backannotate_compact_surrogate(body))
                    return

                if path == "/api/pdk/calibrate_basis":
                    pdk_id = str(body.get("pdk_id") or store.get_active_pdk().get("pdk_id", "28nm"))
                    res = calibrate_pdk_basis_from_spf(
                        spf_text=str(body.get("spf_text", "")),
                        pdk_id=pdk_id,
                        cal_cell=str(body.get("cal_cell", "CAL_CTLE_28NM")),
                        w_nmos_um=float(body.get("w_nmos_um", 36.0)),
                        w_pmos_um=float(body.get("w_pmos_um", 24.0)),
                    )
                    store._pdk_basis = res["basis"]
                    self._send_json(res)
                    return

                if path == "/api/pdk/transfer_predict":
                    basis = body.get("basis") or getattr(store, "_pdk_basis", None)
                    res = predict_unseen_circuit_from_basis(
                        topology=str(body.get("topology", "inv_tia")),
                        basis=basis,
                        custom_spec=body.get("custom_spec") or {},
                    )
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/scan_sources":
                    pdk_id = str(body.get("pdk_id") or store.get_active_pdk().get("pdk_id", "180nm"))
                    corner = str(body.get("corner") or "TYPICAL")
                    preset = str(body.get("preset") or "").strip().lower()
                    pdk_dir = str(body.get("pdk_dir") or "").strip()
                    inline_files = dict(body.get("inline_files") or {})
                    if preset == "demo_180nm_itf_hybrid":
                        pdk_id = "180nm"
                        inline_files = {"process_180nm.itf": DEMO_ITF_180NM}
                    elif preset == "demo_180nm_readable_full":
                        pdk_id = "180nm"
                        inline_files = {
                            "process_180nm.itf": DEMO_ITF_180NM,
                            "device_local_180nm.tbl": (
                                "DEVICE_LOCAL nmos c_gd_ff_um=0.138 c_gs_ff_um=0.162 c_ds_ff_um=0.084 c_db_ff_um=0.132 c_sb_ff_um=0.132 k_rg_ohm_um=375 k_rd_ohm_um=45 k_rs_ohm_um=45\n"
                                "DEVICE_LOCAL pmos c_gd_ff_um=0.152 c_gs_ff_um=0.180 c_ds_ff_um=0.090 c_db_ff_um=0.148 c_sb_ff_um=0.148 k_rg_ohm_um=415 k_rd_ohm_um=50 k_rs_ohm_um=50\n"
                            ),
                        }
                    elif preset == "demo_28nm_encrypted_testkey":
                        pdk_id = "28nm"
                        inline_files = {
                            "rcmax_28nm.nxtgrd": "STARRC_NXTGRD ENCRYPTED BINARY RULE FILE",
                            "calibre_28nm.xrc.enc": "CALIBRE ENCRYPTED RULE DECK",
                        }
                    elif preset == "demo_180nm_emx_proc":
                        pdk_id = "180nm"
                        inline_files = {"stack_180nm_typical.proc": DEMO_EMX_PROC_180NM}
                    elif preset == "demo_180nm_ircx_rcmax":
                        pdk_id = "180nm"
                        corner = "RCMAX"
                        inline_files = {"stack_180nm_rcworst.ircx": DEMO_IRCX_180NM}
                    elif preset == "demo_180nm_assura_pair":
                        pdk_id = "180nm"
                        inline_files = {
                            "procfile": DEMO_ASSURA_PROCFILE_180NM,
                            "p2lvsfile": DEMO_ASSURA_P2LVS_180NM,
                        }
                    elif preset == "demo_180nm_dual_corner_pair":
                        pdk_id = "180nm"
                        inline_files = {
                            "typical/rules": DEMO_CALIBRE_XRC_RULES_180NM,
                            "rcworst/rules": DEMO_CALIBRE_XRC_RCWORST_180NM,
                        }
                    elif preset == "demo_180nm_calibre_xrc":
                        pdk_id = "180nm"
                        inline_files = {"typical/rules": DEMO_CALIBRE_XRC_RULES_180NM}
                    elif preset == "demo_12nm_partial_hide_itf":
                        pdk_id = "12nm"
                        inline_files = {
                            "stack_12nm_rcmax.itf": (
                                "* 12nm BEOL ITF Header (plaintext comments followed by hidden encrypted body)\n"
                                "TECHNOLOGY = NODE_12NM\n"
                                "#beginHide~\n"
                                "c3RhcnJjX2VuY3J5cHRlZF9wYXlsb2Fk\n"
                                "#endHide\n"
                            ),
                            "qrc_12nm.ict": "process \"node_12nm\" {\n  use_encryption stronger\n  encrypted { payload }\n}\n",
                        }
                    elif str(body.get("rule_text") or "").strip():
                        fn = str(body.get("rule_filename") or "user_rules.itf").strip()
                        inline_files[fn] = str(body.get("rule_text"))
                    if str(body.get("emx_proc_text") or "").strip():
                        efn = str(body.get("emx_proc_filename") or "user_emx.proc").strip()
                        inline_files[efn] = str(body.get("emx_proc_text"))
                    sparam_texts = dict(body.get("sparam_texts") or {})
                    if str(body.get("sparam_text") or "").strip():
                        sfn = str(body.get("sparam_filename") or "user_ind.s2p").strip()
                        sparam_texts[sfn] = str(body.get("sparam_text"))
                    res = scan_pdk_parasitic_sources(
                        pdk_dir=pdk_dir, inline_files=inline_files, pdk_id=pdk_id, corner=corner,
                        emx_proc_path=str(body.get("emx_proc_path") or "").strip(),
                        emx_proc_corner2_path=str(body.get("emx_proc_corner2_path") or "").strip(),
                        rule_file_path=str(body.get("rule_file_path") or "").strip(),
                        layermap_path=str(body.get("layermap_path") or "").strip(),
                        sparam_texts=sparam_texts,
                    )
                    store._unified_pdk_db = res["db"]
                    # If user explicitly specified a primary EMX .proc path, sync it into active PDK runtime memory
                    emx_p = str((res.get("emx_config") or {}).get("proc_primary") or "").strip()
                    if emx_p:
                        store._user_emx_proc = emx_p
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/generate_testkey":
                    import base64 as _b64
                    pdk_id = str(body.get("pdk_id") or store.get_active_pdk().get("pdk_id", "180nm"))
                    try:
                        pdk_prof = dict(load_pdk_profile(pdk_id, store.profiles_dir))
                    except Exception:
                        pdk_prof = dict(store.get_active_pdk())
                    cur_db = getattr(store, "_unified_pdk_db", None) or {}
                    if cur_db.get("gds_layer_map"):
                        pdk_prof["gds_layer_map"] = dict(cur_db["gds_layer_map"])
                    res = generate_orthogonal_testkey_coupon(pdk_profile=pdk_prof, pdk_id=pdk_id, include_gds_b64=True)
                    if bool(body.get("load_to_canvas", False)) and res.get("gds_b64"):
                        gds_raw = _b64.b64decode(res["gds_b64"])
                        loaded_st = parse_gds_bytes_to_colayout_state(gds_raw, active_pdk=pdk_prof, source_path=f"ACS_PROCESS_CAL_COUPON_{pdk_id}.gds")
                        store.set_live_oa_design(loaded_st)
                        res["loaded_to_canvas"] = True
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/invert_db":
                    pdk_id = str(body.get("pdk_id") or store.get_active_pdk().get("pdk_id", "180nm"))
                    raw_corner = str(body.get("corner") or "").strip()
                    corner_arg = normalize_beol_corner(raw_corner) if raw_corner else None
                    spf_txt = str(body.get("spf_text") or "").strip()
                    spf_fn = str(body.get("spf_filename") or "").strip()
                    tool_style = str(body.get("tool_style") or "CALIBRE_XRC").upper()
                    if not spf_txt or bool(body.get("use_demo_testkey_spf", False)):
                        spf_txt = synthesize_demo_testkey_spf(pdk_id=pdk_id, corner=corner_arg or "TYPICAL", tool_style=tool_style)
                    base_db = body.get("base_db") or (getattr(store, "_unified_pdk_db", None) if bool(body.get("merge_with_active", True)) else None)
                    res = invert_unified_db_from_spf(spf_txt, pdk_id=pdk_id, corner=corner_arg, base_db=base_db, spf_filename=spf_fn)
                    if res.get("ok"):
                        store._unified_pdk_db = res["db"]
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/verify_db":
                    db = body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db(pdk_id=store.get_active_pdk().get("pdk_id", "180nm"))
                    gt_spf = str(body.get("ground_truth_spf") or "").strip()
                    hot_spf = str(body.get("hot_ground_truth_spf") or "").strip()
                    temp_c = float(body.get("temp_c", 25.0))
                    hot_corner = normalize_beol_corner(str(body.get("hot_corner") or "RCMAX"))
                    hot_temp_c = float(body.get("hot_temp_c", 110.0))
                    double_gate = bool(body.get("double_gate", True))
                    geoms = body.get("layout_geometries") or DEMO_VERIFY_GEOMETRIES_180NM
                    if not gt_spf:
                        noise_pct = float(body.get("demo_noise_pct", 2.5))
                        gt_spf = synthesize_demo_verify_spf(db, noise_pct=noise_pct, temp_c=temp_c)
                        if bool(body.get("dual_corner_demo", True)) and not hot_spf:
                            hot_db = derive_db_at_corner(db, hot_corner)
                            hot_spf = synthesize_demo_verify_spf(hot_db, noise_pct=noise_pct + 0.6, temp_c=hot_temp_c)
                    res = verify_parasitic_db_accuracy(
                        db, ground_truth_spf=gt_spf, layout_geometries=geoms,
                        temp_c=temp_c, double_gate=double_gate,
                        hot_ground_truth_spf=hot_spf, hot_corner=hot_corner, hot_temp_c=hot_temp_c,
                    )
                    store._unified_pdk_db = res["db"]
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/predict":
                    db = body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db(pdk_id=store.get_active_pdk().get("pdk_id", "180nm"))
                    mode = str(body.get("mode") or "SCHEMATIC_ONLY").upper()
                    n_preset = str(body.get("netlist_preset") or "").strip().lower()
                    preset_map = {
                        "demo_180nm_ota": DEMO_SPICE_CURRENT_REUSE_180NM,
                        "demo_180nm_folded_cascode": (
                            "// 180nm Folded-Cascode OTA (Spectre multi= + abutment + DUMMY_TIED)\n"
                            "simulator lang=spectre\n"
                            "subckt AMP_2ND_DEMO (AVDD18 AVSS VINP VINN VO VBP VBN)\n"
                            "  MDMY (AVSS AVSS AVSS AVSS) nch w=8u l=2u multi=2 nf=1\n"
                            "  M_INP (net8 VINP vtail AVSS) nch w=6u l=2u multi=4 nf=1\n"
                            "  M_INN (net10 VINN vtail AVSS) nch w=6u l=2u multi=4 nf=1\n"
                            "  M_CAS1 (VO VBN net8 AVSS) nch w=4u l=2u multi=2 nf=1\n"
                            "  M_LD_T (VO VBP n_stack_mid AVDD18) pch w=8u l=4u multi=2 nf=1\n"
                            "  M_LD_B (n_stack_mid VBP AVDD18 AVDD18) pch w=8u l=4u multi=2 nf=1\n"
                            "ends AMP_2ND_DEMO\n"
                        ),
                        "demo_28nm_ch": DEMO_SPECTRE_DIFF_AMP_28NM,
                        "demo_12nm_inv_tia": DEMO_SPECTRE_FINFET_INV_TIA_12NM,
                        "demo_28nm_pushpull_28ma": (
                            "// 28nm 28mA Complementary Push-Pull Driver (K=3 Y-Tree AC Trunk Split + Zero-Double-Count MOM)\n"
                            "simulator lang=spectre\n"
                            "subckt DRV_PUSHPULL_28MA (VDD VSS INP INN OUTP OUTN)\n"
                            "  MN_P (OUTP INP VSS VSS) nch_lvt w=249.6u l=0.03u nf=312\n"
                            "  MP_P (OUTP INP VDD VDD) pch_lvt w=249.6u l=0.03u nf=312\n"
                            "  MN_N (OUTN INN VSS VSS) nch_lvt w=249.6u l=0.03u nf=312\n"
                            "  MP_N (OUTN INN VDD VDD) pch_lvt w=249.6u l=0.03u nf=312\n"
                            "  C_AC_P (OUTP VDD) cap_mom c=420f\n"
                            "ends DRV_PUSHPULL_28MA\n"
                        ),
                    }
                    spice_txt = str(body.get("spice_netlist") or preset_map.get(n_preset) or DEMO_SPICE_CURRENT_REUSE_180NM)
                    geoms = body.get("layout_geometries") or DEMO_VERIFY_GEOMETRIES_180NM
                    fp_state = store.get_snapshot() if mode == "FLOORPLAN_PREROUTE" else None
                    corner = str(body.get("corner") or "").strip() or None
                    temp_c = float(body.get("temp_c", 25.0))
                    double_gate = bool(body.get("double_gate", True))
                    apply_cpe_dedup = bool(body.get("apply_cpe_dedup", True))
                    include_ind = bool(body.get("include_inductance", True))
                    dg_frac = body.get("double_gate_frac")
                    res = predict_circuit_from_unified_db(
                        db=db, mode=mode, spice_netlist=spice_txt,
                        layout_geometries=geoms, floorplan_state=fp_state,
                        corner=corner, temp_c=temp_c, double_gate=double_gate,
                        apply_cpe_dedup=apply_cpe_dedup, include_inductance=include_ind,
                        double_gate_frac=float(dg_frac) if dg_frac is not None else None,
                        continuous_solver_mode=bool(body.get("continuous_solver_mode", False)),
                        i_branch_ma=float(body.get("i_branch_ma", 0.0)),
                        enable_ytree_split=bool(body.get("enable_ytree_split", True)),
                        n_power_towers=int(body.get("n_power_towers", 1)),
                        layout_access_style=str(body.get("layout_access_style") or "HORIZONTAL_COMB"),
                        em_auto_bus=bool(body.get("em_auto_bus", True)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/gbw_advise":
                    pid = str(body.get("pdk_id") or "").strip()
                    db = build_default_unified_db(pid, str(body.get("corner") or "RCMAX")) if pid else (body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db("12nm", "RCMAX"))
                    res = recommend_gbw_optimal_geometry(
                        db=db,
                        n_fingers_per_dev=int(body.get("n_fingers_per_dev", 96)),
                        wf_um=float(body.get("wf_um", 0.4)),
                        r_drv_ohm=float(body.get("r_drv_ohm", 28.0)),
                        r_load_ohm=float(body.get("r_load_ohm", 55.0)),
                        av_mag=float(body.get("av_mag", 2.2)),
                        i_branch_ma=float(body.get("i_branch_ma", 10.0)),
                        topology=str(body.get("topology") or "cmos_comp"),
                        temp_c=float(body.get("temp_c", 110.0)),
                        corner=str(body.get("corner") or "").strip() or None,
                        layout_access_style=str(body.get("layout_access_style") or "HORIZONTAL_COMB"),
                        sweep_nfin=bool(body.get("sweep_nfin", False)),
                        nfin_candidates=body.get("nfin_candidates"),
                        em_auto_bus=bool(body.get("em_auto_bus", True)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/vg_load":
                    pid = str(body.get("pdk_id") or "").strip()
                    db = build_default_unified_db(pid, str(body.get("corner") or "RCMAX")) if pid else (body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db("12nm", "RCMAX"))
                    res = eval_vg_diff_load_parasitics(
                        db=db,
                        r_base_stripes=int(body.get("r_base_stripes", 6)),
                        zq_stripes=tuple(int(x) for x in (body.get("zq_stripes") or [8, 4, 2, 1])),
                        sw_total_w_um=float(body.get("sw_total_w_um", 24.0)),
                        s_diff_um=float(body.get("s_diff_um", 1.2)),
                        n_towers=int(body.get("n_towers", 2)),
                        temp_c=float(body.get("temp_c", 110.0)),
                        corner=str(body.get("corner") or "").strip() or None,
                    )
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/dual_temp_tcr":
                    pid = str(body.get("pdk_id") or "12nm").strip()
                    cor = normalize_beol_corner(str(body.get("corner") or "RCMAX"))
                    t_cold = float(body.get("temp_cold_c", 25.0))
                    t_hot = float(body.get("temp_hot_c", 110.0))
                    db = build_default_unified_db(pid, cor) if body.get("pdk_id") else (body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db("12nm", cor))
                    spf_c = str(body.get("spf_cold") or "").strip() or synthesize_demo_testkey_spf(pdk_id=pid, corner=cor, tool_style="STARRC", temp_c=t_cold)
                    spf_h = str(body.get("spf_hot") or "").strip() or synthesize_demo_testkey_spf(pdk_id=pid, corner=cor, tool_style="STARRC", temp_c=t_hot)
                    res = calibrate_dual_temp_tcr_from_spfs(db, spf_c, spf_h, temp_cold_c=t_cold, temp_hot_c=t_hot)
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/em_audit":
                    pid = str(body.get("pdk_id") or "").strip()
                    db = build_default_unified_db(pid, str(body.get("corner") or "RCMAX")) if pid else (body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db("12nm", "RCMAX"))
                    t_c = float(body.get("temp_c", 110.0))
                    res = audit_em_and_irdrop_110c(
                        db=db,
                        i_dc_ma=float(body.get("i_dc_ma", 22.0)),
                        width_um=float(body.get("width_um", 0.88)),
                        layer=str(body.get("layer") or "M3"),
                        length_um=float(body.get("length_um", 30.0)),
                        temp_c=t_c,
                        safety_factor=float(body.get("safety_factor", 1.5)),
                        corner=str(body.get("corner") or "").strip() or None,
                    )
                    res["towers_sweep"] = [eval_multitower_vbus_r(db, n_towers=nt, temp_c=t_c) for nt in (1, 2, 3, 4, 8)]
                    self._send_json(res)
                    return

                if path == "/api/pdk/v2/continuity":
                    pid = str(body.get("pdk_id") or "").strip()
                    db = build_default_unified_db(pid, str(body.get("corner") or "RCMAX")) if pid else (body.get("db") or getattr(store, "_unified_pdk_db", None) or build_default_unified_db("12nm", "RCMAX"))
                    res = audit_continuity_and_zero_branch(
                        db=db,
                        n_start=int(body.get("n_start", 24)),
                        n_stop=int(body.get("n_stop", 360)),
                        n_step=int(body.get("n_step", 2)),
                        wf_um=float(body.get("wf_um", 0.4)),
                        temp_c=float(body.get("temp_c", 110.0)),
                    )
                    self._send_json(res)
                    return

                if path in ("/api/libmgr/load_design", "/api/libmgr/peek_view", "/api/libmgr/open_cell_smart"):
                    srv = store.get_servers_info()["active_server"]
                    lib_raw = str(body.get("lib", "")).strip()
                    lib = pathlib.Path(lib_raw).name if ("/" in lib_raw or "\\" in lib_raw) else lib_raw
                    if (
                        not lib
                        or lib.lower() in ("01_gds", "gds", "gds_stream", "gds_live", "colayout_signoff", "analogcosim_signoff")
                        or not re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,63}$", lib)
                    ):
                        snap_proj = store.get_snapshot().get("project") or {}
                        cand_proj_lib = str(snap_proj.get("oa_library") or "").strip()
                        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,63}$", cand_proj_lib) or cand_proj_lib.lower() in ("01_gds", "gds", "gds_stream", "gds_live"):
                            cand_proj_lib = ""
                        lib = str(srv.get("oa_lib") or cand_proj_lib or "DEMO_RF_LIB").strip()
                    cell = str(body.get("cell", "")).strip()
                    wd = str(body.get("work_dir", "")).strip()
                    force_ref = bool(body.get("force_refresh"))
                    srv_id = str(srv.get("id", "local"))
                    pdk_id = store.get_active_pdk().get("pdk_id", "130nm")
                    peek_cache = getattr(store, "_peek_cache", None)
                    if peek_cache is None:
                        peek_cache = {}
                        store._peek_cache = peek_cache
                    cache_dir = ROOT_DIR / "data" / "oa_peek_cache"
                    cache_dir.mkdir(parents=True, exist_ok=True)

                    def _load_cached_or_remote(v_try: str) -> Dict[str, Any]:
                        ckey = (srv_id, wd or srv.get("work_dir", ""), lib, cell, v_try)
                        if not force_ref:
                            # Stale-While-Revalidate (SWR): return local memory/disk cache in <0.05s with ZERO blocking SSH!
                            if ckey in peek_cache:
                                return peek_cache[ckey]
                            cand_prefixes = [srv_id, "remote_eda_default", "remote_eda_host", "local_only"]
                            seen_p = set()
                            for pfx in cand_prefixes:
                                if pfx in seen_p:
                                    continue
                                seen_p.add(pfx)
                                sfn = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{pfx}__{lib}__{cell}__{v_try}.json")
                                df = cache_dir / sfn
                                if df.is_file() and (time.time() - df.stat().st_mtime < 30 * 86400):
                                    try:
                                        cp = json.loads(df.read_text(encoding="utf-8"))
                                        if cp.get("ok") and cp.get("state") and cp.get("oa"):
                                            peek_cache[ckey] = cp
                                            # If disk cache is >90s old, gently nudge background auto-sync without blocking click!
                                            if time.time() - df.stat().st_mtime > 90:
                                                try: store.auto_sync.trigger_async()
                                                except Exception: pass
                                            return cp
                                    except Exception:
                                        pass
                        oa_obj = load_oa_design_readonly(srv, lib, cell, v_try, work_dir_override=wd)
                        st_obj = convert_oa_snapshot_to_colayout_state(oa_obj, pdk_id)
                        pl = {"ok": True, "state": st_obj, "oa": oa_obj, "oa_mtime": time.time()}
                        if len(peek_cache) > 64:
                            peek_cache.clear()
                        peek_cache[ckey] = pl
                        sfn_cur = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{srv_id}__{lib}__{cell}__{v_try}.json")
                        try:
                            (cache_dir / sfn_cur).write_text(json.dumps(pl, ensure_ascii=False), encoding="utf-8")
                        except Exception:
                            pass
                        return pl

                    def _list_avail_views() -> Optional[set]:
                        wd_eff = (wd or str(srv.get("work_dir") or "")).strip().rstrip("/")
                        cand_dirs = [f"{wd_eff}/{lib}"] if wd_eff else []
                        for lp_try in cand_dirs:
                            try:
                                v_res = list_views_in_cell(srv, lp_try, cell, local_browse_root=store.browse_root)
                                raw_v = v_res.get("views") or []
                                out = {v["name"] if isinstance(v, dict) else str(v) for v in raw_v if v}
                                if out:
                                    return out
                            except Exception:
                                pass
                        try:
                            libs_res = list_libraries(srv, work_dir_override=wd_eff, local_browse_root=store.browse_root)
                            for item in (libs_res.get("libraries") or []):
                                if item.get("name") == lib and item.get("path"):
                                    v_res2 = list_views_in_cell(srv, item["path"], cell, local_browse_root=store.browse_root)
                                    raw_v2 = v_res2.get("views") or []
                                    return {v["name"] if isinstance(v, dict) else str(v) for v in raw_v2 if v}
                        except Exception:
                            pass
                        return None

                    if path == "/api/libmgr/load_design":
                        view = str(body.get("view", "layout")).strip()
                        pl = _load_cached_or_remote(view)
                        res = store.set_live_oa_design(json.loads(json.dumps(pl["state"])))
                        res["oa"] = pl["oa"]
                        self._send_json(res)
                        return

                    if path == "/api/libmgr/peek_view":
                        view = str(body.get("view", "schematic_lvs")).strip()
                        alt = "schematic" if view == "schematic_lvs" else "schematic_lvs"
                        pl = None
                        last_exc: Optional[Exception] = None

                        def _has_disk_peek(v_chk: str) -> bool:
                            return any(
                                (cache_dir / re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{p}__{lib}__{cell}__{v_chk}.json")).is_file()
                                for p in (srv_id, "remote_eda_default", "remote_eda_host", "local_only")
                            )

                        # Fast path: check disk/memory cache first without any SSH!
                        if not force_ref:
                            for v_cand in (view, alt, "cdl_schematic"):
                                if (srv_id, wd or srv.get("work_dir", ""), lib, cell, v_cand) in peek_cache or _has_disk_peek(v_cand):
                                    try:
                                        pl = _load_cached_or_remote(v_cand)
                                        break
                                    except Exception as exc:
                                        last_exc = exc

                        # If not cached yet, check lightweight OA view directory listing (0.2s) before booting Virtuoso!
                        if pl is None:
                            avail_sch_views = _list_avail_views()
                            for v_cand in ([view, alt] if view != alt else [view]):
                                if avail_sch_views is not None and v_cand not in avail_sch_views:
                                    continue
                                try:
                                    pl = _load_cached_or_remote(v_cand)
                                    break
                                except Exception as exc:
                                    last_exc = exc

                        # Fallback for standalone GDS/Signoff cells (e.g. ESD_40fF): synthesize Analog Canvas schematic from 03_lvs/*.cdl!
                        if pl is None:
                            cdl_pl = load_signoff_cdl_schematic(srv, cell, lib_name=lib, pdk_id=pdk_id, work_dir=wd)
                            if cdl_pl and cdl_pl.get("ok"):
                                pl = cdl_pl
                                ckey_cdl = (srv_id, wd or srv.get("work_dir", ""), lib, cell, "cdl_schematic")
                                peek_cache[ckey_cdl] = pl
                                for v_save in ("cdl_schematic", view):
                                    sfn_cdl = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{srv_id}__{lib}__{cell}__{v_save}.json")
                                    try:
                                        (cache_dir / sfn_cdl).write_text(json.dumps(pl, ensure_ascii=False), encoding="utf-8")
                                    except Exception:
                                        pass

                        if pl is None:
                            raise last_exc or KeyError(f"未在库 {lib} 或签核目录中找到单元 {cell} 的原理图/CDL 网表")
                        self._send_json(pl)
                        return

                    # /api/libmgr/open_cell_smart — Double-click any floorplan module/inductor/subcell to jump into its layout!
                    pref_view = str(body.get("view", "layout")).strip() or "layout"
                    avail_views: Optional[set] = None
                    last_lay_exc: Optional[Exception] = None
                    for lay_v in ([pref_view] if pref_view != "layout" else ["layout", "layout_v45", "layout_fp"]):
                        # Fast path: check disk cache first; if not cached, check directory view list (0.2s) before spawning Virtuoso!
                        has_cached = any(
                            (cache_dir / re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{p}__{lib}__{cell}__{lay_v}.json")).is_file()
                            for p in (srv_id, "remote_eda_default", "remote_eda_host", "local_only")
                        )
                        if not has_cached and not force_ref:
                            if avail_views is None:
                                avail_views = _list_avail_views()
                            if avail_views is not None and lay_v not in avail_views:
                                continue
                        try:
                            pl = _load_cached_or_remote(lay_v)
                            res = store.set_live_oa_design(json.loads(json.dumps(pl["state"])))
                            oa_obj = pl["oa"]
                            paired_sch = oa_obj.get("paired_sch_view") or pl["state"].get("paired_sch_view") or "schematic_lvs"
                            res["oa"] = oa_obj
                            res["opened_kind"] = "layout"
                            res["lib"] = lib
                            res["cell"] = cell
                            res["view"] = lay_v
                            res["paired_sch_view"] = paired_sch
                            self._send_json(res)
                            return
                        except Exception as exc:
                            last_lay_exc = exc
                            continue
                    # Fast schematic fallback (0.2s directory check instead of 15s headless Virtuoso boot!)
                    if avail_views is None:
                        avail_views = _list_avail_views()
                    for sch_v in ("schematic_lvs", "schematic"):
                        has_sch_cache = any(
                            (cache_dir / re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{p}__{lib}__{cell}__{sch_v}.json")).is_file()
                            for p in (srv_id, "remote_eda_default", "remote_eda_host", "local_only")
                        )
                        if has_sch_cache or (avail_views and sch_v in avail_views):
                            self._send_json({
                                "ok": True,
                                "opened_kind": "schematic_only",
                                "lib": lib,
                                "cell": cell,
                                "sch_view": sch_v,
                            })
                            return
                    if last_lay_exc:
                        raise RuntimeError(f"读取 {lib}/{cell} 失败: {last_lay_exc}")
                    raise KeyError(f"未在库 {lib} 中找到模块 {cell} 的版图或原理图视图")

                if path == "/api/libmgr/restore_main":
                    self._send_json(store.restore_base_project())
                    return

                if path == "/api/signoff/approve":
                    srv = store.get_servers_info()["active_server"]
                    res = save_signoff_manifest_approval(
                        srv=srv,
                        cell_name=str(body.get("cell", "")).strip(),
                        invoked_files=body.get("invoked_files") or {},
                        approval_status=str(body.get("status", "APPROVED")).strip().upper(),
                        human_notes=str(body.get("notes", "")).strip(),
                        work_dir=str(body.get("work_dir", "")).strip(),
                    )
                    self._send_json(res)
                    return

                if path == "/api/signoff/load_gds":
                    import base64 as _b64
                    pdk = store.get_active_pdk()
                    srv = store.get_servers_info()["active_server"]
                    gds_b64 = str(body.get("gds_base64", "")).strip()
                    gds_path = str(body.get("gds_path", "")).strip()
                    cell_ovr = str(body.get("cell", "")).strip()
                    if gds_b64:
                        raw_bytes = _b64.b64decode(gds_b64)
                        src_lbl = gds_path or "Uploaded_Local.gds"
                    else:
                        raw_bytes = fetch_gds_from_server(srv, gds_path)
                        src_lbl = gds_path
                    oa_hint = str(srv.get("oa_lib") or "DEMO_RF_LIB").strip()
                    new_state = parse_gds_bytes_to_colayout_state(
                        raw_bytes, active_pdk=pdk, source_path=src_lbl, cell_override=cell_ovr, oa_lib_hint=oa_hint
                    )
                    res = store.set_live_oa_design(new_state)
                    res["gds_summary"] = new_state.get("gds_summary", {})
                    self._send_json(res)
                    return

                if path == "/api/signoff/project_spf":
                    srv = store.get_servers_info()["active_server"]
                    spf_path = str(body.get("spf_path", "")).strip()
                    txt = get_cached_spf_text(spf_path)
                    if not txt:
                        txt = pull_remote_text_file(srv, spf_path)
                    src_name = pathlib.Path(spf_path).name or spf_path
                    res = store.apply_live_spf(txt, source_name=src_name)
                    res["spf_path"] = spf_path
                    self._send_json(res)
                    return

                if path == "/api/signoff/scan_candidates":
                    srv = store.get_servers_info()["active_server"]
                    res = scan_signoff_candidates(
                        srv=srv,
                        cell_filter=str(body.get("cell_filter", "")).strip(),
                        work_dir=str(body.get("work_dir", "")).strip(),
                        max_depth=int(body.get("max_depth", 4) or 4),
                    )
                    self._send_json(res)
                    return

                if path == "/api/signoff/inspect_selected":
                    srv = store.get_servers_info()["active_server"]
                    res = inspect_selected_signoff_files(
                        srv=srv,
                        selections=body.get("selections") or [],
                        work_dir=str(body.get("work_dir", "")).strip(),
                    )
                    self._send_json(res)
                    return

                if path == "/api/signoff/auto_discover_decks":
                    srv = store.get_servers_info()["active_server"]
                    pdk = store.get_active_pdk()
                    roots_raw = str(body.get("search_roots", "")).strip()
                    roots = [r.strip() for r in roots_raw.split(",") if r.strip()] if roots_raw else None
                    res = auto_discover_signoff_decks(
                        srv=srv,
                        active_pdk=pdk,
                        cell_name=str(body.get("cell", "")).strip(),
                        work_dir=str(body.get("work_dir", "")).strip(),
                        search_roots=roots,
                    )
                    self._send_json(res)
                    return

                if path == "/api/signoff/organize_files":
                    srv = store.get_servers_info()["active_server"]
                    res = organize_signoff_files(
                        srv=srv,
                        cell_name=str(body.get("cell", "")).strip(),
                        files=body.get("files") or [],
                        work_dir=str(body.get("work_dir", "")).strip(),
                        use_symlink=bool(body.get("use_symlink", True)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/local/load_file":
                    # Company-server / local mode: safely read a user-selected simulation file inside browse_root
                    fp_raw = str(body.get("path", "")).strip()
                    if not fp_raw:
                        raise ValueError("path is required")
                    target = pathlib.Path(fp_raw).resolve()
                    try:
                        target.relative_to(store.browse_root)
                    except ValueError:
                        raise PermissionError(f"File outside allowed browse root ({store.browse_root}) blocked")
                    if not target.is_file():
                        raise KeyError(f"File not found: {target}")
                    if target.stat().st_size > MAX_BODY_BYTES:
                        raise ValueError(f"File exceeds {MAX_BODY_BYTES // (1024*1024)} MB safety limit")
                    ext = target.suffix.lower()
                    if ext in (".spf", ".dspf"):
                        txt = target.read_text(encoding="utf-8", errors="ignore")
                        res = store.apply_live_spf(txt, source_name=target.name)
                        res["file_kind"] = "SPF"
                        res["file_name"] = target.name
                        self._send_json(res)
                        return
                    if ext in (".sum", ".rep", ".summary"):
                        txt = target.read_text(encoding="utf-8", errors="ignore")
                        res = parse_calibre_drc_summary(txt)
                        res["file_kind"] = "DRC_SUM"
                        res["file_name"] = target.name
                        self._send_json(res)
                        return
                    if ext in (".s2p", ".s3p"):
                        f0 = float(body.get("f0_ghz", 28.0))
                        res = parse_touchstone_file(str(target), f0_ghz=f0)
                        res["file_kind"] = "SPARAM"
                        res["file_name"] = target.name
                        self._send_json(res)
                        return
                    if ext in (".map", ".tf", ".drc", ".json") or target.name == "cds.lib":
                        txt = target.read_text(encoding="utf-8", errors="ignore")[:20000]
                        self._send_json({
                            "ok": True, "file_kind": "TEXT_CONFIG",
                            "file_name": target.name, "preview": txt,
                        })
                        return
                    raise ValueError(f"Unsupported simulation file extension: {ext}")

                if path == "/api/tcoil_gsgsg":
                    pdk = store.get_active_pdk()
                    res = optimize_gsgsg_tcoil(
                        gsgsg_pitch_um=float(body.get("gsgsg_pitch_um", 100.0)),
                        pad_size_um=float(body.get("pad_size_um", 50.0)),
                        cpw_len_um=float(body.get("cpw_len_um", 45.0)),
                        c_pad_ff=float(body.get("c_pad_ff", 30.0)),
                        c_esd_ff=float(body.get("c_esd_ff", 55.0)),
                        c_load_ff=float(body.get("c_load_ff", 45.0)),
                        r_term_ohm=float(body.get("r_term_ohm", 50.0)),
                        role=str(body.get("role", "RX_IN")),
                        damping_zeta=float(body.get("damping_zeta", 0.866)),
                        i_dc_ma=float(body.get("i_dc_ma", 1.2)),
                        i_rms_ma=float(body.get("i_rms_ma", 2.0)),
                        hbm_kv=float(body.get("hbm_kv", 2.0)),
                        pdk_profile=pdk,
                    )
                    self._send_json(res)
                    return

                if path == "/api/parse_spf":
                    spf_text = str(body.get("spf_text", ""))
                    ablation_mode = str(body.get("ablation_mode", "")).upper()
                    target_net = str(body.get("target_net", "")).strip()
                    if not spf_text.strip():
                        raise ValueError("spf_text cannot be empty")
                    if target_net:
                        validate_ident(target_net.replace("/", "_").replace("-", "_"), "target_net")
                    res = store.apply_live_spf(spf_text)
                    if ablation_mode in ("C_ONLY", "R_ONLY", "NO_C_NET"):
                        res["ablation_preview"] = generate_ablation_spf(
                            spf_text, mode=ablation_mode, target_net=target_net
                        )[:4000]
                    self._send_json(res)
                    return

                if path == "/api/clear_spf":
                    store.clear_live_spf()
                    self._send_json({"ok": True})
                    return

                if path == "/api/parse_drc":
                    sum_text = str(body.get("sum_text", ""))
                    if not sum_text.strip():
                        raise ValueError("sum_text cannot be empty")
                    self._send_json(parse_calibre_drc_summary(sum_text))
                    return

                if path == "/api/supervisor/sync_bus":
                    self._send_json(store.supervisor.sync_bus())
                    return

                if path == "/api/supervisor/init_bus":
                    self._send_json(store.supervisor.init_bus())
                    return

                if path == "/api/supervisor/audit":
                    self._send_json(store.supervisor.run_audit(body))
                    return

                if path == "/api/supervisor/resolve":
                    self._send_json(store.supervisor.resolve(body))
                    return

                if path == "/api/supervisor/bind_owner":
                    self._send_json(store.supervisor.set_owner_binding(
                        str(body.get("block_id", "")).strip(),
                        str(body.get("owner_conversation_id", "")).strip(),
                    ))
                    return

                if path == "/api/supervisor/push_wechat":
                    kind = str(body.get("kind", "briefing") or "briefing")
                    md_txt = store.build_markdown_report() if kind.strip().lower() in ("report_md", "report") else ""
                    self._send_json(
                        store.supervisor.push_wechat(
                            custom_text=str(body.get("text", "")),
                            kind=kind,
                            file_path=str(body.get("file_path", "")),
                            report_markdown=md_txt,
                        )
                    )
                    return

                if path == "/api/supervisor/watcher":
                    self._send_json(store.supervisor.set_watcher(
                        bool(body.get("enabled", False)),
                        float(body.get("interval_s", 15.0)),
                    ))
                    return

                if path == "/api/assistant/ask":
                    snap = store.get_snapshot()
                    pdk = store.get_active_pdk()
                    aud = run_selectable_audit(snap, pdk_profile=pdk)
                    sup = store.supervisor.get_status()
                    res = answer_platform_question(
                        question=str(body.get("question", "")),
                        ui_context=body.get("ui_context") or {},
                        project_state=snap,
                        supervisor_status=sup,
                        audit_summary=aud,
                    )
                    self._send_json(res)
                    return

                if path == "/api/autosync/now":
                    if body.get("wait"):
                        self._send_json(store.auto_sync.run_sync_once())
                    else:
                        store.auto_sync.trigger_async()
                        st = store.auto_sync.get_status()
                        st["triggered"] = True
                        self._send_json(st)
                    return

                if path == "/api/assistant/execute":
                    actions = body.get("actions")
                    if not isinstance(actions, list):
                        raise ValueError("actions must be a list")
                    handlers = {
                        "sync_bus": lambda p: store.supervisor.sync_bus(),
                        "init_bus": lambda p: store.supervisor.init_bus(),
                        "run_gate_audit": lambda p: store.supervisor.run_audit(p),
                        "resolve_gate": lambda p: store.supervisor.resolve(p),
                        "push_wechat": lambda p: store.supervisor.push_wechat(
                            custom_text=str((p or {}).get("text", "")),
                            kind=str((p or {}).get("kind", "briefing") or "briefing"),
                            file_path=str((p or {}).get("file_path", "")),
                            report_markdown=(
                                store.build_markdown_report()
                                if str((p or {}).get("kind", "")).strip().lower() in ("report_md", "report")
                                else ""
                            ),
                        ),
                        "set_module_permission": lambda p: store.update_module({
                            "actor": "human",
                            "module_id": (p or {}).get("module_id", ""),
                            "agent_permission": (p or {}).get("agent_permission", "READ_ONLY"),
                        }),
                        "create_ai_task": lambda p: store.create_agent_task(p or {}),
                        "save_design_intent": lambda p: store.update_design_intent(p or {}),
                        "auto_tighten_floorplan": lambda p: store.auto_tighten_floorplan(p or {}),
                        "backannotate_surrogate": lambda p: store.backannotate_compact_surrogate(p or {}),
                    }
                    self._send_json(execute_assistant_actions(actions, handlers))
                    return

                self._send_json({"error": f"Unknown POST endpoint: {path}"}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self._send_json({"error": f"Internal server error: {exc}"}, status=500)

    return CoLayoutHandler


def pick_free_port(host: str, preferred_port: int) -> int:
    """If preferred_port is busy, smoothly pick the next available port (preferred..preferred+34)."""
    if preferred_port == 0:
        return 0
    for p in range(preferred_port, preferred_port + 35):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, p))
                return p
            except OSError:
                continue
    return 0


def create_server(host: str, port: int, state_path: pathlib.Path,
                  web_dir: pathlib.Path, sparam_dir: Optional[pathlib.Path] = None,
                  servers_path: Optional[pathlib.Path] = None,
                  browse_root: Optional[pathlib.Path] = None) -> ThreadingHTTPServer:
    store = ProjectStore(
        state_path=state_path, sparam_dir=sparam_dir,
        servers_path=servers_path, browse_root=browse_root,
    )
    handler_cls = make_handler(store, web_dir)
    httpd = ThreadingHTTPServer((host, port), handler_cls)
    httpd.store = store
    return httpd


def main():
    parser = argparse.ArgumentParser(description="AnalogCoSim — 模拟芯片设计联合AI仿真平台 Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1; use 0.0.0.0 only inside trusted company LAN)")
    parser.add_argument("--port", type=int, default=8765, help="Preferred port (auto-falls back if busy when --auto-port)")
    parser.add_argument("--auto-port", action="store_true", help="Automatically choose next free port if preferred port is busy")
    parser.add_argument("--auto-open", action="store_true", help="Automatically open default web browser to the running URL")
    parser.add_argument("--state", default=str(ROOT_DIR / "data" / "v19_project_state.json"))
    parser.add_argument("--servers", default=str(ROOT_DIR / "data" / "servers_config.json"))
    parser.add_argument("--browse-root", default="", help="Allowed root folder for server-internal simulation file picker (defaults to user home)")
    parser.add_argument("--web", default=str(ROOT_DIR / "web"))
    parser.add_argument("--sparam-dir", default="<WORK_DIR>/sparam")
    args = parser.parse_args()

    sp_dir = pathlib.Path(args.sparam_dir) if args.sparam_dir and os.path.isdir(args.sparam_dir) else None
    b_root = pathlib.Path(args.browse_root) if args.browse_root and os.path.isdir(args.browse_root) else None
    chosen_port = pick_free_port(args.host, args.port) if args.auto_port else args.port
    httpd = create_server(args.host, chosen_port, pathlib.Path(args.state), pathlib.Path(args.web), sp_dir, pathlib.Path(args.servers), b_root)
    actual_port = httpd.server_address[1]
    disp_host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    url = f"http://{disp_host}:{actual_port}"
    print(f"[AnalogCoSim] Running on {url} (Bind: {args.host}:{actual_port}, BrowseRoot: {b_root or pathlib.Path.home()})", flush=True)
    if getattr(httpd, "store", None) is not None:
        httpd.store.auto_sync.start(initial_delay_s=1.0)
    if args.auto_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[AnalogCoSim] Shutting down cleanly.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
