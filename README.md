![AnalogCoSim: Analog IC Engineer at Dual-Layer Schematic-to-Layout Workbench with Live C_cpl/R_eff Parasitic X-Ray, SPF Calibration Feedback, 4-Track Bode Plot & Guardrails](docs/images/hero_architecture.jpg)

# AnalogCoSim

**English** | [中文主页](README-zh.md) | [📖 Full Illustrated User Manual (ZH · 13 Annotated Screenshots)](docs/USER_MANUAL_ZH.md) | [⚡ Live Pre-Sim Lab (GitHub Pages)](https://haizhang040308-cmyk.github.io/AnalogCoSim/) | [🚀 Zero-Install Cockpit Demo](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | [📰 Technical Case Study & Figures](docs/publicity/EP02_Article.md) | [📐 Design Decisions](docs/decisions.md) | [🛡️ Security](SECURITY.md)

**Philosophy**: Great analog/RF silicon comes from the engineer's physical intuition and sense of mastery — not black-box automation anxiety. `AnalogCoSim` brings **post-layout parasitic foresight directly into pre-layout schematic design**, combines it with **V2.0 three-path adaptive PDK parasitic DB construction (`DIRECT_PARSE / HYBRID / 6-in-1 Orthogonal Test-Key`) + mandatory accuracy verification + 3-mode decoupled geometry prediction (supporting arbitrary SPICE/Spectre netlists, Calibre xRC & StarRC)**, **pure-Python GDSII / StarRC X-ray ablation**, an **embedded 2.5D layered inductor applet with canvas merge**, **4-corner `/dev/shm + nutbin` APS conservative signoff templates**, and **engineer-scoped permissions + read-only 2-round fuse guardrails**. Built in **100% pure Python 3 stdlib** (zero `pip`/`npm` deps — runs even on air-gapped CentOS 7) and exposes **12 open MCP JSON-RPC 2.0 tools** compatible with Antigravity, Claude Code, Cursor, and DeepSeek Harness (`HarnessAMS`).

---

## 0. Instant Try & Independent Onboarding

- **Zero-Install Web Demo**: Open the [Live Pre-Sim Parasitic Lab](https://haizhang040308-cmyk.github.io/AnalogCoSim/) or launch the [Full Interactive Cockpit Snapshot](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) directly in your browser.
- **30-Second Local Launch** (zero `pip`/`npm`, zero Virtuoso needed):
  ```bash
  git clone https://github.com/haizhang040308-cmyk/AnalogCoSim.git
  cd AnalogCoSim
  python3 backend/acs_selfcheck.py          # 7-stage zero-PDK self-check (~36 ms)
  python3 backend/acs_server.py --host 127.0.0.1 --port 8765
  ```
  (On Windows, simply double-click `start_analogcosim.bat`; on Linux/macOS, run `bash start_acs.sh`.)
- **Complete Step-by-Step Illustrated Manual (13 Annotated Screenshots)**: See [`docs/USER_MANUAL_ZH.md`](docs/USER_MANUAL_ZH.md) for every tab, V2.0 three-path PDK DB & 6-in-1 Test-Key workflow, SSH server setup, zero-AI unknown PDK onboarding, 12-tool MCP integration, and troubleshooting FAQ.
- **Full Technical Article, 12 HD Figures/GIFs & Mobile PDF**: Archived cleanly in [`docs/publicity/`](docs/publicity/README.md).

![AnalogCoSim Cockpit Panorama](docs/images/manual/01_overview_cockpit.png)

---

## 1. Key White-Box Capabilities

1. **Pre-Sim Parasitic Foresight & Auto-Tighten (`backend/presim_parasitic_predictor.py`)**: Drag wire span, neighbor spacing, and iso-width `(m, nf)` splits before drawing layout to inspect `TYPICAL`/`RCMAX` $R$, dual-strap $R_g$, $C_{\text{gnd}}$, $C_{\text{cpl}}$, `-3 dB` BW impact, and export switchable `pex_surrogate.scs`.
2. **V2.0 Three-Path Adaptive PDK Parasitic DB, 6-in-1 Orthogonal Test-Key & 3-Mode Decoupled Predictor (`backend/pdk_parasitic_db.py`)**: Scans any PDK directory or rule text against 4 criteria (encryption, format `ITF/ICT/RC-Table`, 6-domain physical coverage, parse confidence) to route automatically into `DIRECT_PARSE`, `HYBRID_CALIBRATION`, or `TESTKEY_PEX` — generating ONE unified 6-in-1 Orthogonal Process Calibration Coupon (`ACS_PROCESS_CAL_COUPON`, binary `.gds` + LVS `.spice` + SKILL + `Calibre xRC / StarRC` decks) that cleanly decouples pure process parasitics ($\Phi_{\text{PDK}}$) from circuit routing ($G_{\text{Layout}}$). Passes a mandatory accuracy verification gate (`PASS <= 10%` / `WARN` / `DOWNGRADE_REQUIRED`) and serves 3 honest prediction modes: arbitrary SPICE/Spectre netlist (`SCHEMATIC_ONLY` deterministic device-local lower bound + `[compact .. loose]` routing envelope), canvas `FLOORPLAN_PREROUTE`, and `LAYOUT_GEOMETRY_FAST_CALC`. Also includes verified 28nm 1-Shot same-style high-speed benchmarks (`M0 → T1–T5`: `38.6% → 3.1%` BW error, `T4 -1.2%` / `T5 +2.2%`) with generic circuit-agnostic `.spf` inversion and routing-contamination alerts.
3. **Pure-Python GDSII + StarRC `.spf` X-Ray, 3-Track Ablation & 11-Elem Compression**: Zero-Virtuoso GDSII decoding, Dijkstra equivalent $R_{\text{eff}}$, `C_ONLY / R_ONLY / NO_C_<NET>` ablation netlists, and compact switchable RC surrogate export (`127×` APS conservative speedup on 14,892-element `.spf`).
4. **Embedded 2.5D Inductor Applet + One-Click Canvas Merge**: 4-step layer-by-layer preview (slotted PGS → underpass → `0-nm` multi-via array → octagonal top coil) with one-click merge onto the main floorplan canvas (`Ctrl+Z` undoable) and live pairwise magnetic coupling refresh.
5. **Engineer-Scoped RBAC, 4-Corner `/dev/shm + nutbin` Fast Signoff & 2-Round Fuse Supervisor**: Per-module scopes (`HTTP 403` enforced), zero-token `SPECTRE_4CORNER_FAST_SIGNOFF` dry-run/remote pipeline (`APS conservative`, `reltol=1e-4`, zero `altergroup`), always-on safety fence, and read-only anti-fake-postsim / Calibre ERC auditing.

---

## 2. Two 100% Open Reproducible Benchmarks (Zero NDA · 130nm)

```bash
python3 examples/case1_130nm_wideband_pex_ablation/run_case1_repro.py
python3 examples/case2_supervisor_fake_postsim_fuse/run_case2_repro.py
python3 scripts/verify_public_release.py  # Full 20-test suite + 12 MCP tools + 0-NDA leak gate
```

- **Case 1**: Pre-sim foresight predicts `MID_P` RCMAX `39.22 fF` / `7.80 GHz` vs real extracted `44.6 fF` / `7.75 GHz` (within `0.05 GHz`), auto-calibrates (`k_c_gnd=1.018, k_c_cpl=1.269`), isolates `95%` coupling dominance (`7.75 → 10.50 GHz` zero-power fix), and catches `1` real `SOFT_CONNECT_PWELL` ERC hazard.
- **Case 2**: Catches 5 P0 fake-postsim/tolerance traps in Round 1, trips the **2-round fuse** (`2,760`-char briefing) in Round 2, signs off cleanly in Round 3 (`max_sv = 0.96329`), and synthesizes a `100 µm` GSGSG T-Coil (`BW: 25.2 → 62.5 GHz`).

License: [MIT](LICENSE)
