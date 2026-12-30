![AnalogCoSim 架构主图：模拟 IC 工程师在双层透视工程台调试片上原理图，实时透视底层多指晶体管与平行金属线寄生（C_cpl / R_eff）并通过 SPF 校准闭环反哺前仿，右侧联动显示四轨幅频响应与防呆护栏](docs/images/hero_architecture.jpg)

# AnalogCoSim

**中文** | [English](README.md) | [⚡ 极简独立版 (`AnalogCoSim-Lite`)](https://github.com/haizhang040308-cmyk/AnalogCoSim-Lite) | [📖 保姆级全图文用户说明书（13张实机标注图）](docs/USER_MANUAL_ZH.md) | [⚡ 在线试玩（GitHub Pages）](https://haizhang040308-cmyk.github.io/AnalogCoSim/) | [🚀 零安装驾驶舱试玩](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | [📰 公众号全套宣传图文与资料](docs/publicity/EP02_Article.md) | [📐 架构取舍](docs/decisions.md) | [🛡️ 安全边界](SECURITY.md)

**理念与简介**：`AnalogCoSim`（**V2.5.0**）不制造“AI 替代芯片工程师”的焦虑，而是致力于把**“后仿的物理掌控感”提前装进模拟 / 射频 / 高速 IC 工程师的前仿桌面**。它是一套 **100% 纯 Python 3 标准库实现**（零 `pip` / `npm` 依赖，兼容断网老 CentOS 7，无需 Virtuoso 即可启动）的开源协同平台，现已升级为 **V2.5.0 单路径统一物理架构**：涵盖**水平梳状/竖直通孔条接入构型物理轴、双温 `25→110 °C` 局部 MOL/通孔 vs 上层铜 TCR 解耦、等总鳍数 (`0 mW`) 非对称 P/N 多 `nfin (2/4/6/8)` 扫参、闭环 `110 °C` EM 自动扩宽干线反馈、中心虚地单开关差分负载 `RLOAD_VG_DIFF`、`PoisonLegacyDict` 纯净性守卫、$C^\infty$ 连续优化器模式、推挽互补 Y 树纯 AC 干线分流、多工艺角原厂分角实读与 8 区正交 Test-Key（含 LOO 防偷看交叉验证）**，并打通画布 Auto 收紧、GDSII/StarRC 三轨消融、2.5D 电感并回与独立只读监理（2 轮熔断），内置 **12 个标准 MCP 工具**。

---

## 0. 完全独立新用户 30 秒极速上手

| 使用方式 | 零门槛入口 | 适合场景 |
| :--- | :--- | :--- |
| **🌐 0 秒在线免安装体验** | [在线前仿寄生试算页](https://haizhang040308-cmyk.github.io/AnalogCoSim/) · [在线完整驾驶舱](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | 点开浏览器直接拖滑块、玩 2.5D 电感并回与 30 秒监理演示 |
| **💻 30 秒本地完整运行** | Windows 双击 `start_analogcosim.bat`；Linux/macOS 运行 `bash start_acs.sh` | 拖入你自己的 `.spf`/`.gds`、连自己的 SSH EDA 服务器与导入未知 PDK |
| **📖 保姆级全图文说明书** | 👉 [**点击阅读完整 13 张实机标注图文手册 (`docs/USER_MANUAL_ZH.md`)**](docs/USER_MANUAL_ZH.md) | 陌生用户从安装启动到 V2.0 三路 PDK 建库、6合1 Test-Key、接服务器、接 12 工具 MCP 全程图文教学 |
| **📰 公众号全套宣传资料** | 👉 [**公众号图文源稿 + 12 张高清图/GIF + 手机精排 PDF (`docs/publicity/`)**](docs/publicity/README.md) | 完整技术推导、28nm 6 电路实测图与动图存档 |

---

## 1. 实机界面一览（更多 13 张逐功能标注大图见 [保姆级说明书](docs/USER_MANUAL_ZH.md)）

### 驾驶舱全景：三栏工程布局 + 设计师电路偏好方向盘 + 模块级权限硬锁
![驾驶舱全景实机标注](docs/images/manual/01_overview_cockpit.png)

### V2.0 三路自适应 PDK 建库 + 6 合 1 正交 Test-Key + 精度验证门禁 + 任意 SPICE 三档预测
![V2.0 三路 PDK 建库与三档几何解耦预测](docs/images/manual/12_v2_three_path_testkey_db.png)

### 6 合 1 正交工艺标定版图（`ACS_PROCESS_CAL_COUPON`）纯 Python 一键生成并直载主画布
![6合1正交Test-Key版图在主画布渲染](docs/images/manual/13_v2_testkey_gds_canvas.png)

### 同画布 2.5D 电感逐层预演 + 一键并回全片主画布（支持 `Ctrl+Z` 与磁耦合刷新）
![2.5D 电感小程序并回主画布](docs/images/manual/07_inductor_25d_merge.png)

---

## 2. 六大核心白盒能力

1. **阶段 1 · 前仿即见后仿 & `Auto` 收紧（`backend/presim_parasitic_predictor.py`）**：画版图前拖动走线长度、邻线间距与等积 `(m, nf)` 拆指，秒出 `TYPICAL / RCMAX` 寄生与带宽底线，一键导出可开关 `pex_surrogate.scs`；
2. **阶段 2–3 · 人在环偏好方向盘 + 五条 BeyondDRC 底线 + 权限隔离**：显式锁定保带宽 / 保 `gm` / 平 `ΔGD` / `0 mW` 宽长比与 `APS conservative (1e-4)`，按模块拧开 `LOCKED / READ_ONLY / ROUTE_ONLY / FULL_EDIT`（后端 `HTTP 403` 硬拦），所有改动支持 30 步 `Ctrl+Z`；
3. **阶段 4 · 纯 Python GDSII / StarRC `.spf` X 光三轨消融 + 11 颗开关代理压缩**：零 Virtuoso 直读二进制 `.gds` 与 `.spf`，Dijkstra 精确算并联等效阻 $R_{\text{eff}}$，一键生成 `C_ONLY / R_ONLY / NO_C_<NET>` 消融网表，并把上万颗碎 RC 压为约 11 颗非负分布开关 RC 回代前仿提速百倍；
4. **阶段 5 · 内嵌 2.5D 分层电感小程序 & GSGSG 协同 T-Coil**：4 步逐层预演（开槽地屏蔽 → 底层穿桥 → `0-nm` 多过孔阵 → 顶层八角线圈），一键并回主画布并实时刷新全片电感两两磁隔离；
5. **V2.3.1 核心升级 · 7 类原生 PDK 规则直读 + 6 合 1 正交 Test-Key + 5 角温漂与真实硅片闭环（`backend/pdk_parasitic_db.py`）**：
   - **三路自适应建库与显式 EMX 选择器**：先按「是否加密（含 `#beginHide / use_encryption` 半加密拦截）/ 文件格式 / 6 大物理域覆盖率 / 可解释性」自动分流为 **路径 1 直读解析**、**路径 2 混合标定**、**路径 3 6 合 1 正交 Test-Key**；现已原生直读 **7 类明文规则**（`EMX .proc` 主/副角与 `.s2p` 锚定、`Assura procfile+p2lvsfile`、`Calibre xRC rules` 直读 2D 场解电容、`Quantus .ict`、`.ircx`、`.itf`、RC 表）并支持绑定目标 PDK `.layermap`；
   - **5 角温漂与 Spectre 实测 0 报错可运行子电路**：支持 `TYPICAL / CMAX / CMIN / RCMAX / RCMIN` 5 个 BEOL 工艺角 × 温度（`tc1/tc2` + `model acs_r_tnom25 resistor tnom=25`）、Planar/FinFET CPE 防双计、串联共扩散拼管自动识别、`DUMMY_TIED` 绑死管跳过、Spectre `multi=` 倍率与 `(...)*1e-15` 零报错语法；
   - **180nm 真实 Calibre xRC `R+C+CC` + Spectre `APS conservative` 闭环实证**：在两颗真实 180nm 版图（42-MOS 折叠共源共栅运放 `AMP_2ND`、29-MOS 动态比较器 `COMP`，LVS=`CORRECT`、`-pdb -rcc` 化简全关含电源地）上实测，零版图 Mode 1 使运放 6 组 `CL (10/50/200 fF) × 温度 (25/110 °C)` 的 `f_-3dB` 误差从纯前仿 `+5.1% ~ +9.7%` 压至 **`-0.34% ~ -0.01%`**、`GBW` 误差 **`-0.89% ~ -0.49%`**、`dcOp` 偏差 `< 0.01%`（单网中位误差 `C ~30%` / `R 22–25%`）；反例拿功能电路 `COMP.spf` 走传统 1-Shot 反提会亮红灯告警并导致迁移误差飙升至 **`421.3%`**；同时保留 28nm 同风格高速双柱 1-Shot 基准（`M0 → T1–T5` 均误 `38.6% → 3.1%`，盲测 `T4 -1.2% / T5 +2.2%`）；
6. **无 AI 确定性算力 + 独立只读监理（2 轮熔断）**：内置 **4 工艺角 `/dev/shm + nutbin + ahdllibdir` 并发加速签核模板**（默认 `Dry-Run` 预览，严锁 `APS conservative` 零 `altergroup`）；第三方只读监理自动拦截假后仿、容差放水与 Calibre ERC 软连接，连卡 2 轮熔断交还工程师拍板。

---

## 3. V2.5.0 八大实战场景一键展示 + 两大 130nm 公开 Benchmark（零 NDA）

无需商业 PDK 或 Cadence License，本机 Python 3 在 **< 1 秒** 内完整复现全部实测数据：

```bash
python3 examples/run_v25_showcase.py      # 一键运行 V2.5.0 八大统一物理实战案例（180nm / 28nm / 12nm）
python3 examples/case1_130nm_wideband_pex_ablation/run_case1_repro.py
python3 examples/case2_supervisor_fake_postsim_fuse/run_case2_repro.py
```

| # | 节点 / 电路场景 | V2.4.0 / V2.5.0 升级能力 | 实跑输出亮点 |
|---|---|---|---|
| **1** | `180nm` 折叠共源共栅运放 | 双角原厂同载 (`typical/rules` + `rcworst/rules`) + `CMAX` 正交推算 + 共扩散/Dummy 保护 | `TYPICAL` 与 `RCMAX` 均 `NATIVE_RULE_FILE`；`CMAX` `R↓0.072 / C↑0.0384`；`STACK_MID` `[2.36..2.45] fF`；`MOM_0DC=True` |
| **2** | `28nm` 28 mA 推挽驱动核 | 自动 `K=3` Y 树纯 AC 干线分流 + 多电源塔 $R_{\text{floor}} + R_1/N$ 饱和曲线 | `R_trunk(110°C)=4.394 Ω`，免除 **`246.09 mV/支路`** 虚假 DC 压降；电源塔 `N=1→4→8`：`24.65 → 8.86 → 6.23 Ω` |
| **3** | `12nm` 高速级 (`110 °C`) | 0 mW 额外功耗 GBW $\tau_\Sigma$ 几何选型（前级内阻 `R_drv` 扫参 + `CMOS`/`CML`） | `5Ω→ALL_DG`；`28Ω→PM_DG_NM_SG`；`120Ω→ALL_SG`；`CML 45Ω→ALL_SG` |
| **4** | `12nm` 169 点扫参 (`N=24..360`) | 离散整数 `K` 阶跃悬崖 vs `continuous_solver_mode` ($C^\infty$) | `N=132→134`：离散 `ΔRd=17.22% / ΔC=12.17%` → 连续 **`1.22% / 1.71%`** (`K_eff 1.000→3.469`, `PASS`) |
| **5** | `12nm` 22 mA 高流走线 | `110 °C` EM / IR 压降 ↔ 加宽线宽 ↔ `ΔC_gnd` 电容代价联动 | `M3 (0.88µm) FAIL 0.11× → W_rec=11.79µm (IR 469.9→35.1mV, +9.00fF)`；`M8 (2.5µm) PASS 1.59× (8.3mV)` |
| **6** | `12nm/180nm` 8区 Test-Key | 3 线宽 OLS ($R^2$) + `2×L`/减鳍双线性 + MOM 零双计 + LOO + 四温温漂 vs 功能电路混叠反例 | 反演 `36` 项、M1 OLS **`R²=1.0`**、`MOM c_area_extra=0.0`、LOO `4.37%/4.4%`；功能电路反提亮 **`HIGH`** 红灯 |
| **7** | `12nm` 接入构型 + 双温 TCR + EM 自扩宽 + 中心虚地负载 | `Comb (0.72)` vs `Bar-Via (0.93)` + `25→110 °C` MOL/Cu TCR + EM 自扩宽 + `RLOAD_VG_DIFF` | `Bar-Via` **`48.58 → 52.25 GHz (+7.55%)`**；TCR `0.000375` vs `0.001965/°C` (**`5.2×`**)；`M6` 扩宽 `0.56→3.56µm (+0.93fF)`；`RLOAD_VG_DIFF` 省容 **`+4.49 fF (+31.4%)`** |
| **8** | `12nm` 非对称多 `nfin` (`2/4/6/8`) + 纯净守卫 | 等总鳍数 (`0 mW`) P/N 差异扫参 + `PoisonLegacyDict` 旧表拦截守卫 | 互补 CMOS 锁定 **`nfin=4`** (`37.17 GHz`)；纯 NMOS CML 在 **`nfin=6`** (`44.21 GHz`) 胜出；旧残余键访问立即抛错拦截 |

- **130nm 案例 1（前仿预估 → 二进制 GDSII/SPF 解析 → 三轨消融 → `.spf` 误差校准闭环）**：零版图预判 `MID_P` RCMAX **`39.22 fF / 7.80 GHz`** vs 实提 **`44.6 fF / 7.75 GHz`**（仅差 `0.05 GHz`），自动反推校准系数 `k_c_gnd=1.018, k_c_cpl=1.269`；三轨消融证伪走线电阻（电容占 `95.0%`），零增功耗移线救回 `7.75 → 10.50 GHz`；ERC 抓出 `1` 处 `SOFT_CONNECT_PWELL` 真隐患并过滤 `2` 处 Dummy。
- **130nm 案例 2（确定性防呆护栏 + 2 轮熔断 + GSGSG T-Coil）**：Round 1 单次拦住 5 项 P0 假后仿/容差/覆盖疏漏，Round 2 触发 **2 轮熔断** 呈交 `2,760` 字三段式中文简报，Round 3 补齐验证零违例放行；EMX 无源性 `max_sv=0.96329 <= 1.01`；`100 µm` GSGSG T-Coil 将带宽从 `25.2` 拓至 **`62.5 GHz`**。

---

## 4. 本地自检、发布门禁与 MCP 挂载

```bash
python3 backend/acs_selfcheck.py          # 7 段式 0-PDK 黄金自检 (~36 ms)
python3 backend/acs_server.py --host 127.0.0.1 --port 8765
python3 scripts/verify_public_release.py  # 全量 24 项单测 + 12 工具 MCP 实测 + 零 NDA 泄露门禁
```

标准 MCP 客户端配置（详见 [保姆级说明书第 10.4 节](docs/USER_MANUAL_ZH.md#104-挂载为标准-mcp-工具antigravity--claude-code--cursor--dsh-通用)）：
```json
{
  "mcpServers": {
    "analogcosim": {
      "command": "python3",
      "args": ["/absolute/path/to/AnalogCoSim/backend/acs_mcp_server.py"]
    }
  }
}
```

许可证：[MIT](LICENSE)
