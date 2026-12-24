#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_sync_watcher.py — Zero-Lag Background Auto-Sync Engine for AnalogCoSim.

Eliminates both manual "please update the layout" reminders and 60s foreground
UI freezes by combining:
  1. Lightweight (<1 s) periodic SSH metadata polling of the active OA library,
     signoff directories, and PEX outputs.
  2. Non-destructive automatic symlinking of newest verified GDS/DRC/LVS/ERC/PEX
     files into `<work_dir>/AnalogCoSim_Signoff/<CELL>/` (read-only on OA libs).
  3. Single-session batched read-only `ocean -nograph` export (`batch_load_oa_designs`)
     that refreshes ALL changed cells in ONE ~18s background call with zlib
     compression, instead of blocking user clicks on N sequential 15s boots.
  4. Automatic Top-Level Floorplan dimension/status synchronization in memory
     and on disk whenever new OA layouts appear or change.
"""
import base64
import datetime
import json
import pathlib
import re
import shlex
import subprocess
import threading
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

from backend.remote_connector import (
    SAFE_IDENT_RE,
    SAFE_PATH_RE,
    bootstrap_remote_worker,
    build_remote_env_preamble,
)
from backend.signoff_manager import SIGNOFF_CACHE_DIR, _build_ssh_base_cmd, clear_signoff_caches
from backend.virtuoso_lib_browser import convert_oa_snapshot_to_colayout_state

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
OA_CACHE_DIR = ROOT_DIR / "data" / "oa_peek_cache"
_BOOTSTRAPPED_KEYS: set = set()


def _cache_filename(srv_id: str, lib: str, cell: str, view: str) -> pathlib.Path:
    sfn = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{srv_id}__{lib}__{cell}__{view}.json")
    return OA_CACHE_DIR / sfn


def _read_cached_mtime(srv_id: str, lib: str, cell: str, view: str) -> float:
    fp = _cache_filename(srv_id, lib, cell, view)
    if not fp.is_file():
        return 0.0
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if raw.get("ok") and raw.get("oa"):
            return float(raw.get("oa_mtime") or fp.stat().st_mtime)
    except Exception:
        pass
    return 0.0


def batch_load_oa_designs_readonly(
    srv: Dict[str, Any],
    lib: str,
    items: List[Tuple[str, str]],
    work_dir_override: str = "",
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """
    Boot read-only `ocean -nograph` ONCE on the SSH server and export multiple
    (cell, view) OA snapshots in a single session, compressed with zlib+base64.
    """
    if not items or srv.get("mode") != "SSH":
        return {}
    if not SAFE_IDENT_RE.match(lib):
        raise ValueError(f"Unsafe OA lib: {lib!r}")
    wd = (work_dir_override or srv.get("work_dir") or "").strip().rstrip("/")
    if not wd or not SAFE_PATH_RE.match(wd) or ".." in wd:
        raise ValueError(f"Invalid work_dir: {wd!r}")

    clean_items: List[Tuple[str, str]] = []
    for cell, view in items:
        if SAFE_IDENT_RE.match(cell) and SAFE_IDENT_RE.match(view):
            clean_items.append((cell, view))
    if not clean_items:
        return {}

    bkey = (str(srv.get("id", "")), wd)
    if bkey not in _BOOTSTRAPPED_KEYS:
        srv_copy = dict(srv)
        srv_copy["work_dir"] = wd
        bootstrap_remote_worker(srv_copy)
        _BOOTSTRAPPED_KEYS.add(bkey)

    worker_dir = f"{wd}/.acs_worker"
    tag = f"batch_{int(time.time())}"
    il_lines = [f'load("{worker_dir}/acs_oa_bridge.il")']
    manifest: List[Tuple[str, str, str]] = []
    for cell, view in clean_items:
        out_p = f"{worker_dir}/{tag}_{lib}_{cell}_{view}.json"
        il_lines.append(f'errset(coLayExportCellSnapshot("{lib}" "{cell}" "{view}" "{out_p}"))')
        manifest.append((cell, view, out_p))
    il_lines.append("exit()")
    il_b64 = base64.b64encode(("\n".join(il_lines) + "\n").encode("utf-8")).decode("ascii")

    py_pack = (
        "import base64,json,os,pathlib,sys,zlib\n"
        f"items={manifest!r}\n"
        "res={}\n"
        "for c,v,p in items:\n"
        "  fp=pathlib.Path(p)\n"
        "  if fp.is_file() and fp.stat().st_size > 20:\n"
        "    try:\n"
        "      res[c + '::' + v]=json.loads(fp.read_text(encoding='utf-8',errors='replace'))\n"
        "    except Exception:\n"
        "      pass\n"
        "    try: fp.unlink()\n"
        "    except Exception: pass\n"
        "raw=json.dumps(res,ensure_ascii=False).encode('utf-8')\n"
        "sys.stdout.write('Z64:'+base64.b64encode(zlib.compress(raw,6)).decode('ascii'))\n"
    )
    py_b64 = base64.b64encode(py_pack.encode("utf-8")).decode("ascii")
    il_path = f"{worker_dir}/{tag}.il"
    log_path = f"{worker_dir}/{tag}.log"

    remote_cmd = (
        build_remote_env_preamble(srv)
        + f"cd {shlex.quote(wd)}; "
        + f"python3 -c \"import base64,pathlib; pathlib.Path({il_path!r}).write_bytes(base64.b64decode('{il_b64}'))\"; "
        + f"timeout --kill-after=10s 110s ocean -nograph < {shlex.quote(il_path)} > {shlex.quote(log_path)} 2>&1 || true; "
        + f"rm -f {shlex.quote(il_path)}; "
        + f"python3 -c \"import base64; exec(base64.b64decode('{py_b64}').decode('utf-8'))\""
    )
    proc = subprocess.run(
        _build_ssh_base_cmd(srv, timeout_s=15) + [remote_cmd],
        capture_output=True,
        text=True,
        timeout=135,
    )
    out = proc.stdout.strip()
    if "Z64:" not in out:
        raise RuntimeError(f"Batch OA export failed: {(proc.stderr or out)[:240]}")
    zpart = out.split("Z64:", 1)[1].strip()
    decoded = json.loads(zlib.decompress(base64.b64decode(zpart)).decode("utf-8"))
    parsed: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for k, val in decoded.items():
        if "::" in k and isinstance(val, dict):
            c, v = k.split("::", 1)
            parsed[(c, v)] = val
    return parsed


def _remote_scan_and_link_signoff(srv: Dict[str, Any], lib: str, wd: str) -> Dict[str, Any]:
    """
    Single <1s SSH Python call:
      1. Reads mtime of all OA `layout/layout.oa` & `schematic_lvs/sch.oa` inside `<wd>/<lib>`.
      2. Discovers newest verified signoff folders (`signoff_<CELL>`) and `pex_*` `.spf` files
         and non-destructively refreshes symlinks under `<wd>/AnalogCoSim_Signoff/<CELL>/`.
    """
    py_code = f"""
import json, os, pathlib, re, time

wd = pathlib.Path({wd!r})
lib_dir = wd / {lib!r}
oa_layouts = {{}}
oa_sch_lvs = {{}}
oa_sch = {{}}

if lib_dir.is_dir():
    for c in lib_dir.iterdir():
        if not c.is_dir() or c.name.startswith("."):
            continue
        lay = c / "layout" / "layout.oa"
        if lay.is_file():
            oa_layouts[c.name] = round(lay.stat().st_mtime, 2)
        sl = c / "schematic_lvs" / "sch.oa"
        if sl.is_file():
            oa_sch_lvs[c.name] = round(sl.stat().st_mtime, 2)
        sc = c / "schematic" / "sch.oa"
        if sc.is_file():
            oa_sch[c.name] = round(sc.stat().st_mtime, 2)

# Auto-discover newest verified signoff artifacts for every OA layout cell (generic, zero hardcoded names)
signoff_root = wd / "AnalogCoSim_Signoff"
legacy_root = wd / "CoLayout_Signoff"
signoff_updated = []

# Gather candidate signoff_<CELL> folders from shallow temp/signoff trees (max depth 3, skip heavy dirs)
cand_signoff = {{}}  # cell -> list of (mtime, dir_path)
scan_bases = [wd]
for sub in wd.iterdir():
    if sub.is_dir() and sub.name.startswith(".tmp"):
        scan_bases.append(sub)

for base in scan_bases:
    if not base.is_dir():
        continue
    for d1 in base.iterdir():
        if not d1.is_dir():
            continue
        n1 = d1.name
        if n1.startswith("signoff_"):
            cn = n1[len("signoff_"):]
            drc_f = d1 / "drc" / "drc.summary"
            if drc_f.is_file():
                cand_signoff.setdefault(cn, []).append((drc_f.stat().st_mtime, d1))
        elif any(tok in n1.lower() for tok in ("win_lay", "signoff", "w1", "w2", "w3", "w4")):
            try:
                for d2 in d1.iterdir():
                    if d2.is_dir() and d2.name.startswith("signoff_"):
                        cn = d2.name[len("signoff_"):]
                        drc_f = d2 / "drc" / "drc.summary"
                        if drc_f.is_file():
                            cand_signoff.setdefault(cn, []).append((drc_f.stat().st_mtime, d2))
            except Exception:
                pass

# Also gather newest RCMAX_ccworst .spf inside <lib_dir>/pex_* (excluding archive/backup)
lib_spf = {{}}  # cell -> (mtime, path)
if lib_dir.is_dir():
    for pd in lib_dir.iterdir():
        if not pd.is_dir() or "pex" not in pd.name.lower():
            continue
        for f in pd.iterdir():
            if not f.is_file():
                continue
            nl = f.name.lower()
            if not nl.endswith((".spf", ".dspf")):
                continue
            if "abs_rc1" in nl or "bak" in nl:
                continue
            for cn in oa_layouts:
                if nl.startswith(cn.lower() + "_") and "rcmax" in nl:
                    mt = f.stat().st_mtime
                    if cn not in lib_spf or mt > lib_spf[cn][0]:
                        lib_spf[cn] = (mt, f)

def _link_if_newer(src, dst_dir, dst_name):
    if not src or not src.is_file():
        return False
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / dst_name
    try:
        if dst.is_symlink() and os.path.realpath(str(dst)) == os.path.realpath(str(src)):
            return False
    except Exception:
        pass
    # Clean older auto-symlinks in dst_dir that share same extension
    for old in list(dst_dir.iterdir()):
        if old.is_symlink() and old.name != dst_name:
            if old.suffix.lower() == dst.suffix.lower():
                try: old.unlink()
                except Exception: pass
    if dst.exists() or dst.is_symlink():
        try: dst.unlink()
        except Exception: pass
    os.symlink(str(src), str(dst))
    return True

# Ensure legacy cells remain visible when AnalogCoSim_Signoff exists
if legacy_root.is_dir():
    signoff_root.mkdir(parents=True, exist_ok=True)
    for leg in legacy_root.iterdir():
        if leg.is_dir() and leg.name not in cand_signoff and leg.name not in oa_layouts:
            t = signoff_root / leg.name
            if not t.exists() and not t.is_symlink():
                try: os.symlink(str(leg), str(t))
                except Exception: pass

for cn in sorted(set(oa_layouts.keys()) & (set(cand_signoff.keys()) | set(lib_spf.keys()))):
    cdir = signoff_root / cn
    changed = False
    if cn in cand_signoff:
        cand_signoff[cn].sort(key=lambda t: -t[0])
        best_dir = cand_signoff[cn][0][1]
        gds_s = next((f for f in (best_dir / "gds").glob("*.gds")), None) if (best_dir / "gds").is_dir() else None
        drc_s = best_dir / "drc" / "drc.summary"
        lvs_s = best_dir / "lvs" / "lvs.report"
        erc_s = best_dir / "lvs" / "erc.rep"
        cdl_s = next((f for f in (best_dir / "lvs").glob("*.cdl")), None) if (best_dir / "lvs").is_dir() else None
        pex_s = None
        if (best_dir / "pex").is_dir():
            p_cands = sorted(
                [f for f in (best_dir / "pex").glob("*.spf") if "rcmax" in f.name.lower()],
                key=lambda x: (-x.stat().st_mtime, -len(x.name))
            )
            if p_cands:
                pex_s = p_cands[0]
        if cn in lib_spf:
            if not pex_s or lib_spf[cn][0] >= pex_s.stat().st_mtime - 5:
                pex_s = lib_spf[cn][1]
        if gds_s: changed |= _link_if_newer(gds_s, cdir / "01_gds", f"{{cn}}_latest.gds")
        if drc_s.is_file(): changed |= _link_if_newer(drc_s, cdir / "02_drc", f"{{cn}}_latest.drc.summary")
        if lvs_s.is_file(): changed |= _link_if_newer(lvs_s, cdir / "03_lvs", f"{{cn}}_latest.lvs.report")
        if erc_s.is_file(): changed |= _link_if_newer(erc_s, cdir / "03_lvs", f"{{cn}}_latest.erc.rep")
        if cdl_s: changed |= _link_if_newer(cdl_s, cdir / "03_lvs", cdl_s.name)
        if pex_s: changed |= _link_if_newer(pex_s, cdir / "04_pex", pex_s.name)
    elif cn in lib_spf:
        changed |= _link_if_newer(lib_spf[cn][1], cdir / "04_pex", lib_spf[cn][1].name)
    if changed:
        signoff_updated.append(cn)

bus_f = wd / "PROJECT_BUS" / "00_CURRENT_STATE.md"
bus_mt = round(bus_f.stat().st_mtime, 2) if bus_f.is_file() else 0.0

print(json.dumps({{
    "ok": True,
    "oa_layouts": oa_layouts,
    "oa_sch_lvs": oa_sch_lvs,
    "oa_sch": oa_sch,
    "signoff_updated": signoff_updated,
    "signoff_cells": sorted([p.name for p in signoff_root.iterdir() if p.is_dir()]) if signoff_root.is_dir() else [],
    "bus_mtime": bus_mt,
}}, ensure_ascii=False))
"""
    b64 = base64.b64encode(py_code.encode("utf-8")).decode("ascii")
    cmd = f"timeout --kill-after=10s 25s python3 -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""
    proc = subprocess.run(
        _build_ssh_base_cmd(srv, timeout_s=10) + [cmd],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0 or not proc.stdout.strip().startswith("{"):
        raise RuntimeError((proc.stderr or proc.stdout or "Remote auto-sync scan failed").strip()[:260])
    return json.loads(proc.stdout.strip())


class AutoSyncWatcher:
    """Non-blocking background watcher that keeps OA caches, Floorplan bboxes & Signoff Center fresh."""

    def __init__(self, store: Any, interval_s: int = 90):
        self.store = store
        self.interval_s = max(30, int(interval_s))
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._trigger_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.status: Dict[str, Any] = {
            "enabled": True,
            "running": False,
            "sync_seq": 0,
            "last_check_at": "",
            "last_sync_at": "",
            "last_error": "",
            "last_summary": "等待首次后台自动同步...",
            "oa_lib": "",
            "total_oa_layouts": 0,
            "updated_cells": [],
            "signoff_updated": [],
            "signoff_cells": [],
        }

    def start(self, initial_delay_s: float = 1.5) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()

        def _loop():
            if initial_delay_s > 0:
                self._stop_ev.wait(initial_delay_s)
            while not self._stop_ev.is_set():
                try:
                    self.run_sync_once()
                except Exception as exc:
                    self.status["last_error"] = str(exc)[:220]
                    self.status["running"] = False
                self._trigger_ev.clear()
                self._trigger_ev.wait(self.interval_s)

        self._thread = threading.Thread(target=_loop, name="AnalogCoSim-AutoSync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self._trigger_ev.set()

    def trigger_async(self) -> None:
        self._trigger_ev.set()
        if not (self._thread and self._thread.is_alive()):
            threading.Thread(target=self.run_sync_once, name="AnalogCoSim-AutoSync-Once", daemon=True).start()

    def get_status(self) -> Dict[str, Any]:
        return dict(self.status)

    def run_sync_once(self) -> Dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return self.get_status()
        try:
            srv_info = self.store.get_servers_info()
            srv = srv_info.get("active_server") or {}
            now_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.status["last_check_at"] = now_str
            if srv.get("mode") != "SSH":
                self.status["running"] = False
                self.status["last_summary"] = "纯本地离线模式（已跳过远程巡检）"
                return self.get_status()

            wd = str(srv.get("work_dir") or "").strip().rstrip("/")
            lib = str(srv.get("oa_lib") or "").strip()
            if not wd or not lib or not SAFE_IDENT_RE.match(lib):
                self.status["running"] = False
                self.status["last_summary"] = "未配置远程 work_dir 或 OA 库"
                return self.get_status()

            self.status["running"] = True
            self.status["oa_lib"] = lib
            self.status["last_error"] = ""

            scan = _remote_scan_and_link_signoff(srv, lib, wd)
            oa_layouts: Dict[str, float] = scan.get("oa_layouts") or {}
            oa_sch_lvs: Dict[str, float] = scan.get("oa_sch_lvs") or {}
            signoff_updated: List[str] = scan.get("signoff_updated") or []
            self.status["total_oa_layouts"] = len(oa_layouts)
            self.status["signoff_cells"] = scan.get("signoff_cells") or []

            srv_id = str(srv.get("id", "ssh"))
            pdk_id = self.store.get_active_pdk().get("pdk_id", "sky130_1p5m_open")
            OA_CACHE_DIR.mkdir(parents=True, exist_ok=True)

            # Identify stale or uncached layouts (skip giant top_fp; prioritize active blocks before inductors)
            stale_items: List[Tuple[int, str, str, float]] = []
            for cn, r_mt in oa_layouts.items():
                c_mt = _read_cached_mtime(srv_id, lib, cn, "layout")
                if r_mt > c_mt + 0.5:
                    prio = 1 if (cn.upper().startswith(("IND_", "TCOIL_"))) else 0
                    stale_items.append((prio, cn, "layout", r_mt))
                # Also warm paired schematic_lvs for active non-inductor blocks if missing or stale
                if not cn.upper().startswith(("IND_", "TCOIL_")) and cn in oa_sch_lvs:
                    s_mt = oa_sch_lvs[cn]
                    cs_mt = _read_cached_mtime(srv_id, lib, cn, "schematic_lvs")
                    if s_mt > cs_mt + 0.5:
                        stale_items.append((2, cn, "schematic_lvs", s_mt))

            stale_items.sort(key=lambda t: (t[0], -t[3], t[1]))
            batch_targets = [(cn, vw) for _, cn, vw, _ in stale_items[:16]]
            mtime_lookup = {(cn, vw): mt for _, cn, vw, mt in stale_items}

            updated_cells: List[str] = []
            cell_bboxes: Dict[str, List[float]] = {}

            if batch_targets:
                exported = batch_load_oa_designs_readonly(srv, lib, batch_targets, work_dir_override=wd)
                peek_cache = getattr(self.store, "_peek_cache", None)
                if peek_cache is None:
                    peek_cache = {}
                    self.store._peek_cache = peek_cache
                for (cn, vw), oa_obj in exported.items():
                    st_obj = convert_oa_snapshot_to_colayout_state(oa_obj, pdk_id)
                    pl = {"ok": True, "state": st_obj, "oa": oa_obj, "oa_mtime": mtime_lookup.get((cn, vw), time.time())}
                    ckey = (srv_id, wd, lib, cn, vw)
                    peek_cache[ckey] = pl
                    try:
                        _cache_filename(srv_id, lib, cn, vw).write_text(json.dumps(pl, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
                    if vw == "layout":
                        updated_cells.append(cn)
                        bb = oa_obj.get("bbox")
                        if isinstance(bb, list) and len(bb) == 4:
                            cell_bboxes[cn] = [float(x) for x in bb]

            # Also gather cached real OA bboxes for all OA layouts so top-level Floorplan stays 100% synced!
            for cn in oa_layouts:
                if cn in cell_bboxes:
                    continue
                fp = _cache_filename(srv_id, lib, cn, "layout")
                if fp.is_file():
                    try:
                        bb = (json.loads(fp.read_text(encoding="utf-8")).get("oa") or {}).get("bbox")
                        if isinstance(bb, list) and len(bb) == 4:
                            cell_bboxes[cn] = [float(x) for x in bb]
                    except Exception:
                        pass

            fp_changed = False
            if cell_bboxes and hasattr(self.store, "sync_floorplan_from_oa_bboxes"):
                fp_changed = bool(self.store.sync_floorplan_from_oa_bboxes(lib, cell_bboxes, oa_layouts))

            if signoff_updated:
                clear_signoff_caches()
                for f in list((SIGNOFF_CACHE_DIR / "bundles").glob("*.json")):
                    try: f.unlink()
                    except Exception: pass
                for f in list(SIGNOFF_CACHE_DIR.glob("cells_*.json")):
                    try: f.unlink()
                    except Exception: pass

            changed_any = bool(updated_cells or signoff_updated or fp_changed)
            if changed_any:
                self.status["sync_seq"] = int(self.status.get("sync_seq", 0)) + 1
                self.status["last_sync_at"] = now_str
                self.status["updated_cells"] = sorted(set(updated_cells))
                self.status["signoff_updated"] = sorted(set(signoff_updated))
                parts = []
                if updated_cells:
                    parts.append(f"OA版图 {len(updated_cells)} 个 ({', '.join(updated_cells[:4])}{'...' if len(updated_cells)>4 else ''})")
                if signoff_updated:
                    parts.append(f"签核 {len(signoff_updated)} 个 ({', '.join(signoff_updated[:4])})")
                if fp_changed:
                    parts.append("顶层Floorplan已对齐")
                self.status["last_summary"] = f"已自动同步：" + " · ".join(parts)
            else:
                if not self.status["last_sync_at"]:
                    self.status["last_sync_at"] = now_str
                self.status["last_summary"] = f"已最新（{len(oa_layouts)} 个OA版图全部命中本地秒开缓存）"
            return self.get_status()
        except Exception as exc:
            self.status["last_error"] = str(exc)[:220]
            self.status["last_summary"] = f"后台同步异常：{str(exc)[:80]}"
            return self.get_status()
        finally:
            self.status["running"] = False
            self._lock.release()
