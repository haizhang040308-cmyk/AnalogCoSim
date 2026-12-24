![AnalogCoSim 架构主图：模拟 IC 工程师在双层透视工程台调试片上原理图，实时透视底层多指晶体管与平行金属线寄生（C_cpl / R_eff）并通过 SPF 校准闭环反哺前仿，右侧联动显示四轨幅频响应与防呆护栏](docs/images/hero_architecture.jpg)

# AnalogCoSim

**中文** | [English](README.md) | [📖 保姆级全图文用户说明书（11张实机标注图）](docs/USER_MANUAL_ZH.md) | [⚡ 在线试玩（GitHub Pages）](https://haizhang040308-cmyk.github.io/AnalogCoSim/) | [🚀 零安装驾驶舱试玩](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | [📰 公众号全套宣传图文与资料](docs/publicity/EP02_Article.md) | [📐 架构取舍](docs/decisions.md) | [🛡️ 安全边界](SECURITY.md)

**理念与简介**：`AnalogCoSim` 不制造“AI 替代芯片工程师”的焦虑，而是致力于把**“后仿的物理掌控感”提前装进模拟 / 射频 / 高速 IC 工程师的前仿桌面**。它是一套 **100% 纯 Python 3 标准库实现**（零 `pip` / `npm` 依赖，兼容断网老 CentOS 7，无需 Virtuoso 即可启动）的开源协同平台，打通了从**人摆骨架 → 前仿即见后仿 → 人在环五条底线 → 授权精优与反标压缩 → 同画布 2.5D 电感并回 → AI 1-Shot 跨电路泛化 → 独立只读监理（2 轮熔断）**的完整闭环，并内置 **9 个标准 MCP 工具**（兼容 Antigravity / Claude Code / Cursor / DeepSeek Harness）。

---

## 0. 完全独立新用户 30 秒极速上手

| 使用方式 | 零门槛入口 | 适合场景 |
| :--- | :--- | :--- |
| **🌐 0 秒在线免安装体验** | [在线前仿寄生试算页](https://haizhang040308-cmyk.github.io/AnalogCoSim/) · [在线完整驾驶舱](https://haizhang040308-cmyk.github.io/AnalogCoSim/demo_snapshot.html) | 点开浏览器直接拖滑块、玩 2.5D 电感并回与 30 秒监理演示 |
| **💻 30 秒本地完整运行** | Windows 双击 `start_analogcosim.bat`；Linux/macOS 运行 `bash start_acs.sh` | 拖入你自己的 `.spf`/`.gds`、连自己的 SSH EDA 服务器与导入未知 PDK |
| **📖 保姆级全图文说明书** | 👉 [**点击阅读完整 11 张实机标注图文手册 (`docs/USER_MANUAL_ZH.md`)**](docs/USER_MANUAL_ZH.md) | 陌生用户从安装启动到接自己服务器、接自己 PDK、接 MCP 全程图文教学 |
| **📰 公众号全套宣传资料** | 👉 [**公众号图文源稿 + 12 张高清图/GIF + 手机精排 PDF (`docs/publicity/`)**](docs/publicity/README.md) | 完整技术推导、28nm HKMG 6 电路实测图与动图存档 |

---

## 1. 实机界面一览（更多 11 张逐功能标注大图见 [保姆级说明书](docs/USER_MANUAL_ZH.md)）

### 驾驶舱全景：三栏工程布局 + 设计师电路偏好方向盘 + 模块级权限硬锁
![驾驶舱全景实机标注](docs/images/manual/01_overview_cockpit.png)

### 同画布 2.5D 电感逐层预演 + 一键并回全片主画布（支持 `Ctrl+Z` 与磁耦合刷新）
![2.5D 电感小程序并回主画布](docs/images/manual/07_inductor_25d_merge.png)

### AI 1-Shot 跨电路零样本泛化：标定 1 个母模 `M0`，直推盲测 `T4 / T5` 与 `Custom` 自动算线长
![1-Shot 跨电路零样本泛化与 auto_span](docs/images/manual/04_pdk_custom_autospan.png)

---

## 2. 六大核心白盒能力

1. **阶段 1 · 前仿即见后仿 & `Auto` 收紧（`backend/presim_parasitic_predictor.py`）**：画版图前拖动走线长度、邻线间距与等积 `(m, nf)` 拆指，秒出 `TYPICAL / RCMAX` 寄生与带宽底线，一键导出可开关 `pex_surrogate.scs`；
2. **阶段 2–3 · 人在环偏好方向盘 + 五条 BeyondDRC 底线 + 权限隔离**：显式锁定保带宽 / 保 `gm` / 平 `ΔGD` / `0 mW` 宽长比与 `APS conservative (1e-4)`，按模块拧开 `LOCKED / READ_ONLY / ROUTE_ONLY / FULL_EDIT`（后端 `HTTP 403` 硬拦），所有改动支持 30 步 `Ctrl+Z`；
3. **阶段 4 · 纯 Python GDSII / StarRC `.spf` X 光三轨消融 + 11 颗开关代理压缩**：零 Virtuoso 直读二进制 `.gds` 与 `.spf`，Dijkstra 精确算并联等效阻 $R_{\text{eff}}$，一键生成 `C_ONLY / R_ONLY / NO_C_<NET>` 消融网表，并把上万颗碎 RC 压为约 11 颗非负分布开关 RC 回代前仿提速百倍；
4. **阶段 5 · 内嵌 2.5D 分层电感小程序 & GSGSG 协同 T-Coil**：4 步逐层预演（开槽地屏蔽 → 底层穿桥 → `0-nm` 多过孔阵 → 顶层八角线圈），一键并回主画布并实时刷新全片电感两两磁隔离；
5. **进阶 · AI 1-Shot 工艺基底标定与跨电路零样本泛化（`M0 → T1–T5`）**：仅凭 1 个覆盖全原语的标定母模 `M0` 经 `*|NET` + 独立 `1 A` 图拓扑 BFS（`max_hops=3`）+ 两点线性拆层回归反演基底，配合 100% Schematic-Only `auto_span` 自动算线长，实测将 5 套未见拓扑的平均带宽误差由理想前仿 **`38.6%` 压至 `3.1%`**（两套先锁预测后落片独立盲测 `T4 -1.2% / T5 +2.2%` 均值 **`1.7%`**），群延时均误 **`2.1%`**；
6. **无 AI 确定性算力 + 独立只读监理（2 轮熔断）**：内置 **4 工艺角 `/dev/shm + nutbin + ahdllibdir` 并发加速签核模板**（默认 `Dry-Run` 预览，严锁 `APS conservative` 零 `altergroup`）；第三方只读监理自动拦截假后仿、容差放水与 Calibre ERC 软连接，连卡 2 轮熔断交还工程师拍板。

---

## 3. 两大 100% 公开可复现 Benchmark 案例（零 NDA · SkyWater SKY130）

无需商业 PDK 或 Cadence License，本机 Python 3 在 **< 0.5 秒** 内完整复现：

```bash
python3 examples/case1_sky130_wideband_pex_ablation/run_case1_repro.py
python3 examples/case2_supervisor_fake_postsim_fuse/run_case2_repro.py
```

- **案例 1（前仿预估 → 二进制 GDSII/SPF 解析 → 三轨消融 → `.spf` 误差校准闭环）**：零版图预判 `MID_P` RCMAX **`39.22 fF / 7.80 GHz`** vs 实提 **`44.6 fF / 7.75 GHz`**（仅差 `0.05 GHz`），自动反推校准系数 `k_c_gnd=1.018, k_c_cpl=1.269`；三轨消融证伪走线电阻（电容占 `95.0%`），零增功耗移线救回 `7.75 → 10.50 GHz`；ERC 抓出 `1` 处 `SOFT_CONNECT_PWELL` 真隐患并过滤 `2` 处 Dummy。
- **案例 2（确定性防呆护栏 + 2 轮熔断 + GSGSG T-Coil）**：Round 1 单次拦住 5 项 P0 假后仿/容差/覆盖疏漏，Round 2 触发 **2 轮熔断** 呈交 `2,760` 字三段式中文简报，Round 3 补齐验证零违例放行；EMX 无源性 `max_sv=0.96329 <= 1.01`；`100 µm` GSGSG T-Coil 将带宽从 `25.2` 拓至 **`62.5 GHz`**。

---

## 4. 本地自检、发布门禁与 MCP 挂载

```bash
python3 backend/acs_selfcheck.py          # 7 段式 0-PDK 黄金自检 (~36 ms)
python3 backend/acs_server.py --host 127.0.0.1 --port 8765
python3 scripts/verify_public_release.py  # 全量 19 项单测 + MCP 实测 + 零 NDA 泄露门禁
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
