# -*- coding: utf-8 -*-
"""
supervisor_dispatcher.py — Independent Read-Only Window-D Reviewer,
Owner-Window Rejection Dispatcher, Stage-Gate Watcher, and WeChat Briefing
Notifier for「模拟芯片设计联合AI仿真平台」.
"""
import json
import os
import pathlib
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from backend.bus_supervisor import (
    ProjectBusClient,
    audit_block_a_active,
    audit_block_b_emx,
    audit_block_c_topsim,
    audit_block_p_presim,
    build_three_part_briefing,
    detect_state_drift,
    evaluate_stage_gate,
    resolve_escalation,
)

WECHAT_PUSH_SCRIPT = (
    pathlib.Path.home()
    / ".gemini"
    / "config"
    / "sidecars"
    / "wechat-antigravity-bot"
    / "wechat_push.mjs"
)
DEFAULT_NODE_EXE = shutil.which("node") or (r"D:\node.exe" if os.path.isfile(r"D:\node.exe") else "node")


def _find_node_exe() -> str:
    if os.path.isfile(DEFAULT_NODE_EXE):
        return DEFAULT_NODE_EXE
    return shutil.which("node") or "node"


def dispatch_window_d_review(block_id: str, audit_result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Optionally spawn an independent READ-ONLY Window-D Antigravity conversation
    to perform senior-reviewer sanity checks on the deterministic evidence packet.
    Gracefully degrades to DRY_RUN_OFFLINE when LS env vars are absent.
    """
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        return {
            "dispatched": False,
            "mode": "DRY_RUN_OFFLINE",
            "reason": "当前进程未注入 ANTIGRAVITY_LS_ADDRESS / CSRF_TOKEN，已完成本地确定性硬证据审计。",
        }

    prompt = (
        f"你是【模拟芯片设计联合AI仿真平台】的独立第三方只读监理（窗口 D）。\n"
        f"铁律：对所有主力设计库与 OA 视图严格只读，严禁修改任何工程文件。\n"
        f"请复核板块 {block_id} 的硬证据审计数据包，确认是否存在物理矛盾或遗漏边界：\n"
        f"{json.dumps(audit_result, ensure_ascii=False, indent=2)[:4000]}"
    )
    payload = json.dumps({
        "title": f"[第三方监理D] {block_id} 独立复核",
        "model": "flash",
        "tags": ["supervisor", "readonly-audit", block_id],
        "prompt": [{"text": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
            conv_id = (data.get("conversation") or {}).get("id", "")
            return {"dispatched": True, "mode": "CONVERSATION_SERVICE", "conversation_id": conv_id}
    except Exception as exc:
        return {"dispatched": False, "mode": "CONVERSATION_SERVICE_ERR", "reason": str(exc)}


def dispatch_rejection_to_owner(block: Dict[str, Any], findings: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Send a structured rejection ticket back to the module's registered owner window
    via `agentapi send-message --as-user`. Never writes directly to primary libraries.
    """
    conv_id = str(block.get("owner_conversation_id", "")).strip()
    agentapi_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if not conv_id:
        return {
            "dispatched": False,
            "mode": "QUEUED_IN_COLAYOUT",
            "reason": f"未绑定 {block.get('owner_window', '')} 的 owner_conversation_id，返工单已写入 CoLayout 任务列。",
        }
    if not agentapi_exe and not shutil.which("agentapi"):
        return {
            "dispatched": False,
            "mode": "QUEUED_IN_COLAYOUT",
            "reason": "当前环境未挂载 agentapi，返工单已写入 CoLayout 任务列等待原窗口拉取。",
        }

    issues_txt = "\n".join(
        f"- [{f.get('severity')}] {f.get('id')}: {f.get('summary')} | 建议: {f.get('fix_hint', '')}"
        for f in findings
    )
    msg = (
        f"[第三方监理打回通知 · 第 {block.get('audit_round', 1)}/{block.get('max_rounds', 2)} 轮]\n"
        f"板块 {block.get('label', '')} 未通过硬证据门禁，请按以下原始问题单在所属沙盒/工程内修复后重提 READY_FOR_AUDIT：\n"
        f"{issues_txt}"
    )
    exe = agentapi_exe or "agentapi"
    cmd = [exe, "agentapi", "send-message", "--as-user", "--", conv_id, msg] if agentapi_exe else [
        exe, "send-message", "--as-user", "--", conv_id, msg
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        return {
            "dispatched": proc.returncode == 0,
            "mode": "AGENTAPI",
            "conversation_id": conv_id,
            "output": (proc.stdout or proc.stderr).strip()[:300],
        }
    except Exception as exc:
        return {"dispatched": False, "mode": "AGENTAPI_ERR", "reason": str(exc)}


def push_briefing_to_wechat(text: str, image_path: str = "", file_path: str = "") -> Dict[str, Any]:
    """Push 3-part supervisor briefing (or optional image/file) via wechat_push.mjs."""
    if not WECHAT_PUSH_SCRIPT.is_file():
        return {"ok": False, "reason": f"未找到微信推送脚本: {WECHAT_PUSH_SCRIPT}"}

    node_exe = _find_node_exe()
    cmd = [node_exe, str(WECHAT_PUSH_SCRIPT)]
    if image_path:
        cmd.extend(["--image", image_path, "--caption", text[:500]])
    elif file_path:
        cmd.extend(["--file", file_path, "--caption", text[:500]])
    else:
        cmd.extend(["--text", text])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            return {"ok": False, "returncode": proc.returncode, "reason": err or out or "wechat_push 退出非零"}
        try:
            parsed = json.loads(out.splitlines()[-1]) if out else {"ok": True}
        except Exception:
            parsed = {"ok": True, "raw": out}
        return parsed
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


class SupervisorManager:
    """High-level coordinator uniting ProjectBus, Gate Auditors, Dispatcher & Watcher."""

    def __init__(
        self,
        get_state_fn: Callable[[], Dict[str, Any]],
        get_active_server_fn: Callable[[], Dict[str, Any]],
        on_task_created_fn: Optional[Callable[[str, str, str], None]] = None,
        bus_dir: Optional[pathlib.Path] = None,
    ):
        self.bus = ProjectBusClient(local_bus_dir=bus_dir)
        self._get_state = get_state_fn
        self._get_server = get_active_server_fn
        self._on_task_created = on_task_created_fn
        self._lock = threading.RLock()
        self._watcher_thread: Optional[threading.Thread] = None
        self._watcher_stop = threading.Event()
        self._last_watcher_run = ""

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            snap = self.bus.read_bus_snapshot()
            st = self._get_state()
            drifts = detect_state_drift(st, snap)
            briefing = build_three_part_briefing(st, snap, drifts=drifts)
            return {
                "platform_name": "模拟芯片设计联合AI仿真平台",
                "bus": {
                    "local_bus_dir": snap["local_bus_dir"],
                    "remote_bus_dir": snap["remote_bus_dir"],
                    "files_present": snap["files_present"],
                    "lock_warnings": snap["lock_warnings"],
                    "current_state_md": snap["current_state_md"],
                    "locked_params": snap["locked_params"],
                    "window_locks_md": snap["window_locks_md"],
                    "changelog_md": snap["changelog_md"],
                },
                "gate_status": snap["gate_status"],
                "role_contracts": snap.get("role_contracts") or {},
                "drifts": drifts,
                "briefing": briefing,
                "watcher_running": bool(self._watcher_thread and self._watcher_thread.is_alive()),
                "last_watcher_run": self._last_watcher_run,
            }

    def sync_bus(self) -> Dict[str, Any]:
        with self._lock:
            srv = self._get_server()
            sync_res = self.bus.sync_from_server(srv)
            status = self.get_status()
            status["sync_mode"] = sync_res.get("sync_mode", "LOCAL_ONLY")
            status["synced_files"] = sync_res.get("synced_files", [])
            status["sync_note"] = sync_res.get("sync_note", "")
            return status

    def init_bus(self) -> Dict[str, Any]:
        with self._lock:
            res = self.bus.bootstrap_bus_templates(self._get_state())
            status = self.get_status()
            status["init_created"] = res["created"]
            return status

    def run_audit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            block_id = str(payload.get("block_id", "")).strip()
            evidence = payload.get("evidence") or {}
            artifact_paths = payload.get("artifact_paths") or {}
            spawn_window_d = bool(payload.get("spawn_window_d", False))
            auto_push_wechat = bool(payload.get("push_wechat", False))

            snap = self.bus.read_bus_snapshot()
            locked_params = snap.get("locked_params") or {}

            if block_id == "P_PRE_SIM":
                audit_res = audit_block_p_presim(evidence, locked_params=locked_params)
            elif block_id == "A_ACTIVE_LAYOUT":
                audit_res = audit_block_a_active(evidence, locked_params=locked_params)
            elif block_id == "B_EMX_PASSIVE":
                audit_res = audit_block_b_emx(evidence)
            elif block_id == "C_TOP_POSTSIM":
                expected = {}
                gate_blocks = (snap.get("gate_status") or {}).get("blocks") or {}
                a_spf = ((gate_blocks.get("A_ACTIVE_LAYOUT") or {}).get("artifact_paths") or {}).get("spf")
                b_snp = ((gate_blocks.get("B_EMX_PASSIVE") or {}).get("artifact_paths") or {}).get("snp")
                if a_spf:
                    expected["A_SPF"] = a_spf
                if b_snp:
                    expected["B_SNP"] = b_snp
                expected.update(payload.get("expected_artifacts") or {})
                audit_res = audit_block_c_topsim(evidence, expected_artifacts=expected)
            else:
                raise KeyError(
                    f"Unknown block_id '{block_id}'. Must be P_PRE_SIM, A_ACTIVE_LAYOUT, B_EMX_PASSIVE, or C_TOP_POSTSIM."
                )

            window_d_info = dispatch_window_d_review(block_id, audit_res) if spawn_window_d else {"dispatched": False, "mode": "NOT_REQUESTED"}
            gate_out = evaluate_stage_gate(
                self.bus,
                block_id=block_id,
                audit_result=audit_res,
                artifact_paths=artifact_paths or None,
            )
            blk = gate_out["block"]

            dispatch_info: Dict[str, Any] = {"dispatched": False, "mode": "NONE"}
            if blk["state"] == "AUDIT_REJECT":
                p01 = [f for f in audit_res.get("findings", []) if f.get("severity") in ("P0", "P1")]
                dispatch_info = dispatch_rejection_to_owner(blk, p01)
                if self._on_task_created and p01:
                    summary_txt = "; ".join(f"[{f['severity']}] {f['summary']}" for f in p01[:4])
                    self._on_task_created(
                        block_id,
                        f"ThirdPartyGate R{blk['audit_round']}",
                        f"第三方监理打回（第{blk['audit_round']}轮）：{summary_txt} 【严禁在旧版图打补丁，必须从零规范修复并重新交卷】",
                    )

            status = self.get_status()
            wechat_res = None
            if auto_push_wechat and blk["state"] in ("SIGNED_OFF", "ESCALATED_TO_USER"):
                wechat_res = push_briefing_to_wechat(status["briefing"]["text_report"])

            return {
                "ok": True,
                "block_id": block_id,
                "audit_result": audit_res,
                "block": blk,
                "window_d_dispatch": window_d_info,
                "owner_dispatch": dispatch_info,
                "wechat_push": wechat_res,
                "status": status,
            }

    def resolve(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            block_id = str(payload.get("block_id", "")).strip()
            decision = str(payload.get("decision", "")).strip()
            comment = str(payload.get("comment", "")).strip()
            resolve_escalation(self.bus, block_id, decision, comment)
            return {"ok": True, "status": self.get_status()}

    def set_owner_binding(self, block_id: str, owner_conversation_id: str) -> Dict[str, Any]:
        with self._lock:
            gate = self.bus.ensure_gate_status()
            if block_id not in gate["blocks"]:
                raise KeyError(f"Unknown block_id: {block_id}")
            gate["blocks"][block_id]["owner_conversation_id"] = owner_conversation_id.strip()
            self.bus.save_gate_status(gate)
            return {"ok": True, "block": gate["blocks"][block_id]}

    def resolve_push_target(
        self,
        kind: str = "briefing",
        file_path: str = "",
        custom_text: str = "",
        report_markdown: str = "",
    ) -> Dict[str, Any]:
        """Resolve local attachment/briefing payload for WeChat delivery."""
        acs_root = pathlib.Path(__file__).resolve().parent.parent
        k = (kind or "briefing").strip().lower()
        status = self.get_status()
        caption = custom_text.strip() or status["briefing"]["text_report"]

        target: Optional[pathlib.Path] = None
        if k in ("snapshot", "html"):
            target = acs_root / "AnalogCoSim_Dashboard_Snapshot.html"
            if not custom_text.strip():
                caption = "📊 AnalogCoSim 交互式离线工程快照（可在手机微信直接点开或转发）"
        elif k in ("share_zip", "share", "zip"):
            target = acs_root / "AnalogCoSim_Portable_Share.zip"
            if not custom_text.strip():
                caption = "📦 AnalogCoSim 脱敏可移植分享包（可在微信直接保存或转发同事）"
        elif k in ("report_md", "report"):
            base_dir = self.bus.local_bus_dir.parent if getattr(self.bus, "local_bus_dir", None) else (acs_root / "data")
            base_dir.mkdir(parents=True, exist_ok=True)
            target = base_dir / "AnalogCoSim_Review_Report.md"
            md_body = (report_markdown or "").strip() or caption
            target.write_text(md_body, encoding="utf-8")
            if not custom_text.strip():
                caption = "📝 AnalogCoSim 全流程签核审查报告（Markdown 附件）"
        elif k in ("custom_file", "file") or file_path.strip():
            raw = file_path.strip()
            if not raw:
                return {"ok": False, "kind": k, "reason": "未提供本地文件路径 file_path"}
            target = pathlib.Path(raw).expanduser().resolve()
        else:
            return {"ok": True, "kind": "briefing", "mode": "text", "text": caption}

        if not target.is_file():
            return {"ok": False, "kind": k, "file_path": str(target), "reason": f"未找到可发送文件: {target.name}"}

        img_exts = {".png", ".jpg", ".jpeg", ".webp"}
        mode = "image" if target.suffix.lower() in img_exts else "file"
        return {
            "ok": True,
            "kind": k,
            "mode": mode,
            "file_path": str(target),
            "file_name": target.name,
            "text": caption,
        }

    def push_wechat(
        self,
        custom_text: str = "",
        kind: str = "briefing",
        file_path: str = "",
        report_markdown: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            resolved = self.resolve_push_target(
                kind=kind,
                file_path=file_path,
                custom_text=custom_text,
                report_markdown=report_markdown,
            )
            if not resolved.get("ok"):
                return {
                    "ok": False,
                    "kind": resolved.get("kind", kind),
                    "wechat_result": {"ok": False, "reason": resolved.get("reason", "文件解析失败")},
                }
            if resolved["mode"] == "image":
                res = push_briefing_to_wechat(resolved["text"], image_path=resolved["file_path"])
            elif resolved["mode"] == "file":
                res = push_briefing_to_wechat(resolved["text"], file_path=resolved["file_path"])
            else:
                res = push_briefing_to_wechat(resolved["text"])
            return {
                "ok": bool(res.get("ok")),
                "kind": resolved["kind"],
                "mode": resolved["mode"],
                "file_name": resolved.get("file_name", ""),
                "wechat_result": res,
                "sent_preview": resolved["text"][:300],
            }

    def set_watcher(self, enabled: bool, interval_s: float = 15.0) -> Dict[str, Any]:
        with self._lock:
            gate = self.bus.ensure_gate_status()
            gate["watcher_enabled"] = bool(enabled)
            self.bus.save_gate_status(gate)
            if enabled and not (self._watcher_thread and self._watcher_thread.is_alive()):
                self._watcher_stop.clear()
                self._watcher_thread = threading.Thread(
                    target=self._watcher_loop,
                    args=(max(3.0, float(interval_s)),),
                    daemon=True,
                )
                self._watcher_thread.start()
            elif not enabled:
                self._watcher_stop.set()
            return {"ok": True, "watcher_enabled": bool(enabled), "watcher_running": bool(enabled)}

    def _watcher_loop(self, interval_s: float) -> None:
        while not self._watcher_stop.is_set():
            try:
                gate = self.bus.ensure_gate_status()
                for bid, blk in (gate.get("blocks") or {}).items():
                    if blk.get("state") == "READY_FOR_AUDIT":
                        ev = blk.get("staged_evidence") or {}
                        self.run_audit({"block_id": bid, "evidence": ev, "push_wechat": True})
                        self._last_watcher_run = f"{bid} @ {time.strftime('%H:%M:%S')}"
            except Exception:
                pass
            self._watcher_stop.wait(interval_s)
