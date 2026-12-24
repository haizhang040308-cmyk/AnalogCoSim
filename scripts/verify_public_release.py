#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_public_release.py — One-Click Public Release Verification Gate for AnalogCoSim.

Runs in order:
  1. Python stdlib bytecode compilation check across backend/
  2. 6-Stage Zero-PDK Golden Self-Check
  3. Reproducible Open Benchmarks (Case 1 & Case 2)
  4. Standalone GitHub Pages Demo Snapshot refresh
  5. Complete automated unittest suite (including MCP stdio, live HTTP 403, and 0-leak scan)
"""
from __future__ import annotations

import compileall
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_step(title: str, cmd: list) -> None:
    print(f"\n==> [{title}]")
    t0 = time.perf_counter()
    r = subprocess.run(cmd, cwd=str(ROOT), text=True)
    dt = round((time.perf_counter() - t0) * 1000.0, 1)
    if r.returncode != 0:
        print(f"[FAIL] {title} exited with {r.returncode} ({dt} ms)")
        sys.exit(r.returncode)
    print(f"[PASS] {title} ({dt} ms)")


def main():
    t_all = time.perf_counter()
    ok_compile = compileall.compile_dir(str(ROOT / "backend"), quiet=1)
    if not ok_compile:
        print("[FAIL] backend bytecode compilation failed")
        sys.exit(1)
    print("[PASS] backend/ bytecode compilation clean")

    run_step("6-Stage 0-PDK Golden Self-Check", [sys.executable, "backend/acs_selfcheck.py"])
    run_step("Case 1 Open Repro (Sky130 PEX Ablation)", [sys.executable, "examples/case1_sky130_wideband_pex_ablation/run_case1_repro.py"])
    run_step("Case 2 Open Repro (Supervisor 2-Round Fuse + T-Coil)", [sys.executable, "examples/case2_supervisor_fake_postsim_fuse/run_case2_repro.py"])
    run_step("Refresh Standalone Interactive Demo Snapshot", [
        sys.executable, "backend/export_standalone_html.py",
        "--state", "data/v19_project_state.json",
        "--template", "web/index.html",
        "--out", "docs/demo_snapshot.html",
    ])
    run_step("Full Automated Unittest + MCP + Zero-NDA Leak Gate", [
        sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v",
    ])
    total_s = round(time.perf_counter() - t_all, 2)
    print(f"\n============================================================")
    print(f"ALL PUBLIC RELEASE CHECKS PASSED 100% in {total_s} s!")
    print(f"============================================================")


if __name__ == "__main__":
    main()
