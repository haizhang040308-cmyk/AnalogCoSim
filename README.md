![AnalogCoSim: Analog IC Engineer at Dual-Layer Schematic-to-Layout Workbench with Live C_cpl/R_eff Parasitic X-Ray, SPF Calibration Feedback, 4-Track Bode Plot & Guardrails](docs/images/hero_architecture.jpg)

# AnalogCoSim

**English** | [中文主页](README-zh.md) | [📖 Full Illustrated User Manual (ZH · 11 Annotated Screenshots)](docs/USER_MANUAL_ZH.md) | [⚡ Live Pre-Sim Lab (GitHub Pages)](https://haizhang040308-cmyk.github.io/AnalogCoSim/) | [🚀 Zero-Install Cockpit Demo](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | [📰 Technical Case Study & Figures](docs/publicity/EP02_Article.md) | [📐 Design Decisions](docs/decisions.md) | [🛡️ Security](SECURITY.md)

**Philosophy**: Great analog/RF silicon comes from the engineer's physical intuition and sense of mastery — not black-box automation anxiety. `AnalogCoSim` brings **post-layout parasitic foresight directly into pre-layout schematic design**, combines it with **pure-Python GDSII / StarRC X-ray ablation**, **1-Shot cross-circuit PDK basis generalization**, an **embedded 2.5D layered inductor applet with canvas merge**, **4-corner `/dev/shm + nutbin` APS conservative signoff templates**, and **engineer-scoped permissions + read-only 2-round fuse guardrails**. Built in **100% pure Python 3 stdlib** (zero `pip`/`npm` deps — runs even on air-gapped CentOS 7) and exposes **9 open MCP JSON-RPC 2.0 tools** compatible with Antigravity, Claude Code, Cursor, and DeepSeek Harness (`HarnessAMS`).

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
- **Complete Step-by-Step Illustrated Manual (11 Annotated Screenshots)**: See [`docs/USER_MANUAL_ZH.md`](docs/USER_MANUAL_ZH.md) for every tab, SSH server setup, zero-AI unknown PDK onboarding, MCP integration, and troubleshooting FAQ.
- **Full Technical Article, 12 HD Figures/GIFs & Mobile PDF**: Archived cleanly in [`docs/publicity/`](docs/publicity/README.md).

![AnalogCoSim Cockpit Panorama](docs/images/manual/01_overview_cockpit.png)

---

## 1. Key White-Box Capabilities

1. **Pre-Sim Parasitic Foresight & Auto-Tighten (`backend/presim_parasitic_predictor.py`)**: Drag wire span, neighbor spacing, and iso-width `(m, nf)` splits before drawing layout to inspect `TYPICAL`/`RCMAX` $R$, dual-strap $R_g$, $C_{\text{gnd}}$, $C_{\text{cpl}}$, `-3 dB` BW impact, and export switchable `pex_surrogate.scs`.
2. **1-Shot PDK Physical Basis & Zero-Shot Cross-Circuit Generalization (`M0 → T1–T5`)**: Calibrates a split via+metal physical basis (`R_via + r_metal/µm`) from ONE representative cell (`M0`) via exact `*|NET` + exclusive `1 A` Graph-BFS (`max_hops=3`), paired with 100% schematic-only `auto_span` wire estimation — cutting 5-circuit average pre-layout BW error on generic 28nm HKMG from **`38.6% → 3.1%`** (**`1.7%`** mean across 2 pre-locked independent blind tests `T4 -1.2%` & `T5 +2.2%`), and supports live custom `.spf` inversion right in the UI.
3. **Pure-Python GDSII + StarRC `.spf` X-Ray, 3-Track Ablation & 11-Elem Compression**: Zero-Virtuoso GDSII decoding, Dijkstra equivalent $R_{\text{eff}}$, `C_ONLY / R_ONLY / NO_C_<NET>` ablation netlists, and compact switchable RC surrogate export (`127×` APS conservative speedup on 14,892-element `.spf`).
4. **Embedded 2.5D Inductor Applet + One-Click Canvas Merge**: 4-step layer-by-layer preview (slotted PGS → underpass → `0-nm` multi-via array → octagonal top coil) with one-click merge onto the main floorplan canvas (`Ctrl+Z` undoable) and live pairwise magnetic coupling refresh.
5. **Engineer-Scoped RBAC, 4-Corner `/dev/shm + nutbin` Fast Signoff & 2-Round Fuse Supervisor**: Per-module scopes (`HTTP 403` enforced), zero-token `SPECTRE_4CORNER_FAST_SIGNOFF` dry-run/remote pipeline (`APS conservative`, `reltol=1e-4`, zero `altergroup`), always-on safety fence, and read-only anti-fake-postsim / Calibre ERC auditing.

---

## 2. Two 100% Open Reproducible Benchmarks (Zero NDA · SkyWater SKY130)

```bash
python3 examples/case1_sky130_wideband_pex_ablation/run_case1_repro.py
python3 examples/case2_supervisor_fake_postsim_fuse/run_case2_repro.py
python3 scripts/verify_public_release.py  # Full 19-test suite + MCP + 0-NDA leak gate
```

- **Case 1**: Pre-sim foresight predicts `MID_P` RCMAX `39.22 fF` / `7.80 GHz` vs real extracted `44.6 fF` / `7.75 GHz` (within `0.05 GHz`), auto-calibrates (`k_c_gnd=1.018, k_c_cpl=1.269`), isolates `95%` coupling dominance (`7.75 → 10.50 GHz` zero-power fix), and catches `1` real `SOFT_CONNECT_PWELL` ERC hazard.
- **Case 2**: Catches 5 P0 fake-postsim/tolerance traps in Round 1, trips the **2-round fuse** (`2,760`-char briefing) in Round 2, signs off cleanly in Round 3 (`max_sv = 0.96329`), and synthesizes a `100 µm` GSGSG T-Coil (`BW: 25.2 → 62.5 GHz`).

License: [MIT](LICENSE)
