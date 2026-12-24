# -*- coding: utf-8 -*-
"""
remote_connector.py — Pluggable Multi-Server SSH Control Plane & Deterministic
No-AI Compute Job Runner for CoLayout.

Design Principles:
  1. 100% Detached Local Control Plane: The app runs locally on Windows/Mac/Linux
     and connects dynamically to ANY user-selected remote EDA server (any IP,
     any SSH port, any username, any working directory).
  2. Zero Plaintext Passwords: Uses standard OpenSSH keys (~/.ssh/config or
     id_ed25519/id_rsa) with BatchMode=yes. Provides a one-line key-copy helper
     for brand-new servers.
  3. Strict Whitelist & Command-Injection Prevention: Frontend can NEVER pass
     arbitrary shell strings; only validated server fields and whitelisted job
     types (PRECHECK, PULL_FILE, BOOTSTRAP, GSGSG_TCOIL, COUPLE_CHECK,
     OA_AUDIT_READONLY) are executed with strict regex + shlex.quote.
  4. Non-Destructive: Never kills VNC sessions and never writes to OA libraries
     during precheck or read-only audit.
"""
import datetime
import json
import os
import pathlib
import re
import shlex
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent

SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{1,48}$")
SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-_]{1,128}$")
SAFE_USER_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/\-]{1,256}$")
SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# Whitelisted EDA env setup: ONLY `source /path/to/env.sh` or `module load tool1 tool2` (0 shell chaining/injection!)
SAFE_ENV_CMD_RE = re.compile(
    r"^(?:source\s+/[A-Za-z0-9._/\-]{1,240}|module\s+load(?:\s+[A-Za-z0-9._/\-]{1,64}){1,12})$"
)


def build_remote_env_preamble(srv: Dict[str, Any]) -> str:
    """Safely load ~/.bashrc plus optional server-specific EDA setup (`source ...` or `module load ...`)."""
    base = "source ~/.bashrc >/dev/null 2>&1 || true; "
    env_cmd = str((srv or {}).get("env_setup_cmd", "")).strip()
    if env_cmd:
        if not SAFE_ENV_CMD_RE.match(env_cmd) or ".." in env_cmd:
            raise ValueError(f"Unsafe env_setup_cmd blocked: {env_cmd!r}")
        base += f"{env_cmd} >/dev/null 2>&1 || true; "
    return base

MAX_REMOTE_FILE_BYTES = 16 * 1024 * 1024  # 16 MB cap for pulled .spf / .sum


def validate_server_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and sanitize a server profile record."""
    if not isinstance(rec, dict):
        raise ValueError("Server record must be a JSON object")
    sid = str(rec.get("id", "")).strip().lower()
    if not SAFE_ID_RE.match(sid):
        raise ValueError(f"Invalid server id '{sid}' (lowercase a-z, 0-9, _, -)")
    mode = str(rec.get("mode", "SSH")).upper()
    if mode not in ("LOCAL", "SSH"):
        raise ValueError(f"Invalid server mode '{mode}'")

    name = str(rec.get("name", sid)).strip()[:90]
    ssh_alias = str(rec.get("ssh_alias", "")).strip()
    host = str(rec.get("host", "")).strip()
    user = str(rec.get("user", "")).strip()
    port = int(rec.get("port", 22))
    work_dir = str(rec.get("work_dir", "")).strip()
    sparam_dir = str(rec.get("sparam_dir", "")).strip()
    oa_lib = str(rec.get("oa_lib", "")).strip()
    default_pdk = str(rec.get("default_pdk", "")).strip()
    env_setup_cmd = str(rec.get("env_setup_cmd", "")).strip()

    if env_setup_cmd and (not SAFE_ENV_CMD_RE.match(env_setup_cmd) or ".." in env_setup_cmd):
        raise ValueError(
            "env_setup_cmd 仅允许安全格式：'source /路径/env.sh' 或 'module load 工具1 工具2'（禁止分号/管道拼接）"
        )

    if mode == "SSH":
        if ssh_alias and not SAFE_HOST_RE.match(ssh_alias):
            raise ValueError(f"Unsafe ssh_alias: {ssh_alias!r}")
        if not ssh_alias:
            if not SAFE_HOST_RE.match(host):
                raise ValueError(f"Invalid host/IP: {host!r}")
            if not SAFE_USER_RE.match(user):
                raise ValueError(f"Invalid SSH username: {user!r}")
        if not (1 <= port <= 65535):
            raise ValueError(f"Invalid SSH port: {port}")
        if work_dir and (not SAFE_PATH_RE.match(work_dir) or ".." in work_dir):
            raise ValueError(f"Invalid remote work_dir (must be clean absolute Unix path): {work_dir!r}")
        if sparam_dir and (not SAFE_PATH_RE.match(sparam_dir) or ".." in sparam_dir):
            raise ValueError(f"Invalid remote sparam_dir: {sparam_dir!r}")

    return {
        "id": sid,
        "name": name,
        "mode": mode,
        "ssh_alias": ssh_alias,
        "host": host,
        "port": port,
        "user": user,
        "work_dir": work_dir,
        "sparam_dir": sparam_dir,
        "oa_lib": oa_lib,
        "default_pdk": default_pdk,
        "env_setup_cmd": env_setup_cmd,
        "notes": str(rec.get("notes", ""))[:240],
    }


def discover_local_ssh_config() -> List[Dict[str, Any]]:
    """Read-only parser for ~/.ssh/config so users can import existing SSH hosts in 1 click."""
    cfg_path = pathlib.Path.home() / ".ssh" / "config"
    if not cfg_path.is_file():
        return []
    hosts: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    try:
        for raw in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw.split("#")[0].strip()
            if not s:
                continue
            parts = s.split(None, 1)
            if len(parts) != 2:
                continue
            k, v = parts[0].lower(), parts[1].strip()
            if k == "host":
                alias = v.split()[0]
                if "*" in alias or "?" in alias:
                    cur = None
                    continue
                cur = {"ssh_alias": alias, "host": alias, "port": 22, "user": ""}
                hosts.append(cur)
            elif cur is not None:
                if k == "hostname":
                    cur["host"] = v
                elif k == "port" and v.isdigit():
                    cur["port"] = int(v)
                elif k == "user":
                    cur["user"] = v
    except Exception:
        return []
    return hosts


def _build_ssh_base_cmd(srv: Dict[str, Any], timeout_s: int = 8) -> List[str]:
    """Construct safe OpenSSH argv list (zero shell=True!)."""
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={int(timeout_s)}",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    if srv.get("ssh_alias"):
        cmd.append(srv["ssh_alias"])
    else:
        cmd.extend(["-p", str(int(srv["port"])), f"{srv['user']}@{srv['host']}"])
    return cmd


def _build_scp_dest(srv: Dict[str, Any], remote_path: str) -> List[str]:
    cmd = ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
    if srv.get("ssh_alias"):
        return cmd, f"{srv['ssh_alias']}:{remote_path}"
    cmd.extend(["-P", str(int(srv["port"]))])
    return cmd, f"{srv['user']}@{srv['host']}:{remote_path}"


def build_key_setup_hint(srv: Dict[str, Any]) -> str:
    """Foolproof one-line command for a user whose new server does not yet have SSH key auth."""
    host = srv.get("host") or srv.get("ssh_alias") or "<服务器IP>"
    user = srv.get("user") or "<用户名>"
    port = int(srv.get("port", 22))
    return (
        f'type %USERPROFILE%\\.ssh\\id_ed25519.pub | ssh -p {port} {user}@{host} '
        f'"mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"'
    )


def test_server_connection(srv: Dict[str, Any]) -> Dict[str, Any]:
    """
    Test connectivity & run Iron-Law-2 environment precheck (latency, disk space,
    EDA tool availability, cds.lib presence) on the selected server. Strictly read-only.
    """
    if srv.get("mode") == "LOCAL":
        return {
            "ok": True,
            "mode": "LOCAL",
            "latency_ms": 0,
            "hostname": "Local Windows/PC",
            "tools": {"python3": "Local Stdlib Ready"},
            "disk": "Local Disk",
            "message": "纯本地离线模式就绪（无需服务器即可看版图、拖 .spf/.sum、算 T-Coil）",
        }

    work_dir = srv.get("work_dir") or "~"
    q_wd = shlex.quote(work_dir) if work_dir != "~" else "$HOME"
    probe_script = (
        build_remote_env_preamble(srv)
        + "echo HOST=$(hostname); "
        + "echo PY=$(which python3 2>/dev/null || echo MISSING); "
        + "echo VIRT=$(which virtuoso 2>/dev/null || echo MISSING); "
        + "echo SPEC=$(which spectre 2>/dev/null || echo MISSING); "
        + "echo CAL=$(which calibre 2>/dev/null || echo MISSING); "
        + "echo STAR=$(which StarXtract 2>/dev/null || echo MISSING); "
        + "echo EMX=$(which emx 2>/dev/null || echo MISSING); "
        + "echo LIC=$([ -n \"$CDS_LIC_FILE\" ] || [ -n \"$LM_LICENSE_FILE\" ] && echo OK || echo CHECK); "
        + f"echo WD_OK=$([ -d {q_wd} ] && echo YES || echo NO); "
        + f"echo DISK=$(df -h {q_wd} 2>/dev/null | tail -n 1 | awk '{{print $4\" free (\"$5\" used)\"}}'); "
        + f"echo CDS=$([ -f {q_wd}/cds.lib ] && grep -c '^DEFINE ' {q_wd}/cds.lib || echo 0)"
    )

    t0 = time.time()
    try:
        proc = subprocess.run(
            _build_ssh_base_cmd(srv, timeout_s=8) + [probe_script],
            capture_output=True, text=True, timeout=15,
        )
    except FileNotFoundError:
        return {"ok": False, "error": "本机未找到 ssh 命令（请确认 Windows OpenSSH 客户端已启用）"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "连接超时（>15s），请检查 IP、端口号与网络/VPN", "key_hint": build_key_setup_hint(srv)}

    lat_ms = round((time.time() - t0) * 1000)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "SSH connection failed").strip()
        return {
            "ok": False,
            "latency_ms": lat_ms,
            "error": err[:300],
            "key_hint": build_key_setup_hint(srv),
        }

    kv: Dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    tools = {
        "python3": kv.get("PY", "MISSING") != "MISSING",
        "virtuoso": kv.get("VIRT", "MISSING") != "MISSING",
        "spectre": kv.get("SPEC", "MISSING") != "MISSING",
        "calibre": kv.get("CAL", "MISSING") != "MISSING",
        "starrc": kv.get("STAR", "MISSING") != "MISSING",
        "emx": kv.get("EMX", "MISSING") != "MISSING",
    }
    return {
        "ok": True,
        "mode": "SSH",
        "latency_ms": lat_ms,
        "hostname": kv.get("HOST", srv.get("host", "")),
        "work_dir_exists": kv.get("WD_OK") == "YES",
        "disk": kv.get("DISK", "unknown"),
        "cds_lib_count": int(kv.get("CDS", "0") or 0),
        "tools": tools,
        "message": f"已连通 {kv.get('HOST','')} ({lat_ms}ms) · 磁盘 {kv.get('DISK','')} · cds.lib {kv.get('CDS','0')} 个库",
    }


_BOOTSTRAP_CACHE: Dict[str, float] = {}


def bootstrap_remote_worker(srv: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """Push lightweight worker scripts (auto_ind_gen_v4.py + SKILL) to <work_dir>/.acs_worker."""
    if srv.get("mode") != "SSH" or not srv.get("work_dir"):
        raise ValueError("Please select an SSH server with a valid work_dir first")
    worker_dir = srv["work_dir"].rstrip("/") + "/.acs_worker"
    cache_key = f"{srv.get('id','')}|{srv.get('host','')}|{worker_dir}"
    if not force and (time.time() - _BOOTSTRAP_CACHE.get(cache_key, 0.0) < 300.0):
        return {"ok": True, "worker_dir": worker_dir, "cached": True}
    subprocess.run(
        _build_ssh_base_cmd(srv, timeout_s=15) + [f"mkdir -p {shlex.quote(worker_dir)}"],
        check=True, capture_output=True, text=True, timeout=30,
    )
    files_to_push = [
        ROOT_DIR / "backend" / "auto_ind_gen_v4.py",
        ROOT_DIR / "skill" / "acs_oa_bridge.il",
        ROOT_DIR / "skill" / "pdk_gsgsg_tcoil_v4.il",
    ]
    scp_base, remote_dest = _build_scp_dest(srv, worker_dir + "/")
    cmd = scp_base + [str(f) for f in files_to_push if f.is_file()] + [remote_dest]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
    if proc.returncode != 0:
        raise RuntimeError(f"SCP bootstrap failed: {(proc.stderr or proc.stdout).strip()[:250]}")
    _BOOTSTRAP_CACHE[cache_key] = time.time()
    return {"ok": True, "worker_dir": worker_dir, "files_pushed": [f.name for f in files_to_push if f.is_file()]}


def browse_remote_files(srv: Dict[str, Any], kind: str = "spf") -> Dict[str, Any]:
    """Read-only list of .spf / .sum / .s2p/.s3p files under the selected server's work_dir."""
    if srv.get("mode") != "SSH" or not srv.get("work_dir"):
        return {"ok": False, "files": [], "error": "仅 SSH 服务器模式支持远程文件浏览"}
    wd = srv["work_dir"]
    patterns = {
        "spf": r"\( -name '*.spf' -o -name '*.dspf' \)",
        "sum": r"\( -name '*.sum' -o -name '*.drc.summary' \)",
        "sparam": r"\( -name '*.s2p' -o -name '*.s3p' \)",
    }
    pat = patterns.get(kind.lower())
    if not pat:
        raise ValueError("kind must be spf | sum | sparam")

    find_cmd = f"find {shlex.quote(wd)} -maxdepth 4 -type f {pat} 2>/dev/null | head -n 40"
    proc = subprocess.run(_build_ssh_base_cmd(srv) + [find_cmd], capture_output=True, text=True, timeout=15)
    files = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return {"ok": True, "kind": kind, "work_dir": wd, "files": files}


def pull_remote_text_file(srv: Dict[str, Any], remote_path: str) -> str:
    """Safely fetch a whitelisted text/bus/report file strictly inside work_dir."""
    if srv.get("mode") != "SSH" or not srv.get("work_dir"):
        raise ValueError("SSH server with work_dir required")
    rp = str(remote_path or "").strip()
    if not SAFE_PATH_RE.match(rp) or ".." in rp:
        raise ValueError(f"Unsafe remote path rejected: {rp!r}")
    wd = srv["work_dir"].rstrip("/") + "/"
    if not rp.startswith(wd):
        raise PermissionError(f"Remote path must be inside configured work_dir ({wd})")
    allowed_exts = (
        ".spf", ".dspf", ".sum", ".s2p", ".s3p", ".s4p", ".summary",
        ".md", ".json", ".scs", ".report", ".log", ".txt",
    )
    if not rp.lower().endswith(allowed_exts):
        raise ValueError(f"Unsupported remote text file extension: {rp}")

    cmd = f"head -c {MAX_REMOTE_FILE_BYTES} {shlex.quote(rp)}"
    proc = subprocess.run(
        _build_ssh_base_cmd(srv) + [cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to read remote file: {proc.stderr.strip()[:200]}")
    return proc.stdout


class DeterministicJobRunner:
    """
    No-AI Deterministic Compute Job Queue.
    Dispatches repeatable optimization/check jobs either locally or onto the
    currently selected remote SSH EDA server — 0 LLM tokens needed!
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._jobs: List[Dict[str, Any]] = []
        self._procs: Dict[str, subprocess.Popen] = {}

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._jobs[:30])

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = next((j for j in self._jobs if j["id"] == job_id), None)
            if not job:
                raise KeyError(f"Job not found: {job_id}")
            proc = self._procs.pop(job_id, None)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            if job["status"] == "RUNNING":
                job["status"] = "CANCELLED"
                job["summary"] = "已由人工手动停止"
                job["finished_at"] = datetime.datetime.now().strftime("%H:%M:%S")
            return {"ok": True, "job": job}

    def start_job(self, job_type: str, srv: Dict[str, Any], params: Dict[str, Any],
                  state_snapshot: Dict[str, Any], pdk_profile: Dict[str, Any]) -> Dict[str, Any]:
        jt = str(job_type or "").upper()
        allowed = {
            "SERVER_PRECHECK", "COUPLE_SCREEN", "GSGSG_TCOIL_SWEEP", "REMOTE_OA_AUDIT",
            "SIGN_OFF_PEX_FLOW", "ABLATION_SPECTRE", "EMX_TCOIL_AUTO_OPT", "AUTOINDGEN_V3_SYNTH",
            "SPECTRE_4CORNER_FAST_SIGNOFF",
        }
        if jt not in allowed:
            raise ValueError(f"Unsupported deterministic job_type: {jt} (allowed: {sorted(allowed)})")

        dry_run = bool(params.get("dry_run", True))
        with self._lock:
            jid = f"JOB_{len(self._jobs) + 1:03d}"
            job = {
                "id": jid,
                "job_type": jt,
                "dry_run": dry_run,
                "server_id": srv.get("id", "local_only"),
                "server_name": srv.get("name", "Local"),
                "status": "RUNNING",
                "created_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "finished_at": "",
                "summary": "正在生成执行方案（Dry-Run 预览）..." if dry_run and jt in ("SIGN_OFF_PEX_FLOW", "ABLATION_SPECTRE", "EMX_TCOIL_AUTO_OPT", "AUTOINDGEN_V3_SYNTH", "SPECTRE_4CORNER_FAST_SIGNOFF") else "正在执行确定性算力任务（0 Token）...",
                "log": "",
                "result": None,
            }
            self._jobs.insert(0, job)

        t = threading.Thread(
            target=self._exec_job,
            args=(job, srv, params, state_snapshot, pdk_profile),
            daemon=True,
        )
        t.start()
        return job

    def _exec_job(self, job: Dict[str, Any], srv: Dict[str, Any], params: Dict[str, Any],
                  state_snapshot: Dict[str, Any], pdk_profile: Dict[str, Any]) -> None:
        from backend.auto_ind_gen_v4 import check_fullchip_coupling, optimize_gsgsg_tcoil
        from backend.heavy_pipelines import (
            build_ablation_spectre_plan,
            build_autoindgen_v3_plan,
            build_emx_tcoil_opt_plan,
            build_fast_4corner_signoff_plan,
            build_signoff_pex_plan,
        )

        try:
            jt = job["job_type"]
            if jt in ("SIGN_OFF_PEX_FLOW", "ABLATION_SPECTRE", "EMX_TCOIL_AUTO_OPT", "AUTOINDGEN_V3_SYNTH", "SPECTRE_4CORNER_FAST_SIGNOFF"):
                if jt == "SIGN_OFF_PEX_FLOW":
                    plan = build_signoff_pex_plan(srv, pdk_profile, params, job["id"])
                elif jt == "ABLATION_SPECTRE":
                    plan = build_ablation_spectre_plan(srv, pdk_profile, params, job["id"])
                elif jt == "AUTOINDGEN_V3_SYNTH":
                    plan = build_autoindgen_v3_plan(srv, pdk_profile, params, job["id"])
                elif jt == "SPECTRE_4CORNER_FAST_SIGNOFF":
                    plan = build_fast_4corner_signoff_plan(srv, pdk_profile, params, job["id"])
                else:
                    plan = build_emx_tcoil_opt_plan(srv, pdk_profile, params, job["id"])

                if job.get("dry_run", True):
                    job["status"] = "PREVIEW_READY"
                    warn_txt = (" ⚠️ " + "; ".join(plan.get("warnings", []))) if plan.get("warnings") else ""
                    job["summary"] = f"[Dry-Run 预览通过 · 0改动OA] {plan.get('target', plan['pipeline'])} 已校验完毕{warn_txt}"
                    job["result"] = plan
                    job["log"] = plan["script"]
                    return

                # Live remote execution path (explicitly confirmed by human!)
                if srv.get("mode") != "SSH":
                    raise ValueError("实跑重型 EDA 流水线前，请先在顶部选择一台已连通的 SSH 服务器（纯本地模式仅支持 Dry-Run 预览）")
                pre = test_server_connection(srv)
                if not pre.get("ok"):
                    raise RuntimeError(f"服务器预检未通过，已中止实跑：{pre.get('error')}")
                run_dir = plan["run_dir"]
                remote_sh = f"{run_dir}/run_{job['id']}.sh"
                # Upload safe script via stdin (zero quoting injection) and run in isolated run_dir
                mk_cmd = _build_ssh_base_cmd(srv, timeout_s=10) + [
                    f"mkdir -p {shlex.quote(run_dir)} && cat > {shlex.quote(remote_sh)} && chmod +x {shlex.quote(remote_sh)}"
                ]
                env_pre = build_remote_env_preamble(srv)
                subprocess.run(mk_cmd, input="#!/bin/bash\nset -e\n" + env_pre + "\n" + plan["script"] + "\n",
                               text=True, check=True, capture_output=True, timeout=20)
                exec_cmd = _build_ssh_base_cmd(srv, timeout_s=10) + [f"bash {shlex.quote(remote_sh)}"]
                proc = subprocess.Popen(exec_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                with self._lock:
                    self._procs[job["id"]] = proc
                out, _ = proc.communicate(timeout=300)
                with self._lock:
                    self._procs.pop(job["id"], None)
                if job["status"] == "CANCELLED":
                    return
                job["status"] = "DONE" if proc.returncode == 0 else "FAILED"
                job["summary"] = f"服务器实跑{'完成' if proc.returncode == 0 else '退出码 ' + str(proc.returncode)}：{plan.get('target', jt)}"
                job["result"] = plan
                job["log"] = (out or "")[-6000:]
                return

            if jt == "SERVER_PRECHECK":
                res = test_server_connection(srv)
                job["status"] = "DONE" if res.get("ok") else "FAILED"
                job["summary"] = res.get("message") or res.get("error", "Completed")
                job["result"] = res
                job["log"] = json.dumps(res, ensure_ascii=False, indent=2)

            elif jt == "COUPLE_SCREEN":
                thr = float(params.get("min_ratio_od", 2.5))
                res = check_fullchip_coupling(state_snapshot.get("inductors", []), min_ratio_od=thr)
                job["status"] = "DONE"
                job["summary"] = f"120 对电感磁耦合筛查完成：最小间距 {res['min_ratio_od_found']}×OD，违例 {res['violations_under_threshold']} 条"
                job["result"] = res
                job["log"] = f"EMX 联合签核命令已就绪:\n{res['joint_emx_ready_cmd']}"

            elif jt == "GSGSG_TCOIL_SWEEP":
                # Deterministic multi-zeta & pitch sweep (0 AI tokens!)
                pitches = [100.0, 125.0, 150.0]
                role = str(params.get("role", "RX_IN")).upper()
                rows = []
                for pt in pitches:
                    r = optimize_gsgsg_tcoil(
                        gsgsg_pitch_um=pt, role=role,
                        c_pad_ff=float(params.get("c_pad_ff", 30)),
                        c_esd_ff=float(params.get("c_esd_ff", 55)),
                        c_load_ff=float(params.get("c_load_ff", 45)),
                        pdk_profile=pdk_profile,
                    )
                    rows.append({
                        "pitch_um": pt,
                        "l_cpw_ph": r["gsgsg_config"]["l_cpw_ph"],
                        "l1_ph": r["tcoil_target"]["l1_coil_ph"],
                        "l2_ph": r["tcoil_target"]["l2_coil_ph"],
                        "bw_ghz": r["tcoil_target"]["bw_with_tcoil_ghz"],
                        "pn_xod": r["pdk_coil_layout"]["pn_spacing_over_od"],
                        "status": r["status"],
                    })
                job["status"] = "DONE"
                job["summary"] = f"[{pdk_profile.get('pdk_id')}] 完成 100/125/150µm GSGSG T-Coil 全自动扫参（0 Token）"
                job["result"] = rows
                job["log"] = "\n".join(
                    f"Pitch={x['pitch_um']:.0f}um | L_cpw={x['l_cpw_ph']}pH | L1/L2={x['l1_ph']}/{x['l2_ph']}pH | BW={x['bw_ghz']}GHz | P-N={x['pn_xod']}xOD ({x['status']})"
                    for x in rows
                )

            elif jt == "REMOTE_OA_AUDIT":
                if srv.get("mode") != "SSH":
                    raise ValueError("REMOTE_OA_AUDIT 需要先在顶部选择一台 SSH 服务器")
                lib = str(params.get("lib", srv.get("oa_lib") or "INDQ_EMX")).strip()
                cell = str(params.get("cell", "IND_S12_150PH_SH")).strip()
                view = str(params.get("view", "layout")).strip()
                for val, nm in [(lib, "lib"), (cell, "cell"), (view, "view")]:
                    if not SAFE_IDENT_RE.match(val):
                        raise ValueError(f"Unsafe OA {nm}: {val!r}")
                bootstrap_remote_worker(srv)
                wd = srv["work_dir"].rstrip("/")
                out_json = f"{wd}/.acs_worker/oa_audit_{cell}.json"
                il_tmp = f"{wd}/.acs_worker/run_audit_{cell}.il"
                remote_cmd = (
                    build_remote_env_preamble(srv)
                    + f"cd {shlex.quote(wd)}; rm -f {shlex.quote(out_json)}; "
                    f"printf 'load(\"{wd}/.acs_worker/acs_oa_bridge.il\")\\n"
                    f"coLayExportCellSnapshot(\"{lib}\" \"{cell}\" \"{view}\" \"{out_json}\")\\nexit()\\n' > {shlex.quote(il_tmp)}; "
                    f"ocean -nograph < {shlex.quote(il_tmp)} >/dev/null 2>&1; "
                    f"head -n 35 {shlex.quote(out_json)}"
                )
                proc = subprocess.run(_build_ssh_base_cmd(srv, timeout_s=10) + [remote_cmd],
                                      capture_output=True, text=True, timeout=60)
                if proc.returncode != 0 or not proc.stdout.strip():
                    raise RuntimeError(f"Remote OA audit returned error: {(proc.stderr or proc.stdout)[:250]}")
                job["status"] = "DONE"
                job["summary"] = f"远程只读 OA 体检完成：{lib}/{cell}/{view}（零改动 OA 库）"
                job["log"] = proc.stdout.strip()
        except Exception as exc:
            job["status"] = "FAILED"
            job["summary"] = f"任务失败：{exc}"
            job["log"] = str(exc)
        finally:
            job["finished_at"] = datetime.datetime.now().strftime("%H:%M:%S")
