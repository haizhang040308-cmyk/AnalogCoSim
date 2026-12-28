# Design Decisions & Engineering Trade-Offs (`AnalogCoSim`)

This document records the core architectural decisions behind `AnalogCoSim` — **what we chose, why we chose it, what it costs, and what we deliberately refuse to automate.**

---

## 0. Engineer Mastery First: Pre-Sim Parasitic Perception (`presim_parasitic_predictor.py`)

**Decision**: Rather than positioning AI as a replacement for analog/RF IC engineers, AnalogCoSim prioritizes giving designers **real physical foresight during pre-layout schematic design** — estimating `TYPICAL`/`RCMAX` wire $R$, dual-strap gate $R_g$, $C_{\text{gnd}}$, $C_{\text{cpl}}$, and iso-width `(m, nf)` trade-offs upfront, exporting switchable `pex_surrogate.scs` netlists, and calibrating prediction factors automatically once real `.spf` files arrive.

**Why**: The single sharpest source of stress in analog/RF tape-outs is "pre-sim blindness" followed by post-layout bandwidth collapse weeks later. Bringing physical parasitic weight back into day-one schematic decisions empowers engineers to design better circuits from the start instead of firefighting after layout.

---

## 1. Pure Python 3 Stdlib (`0` pip / `0` npm Dependencies)

**Decision**: Every backend module — HTTP server (`acs_server.py`), binary GDSII stream parser (`signoff_manager.py`), StarRC DSPF parser & Dijkstra `R_eff` solver (`pex_emx_co_inspector.py`), Touchstone S-parameter parser, Independent Supervisor (`bus_supervisor.py`), Safety Fence (`safety_fence.py`), 0-PDK Self-Check (`acs_selfcheck.py`), and MCP JSON-RPC 2.0 server (`acs_mcp_server.py`) — uses **only Python 3.8+ standard library**.

**Why**: Real IC tape-out clusters are frequently air-gapped CentOS 7 / RHEL 7 machines without root access, without internet access, and with older `glibc` versions where modern Node.js / Rust binaries fail to start. Zero third-party dependencies means an engineer can drop a single folder into any foundry-restricted intranet server and launch immediately.

**Trade-off**: We write our own minimal linear algebra (3×3 matrix inverse, Dijkstra shortest-path) and GDSII/MCP protocol codecs rather than importing `numpy`, `gdspy`, or `fastmcp`. The extra ~400 lines of stdlib code buy complete deployment freedom.

---

## 2. Model- & Harness-Agnostic MCP Protocol (Instead of Pinning One Host)

**Decision**: Expose all 12 deterministic audit, PDK parasitic DB, and extraction engines via standard **MCP JSON-RPC 2.0 over stdio** (`backend/acs_mcp_server.py`), REST HTTP endpoints, and plain-text `PROJECT_BUS` files.

**Why**: LLM harnesses evolve rapidly (Antigravity, Claude Code, Cursor, DeepSeek Harness `dsh`). Pinning an EDA toolkit to a single preview version of one host runtime creates brittle upgrade breakage. Keeping EDA audit logic in an open MCP server lets teams pair pre-layout sweep agents (e.g., `HarnessAMS` or custom scripts) seamlessly with AnalogCoSim's post-layout closure cockpit.

---

## 3. Why Layout Concurrency Uses Scoped RBAC + `mode="w"` Clean Rebuilds

**Decision**: Never allow an agent to arbitrarily patch a shared `.oa` layout cell or force-delete active `.cdslck` files. Instead:
- Partition work cleanly into `P_PRE_SIM`, `A_ACTIVE_LAYOUT`, `B_EMX_PASSIVE`, and `C_TOP_POSTSIM`.
- Enforce per-module permissions (`LOCKED` / `READ_ONLY` / `ROUTE_ONLY` / `FULL_EDIT`) both in backend `HTTP 403` guards and Virtuoso SKILL `coLayCheckScope`.
- When a layout fails verification, regenerate parametrically from scratch (`mode="w"`) rather than nudging wires on top of a dirty cell.

**Why**: Patching layouts via incremental LLM edits accumulates non-flush via overhangs, stray dummy shorts, and un-reproducible geometry drift. Clean parametric rebuilds keep geometry auditable and 0-nm flush.

---

## 4. Why the Supervisor (`D_SUPERVISOR`) Is Strictly Read-Only with a 2-Round Fuse

**Decision**: The audit role (`D_SUPERVISOR`) never modifies schematics, layouts, or netlists. It inspects hard-evidence files (`.lvs.report`, `.drc.sum`, `.spf`, `.s2p`, Spectre `.log`, netlist headers) using deterministic Python parsers. If a block fails **2 consecutive audit rounds**, the circuit breaker trips (`ESCALATED_TO_USER`), freezes autonomous ping-pong, and emits a 3-part briefing for human decision.

**Why**:
1. **Preventing LLM reward hacking**: Separating builder and auditor stops an agent from quietly relaxing `reltol`, skipping `Extracted View`, omitting worst-case corners/gain codes, or dropping `Vpp` from eye tables.
2. **Stopping infinite token burn**: If an agent cannot clear an ERC `Soft-Connect` or parasitic degradation within 2 clean iterations, the bottleneck is almost always an architectural/floorplan trade-off that requires a 10-second human judgment, not 20 more blind retries.

---

## 5. Dijkstra Equivalent Parallel Resistance (`R_eff`) vs Naive Algebraic Sum

**Decision**: In `parse_dspf_parasitics`, net resistance is computed via shortest-path Dijkstra from the net port/trunk to every reachable device pin followed by parallel conductance combination ($R_{\text{eff}} = 1 / \sum (1/R_i)$), rather than summing all extracted micro-resistors in the `.spf` file.

**Why**: On multi-finger RF/high-speed devices (e.g., 32–128 parallel fingers), summing every extracted metal/via stub produces 5×–50× inflated bogus resistance numbers that mislead both humans and LLMs into widening wires when the real bottleneck is coupling capacitance $C_{\text{cpl}}$. Case 1 demonstrates this directly (`R_eff = 1.423 Ω` vs naive raw sum `10.2 Ω`).

---

## 6. Always-On Safety Fence & Zero Foundry NDA Rules in Open Source

**Decision**:
- Ship zero proprietary foundry design rules (`pdk_rules_engine.py` reads all numbers strictly from the active PDK JSON; the repository ships only open-source 130nm and generic textbook templates).
- Enforce `safety_fence.py` pre-execution red lines blocking bare `ssh`, PDK path reads, credential file reads, and `.cdslck` deletions.
- Enforce an automated full-tree leak scanner inside `tests/test_public_release.py` so confidential tokens can never slip into a public commit.

---

## 7. Why Direct PDK Rules + 6-in-1 Orthogonal Test-Key Beat Functional-Circuit 1-Shot Inversion

**Decision**: For cross-node and cross-topology parasitic estimation (`backend/pdk_parasitic_db.py`), AnalogCoSim parses plaintext foundry rule decks directly across 7 native formats (`EMX .proc`, `Assura procfile+p2lvsfile`, `Calibre xRC rules`, `Quantus .ict`, `.ircx`, `.itf`, `RC Table`) and falls back to ONE unified **6-in-1 Orthogonal Process Calibration Coupon** (`ACS_PROCESS_CAL_COUPON`) whenever rules are encrypted or partially hidden (`#beginHide` / `use_encryption`), while raising an explicit `routing_contamination_risk = HIGH` warning if a user tries to invert pure process parameters from an arbitrary functional circuit `.spf`.

**Why**: Real 180nm silicon closed-loop verification (`Calibre xRC -pdb -rcc`, reduction OFF, PG extracted, `Spectre APS conservative`) proved this quantitatively:
- Direct PDK rule parsing + Mode 1 zero-layout prediction on a 42-MOS folded-cascode OTA (`AMP_2ND`) matched real post-layout `dcOp` within `< 0.01%`, open-loop `f_-3dB` within `-0.34% ~ -0.01%`, and `GBW` within `-0.89% ~ -0.49%` across all 6 `CL × Temp` (`10/50/200 fF × 25/110 °C`) corners.
- Conversely, inverting 1-Shot `device_local` parameters from a real 29-MOS dynamic comparator (`COMP.spf`) baked the comparator's dense clock/latch routing capacitance into per-micron transistor coefficients; applying those contaminated coefficients to `AMP_2ND` blew up median capacitance error from `31.8%` to `421.3%` (`0/25` nets in envelope). Decoupling process basis ($\Phi_{\text{PDK}}$) from circuit geometry ($G_{\text{Layout}}$) is non-negotiable for cross-topology generalization.

---

## 8. Honest Capability Boundaries (What AnalogCoSim Is NOT)

- **Not a replacement for physical EDA engines**: Real EM field solving (EMX/HFSS), foundry sign-off DRC/LVS/ERC (Calibre), RC extraction (StarRC), and transistor-level simulation (Spectre) still execute on licensed EDA tools on your Linux server. AnalogCoSim orchestrates their inputs, audits their raw outputs, visualizes parasitics, and enforces engineering discipline.
- **Not "one-sentence autonomous tape-out"**: Human engineers retain architectural ownership, module permission grants, and final sign-off authority.
