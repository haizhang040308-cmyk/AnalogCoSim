![AnalogCoSim: Analog IC Engineer at Dual-Layer Schematic-to-Layout Workbench with Live C_cpl/R_eff Parasitic X-Ray, SPF Calibration Feedback, 4-Track Bode Plot & Guardrails](docs/images/hero_architecture.jpg)

# AnalogCoSim

**English** | [中文主页](README-zh.md) | [⚡ Lightweight Edition (`AnalogCoSim-Lite`)](https://github.com/haizhang040308-cmyk/AnalogCoSim-Lite) | [📖 Full Illustrated User Manual (ZH · 13 Annotated Screenshots)](docs/USER_MANUAL_ZH.md) | [⚡ Live Pre-Sim Lab (GitHub Pages)](https://haizhang040308-cmyk.github.io/AnalogCoSim/) | [🚀 Zero-Install Cockpit Demo](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | [📰 Technical Case Study & Figures](docs/publicity/EP02_Article.md) | [📐 Design Decisions](docs/decisions.md) | [🛡️ Security](SECURITY.md)

**Philosophy**: Great analog/RF silicon comes from the engineer's physical intuition and sense of mastery — not black-box automation anxiety. `AnalogCoSim` (**V2.5.0**) brings **post-layout parasitic foresight directly into pre-layout schematic design**, combining **unified single-path algebraic physics (`HORIZONTAL_COMB` vs `VERTICAL_BAR_VIA` access-style axis, dual-temp `25→110 °C` local MOL/via vs upper-Cu TCR decoupling, asymmetric P/N multi-`nfin` `2/4/6/8` `0 mW` sweep, closed-loop `110 °C` EM auto-bus widening, center virtual-ground differential load `RLOAD_VG_DIFF`, `PoisonLegacyDict` purity guard, `continuous_solver_mode` zero-cliff relaxation, Push-Pull Y-tree AC trunk splitting, and 0 mW GBW $\tau_\Sigma$ advisor)** with **three-path adaptive PDK parasitic DB construction (`DIRECT_PARSE / HYBRID / 8-Zone Orthogonal Test-Key`) across 7 native plaintext rule parsers + automatic multi-corner native bucketing + LOO anti-peek accuracy verification**, alongside **pure-Python GDSII / StarRC X-ray ablation**, an **embedded 2.5D layered inductor applet with canvas merge**, **4-corner `/dev/shm + nutbin` APS conservative signoff templates**, and **engineer-scoped permissions + read-only 2-round fuse guardrails**. Built in **100% pure Python 3 stdlib** (zero `pip`/`npm` deps — runs even on air-gapped CentOS 7) and exposes **12 open MCP JSON-RPC 2.0 tools**.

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
2. **V2.3.1 Three-Path Adaptive PDK Parasitic DB, 7 Native Rule Parsers, 6-in-1 Test-Key & Silicon-Verified Prediction (`backend/pdk_parasitic_db.py`)**: Scans any PDK directory, explicit user-specified `EMX .proc` (primary + second corner + `.s2p`), `.map` LayerMap, or rule file against 4 criteria (including `#beginHide` / `use_encryption` partial-encryption detection) across **7 native plaintext parsers** (`ITF`, `iRCX`, `EMX .proc`, `Quantus .ict`, `Assura procfile+p2lvsfile`, `Calibre xRC rules`, `RC Table`) to route cleanly into `DIRECT_PARSE`, `HYBRID_CALIBRATION`, or `TESTKEY_PEX` (generating ONE unified 6-in-1 Orthogonal Process Calibration Coupon `ACS_PROCESS_CAL_COUPON`). Passes a mandatory split `C_gnd/C_cpl/R` & dual-corner/temp accuracy gate (`PASS <= 10%` / `WARN` / `DOWNGRADE_REQUIRED`) and serves 3 honest modes across **5 BEOL corners (`TYPICAL/CMAX/CMIN/RCMAX/RCMIN`) × temperature (`tc1/tc2`, `model acs_r_tnom25 resistor tnom=25`)** with automatic Planar/FinFET CPE dedup, series-stack abutment detection, `DUMMY_TIED` skip, Spectre `multi=` support, and Spectre-verified 0-error wrappers. **Real silicon closure**:
   - **180nm Real Calibre xRC `R+C+CC` + Spectre `APS conservative` Closure**: On two real 180nm layouts (42-MOS Folded-Cascode OTA `AMP_2ND` & 29-MOS Dynamic Comparator `COMP`, LVS=`CORRECT`, `-pdb -rcc`, reduction OFF, PG extracted), zero-layout Mode 1 matches `dcOp` `< 0.01%`, reduces open-loop `f_-3dB` error from `+5.1% ~ +9.7%` (pre-sim) down to **`-0.34% ~ -0.01%`** and `GBW` error to **`-0.89% ~ -0.49%`** across all 6 `CL (10/50/200 fF) × Temp (25/110 °C)` conditions (`C_MedAPE ~30%`, `R_MedAPE 22–25%`). Negative control: inverting 1-Shot from functional `COMP.spf` triggers `routing_contamination_risk = HIGH` and degrades `AMP_2ND` median error from `31.8% → 421.3%`.
   - **28nm 1-Shot Same-Style High-Speed Benchmark (`M0 → T1–T5`)**: `38.6% → 3.1%` mean BW error (`T4 -1.2%` / `T5 +2.2%` pre-locked blind tests).
3. **Pure-Python GDSII + StarRC `.spf` X-Ray, 3-Track Ablation & 11-Elem Compression**: Zero-Virtuoso GDSII decoding, Dijkstra equivalent $R_{\text{eff}}$, `C_ONLY / R_ONLY / NO_C_<NET>` ablation netlists, and compact switchable RC surrogate export (`127×` APS conservative speedup on 14,892-element `.spf`).
4. **Embedded 2.5D Inductor Applet + One-Click Canvas Merge**: 4-step layer-by-layer preview (slotted PGS → underpass → `0-nm` multi-via array → octagonal top coil) with one-click merge onto the main floorplan canvas (`Ctrl+Z` undoable) and live pairwise magnetic coupling refresh.
5. **Engineer-Scoped RBAC, 4-Corner `/dev/shm + nutbin` Fast Signoff & 2-Round Fuse Supervisor**: Per-module scopes (`HTTP 403` enforced), zero-token `SPECTRE_4CORNER_FAST_SIGNOFF` dry-run/remote pipeline (`APS conservative`, `reltol=1e-4`, zero `altergroup`), always-on safety fence, and read-only anti-fake-postsim / Calibre ERC auditing.

---

## 2. Reproducible Zero-NDA Benchmarks & V2.5.0 Eight-Case Showcase

```bash
python3 examples/run_v25_showcase.py      # V2.5.0 8-case unified-physics showcase (180nm / 28nm / 12nm)
python3 examples/case1_130nm_wideband_pex_ablation/run_case1_repro.py
python3 examples/case2_supervisor_fake_postsim_fuse/run_case2_repro.py
python3 scripts/verify_public_release.py  # Full 27-test suite + 12 MCP tools + 0-NDA leak gate
```

| # | Node / Circuit | V2.4.0 / V2.5.0 Unified-Physics Upgrade | Real Computed Result |
|---|---|---|---|
| **1** | `180nm` Folded-Cascode OTA | Dual-corner native parse (`typical/rules` + `rcworst/rules`) + `CMAX` + abutment | `TYPICAL` & `RCMAX` `NATIVE_RULE_FILE`; `CMAX` `R↓0.072 / C↑0.0384`; `STACK_MID` `[2.36..2.45] fF` |
| **2** | `28nm` 28 mA Push-Pull Driver | Auto `K=3` Y-tree AC trunk split + multi-tower `R_floor + R_1/N` | `R_trunk(110°C)=4.394 Ω`, avoids **`246.09 mV/branch`** fake DC IR drop; `R_vbus`: `24.65 → 8.86 → 6.23 Ω` |
| **3** | `12nm` High-Speed Stage | 0 mW GBW $\tau_\Sigma$ Geometry Advisor (`R_drv` sweep, CMOS vs CML) | `5 Ω → ALL_DG`; `28 Ω → PM_DG_NM_SG`; `120 Ω → ALL_SG`; `CML 45 Ω → ALL_SG` |
| **4** | `12nm` 169-pt Sweep (`N=24..360`) | Discrete integer-`K` cliff vs `continuous_solver_mode` ($C^\infty$) | `N=132→134`: discrete `17.22% / 12.17%` → continuous **`1.22% / 1.71%`** (`K_eff: 1.000→3.469`, `PASS`) |
| **5** | `12nm` 22 mA High-Current Line | `110 °C` EM / IR-Drop ↔ Wire-Width ↔ `ΔC_gnd` guardrail | `M3 (0.88µm) FAIL 0.11× → W_rec=11.79µm (IR 469.9→35.1mV, +9.00fF)`; `M8 (2.5µm) PASS 1.59× (8.3mV)` |
| **6** | `12nm/180nm` 8-Zone Test-Key | 3-width OLS ($R^2$) + `2×L`/fin scaling + MOM 0-DC + LOO + 4-temp | `36` params, M1 OLS **`R²=1.0`**, `MOM c_area_extra=0.0`, LOO `4.37%/4.4%`; functional SPF triggers **`HIGH`** risk |
| **7** | `12nm` Bar-Via + Dual-Temp TCR + EM Auto-Bus + `RLOAD_VG_DIFF` | `Comb (0.72)` vs `Bar-Via (0.93)` + `25→110 °C` MOL/Cu TCR + EM Auto-Bus + Center Virtual-Ground Load | `Bar-Via` **`48.58 → 52.25 GHz (+7.55%)`**; TCR `0.000375` vs `0.001965/°C` (**`5.2×`**); `M6` widens `0.56→3.56µm (+0.93fF)`; `RLOAD_VG_DIFF` saves **`+4.49 fF (+31.4%)`** |
| **8** | `12nm` Multi-`nfin` (`2/4/6/8`) + `PoisonLegacyDict` | Constant-total-fin (`0 mW`) asymmetric P/N sweep + fail-closed purity guard | Complementary CMOS locks **`nfin=4`** (`37.17 GHz`); pure-NMOS CML wins **`nfin=6`** (`44.21 GHz`); stale legacy keys blocked fail-closed |

- **Case 1 (130nm)**: Pre-sim foresight predicts `MID_P` RCMAX `39.22 fF` / `7.80 GHz` vs real extracted `44.6 fF` / `7.75 GHz` (within `0.05 GHz`), auto-calibrates (`k_c_gnd=1.018, k_c_cpl=1.269`), isolates `95%` coupling dominance (`7.75 → 10.50 GHz` zero-power fix), and catches `1` real `SOFT_CONNECT_PWELL` ERC hazard.
- **Case 2 (130nm)**: Catches 5 P0 fake-postsim/tolerance traps in Round 1, trips the **2-round fuse** (`2,760`-char briefing) in Round 2, signs off cleanly in Round 3 (`max_sv = 0.96329`), and synthesizes a `100 µm` GSGSG T-Coil (`BW: 25.2 → 62.5 GHz`).

License: [MIT](LICENSE)
