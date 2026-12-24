# -*- coding: utf-8 -*-
"""
bus_supervisor.py — Shared PROJECT_BUS Client, Deterministic Hard-Evidence
Gate Auditor (Blocks A / B / C), 2-Round Circuit Breaker, and 3-Part Audit
Briefing Generator for「模拟芯片设计联合AI仿真平台」.

Zero third-party dependencies (100% Python 3 stdlib).
"""
import copy
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from backend.remote_connector import (
    _build_ssh_base_cmd,
    build_remote_env_preamble,
    pull_remote_text_file,
)
from backend.signoff_manager import (
    parse_calibre_drc_sum_full,
    parse_calibre_lvs_report,
    parse_starrc_spf_full,
)

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_BUS_CACHE_DIR = ROOT_DIR / "data" / "project_bus_cache"
DEFAULT_REMOTE_BUS_DIR = "<WORK_DIR>/PROJECT_BUS"

GATE_STATES = {
    "WORKING",
    "READY_FOR_AUDIT",
    "AUDIT_PASS",
    "AUDIT_REJECT",
    "ESCALATED_TO_USER",
    "SIGNED_OFF",
}

BLOCK_ORDER = (
    "P_PRE_SIM",
    "A_ACTIVE_LAYOUT",
    "B_EMX_PASSIVE",
    "C_TOP_POSTSIM",
)

DEFAULT_BLOCKS = {
    "P_PRE_SIM": {
        "label": "窗口 P · 前仿电路定参、TB搭建与眼图精调",
        "owner_window": "win_pre",
        "owner_conversation_id": "",
        "state": "WORKING",
        "audit_round": 0,
        "max_rounds": 2,
        "artifact_paths": {},
        "artifact_sha256": "",
        "last_verdict": "",
        "last_audit_at": "",
        "findings": [],
        "intercepted_issues": [],
        "pending_decisions": [],
    },
    "A_ACTIVE_LAYOUT": {
        "label": "窗口 A · 有源版图与 StarRC PEX",
        "owner_window": "win_lay",
        "owner_conversation_id": "",
        "state": "WORKING",
        "audit_round": 0,
        "max_rounds": 2,
        "artifact_paths": {},
        "artifact_sha256": "",
        "last_verdict": "",
        "last_audit_at": "",
        "findings": [],
        "intercepted_issues": [],
        "pending_decisions": [],
    },
    "B_EMX_PASSIVE": {
        "label": "窗口 B · EMX 无源电感/T-Coil",
        "owner_window": "win_emx",
        "owner_conversation_id": "",
        "state": "WORKING",
        "audit_round": 0,
        "max_rounds": 2,
        "artifact_paths": {},
        "artifact_sha256": "",
        "last_verdict": "",
        "last_audit_at": "",
        "findings": [],
        "intercepted_issues": [],
        "pending_decisions": [],
    },
    "C_TOP_POSTSIM": {
        "label": "窗口 C · 顶层后仿回归",
        "owner_window": "win_sim",
        "owner_conversation_id": "",
        "state": "WORKING",
        "audit_round": 0,
        "max_rounds": 2,
        "artifact_paths": {},
        "artifact_sha256": "",
        "last_verdict": "",
        "last_audit_at": "",
        "findings": [],
        "intercepted_issues": [],
        "pending_decisions": [],
    },
}

DEFAULT_ROLE_CONTRACTS = {
    "schema_version": "1.0",
    "purpose": "消除多窗口互相踩踏、消灭低价值反复确认、明确免请示自主决策区与2轮熔断上报红线。",
    "global_workflow_rules": [
        "单单元单写者：严禁跨窗口修改他方资产，遇活锁绝不强删 .cdslck。",
        "先单点快证伪，再铺全量矩阵：任何大改动先跑 1 个最快代表点（核心点或最差角），确认物理方向有效后再跑全 AGC 档位与全 PVT 角。",
        "不猜不问即可拍板：凡属于本角色「免请示自主决策区」的工艺网格、偶指拆分、TB 标准、容差与自包含归档问题，直接执行并写日志，禁止停下来向用户反复确认。",
        "连卡 2 次即停摊牌：同一报错或指标停滞连续 2 轮，必须停止盲试，打包原始 log + 已证实根因 + 候选方案上报用户。",
    ],
    "roles": {
        "P_PRE_SIM": {
            "title": "窗口 P · 前仿电路与 TB 设计师",
            "exclusive_write_scope": [
                "原理图 schematic 与 schematic_lvs（含前仿占位 C_PRE_* / 清理脚本）",
                "前仿测试台 TB_*、maestro.sdb & active.state 同步",
                "经监理 D 放行后更新 01_LOCKED_PARAMS.json",
            ],
            "forbidden_scope": [
                "禁止修改有源版图与 EMX 无源模型",
                "禁止自审自批前仿放行，禁止放宽 reltol/gmin 凑眼图，禁止残留 STB 断环大电感至 tran",
            ],
            "auto_decide_without_asking": [
                "电阻自动量化到 10nm 网格且满足 segL >= segW；MOM lr 取整半/整十分位且 m 取偶数",
                "百指高速管自动按 N_tot = m * nf 偶数甜点拆分（nf∈[10,20], m∈[4,8]），匹配管自动对齐偶指",
                "最高增益满足系统上限后，自动停止堆砌过剩增益，优先转化为贝塞尔平坦度、眼图质量（压低 Split/Thk/OS、抬高 RLM）与低功耗",
                "发现上升/下降沿不对称或眼顶凹陷时，自动按 5 步法医归因（先关/开噪声，再测 Ov_step/GD，再逐级 Vpp/RLM 解剖）并直接调整",
                "自动同步 maestro.sdb 与 active.state，自动跑 schCheck(0/0) 与 createNetlist(0/0)",
            ],
            "must_escalate_rules": [
                "需突破系统功耗/面积/带宽/眼图既定目标或修改外部封装/PD/ESD 假设时，上报用户",
                "收到 C 端反哺的 02_PEX_SURROGATE.scs 后若无法在不破系统边界下救回，上报多档帕累托方案供用户拍板",
            ],
            "handoff_contract": [
                "schCheck & createNetlist (0/0) 报告",
                "Maestro 导出网表头 + Spectre .log（reltol<=1e-3, 全核心管 region==2）",
                "已挂载 02_PEX_SURROGATE.scs / 真实 C_pd+C_pad+C_esd 的 CLEAN+NOISE 双跑结果",
                "全 AGC 档位 + 全 PVT 角指标表（必含 ZT/Vpp/MinEH/EW/Rib/Split/Thk/RLM/OS/Dent/Pk/ΔGD）",
            ],
        },
        "A_ACTIVE_LAYOUT": {
            "title": "窗口 A · 有源版图与 StarRC PEX 设计师",
            "exclusive_write_scope": [
                "有源模块版图（TIA_1A / LSA / GM_CORE / BIAS 等）",
                "StarRC PEX 提取（RCMAX_ccworst）与最新 .spf 产物",
            ],
            "forbidden_scope": [
                "禁止修改 01_LOCKED_PARAMS.json 锁定的器件尺寸与 fingers 总数",
                "禁止在旧版图局部挪线打补丁（必须 mode='w' 白纸参数化重建），禁止强删 .cdslck",
            ],
            "auto_decide_without_asking": [
                "严格执行高速线最短 > 对称匹配 > 紧凑 > 低速线、奇数层纵/偶数层横（Odd-V / Even-H）",
                "直接落实 0-nm 齐平零外凸（ViaOverhangs=0）、每处换层>=2孔、110°C EM 阶梯汇流与双端栅连接",
                "直接按 ABBA/共质心/Dummy gate_skip 接死规则重绘以清零非密度 DRC、LVS、Antenna 与真实 ERC 隐患",
                "单模块提取严格剔除自身 C_PRE_* 并 100% 保留未铺版块与对称臂 C_PRE_*",
            ],
            "must_escalate_rules": [
                "若按锁定器件参数无法塞进 Floorplan 边框或寄生无法压至目标以内，禁止擅自改管子，立即上报",
            ],
            "handoff_contract": [
                "Calibre LVS .report (CORRECT)",
                "Calibre DRC/ANT .sum (Non-Density DRC=0, Antenna=0)",
                "Calibre ERC 报告（0 真实电学隐患）",
                "StarRC RCMAX_ccworst .spf 及 C_PRE_* 留存边界清单",
            ],
        },
        "B_EMX_PASSIVE": {
            "title": "窗口 B · EMX 无源电感 / T-Coil 设计师",
            "exclusive_write_scope": [
                "TCOIL / IND 无源版图与 EMX 3D 电磁提取",
                "自包含 .s2p/.s3p/.s4p 模型（归档于 <lib>/<cell>/）",
            ],
            "forbidden_scope": [
                "禁止长期指向临时 EMX_work 路径",
                "禁止擅改外部 GSGSG 标准探针 Pitch（锁定 100/125/150 µm）",
            ],
            "auto_decide_without_asking": [
                "默认锁定 RCMAX_ccworst 作为主力签核提取角，并在 FF 角补抽一份 TYPICAL 模型防高 Q 过峰",
                "非对称 T-Coil 按 MFED 最大平坦群延时目标收玫，Pad 侧 L1 按 EM + 2kV HBM 浪涌加宽",
                "自动筛查 16 电感互耦 K > 1 与无源性/互易性，异常直接调线宽/距离重跑",
            ],
            "must_escalate_rules": [
                "若遇到面积与 Q/带宽不可调和的物理地板冲突或 Re[Z] <= 0，立即上报",
            ],
            "handoff_contract": [
                "自包含 .sNp Touchstone（无源性 PASS、明确参考地、RCMAX_ccworst + FF TYPICAL）",
                "无源模块 DRC=0 与 LVS/EM 浪涌核验摘要",
            ],
        },
        "C_TOP_POSTSIM": {
            "title": "窗口 C · 顶层后仿与回归工程师",
            "exclusive_write_scope": [
                "顶层测试台回归网表、仿真输出与全区段汇总表",
                "向 02_PEX_SURROGATE.scs 输出真实寄生反哺代理（只供 P 联合调参用）",
            ],
            "forbidden_scope": [
                "严格只读 P 的电路、A 的版图、B 的电感——发现寄生退化禁止自己去改管子或挪线",
                "禁止只跑好看子区间掩盖最差档位/最差角，禁止省略 Vpp，禁止放宽 reltol/gmin",
            ],
            "auto_decide_without_asking": [
                "自动核对并切换网表 include 至 A/B 最新时间戳的 .spf / .sNp 与 Extracted View",
                "先跑最差/代表性 1 点快速证伪，有效后再全量铺开 G0..G13 与全 PVT + MC 回归",
                "发现后仿相对前仿异常变好（如 BW 反升 >5%）时，自动跑 C_ONLY/R_ONLY 寄生消融定位原因",
            ],
            "must_escalate_rules": [
                "后仿全维度达标即交 D 终审；若确认必须改 01_LOCKED_PARAMS.json 才能救回，打包消融证据上报用户拍板回退给 P",
            ],
            "handoff_contract": [
                "Spectre 网表头（含完整 include 路径与 Config View）",
                "Spectre .log（标准容差 + dcOp 收敛 + region==2）",
                "全档位 + 全 PVT 眼图全列指标表（含 ZT/Vpp/MinEH/EW/RLM/OS）",
            ],
        },
        "D_SUPERVISOR": {
            "title": "窗口 D · 独立第三方只读监理（平台门禁）",
            "exclusive_write_scope": [
                "04_GATE_STATUS.json、CHANGELOG.md 与三段式《审计简报》",
            ],
            "forbidden_scope": [
                "对所有 OA 主力库、原理图、版图、TB 与仿真网表严格只读！严禁直接替 A/B/C/P 改图",
            ],
            "auto_decide_without_asking": [
                "直查磁盘原始 log/report/.spf/.sNp，不轻信文字总结",
                "遇到 P0/P1 且 round < 2 时，自动生成带原始报错行的返工工单派回原窗口，无需打扰用户",
            ],
            "must_escalate_rules": [
                "遇 P2 级参数/权衡/物理反常，或同一板块连续打回 >= 2 轮，立即硬熔断并推送简报至用户微信",
            ],
            "handoff_contract": [
                "三段式《监理审计简报》：一、全区间硬指标快照；二、已拦截闭环问题清单；三、需人工拍板项",
            ],
        },
    },
}


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_text(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".bus_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


# =============================================================================
# 1. PROJECT_BUS Sync, Lock Compatibility & Drift Detection
# =============================================================================
class ProjectBusClient:
    """Manages local/remote PROJECT_BUS files and 04_GATE_STATUS.json state machine."""

    BUS_FILES = (
        "00_CURRENT_STATE.md",
        "01_LOCKED_PARAMS.json",
        "02_PEX_SURROGATE.scs",
        "03_WINDOW_LOCKS.md",
        "02_WINDOW_LOCKS.md",
        "04_GATE_STATUS.json",
        "05_ROLE_CONTRACTS.json",
        "CHANGELOG.md",
    )

    def __init__(
        self,
        local_bus_dir: Optional[pathlib.Path] = None,
        remote_bus_dir: str = DEFAULT_REMOTE_BUS_DIR,
    ):
        self.local_bus_dir = (local_bus_dir or DEFAULT_BUS_CACHE_DIR).resolve()
        self.remote_bus_dir = remote_bus_dir.rstrip("/")
        self.local_bus_dir.mkdir(parents=True, exist_ok=True)

    def ensure_gate_status(self) -> Dict[str, Any]:
        gate_path = self.local_bus_dir / "04_GATE_STATUS.json"
        if gate_path.is_file():
            try:
                data = json.loads(gate_path.read_text(encoding="utf-8"))
                blocks = data.setdefault("blocks", {})
                for bid, bdef in DEFAULT_BLOCKS.items():
                    if bid not in blocks:
                        blocks[bid] = copy.deepcopy(bdef)
                    else:
                        for k, v in bdef.items():
                            blocks[bid].setdefault(k, copy.deepcopy(v))
                data.setdefault("schema_version", "1.0")
                data.setdefault("bus_dir", self.remote_bus_dir)
                data.setdefault("intercepted_history", [])
                data.setdefault("watcher_enabled", False)
                return data
            except Exception:
                pass
        fresh = {
            "schema_version": "1.0",
            "updated_at": _now_str(),
            "bus_dir": self.remote_bus_dir,
            "watcher_enabled": False,
            "blocks": copy.deepcopy(DEFAULT_BLOCKS),
            "intercepted_history": [],
        }
        _atomic_write_json(gate_path, fresh)
        return fresh

    def save_gate_status(self, data: Dict[str, Any]) -> Dict[str, Any]:
        data["updated_at"] = _now_str()
        _atomic_write_json(self.local_bus_dir / "04_GATE_STATUS.json", data)
        return data

    def ensure_role_contracts(self) -> Dict[str, Any]:
        p = self.local_bus_dir / "05_ROLE_CONTRACTS.json"
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        data = copy.deepcopy(DEFAULT_ROLE_CONTRACTS)
        data["updated_at"] = _now_str()
        _atomic_write_json(p, data)
        return data

    def bootstrap_bus_templates(self, project_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Create missing standard PROJECT_BUS skeleton files locally without overwriting existing ones."""
        created: List[str] = []
        self.ensure_gate_status()
        if not (self.local_bus_dir / "05_ROLE_CONTRACTS.json").is_file():
            self.ensure_role_contracts()
            created.append("05_ROLE_CONTRACTS.json")
        else:
            self.ensure_role_contracts()

        proj = (project_state or {}).get("project") or {}
        top_core = proj.get("top_core", "SKY130_WB_TIA_TOP")
        oa_lib = proj.get("oa_library", "<WORK_DIR>/DEMO_RF_LIB")

        skeletons = {
            "00_CURRENT_STATE.md": (
                f"# PROJECT_BUS 全局唯一真理看板\n\n"
                f"- 主力设计库: `{oa_lib}` (`{top_core}`)\n"
                f"- 流程门禁: `P_PRE_SIM` → `A_ACTIVE_LAYOUT` + `B_EMX_PASSIVE` → `C_TOP_POSTSIM`\n"
                f"- 规则依据: `05_ROLE_CONTRACTS.json`（单写者互斥 + 免请示自主决策 + 2轮熔断）\n"
            ),
            "01_LOCKED_PARAMS.json": json.dumps({
                "schema_version": "1.0",
                "locked_by": "P_PRE_SIM",
                "updated_at": _now_str(),
                "devices": {},
                "notes": "窗口 P 通过 P_PRE_SIM 门禁后在此锁定器件尺寸与偏置，窗口 A/B 严格只读执行。",
            }, ensure_ascii=False, indent=2),
            "02_PEX_SURROGATE.scs": (
                "// Version-controlled PEX surrogate caps/resistors fed back from C/A to P\n"
                "// Example: C_PRE_TIA_IN (IN AVSS) capacitor c=20f\n"
            ),
            "03_WINDOW_LOCKS.md": (
                "# 多窗口单写者互斥锁表 (03_WINDOW_LOCKS.md)\n\n"
                "| 窗口 | 角色 | 唯一可写资产 | 沙盒目录 | 锁状态 |\n"
                "| :--- | :--- | :--- | :--- | :--- |\n"
                "| 窗口 P | 前仿电路与TB | schematic / schematic_lvs / TB_* / 01_LOCKED_PARAMS.json | `.tmp/win_pre` | IDLE |\n"
                "| 窗口 A | 有源版图与PEX | TIA_1A / LSA / GM_CORE 版图与 .spf | `.tmp/win_lay` | IDLE |\n"
                "| 窗口 B | EMX无源电感 | TCOIL / IND 版图与 .sNp | `.tmp/win_emx` | IDLE |\n"
                "| 窗口 C | 顶层后仿回归 | 顶层回归网表与 02_PEX_SURROGATE.scs (对P/A/B只读) | `.tmp/win_sim` | IDLE |\n"
                "| 窗口 D | 第三方只读监理 | 仅写 04_GATE_STATUS.json / CHANGELOG.md (主力库只读) | `.tmp/audit` | ACTIVE |\n"
            ),
            "CHANGELOG.md": f"# PROJECT_BUS 签核变更流水\n\n- [{_now_str()}] 初始化 00~05 总线协议与 P/A/B/C/D 行为契约。\n",
        }
        for fname, content in skeletons.items():
            fp = self.local_bus_dir / fname
            if not fp.is_file():
                _atomic_write_text(fp, content)
                created.append(fname)
        return {"created": created, "bus_dir": str(self.local_bus_dir)}

    def read_bus_snapshot(self) -> Dict[str, Any]:
        """Read all cached/local PROJECT_BUS files without failing on missing optional ones."""
        gate = self.ensure_gate_status()
        role_contracts = self.ensure_role_contracts()
        files_present: Dict[str, bool] = {}
        contents: Dict[str, str] = {}
        for name in self.BUS_FILES:
            p = self.local_bus_dir / name
            files_present[name] = p.is_file()
            if p.is_file():
                contents[name] = p.read_text(encoding="utf-8", errors="ignore")

        locked_params: Dict[str, Any] = {}
        if contents.get("01_LOCKED_PARAMS.json"):
            try:
                locked_params = json.loads(contents["01_LOCKED_PARAMS.json"])
            except Exception as exc:
                locked_params = {"_parse_error": str(exc)}

        lock_warnings: List[str] = []
        has_03 = files_present.get("03_WINDOW_LOCKS.md", False)
        has_02 = files_present.get("02_WINDOW_LOCKS.md", False)
        cur_md = contents.get("00_CURRENT_STATE.md", "")
        if has_02 and has_03:
            lock_warnings.append(
                "同时存在 02_WINDOW_LOCKS.md 与 03_WINDOW_LOCKS.md，存在双锁分裂风险，请归并为唯一锁文件。"
            )
        elif has_02 and not has_03 and ("02_WINDOW_LOCKS.md" not in cur_md):
            lock_warnings.append(
                "检测到 02_WINDOW_LOCKS.md 而缺少 03_WINDOW_LOCKS.md（总线编号与规则不统一，建议统一命名防止多窗口读写错锁文件）"
            )

        locks_text = contents.get("03_WINDOW_LOCKS.md") or contents.get("02_WINDOW_LOCKS.md") or ""
        return {
            "local_bus_dir": str(self.local_bus_dir),
            "remote_bus_dir": self.remote_bus_dir,
            "files_present": files_present,
            "lock_warnings": lock_warnings,
            "current_state_md": contents.get("00_CURRENT_STATE.md", ""),
            "locked_params": locked_params,
            "pex_surrogate_scs": contents.get("02_PEX_SURROGATE.scs", ""),
            "window_locks_md": locks_text,
            "changelog_md": contents.get("CHANGELOG.md", ""),
            "gate_status": gate,
            "role_contracts": role_contracts,
        }

    def sync_from_server(self, srv: Dict[str, Any]) -> Dict[str, Any]:
        """Pull PROJECT_BUS files from remote SSH server into local cache (read-only on server)."""
        if not srv or srv.get("mode") != "SSH":
            snap = self.read_bus_snapshot()
            snap["sync_mode"] = "LOCAL_ONLY"
            snap["synced_files"] = [k for k, v in snap["files_present"].items() if v]
            snap["sync_note"] = "当前为纯本地模式，直接读取本地 PROJECT_BUS 缓存。"
            return snap

        if srv.get("work_dir"):
            self.remote_bus_dir = f"{str(srv['work_dir']).rstrip('/')}/PROJECT_BUS"

        # Probe which files exist under remote_bus_dir
        cmd_base = _build_ssh_base_cmd(srv, timeout_s=8)
        probe_py = (
            "import json,os;"
            f"d={json.dumps(self.remote_bus_dir)};"
            "out={f:os.path.isfile(os.path.join(d,f)) for f in "
            f"{json.dumps(list(self.BUS_FILES))}"
            "};"
            "print(json.dumps({'exists':os.path.isdir(d),'files':out}))"
        )
        remote_cmd = build_remote_env_preamble(srv) + f"python3 -c {json.dumps(probe_py)}"
        proc = subprocess.run(
            cmd_base + [remote_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"SSH 探测 PROJECT_BUS 失败: {(proc.stderr or proc.stdout).strip()}")

        probe = json.loads(proc.stdout.strip().splitlines()[-1])
        synced: List[str] = []
        if probe.get("exists"):
            remote_files = probe.get("files") or {}
            for fname, ok in remote_files.items():
                if not ok:
                    continue
                txt = pull_remote_text_file(srv, f"{self.remote_bus_dir}/{fname}")
                _atomic_write_text(self.local_bus_dir / fname, txt)
                synced.append(fname)
            # Prune stale local duplicate lock file so server lock filename is single source of truth
            if remote_files.get("02_WINDOW_LOCKS.md") and not remote_files.get("03_WINDOW_LOCKS.md"):
                (self.local_bus_dir / "03_WINDOW_LOCKS.md").unlink(missing_ok=True)
            elif remote_files.get("03_WINDOW_LOCKS.md") and not remote_files.get("02_WINDOW_LOCKS.md"):
                (self.local_bus_dir / "02_WINDOW_LOCKS.md").unlink(missing_ok=True)

        snap = self.read_bus_snapshot()
        snap["sync_mode"] = "SSH_REMOTE"
        snap["remote_dir_exists"] = bool(probe.get("exists"))
        snap["synced_files"] = synced
        snap["sync_note"] = (
            f"已从 {srv.get('ssh_alias') or srv.get('host')} 同步 {len(synced)} 个总线文件。"
            if probe.get("exists")
            else f"远端目录 {self.remote_bus_dir} 尚未创建，当前使用本地门禁缓存。"
        )
        return snap

    def append_changelog(self, entry: str) -> None:
        p = self.local_bus_dir / "CHANGELOG.md"
        prev = p.read_text(encoding="utf-8", errors="ignore") if p.is_file() else "# PROJECT_BUS CHANGELOG\n\n"
        line = f"- [{_now_str()}] {entry.strip()}\n"
        _atomic_write_text(p, prev.rstrip() + "\n" + line)


def detect_state_drift(project_state: Dict[str, Any], bus_snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Detect stale fields / version drift between CoLayout UI state and signoff/bus truth."""
    drifts: List[Dict[str, Any]] = []
    proj = project_state.get("project") or {}
    post = proj.get("post_codesign_v20") or {}
    v48 = project_state.get("v20_v48_signoff") or {}

    # Known version drift pattern (e.g. post_codesign_v20=v46 vs v20_v48_signoff=v48m)
    post_pex = str(post.get("Active_PEX", ""))
    v48_tia = (v48.get("tia_layout") or {})
    v48_ver = str(v48_tia.get("version", ""))
    if post_pex and v48_ver and v48_ver not in post_pex:
        drifts.append({
            "id": "DRIFT_TIA_VERSION",
            "severity": "P0",
            "summary": f"本地看板版本漂移：post_codesign_v20 仍引用 '{post_pex}'，而 v20_v48_signoff 已推进至 '{v48_ver}' ({v48_tia.get('area_um2')} µm²)。",
            "recommendation": "同步 PROJECT_BUS 真理看板并刷新主工程指标快照。",
        })

    post_pwr = post.get("Power_mW")
    v48_pwr = (v48.get("global_codesign_oa") or {}).get("DC_POWER_mW")
    if post_pwr is not None and v48_pwr is not None and abs(float(post_pwr) - float(v48_pwr)) > 1.0:
        drifts.append({
            "id": "DRIFT_POWER_MISMATCH",
            "severity": "P0",
            "summary": f"功耗记录不一致：post_codesign_v20={post_pwr} mW vs v20_v48_signoff={v48_pwr} mW。",
            "recommendation": "统一以最新签核仿真输出为准，清理过期字段。",
        })

    for w in bus_snapshot.get("lock_warnings") or []:
        drifts.append({
            "id": "DRIFT_LOCK_FILENAME",
            "severity": "P0",
            "summary": w,
            "recommendation": "将锁表文件名统一为唯一锁文件（或与 00_CURRENT_STATE.md 保持一致）。",
        })

    # Guard against pointing local dashboard at a forbidden or superseded OA library
    locked_params = bus_snapshot.get("locked_params") or {}
    primary_oa = str(locked_params.get("primary_oa_lib", "")).strip()
    local_oa = str(proj.get("oa_library", "")).strip()
    forbidden = [str(x).strip() for x in (locked_params.get("forbidden_paths") or []) if str(x).strip()]
    if local_oa and any(local_oa.rstrip("/") == fp.rstrip("/") for fp in forbidden):
        drifts.append({
            "id": "DRIFT_FORBIDDEN_OA_LIB",
            "severity": "P0",
            "summary": f"本地看板仍绑定禁区库 '{local_oa}'，而 01_LOCKED_PARAMS.json 唯一主力库为 '{primary_oa}'。",
            "recommendation": "将本地看板 oa_library 与服务器配置对齐到最新唯一主力库。",
        })
    elif primary_oa and local_oa and local_oa.rstrip("/") != primary_oa.rstrip("/"):
        drifts.append({
            "id": "DRIFT_OA_LIB_MISMATCH",
            "severity": "P0",
            "summary": f"本地看板库 '{local_oa}' 与总线唯一主力库 '{primary_oa}' 不一致。",
            "recommendation": "同步对齐本地看板与服务器主力 OA 库配置。",
        })

    return drifts


# =============================================================================
# 2. Deterministic Hard-Evidence Auditors (Anti-"AI Fooling AI")
# =============================================================================
def _finding(
    fid: str,
    severity: str,
    category: str,
    summary: str,
    evidence: str = "",
    fix_hint: str = "",
) -> Dict[str, Any]:
    return {
        "id": fid,
        "severity": severity,  # P0 | P1 | P2
        "category": category,
        "summary": summary,
        "evidence": evidence[:500],
        "fix_hint": fix_hint,
    }


def classify_erc_findings(erc_text: str) -> Dict[str, Any]:
    """
    Classify Calibre ERC output into real electrical hazards vs waivable/cosmetic notices.
    Never blindly ignore ERC or treat total count alone as sufficient.
    """
    hazard_patterns = [
        ("SOFT_CONNECT", r"soft[\s_-]*connect"),
        ("FLOATING_WELL_SUB", r"floating[\s_-]+(?:n?well|p?well|dnw|substrate|bulk)"),
        ("WELL_BIAS_CONFLICT", r"(?:nwell|pwell|dnw).*?(?:short|conflict|multi[\s_-]?net|unconnected)"),
        ("MISSING_TAP", r"missing[\s_-]+(?:well|sub(?:strate)?)[\s_-]*tap|no[\s_-]+tap"),
        ("FLOATING_GATE", r"floating[\s_-]+gate"),
        ("UNCONNECTED_BULK", r"(?:body|bulk)[\s_-]+(?:open|floating|unconnected)"),
    ]
    waivable_patterns = [
        r"\begate\b",
        r"dummy\s+gate\s+tied",
        r"stamped\s+well\s+info",
    ]
    real_hazards: List[Dict[str, Any]] = []
    waivable: List[str] = []

    for idx, raw_line in enumerate(erc_text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        # Ignore zero-count summary lines
        if re.search(r"(?:TOTAL\s+Result\s+Count|count)\s*[:=]\s*0\b", line, re.I):
            continue
        if any(re.search(pat, line, re.I) for pat in waivable_patterns):
            waivable.append(f"L{idx}: {line}")
            continue
        for htype, hpat in hazard_patterns:
            if re.search(hpat, line, re.I):
                real_hazards.append({"type": htype, "line": idx, "text": line})
                break

    m_tot = re.search(r"TOTAL\s+ERC\s+Results\s*[:=]\s*(\d+)", erc_text, re.I)
    reported_total = int(m_tot.group(1)) if m_tot else len(real_hazards) + len(waivable)
    return {
        "reported_total": reported_total,
        "real_hazard_count": len(real_hazards),
        "real_hazards": real_hazards[:50],
        "waivable_count": len(waivable),
        "waivable_samples": waivable[:15],
    }


def _extract_mos_fingers_from_netlist(netlist_text: str) -> Dict[str, int]:
    """Sum total fingers/multiplicity per cell/subckt or instance prefix in SPICE/CDL/SPF."""
    totals: Dict[str, int] = {}
    for line in netlist_text.splitlines():
        s = line.strip()
        if not s or s.startswith("*") or s.startswith("//"):
            continue
        if not re.match(r"^[MX]\S+", s, re.I):
            continue
        toks = s.split()
        inst = toks[0]
        m_val = 1
        nf_val = 1
        mm = re.search(r"\bm\s*=\s*(\d+)", s, re.I)
        mnf = re.search(r"\bnf\s*=\s*(\d+)", s, re.I)
        if mm:
            m_val = int(mm.group(1))
        if mnf:
            nf_val = int(mnf.group(1))
        # Preserve instance name prefix (e.g. M1 or MM_IN_P_1 -> MM_IN_P)
        key = re.sub(r"(?:_\d+|<\d+>|\[\d+\])$", "", inst)
        totals[key] = totals.get(key, 0) + (m_val * nf_val)
    return totals


def audit_block_p_presim(
    evidence: Dict[str, Any],
    locked_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Hard-evidence Gate 0 audit for Window P (Pre-Sim Schematic, TB & Eye Signoff),
    grounded in local high-speed-ic-circuit-design, high-speed-eye-diagram-mastery,
    and analog-gmid-circuit-design guardrails:
      1. schCheck(0,0) + createNetlist(0,0) + Maestro sdb/active.state 0-diff
      2. TB anti-fake checks: no leftover STB 1G H inductor in tran, standard reltol/gmin,
         dcOp converged & 100% SAT (region==2), real C_pd+C_pad+C_esd & PEX surrogate mounted
      3. Eye-Quality-First mandatory gate: CLEAN+NOISE dual-run, Pk/Reb/Ov_step/GD(0.1-10G & 3-35G),
         full eye columns (incl. Vpp, Rib_R/F, Split, Thk, RLM, OS, Dent) + no asymmetric edge tail
      4. PDN/VCM_BIAS non-negative Re[Z] & schematic_lvs placeholder strip check
    """
    findings: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {}

    sch_check = evidence.get("sch_check")  # e.g. {"errors": 0, "warnings": 0}
    netlist_check = evidence.get("create_netlist")  # e.g. {"errors": 0, "warnings": 0}
    maestro_diff = evidence.get("maestro_sdb_active_diff")
    netlist_hdr = str(evidence.get("netlist_header_text", ""))
    spectre_log = str(evidence.get("spectre_log_text", ""))
    has_surrogate = evidence.get("has_pex_surrogate")
    has_noise_run = evidence.get("has_noise_run")
    has_clean_run = evidence.get("has_clean_run")
    vcm_min_rez = evidence.get("vcm_min_real_z_ohm")
    req_codes = [str(c) for c in (evidence.get("required_gain_codes") or ["G0", "G7", "G13"])]
    sim_codes = [str(c) for c in (evidence.get("simulated_gain_codes") or [])]
    req_corners = [str(c) for c in (evidence.get("required_corners") or ["TT", "FF_0C", "FF_110C", "SS_85C"])]
    sim_corners = [str(c) for c in (evidence.get("simulated_corners") or [])]
    eye_rows = evidence.get("eye_rows") or []

    if sch_check is not None:
        errs = int(sch_check.get("errors", 0))
        warns = int(sch_check.get("warnings", 0))
        metrics["sch_check"] = f"{errs}/{warns}"
        if errs > 0 or warns > 0:
            findings.append(_finding(
                "P_SCH_CHECK_DIRTY", "P0", "OA_Integrity",
                f"schCheck 未达到 (0 0) 零警告标准（当前 {errs} Err / {warns} Warn）",
                fix_hint="按 0.0625 网格修复悬空线头、短桩或标注警告后重跑 schCheck",
            ))

    if netlist_check is not None:
        nerr = int(netlist_check.get("errors", 0))
        nwarn = int(netlist_check.get("warnings", 0))
        if nerr > 0 or nwarn > 0:
            findings.append(_finding(
                "P_NETLIST_DIRTY", "P0", "OA_Integrity",
                f"createNetlist 未清零（{nerr} Err / {nwarn} Warn）",
                fix_hint="排查 CDF 参数钳位（如 segL<segW）、veriloga ahdlUpdateViewInfo 或端口不匹配",
            ))

    if maestro_diff is not None and int(maestro_diff) > 0:
        findings.append(_finding(
            "P_MAESTRO_DESYNC", "P0", "MaestroSync",
            f"maestro.sdb 与 active.state 存在 {maestro_diff} 处变量差异（打开 Maestro 会静默回退旧变量）",
            fix_hint="同步更新 maestro.sdb 与 active.state XML variableTable 后复核 0 差异",
        ))

    # TB anti-fake checks
    if netlist_hdr.strip():
        # Check for leftover huge break-loop inductor in tran/eye netlist
        if re.search(r"\b(?:1G|1e9|1000M)\b", netlist_hdr) and re.search(r"\btran\b", netlist_hdr + "\n" + spectre_log, re.I):
            findings.append(_finding(
                "P_STB_INDUCTOR_IN_TRAN", "P0", "TB_FakeTrap",
                "瞬态/眼图网表疑似残留 STB 断环大电感（1G H）",
                fix_hint="STB 断环电感严禁残留在 tran 仿真中，须使用独立 iprobe 或切换配置",
            ))
        if has_surrogate is False and not re.search(r"C_PRE_|SURROGATE", netlist_hdr, re.I):
            findings.append(_finding(
                "P_ZERO_PARASITIC_PRESIM", "P0", "TB_FakeTrap",
                "前仿网表未挂载 02_PEX_SURROGATE.scs / C_PRE_* 版图寄生占位（严禁零寄生虚高前仿）",
                fix_hint="接入 C_pd+C_pad+C_esd 与合理预估 C_PRE_* 后再锁定参数",
            ))

    if not spectre_log.strip():
        findings.append(_finding("P_LOG_MISSING", "P0", "SpectreLog", "缺少前仿 Spectre 原始 .log"))
    else:
        m_rel = re.search(r"\breltol\s*=\s*([0-9.eE+-]+)", spectre_log)
        if m_rel and float(m_rel.group(1)) > 2e-3:
            findings.append(_finding("P_RELAXED_RELTOL", "P0", "ToleranceCheat", f"前仿 reltol={m_rel.group(1)} 被放宽 (>2e-3)"))
        if re.search(r"dcOp\s+.*failed|did\s+not\s+converge", spectre_log, re.I):
            findings.append(_finding("P_DCOP_FAIL", "P0", "dcOp", "前仿 dcOp 未收敛"))
        if re.search(r"region\s*!=\s*2|subthreshold|triode|cutoff\s+detected", spectre_log, re.I):
            findings.append(_finding("P_FET_NON_SAT", "P1", "dcOp", "前仿存在核心管未处于饱和区 (region != 2)"))

    if has_clean_run is False or has_noise_run is False:
        findings.append(_finding(
            "P_MISSING_CLEAN_NOISE_PAIR", "P0", "EyeQuality",
            "缺少 CLEAN（无噪）与 NOISE（noisefmax）双对照仿真，无法区分确定性 ISI 与热噪声",
            fix_hint="同步跑 CLEAN 与 NOISE 眼图，确保无噪边沿同样极细无分叉",
        ))

    if vcm_min_rez is not None and float(vcm_min_rez) <= 0.0:
        findings.append(_finding(
            "P_VCM_NEG_REAL_Z", "P2", "Stability",
            f"高阻偏置/PDN 端口检测到负阻 min Re[Z] = {vcm_min_rez} Ω",
            fix_hint="检查 VCM_RL 与 VCM_BIAS 分离及本地 1–2kΩ+2–5pF RC 阻尼隔离",
        ))

    missing_codes = [c for c in req_codes if c not in sim_codes]
    missing_corners = [c for c in req_corners if c not in sim_corners]
    if missing_codes:
        findings.append(_finding("P_INCOMPLETE_CODES", "P0", "Coverage", f"前仿 AGC 档位不全，缺失: {', '.join(missing_codes)}"))
    if missing_corners:
        findings.append(_finding("P_INCOMPLETE_CORNERS", "P0", "Coverage", f"前仿 PVT 角不全，缺失: {', '.join(missing_corners)}"))

    # Eye-quality-first quantitative rules
    for row in eye_rows:
        code = row.get("code", "?")
        missing_cols = [
            k for k in ("code", "zt", "vpp", "mineh", "ew", "rlm", "os", "rib_r", "rib_f", "split")
            if row.get(k) in (None, "")
        ]
        if missing_cols:
            findings.append(_finding(
                "P_EYE_MISSING_COLS", "P0", "DeliverableFormat",
                f"前仿眼图 {code} 缺少强制指标: {', '.join(missing_cols)}",
                fix_hint="必须并列提供 ZT/Vpp/MinEH/EW/Rib_R/Rib_F/Split/RLM/OS",
            ))
            continue
        rib_r = float(row["rib_r"])
        rib_f = float(row["rib_f"])
        if min(rib_r, rib_f) > 0 and max(rib_r, rib_f) / min(rib_r, rib_f) > 2.2:
            findings.append(_finding(
                "P_EYE_EDGE_ASYMMETRY", "P1", "EyeQuality",
                f"前仿无噪眼图 {code} 上升/下降沿严重不对称 (Rib_R={rib_r}, Rib_F={rib_f})",
                fix_hint="按眼图 Step 3 做逐级 Vpp/RLM 解剖并提高过驱动 Vov（忌盲加末级指宽）",
            ))
        if float(row["rlm"]) < 0.90:
            findings.append(_finding(
                "P_EYE_LOW_RLM", "P1", "EyeQuality",
                f"前仿 {code} RLM={row['rlm']} < 0.90（外眼压缩严重）",
                fix_hint="核查中间级摆幅 ≤500mVpp 与局部负反馈/电流分配",
            ))
        if float(row["os"]) > 10.0:
            findings.append(_finding(
                "P_EYE_HIGH_OS", "P1", "EyeQuality",
                f"前仿 {code} 过冲 OS={row['os']}% > 10%（易砸出眼弧凹陷）",
                fix_hint="按贝塞尔平坦模板错峰调整 CTLE CS1>CS2>CS3",
            ))

    metrics["simulated_codes"] = sim_codes
    metrics["simulated_corners"] = sim_corners
    return {"block_id": "P_PRE_SIM", "metrics": metrics, "findings": findings}


def audit_block_a_active(
    evidence: Dict[str, Any],
    locked_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Hard-evidence audit for Window A (Active Layout + StarRC PEX):
      - Calibre LVS == CORRECT + Port/Net/Inst match
      - Calibre DRC non_density == 0 & Antenna == 0
      - Deep ERC real hazards == 0
      - StarRC .spf metadata + C_PRE_* retention boundary check
      - Cross-check against 01_LOCKED_PARAMS.json
    """
    findings: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {}

    lvs_text = str(evidence.get("lvs_report_text", ""))
    drc_text = str(evidence.get("drc_sum_text", ""))
    ant_text = str(evidence.get("ant_sum_text", ""))
    erc_text = str(evidence.get("erc_report_text", ""))
    spf_text = str(evidence.get("spf_text", ""))
    c_pre_removed = [str(x) for x in (evidence.get("c_pre_removed") or [])]
    c_pre_retained = [str(x) for x in (evidence.get("c_pre_retained") or [])]
    laid_out_blocks = {str(x) for x in (evidence.get("laid_out_blocks") or [])}
    unlaid_blocks = {str(x) for x in (evidence.get("unlaid_blocks") or [])}

    # 1. LVS check
    if not lvs_text.strip():
        findings.append(_finding("A_LVS_MISSING", "P0", "LVS", "缺少原始 LVS 报告，无法放行", fix_hint="提供 Calibre .lvs.report 原文"))
    else:
        lvs = parse_calibre_lvs_report(lvs_text, evidence.get("lvs_path", ""))
        metrics["lvs_verdict"] = lvs["verdict"]
        metrics["lvs_instances"] = lvs["instances"]
        if lvs["verdict"] != "CORRECT":
            findings.append(_finding(
                "A_LVS_FAIL", "P0", "LVS",
                f"LVS 结论为 {lvs['verdict']}（非 CORRECT）",
                evidence=f"layout={lvs['layout_name']} ports={lvs['ports']} nets={lvs['nets']} inst={lvs['instances']}",
                fix_hint="排查 LVS 不一致网表并重跑提取",
            ))

    # 2. DRC non-density check
    if not drc_text.strip():
        findings.append(_finding("A_DRC_MISSING", "P0", "DRC", "缺少原始 Calibre DRC .sum 报告", fix_hint="提供 .drc.summary 原文"))
    else:
        drc = parse_calibre_drc_sum_full(drc_text, evidence.get("drc_path", ""))
        metrics["drc_non_density_failed"] = drc["non_density_failed"]
        metrics["drc_density_failed"] = drc["density_failed"]
        if drc["non_density_failed"] > 0:
            non_dens_list = [v for v in drc["violations"] if not v["is_density"]][:5]
            top_v = ", ".join(f"{v['rule']}({v['count']})" for v in non_dens_list)
            findings.append(_finding(
                "A_DRC_HARD_FAIL", "P0", "DRC",
                f"存在 {drc['non_density_failed']} 条非密度硬 DRC 违例",
                evidence=top_v,
                fix_hint="在版图窗口 A 用 mode='w' 规范重建并清零非密度 DRC",
            ))

    # 3. Antenna check (if provided)
    if ant_text.strip():
        ant = parse_calibre_drc_sum_full(ant_text, evidence.get("ant_path", ""))
        metrics["antenna_failed"] = ant["non_density_failed"]
        if ant["non_density_failed"] > 0:
            findings.append(_finding(
                "A_ANT_FAIL", "P0", "Antenna",
                f"存在 {ant['non_density_failed']} 条 Antenna 违例",
                evidence=", ".join(f"{v['rule']}({v['count']})" for v in ant["violations"][:5]),
                fix_hint="在栅极走线插跳线桥（Via Jumper）或并接反向二极管",
            ))

    # 4. Deep ERC check
    combined_erc = erc_text.strip() or lvs_text
    if combined_erc:
        erc = classify_erc_findings(combined_erc)
        metrics["erc_real_hazards"] = erc["real_hazard_count"]
        metrics["erc_waivable"] = erc["waivable_count"]
        if erc["real_hazard_count"] > 0:
            sample = "; ".join(f"[{h['type']}] {h['text']}" for h in erc["real_hazards"][:3])
            findings.append(_finding(
                "A_ERC_REAL_HAZARD", "P0", "ERC",
                f"ERC 检出 {erc['real_hazard_count']} 处真实电学隐患（Soft-Connect/浮空阱/缺失Tap等）",
                evidence=sample,
                fix_hint="补齐护环/衬底 Tap 连接与偏置隔离，禁止盲目忽略 ERC",
            ))

    # 5. StarRC .spf check & RCMAX_ccworst check
    if not spf_text.strip():
        findings.append(_finding("A_SPF_MISSING", "P0", "PEX", "缺少 StarRC .spf 提取网表", fix_hint="执行 RCMAX_ccworst StarRC 提取并附带 .spf"))
    else:
        spf = parse_starrc_spf_full(spf_text, evidence.get("spf_path", ""))
        metrics["spf_nets"] = spf["net_count"]
        metrics["spf_res"] = spf["res_count"]
        metrics["spf_cap"] = spf["cap_count"]
        metrics["tcad_grd_file"] = spf["tcad_grd_file"]
        grd_str = f"{spf['tcad_grd_file']} {evidence.get('pex_corner', '')}".lower()
        if "typ" in grd_str and "rcmax" not in grd_str and "rc_worst" not in grd_str:
            findings.append(_finding(
                "A_PEX_WRONG_CORNER", "P0", "PEX",
                "有源 PEX 未采用 RCMAX_ccworst (RC_WORST) 主力签核角",
                evidence=f"tcad_grd={spf['tcad_grd_file']}, corner={evidence.get('pex_corner', '')}",
                fix_hint="切换 StarRC 提取角为 RCMAX_ccworst",
            ))
        if spf["res_count"] == 0 or spf["cap_count"] == 0:
            findings.append(_finding(
                "A_PEX_INCOMPLETE_MODE", "P0", "PEX",
                f"提取网表疑似非完整 R+C+CC 模式（R={spf['res_count']}, C={spf['cap_count']}）",
                fix_hint="核对 StarRC REDUCTION / EXTRACTION 模式",
            ))

    # 6. C_PRE_* boundary retention check
    if laid_out_blocks or unlaid_blocks:
        wrongly_deleted = [c for c in c_pre_removed if any(u in c for u in unlaid_blocks)]
        missing_retain = [u for u in unlaid_blocks if not any(u in r for r in c_pre_retained)]
        if wrongly_deleted or missing_retain:
            findings.append(_finding(
                "A_CPRE_BOUNDARY_ERR", "P0", "C_PRE_Boundary",
                "单模块后仿误删未铺版块或对称臂的占位电容 C_PRE_*",
                evidence=f"wrongly_deleted={wrongly_deleted}, missing_retain={missing_retain}",
                fix_hint="仅剔除已铺版模块自身 C_PRE_*，100% 保留未铺版及对称臂占位电容",
            ))

    # 7. Cross-check 01_LOCKED_PARAMS.json device fingers/widths
    if locked_params and not locked_params.get("_parse_error") and spf_text.strip():
        locked_devs = locked_params.get("devices") or {}
        if locked_devs:
            extracted_f = _extract_mos_fingers_from_netlist(spf_text)
            for dev_key, spec in locked_devs.items():
                exp_f = spec.get("total_fingers")
                if exp_f is None:
                    continue
                dk = dev_key.lower()
                matched = [
                    v for k, v in extracted_f.items()
                    if k.lower() == dk or k.lower().lstrip("mx") == dk.lstrip("mx")
                ]
                if matched and sum(matched) != int(exp_f):
                    findings.append(_finding(
                        "A_PARAM_DRIFT_LOCKED", "P2", "ParamConsistency",
                        f"提取网表器件 {dev_key} 总指数量 ({sum(matched)}) 与 01_LOCKED_PARAMS.json ({exp_f}) 不一致！",
                        evidence=f"extracted={matched}, locked={spec}",
                        fix_hint="涉嫌擅自修改锁定器件尺寸，须人工拍板确认或还原参数",
                    ))

    return {"block_id": "A_ACTIVE_LAYOUT", "metrics": metrics, "findings": findings}


def _parse_touchstone_max_sv(snp_text: str) -> Dict[str, Any]:
    """
    Lightweight general N-port Touchstone passivity & reciprocity checker.
    Checks S-parameter magnitude / row-sum upper bound & |S_ij - S_ji|.
    """
    n_ports = 2
    unit_mult = 1e9
    fmt = "RI"
    data_nums: List[float] = []
    for raw in snp_text.splitlines():
        line = raw.split("!", 1)[0].strip()
        if not line:
            continue
        if line.startswith("#"):
            up = line.upper()
            if "MHZ" in up:
                unit_mult = 1e6
            elif "KHZ" in up:
                unit_mult = 1e3
            elif "HZ" in up and "GHZ" not in up:
                unit_mult = 1.0
            if "MA" in up.split():
                fmt = "MA"
            elif "DB" in up.split():
                fmt = "DB"
            else:
                fmt = "RI"
            continue
        for tok in line.split():
            try:
                data_nums.append(float(tok))
            except ValueError:
                pass

    # Infer port count from evidence or 2/3/4 port structure
    # Assume 2-port by default unless 1+2*N*N fits cleanly for N=3 or N=4
    for cand_n in (4, 3, 2):
        rec_len = 1 + 2 * cand_n * cand_n
        if len(data_nums) >= rec_len and len(data_nums) % rec_len == 0:
            n_ports = cand_n
            break

    rec_len = 1 + 2 * n_ports * n_ports
    n_pts = len(data_nums) // rec_len
    max_s_row_norm = 0.0
    max_reciprocity_err = 0.0
    passive_violations = 0
    freqs_ghz: List[float] = []

    for pt in range(n_pts):
        chunk = data_nums[pt * rec_len: (pt + 1) * rec_len]
        f_ghz = (chunk[0] * unit_mult) / 1e9
        freqs_ghz.append(f_ghz)
        s_mat: List[List[complex]] = [[0j] * n_ports for _ in range(n_ports)]
        idx = 1
        for r in range(n_ports):
            for c in range(n_ports):
                v1, v2 = chunk[idx], chunk[idx + 1]
                idx += 2
                if fmt == "RI":
                    val = complex(v1, v2)
                elif fmt == "MA":
                    rad = math.radians(v2)
                    val = complex(v1 * math.cos(rad), v1 * math.sin(rad))
                else:  # DB
                    mag = 10.0 ** (v1 / 20.0)
                    rad = math.radians(v2)
                    val = complex(mag * math.cos(rad), mag * math.sin(rad))
                s_mat[r][c] = val

        # Check passivity via Gershgorin / Frobenius-bounded spectral proxy on S^H * S
        # Compute Hermitian G = S^H * S; max eigenvalue <= max row sum of |G_ij|
        g_mat = [[0j] * n_ports for _ in range(n_ports)]
        for i in range(n_ports):
            for j in range(n_ports):
                g_mat[i][j] = sum(s_mat[k][i].conjugate() * s_mat[k][j] for k in range(n_ports))
        row_bound = max(sum(abs(g_mat[i][j]) for j in range(n_ports)) for i in range(n_ports))
        sv_bound = math.sqrt(max(0.0, row_bound))
        if sv_bound > max_s_row_norm:
            max_s_row_norm = sv_bound
        if sv_bound > 1.01:
            passive_violations += 1

        for i in range(n_ports):
            for j in range(i + 1, n_ports):
                err = abs(s_mat[i][j] - s_mat[j][i])
                if err > max_reciprocity_err:
                    max_reciprocity_err = err

    return {
        "n_ports": n_ports,
        "num_freq_points": n_pts,
        "f_min_ghz": round(min(freqs_ghz), 4) if freqs_ghz else 0.0,
        "f_max_ghz": round(max(freqs_ghz), 4) if freqs_ghz else 0.0,
        "max_sv_bound": round(max_s_row_norm, 5),
        "passive_violations": passive_violations,
        "max_reciprocity_err": round(max_reciprocity_err, 5),
    }


def audit_block_b_emx(evidence: Dict[str, Any]) -> Dict[str, Any]:
    """
    Hard-evidence audit for Window B (EMX Passive Inductors / T-Coils):
      - Touchstone passivity & reciprocity check
      - Required extraction corners (RCMAX_ccworst primary + FF TYPICAL)
      - Reference ground & DC continuity / positive Re[Z]
    """
    findings: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {}

    snp_text = str(evidence.get("snp_text", ""))
    corner = str(evidence.get("corner", "")).strip()
    ref_gnd = str(evidence.get("ref_ground", "")).strip()
    has_ff_typical = evidence.get("has_ff_typical")
    min_real_z = evidence.get("min_real_z_ohm")

    if not snp_text.strip():
        findings.append(_finding("B_SNP_MISSING", "P0", "EMX_Touchstone", "缺少 EMX .sNp Touchstone 文件", fix_hint="提供最新 EMX 导出的 .s2p/.s3p/.s4p"))
    else:
        ts = _parse_touchstone_max_sv(snp_text)
        metrics.update(ts)
        if ts["num_freq_points"] < 5:
            findings.append(_finding("B_SNP_SPARSE", "P0", "EMX_Touchstone", f"Touchstone 频点过少 ({ts['num_freq_points']} 点)", fix_hint="重新扫频覆盖 DC~100GHz+"))
        if ts["passive_violations"] > 0:
            findings.append(_finding(
                "B_PASSIVITY_FAIL", "P0", "Passivity",
                f"S 参数存在 {ts['passive_violations']} 个非无源频点 (max_sv={ts['max_sv_bound']} > 1.01)",
                evidence=f"max_sv_bound={ts['max_sv_bound']}",
                fix_hint="检查 EMX 端口参考面、去嵌或网格设置，确保 100% 无源",
            ))
        if ts["max_reciprocity_err"] > 0.05:
            findings.append(_finding(
                "B_RECIPROCITY_WARN", "P1", "Reciprocity",
                f"无源结构互易性偏差较大 |S_ij - S_ji|={ts['max_reciprocity_err']}",
                fix_hint="核查端口编号、对称网格与参考地配置",
            ))

    if corner and "typ" in corner.lower() and "rcmax" not in corner.lower():
        findings.append(_finding(
            "B_CORNER_NOT_RCW", "P0", "Corner",
            f"主签核电感提取角为 {corner}，未按主力 RCMAX_ccworst 签核",
            fix_hint="主力 EMX 模型锁定 RCMAX_ccworst，仅在 FF 角补抽 TYPICAL 防高 Q 过峰",
        ))
    if has_ff_typical is False:
        findings.append(_finding(
            "B_MISSING_FF_TYP", "P1", "Corner",
            "尚未补抽 FF TYPICAL 顶层厚铜电感模型（用于复核高 Q 过峰/中频凹陷）",
            fix_hint="补抽一份 TYPICAL 模型供窗口 C 在 FF 角复核",
        ))
    if not ref_gnd:
        findings.append(_finding(
            "B_REF_GND_UNSPECIFIED", "P0", "PortGround",
            "未声明 EMX 端口参考地归属",
            fix_hint="明确端口参考节点（如 AVSS_RING / SUB_REF）并保持与顶层网表一致",
        ))
    if min_real_z is not None and float(min_real_z) <= 0.0:
        findings.append(_finding(
            "B_NEG_REAL_Z", "P2", "Stability",
            f"无源/高阻口检测到非正实部阻抗 min Re[Z] = {min_real_z} Ω",
            fix_hint="立即冻结并排查负阻振荡或参考面反相问题",
        ))

    return {"block_id": "B_EMX_PASSIVE", "metrics": metrics, "findings": findings}


def audit_block_c_topsim(
    evidence: Dict[str, Any],
    expected_artifacts: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Hard-evidence audit for Window C (Top-Level Post-Sim Regression):
      1. Anti-Fake-Postsim 4-point check on netlist header & Spectre .log
      2. Full AGC gain codes & PVT corner completeness + required eye fields (incl. Vpp)
      3. Reverse-Physical-Intuition Anomaly Probe ("too good to be true" pre vs post jump)
    """
    findings: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {}

    netlist_hdr = str(evidence.get("netlist_header_text", ""))
    spectre_log = str(evidence.get("spectre_log_text", ""))
    config_view = str(evidence.get("config_view", "")).strip()
    pre_ref = evidence.get("pre_metrics") or {}
    post_res = evidence.get("post_metrics") or {}
    req_codes = [str(c) for c in (evidence.get("required_gain_codes") or ["G0", "G7", "G13"])]
    sim_codes = [str(c) for c in (evidence.get("simulated_gain_codes") or [])]
    req_corners = [str(c) for c in (evidence.get("required_corners") or ["TT", "FF_110C", "SS_85C"])]
    sim_corners = [str(c) for c in (evidence.get("simulated_corners") or [])]
    eye_rows = evidence.get("eye_rows") or []

    # 1. Anti-Fake-Postsim check
    if config_view and not re.search(r"extracted|calibre|starrc|pex|spf", config_view, re.I):
        findings.append(_finding(
            "C_FAKE_POSTSIM_VIEW", "P0", "AntiFakePostsim",
            f"Config/Hierarchy 视图为 '{config_view}'，未切入真实 Extracted View",
            fix_hint="将仿真 Hierarchy 切入 Extracted View / DSPF include 后重跑",
        ))

    if not netlist_hdr.strip():
        findings.append(_finding("C_NETLIST_MISSING", "P0", "AntiFakePostsim", "缺少 Spectre 原始网表头，无法核验 include 版本"))
    else:
        includes = re.findall(r'^\s*(?:include|ahdl_include)\s+"([^"]+)"', netlist_hdr, re.M | re.I)
        metrics["included_files"] = includes
        expected = expected_artifacts or {}
        for key, exp_path in expected.items():
            if exp_path and not any(exp_path in inc or pathlib.PurePosixPath(exp_path).name == pathlib.PurePosixPath(inc).name and exp_path == inc for inc in includes):
                # Check if older version with same basename pattern is included
                findings.append(_finding(
                    "C_STALE_ARTIFACT_INCLUDE", "P0", "VersionAlignment",
                    f"顶层网表未引用最新 {key} 产物 ({exp_path})",
                    evidence=f"actual_includes={includes}",
                    fix_hint=f"更新顶层网表 include 路径为最新签核版 {exp_path}",
                ))

    # 2. Spectre .log tolerance / dcOp / saturation check
    if not spectre_log.strip():
        findings.append(_finding("C_LOG_MISSING", "P0", "SpectreLog", "缺少 Spectre 原始 .log，无法核验收敛容差与 dcOp"))
    else:
        m_rel = re.search(r"\breltol\s*=\s*([0-9.eE+-]+)", spectre_log)
        if m_rel and float(m_rel.group(1)) > 2e-3:
            findings.append(_finding(
                "C_RELAXED_RELTOL", "P0", "ToleranceCheat",
                f"Spectre reltol 被异常放宽至 {m_rel.group(1)} (> 2e-3)",
                fix_hint="恢复标准精度容差 reltol<=1e-3，排查真实不收敛原因",
            ))
        m_gmin = re.search(r"\bgmin\s*=\s*([0-9.eE+-]+)", spectre_log)
        if m_gmin and float(m_gmin.group(1)) > 1e-10:
            findings.append(_finding(
                "C_RELAXED_GMIN", "P0", "ToleranceCheat",
                f"Spectre gmin 被异常放宽至 {m_gmin.group(1)} (> 1e-10)",
                fix_hint="恢复默认 gmin 并修复浮空节点/直流偏置",
            ))
        if re.search(r"dcOp\s+.*failed|did\s+not\s+converge", spectre_log, re.I):
            findings.append(_finding("C_DCOP_FAIL", "P0", "dcOp", "dcOp 未收敛，禁止采用后续瞬态/AC 结果"))
        if re.search(r"region\s*!=\s*2|subthreshold|triode|cutoff\s+detected", spectre_log, re.I):
            findings.append(_finding("C_FET_NON_SAT", "P1", "dcOp", "检测到核心管未处于饱和区 (region != 2)", fix_hint="核查偏置点与 VDS 裕度"))

    # 3. Completeness of gain codes, corners, and eye metrics (including Vpp)
    missing_codes = [c for c in req_codes if c not in sim_codes]
    missing_corners = [c for c in req_corners if c not in sim_corners]
    if missing_codes:
        findings.append(_finding(
            "C_INCOMPLETE_CODES", "P0", "Coverage",
            f"AGC 档位覆盖不全，缺失: {', '.join(missing_codes)}（严禁只跑好看子区间）",
            fix_hint="补齐全部锁定档位后再提交审计",
        ))
    if missing_corners:
        findings.append(_finding(
            "C_INCOMPLETE_CORNERS", "P0", "Coverage",
            f"PVT 工艺角覆盖不全，缺失: {', '.join(missing_corners)}",
            fix_hint="补跑缺失工艺角",
        ))
    for row in eye_rows:
        missing_cols = [k for k in ("code", "zt", "vpp", "mineh", "ew", "rlm", "os") if row.get(k) in (None, "")]
        if missing_cols:
            findings.append(_finding(
                "C_EYE_MISSING_COLS", "P0", "DeliverableFormat",
                f"眼图汇报行 {row.get('code', '?')} 缺少强制字段: {', '.join(missing_cols)}（禁止省略 Vpp）",
                fix_hint="补齐 ZT/Vpp/MinEH/EW/RLM/OS 全列数据",
            ))

    # 4. Reverse-Physical-Intuition Anomaly Probe ("Too Good To Be True")
    if pre_ref and post_res:
        pre_bw = pre_ref.get("bw_ghz")
        post_bw = post_res.get("bw_ghz")
        if pre_bw and post_bw and float(post_bw) > float(pre_bw) * 1.05:
            findings.append(_finding(
                "C_ANOMALY_BW_JUMP", "P2", "PhysicalAnomaly",
                f"物理反常告警：后仿带宽 ({post_bw} GHz) 较前仿 ({pre_bw} GHz) 异常反升 >5%！",
                evidence=f"pre_bw={pre_bw}, post_bw={post_bw}",
                fix_hint="怀疑漏提关键耦合电容、断开了负载支路或电感过峰虚高，须人工排查并做寄生消融",
            ))
        pre_p = pre_ref.get("power_mw")
        post_p = post_res.get("power_mw")
        if pre_p and post_p and float(post_p) < float(pre_p) * 0.85:
            findings.append(_finding(
                "C_ANOMALY_PWR_DROP", "P2", "PhysicalAnomaly",
                f"物理反常告警：后仿功耗 ({post_p} mW) 较前仿 ({pre_p} mW) 异常骤降 >15%！",
                evidence=f"pre_power={pre_p}, post_power={post_p}",
                fix_hint="怀疑供电/偏置路径断路或器件悬空，须人工核查 dcOp 支路电流",
            ))

    metrics["simulated_codes"] = sim_codes
    metrics["simulated_corners"] = sim_corners
    metrics["post_metrics"] = post_res
    return {"block_id": "C_TOP_POSTSIM", "metrics": metrics, "findings": findings}


# =============================================================================
# 3. 2-Round Circuit Breaker State Machine & 3-Part Briefing
# =============================================================================
def evaluate_stage_gate(
    bus: ProjectBusClient,
    block_id: str,
    audit_result: Dict[str, Any],
    artifact_paths: Optional[Dict[str, str]] = None,
    reviewer_note: str = "",
) -> Dict[str, Any]:
    """
    Apply graded verdict + max-2-round circuit breaker on 04_GATE_STATUS.json.
    Never overwrites primary OA libraries.
    """
    if block_id not in DEFAULT_BLOCKS:
        raise KeyError(f"Unknown block_id: {block_id}")

    gate = bus.ensure_gate_status()
    blk = gate["blocks"][block_id]
    findings = audit_result.get("findings") or []
    p2_list = [f for f in findings if f.get("severity") == "P2"]
    p01_list = [f for f in findings if f.get("severity") in ("P0", "P1")]

    max_rounds = int(blk.get("max_rounds", 2))
    cur_round = int(blk.get("audit_round", 0))
    now = _now_str()

    if artifact_paths:
        blk["artifact_paths"] = artifact_paths
        blk["artifact_sha256"] = sha256_text(json.dumps(artifact_paths, sort_keys=True))

    blk["last_audit_at"] = now
    blk["findings"] = findings
    blk["metrics"] = audit_result.get("metrics") or {}
    if reviewer_note:
        blk["reviewer_note"] = reviewer_note

    if p2_list:
        blk["state"] = "ESCALATED_TO_USER"
        blk["last_verdict"] = "ESCALATE_P2"
        blk["pending_decisions"] = [
            {"id": f["id"], "summary": f["summary"], "fix_hint": f.get("fix_hint", "")}
            for f in p2_list
        ]
        bus.append_changelog(f"[熔断上报] {block_id} 触发 P2 级系统权衡/物理异常 ({len(p2_list)} 项)，已冻结等待人工拍板。")
    elif p01_list:
        next_round = cur_round + 1
        blk["audit_round"] = next_round
        if next_round >= max_rounds:
            blk["state"] = "ESCALATED_TO_USER"
            blk["last_verdict"] = "CIRCUIT_BREAKER_TRIPPED"
            blk["pending_decisions"] = [
                {
                    "id": f["id"],
                    "summary": f"[连续打回第 {next_round} 轮仍未清零] {f['summary']}",
                    "fix_hint": f.get("fix_hint", ""),
                }
                for f in p01_list
            ]
            bus.append_changelog(f"[2轮熔断] {block_id} 连续 {next_round} 轮未通过审计，停止自动乒乓并上报用户。")
        else:
            blk["state"] = "AUDIT_REJECT"
            blk["last_verdict"] = f"REJECT_ROUND_{next_round}"
            blk["pending_decisions"] = []
            for f in p01_list:
                rec = {
                    "at": now,
                    "block_id": block_id,
                    "round": next_round,
                    "id": f["id"],
                    "severity": f["severity"],
                    "summary": f["summary"],
                    "status": "DISPATCHED_FOR_FIX",
                }
                blk["intercepted_issues"].insert(0, rec)
                gate["intercepted_history"].insert(0, rec)
            blk["intercepted_issues"] = blk["intercepted_issues"][:30]
            gate["intercepted_history"] = gate["intercepted_history"][:60]
            bus.append_changelog(f"[打回修复 R{next_round}] {block_id} 拦截 {len(p01_list)} 项 P0/P1 问题，派回原窗口 {blk['owner_window']}。")
    else:
        blk["state"] = "SIGNED_OFF"
        blk["last_verdict"] = "PASS"
        blk["pending_decisions"] = []
        # Mark previously dispatched issues on this block as RESOLVED
        for item in blk.get("intercepted_issues", []):
            if item.get("status") == "DISPATCHED_FOR_FIX":
                item["status"] = "RESOLVED_ON_REAUDIT"
        for item in gate.get("intercepted_history", []):
            if item.get("block_id") == block_id and item.get("status") == "DISPATCHED_FOR_FIX":
                item["status"] = "RESOLVED_ON_REAUDIT"
        bus.append_changelog(f"[审计放行] {block_id} 通过硬证据门禁 (round={cur_round})，已置 SIGNED_OFF。")

    bus.save_gate_status(gate)
    return {"block": blk, "gate_status": gate}


def resolve_escalation(
    bus: ProjectBusClient,
    block_id: str,
    decision: str,
    comment: str = "",
) -> Dict[str, Any]:
    """Human resolves an ESCALATED_TO_USER block (APPROVE_WAIVER | RETRY_RESET)."""
    gate = bus.ensure_gate_status()
    if block_id not in gate["blocks"]:
        raise KeyError(f"Unknown block_id: {block_id}")
    blk = gate["blocks"][block_id]
    act = decision.upper().strip()
    if act not in ("APPROVE_WAIVER", "RETRY_RESET"):
        raise ValueError("decision must be APPROVE_WAIVER or RETRY_RESET")

    if act == "APPROVE_WAIVER":
        blk["state"] = "SIGNED_OFF"
        blk["last_verdict"] = "HUMAN_APPROVED_WAIVER"
        blk["pending_decisions"] = []
        bus.append_changelog(f"[人工拍板放行] {block_id}: {comment or '确认特例放行'}")
    else:
        blk["state"] = "WORKING"
        blk["audit_round"] = 0
        blk["last_verdict"] = "HUMAN_RESET_RETRY"
        blk["pending_decisions"] = []
        bus.append_changelog(f"[人工打回重做] {block_id} 计数归零: {comment or '按人工意见重新设计'}")

    if comment:
        blk["human_comment"] = comment
    bus.save_gate_status(gate)
    return {"block": blk, "gate_status": gate}


def build_three_part_briefing(
    project_state: Dict[str, Any],
    bus_snapshot: Dict[str, Any],
    drifts: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Generate the fixed 3-part Audit Briefing for CoLayout UI and WeChat delivery:
      1) 签核放行结论与全区间硬指标快照
      2) 监理拦截并已自动闭环的问题清单
      3) 需人工拍板的遗留风险 / 未覆盖边界
    """
    gate = bus_snapshot.get("gate_status") or {}
    blocks = gate.get("blocks") or {}
    proj = project_state.get("project") or {}
    v48 = project_state.get("v20_v48_signoff") or {}
    ac = v48.get("ac_signoff") or {}
    eyes = v48.get("eyes_18ns") or {}

    # 1) Metrics & block status snapshot
    block_summaries = []
    for bid in BLOCK_ORDER:
        b = blocks.get(bid) or {}
        block_summaries.append({
            "block_id": bid,
            "label": b.get("label", bid),
            "state": b.get("state", "WORKING"),
            "round": b.get("audit_round", 0),
            "max_rounds": b.get("max_rounds", 2),
            "verdict": b.get("last_verdict", ""),
            "last_audit_at": b.get("last_audit_at", ""),
        })

    # Worst-case calculation across v48 AC & Eyes (full transparency)
    worst_eye = None
    for k, row in eyes.items():
        if isinstance(row, dict) and row.get("mineh") is not None:
            if worst_eye is None or float(row["mineh"]) < float(worst_eye["mineh"]):
                worst_eye = {"tag": k, **row}

    # 2) Intercepted issues
    intercepted = gate.get("intercepted_history") or []

    # 3) Pending human decisions + drift warnings
    pending: List[Dict[str, Any]] = []
    for d in (drifts or []):
        pending.append({"source": "BUS_DRIFT", "severity": d["severity"], "summary": d["summary"], "fix_hint": d.get("recommendation", "")})
    for bid, b in blocks.items():
        for p in b.get("pending_decisions") or []:
            pending.append({"source": bid, "severity": "P2/BREAKER", "summary": p["summary"], "fix_hint": p.get("fix_hint", "")})

    all_signed = all((blocks.get(bid) or {}).get("state") == "SIGNED_OFF" for bid in DEFAULT_BLOCKS)
    overall = "READY_FOR_SIGNOFF" if (all_signed and not pending) else ("ACTION_REQUIRED" if pending else "IN_PROGRESS")

    lines = [
        "【模拟芯片设计联合AI仿真平台 · 第三方监理审计简报】",
        f"工程：{proj.get('top_core', 'SKY130_WB_TIA_TOP')} | 总体状态：{overall}",
        "",
        "一、各板块门禁与硬指标快照",
    ]
    for bs in block_summaries:
        lines.append(f"- {bs['label']}：{bs['state']} (R{bs['round']}/{bs['max_rounds']}, {bs['verdict'] or '未审'})")
    if v48:
        tia = v48.get("tia_layout") or {}
        lines.append(
            f"- 最新签核快照 ({v48.get('updated', '')})：{tia.get('cell', 'TIA_1A_N')} {tia.get('version', '')} "
            f"{tia.get('area_um2', '-')} µm² | LVS={tia.get('lvs', '-')} | ERC={tia.get('erc_real_hazards', '-')} | "
            f"DC功耗={(v48.get('global_codesign_oa') or {}).get('DC_POWER_mW', '-')} mW"
        )
    if worst_eye:
        lines.append(
            f"- 实测眼图最差角 ({worst_eye['tag']})：MinEH={worst_eye['mineh']} mV | "
            f"Vpp={worst_eye['vpp']} mV | RLM={worst_eye['rlm']} | OS={worst_eye['os']}%"
        )

    lines.append("")
    lines.append("二、监理拦截并闭环的问题记录")
    if intercepted:
        for item in intercepted[:8]:
            lines.append(f"- [{item.get('status')}] {item.get('block_id')} R{item.get('round')}: {item.get('summary')}")
    else:
        lines.append("- 本周期暂无拦截打回记录。")

    lines.append("")
    lines.append("三、需您拍板的遗留风险 / 状态漂移")
    if pending:
        for p in pending:
            lines.append(f"- [{p['source']}] {p['summary']}")
    else:
        lines.append("- 无待决项，可进入下一阶段。")

    return {
        "overall": overall,
        "generated_at": _now_str(),
        "block_summaries": block_summaries,
        "worst_eye": worst_eye,
        "intercepted": intercepted[:20],
        "pending_decisions": pending,
        "text_report": "\n".join(lines),
    }
