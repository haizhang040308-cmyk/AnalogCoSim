# -*- coding: utf-8 -*-
"""
platform_assistant.py — Context-Aware Platform Assistant & Whitelisted Action
Copilot for「模拟芯片设计联合AI仿真平台」.

Two-Layer Design:
  1. Read-Only Consultation (Instant, 0-Token):
     Explains Gate rejections, RCC hotspots, PDK findings, State drifts, and
     P/A/B/C/D role contracts using live platform data + plain-Chinese guidance.
  2. Controlled Platform Action Copilot (Human-Confirmed):
     Maps natural-language requests ONLY to safe whitelisted platform APIs
     (sync_bus, init_bus, run_audit, resolve_gate, push_wechat, module_update,
      create_agent_task, ui_navigate). NEVER directly mutates OA libraries or
     bypasses P/A/B/C/D single-writer locks.
"""
import re
from typing import Any, Callable, Dict, List, Optional


KNOWLEDGE_BASE: Dict[str, Dict[str, str]] = {
    "P_SCH_CHECK_DIRTY": {
        "title": "前仿原理图 schCheck 未清零",
        "meaning": "Virtuoso 原理图检查存在错误或警告（常见：悬空线头 dangle、未对齐 0.0625 网格、标签穿线或短桩未连）。",
        "impact": "直接生成网表可能漏连或端口短路，导致后续 LVS/前仿口径全错。",
        "advice": "打回给窗口 P 在原理图修到 schCheck=(0 0) 并显式 dbSave；这类规格修复属于窗口 P 免请示自主决策区。",
    },
    "P_MAESTRO_DESYNC": {
        "title": "ADE Maestro maestro.sdb 与 active.state 变量不同步",
        "meaning": "批改变量时只改了 maestro.sdb，没有同步改 XML active.state 里的 variableTable。",
        "impact": "在 Virtuoso 打开 Maestro 时会被旧 active.state 静默覆盖回退，跑出假参数结果。",
        "advice": "打回窗口 P 用脚本双边改写并核验 0 差异后重出网表。",
    },
    "P_STB_INDUCTOR_IN_TRAN": {
        "title": "瞬态/眼图网表残留 STB 断环大电感（1G H）",
        "meaning": "做环路稳定性 STB 用的断环 1G H 大电感被错误留在了 tran 瞬态仿真网表里。",
        "impact": "直流/低频反馈环路在瞬态中被切断，眼图和偏置完全失真。",
        "advice": "在窗口 P 移除 tran 网表中的 1G H 断环电感（改用 iprobe 或独立配置）。",
    },
    "P_ZERO_PARASITIC_PRESIM": {
        "title": "前仿未挂载寄生代理（零寄生虚高风险）",
        "meaning": "前仿网表未包含 02_PEX_SURROGATE.scs 或 C_PRE_* 寄生占位电容。",
        "impact": "前仿带宽和眼图虚高，一进版图 A 就会坍塌返工。",
        "advice": "挂载真实 C_pd+C_pad+C_esd 与合理 C_PRE_* 代理后重新定参锁定。",
    },
    "P_EYE_EDGE_ASYMMETRY": {
        "title": "无噪前仿眼图上升/下降沿严重不对称",
        "meaning": "上升沿和下降沿过零线束宽度 Rib_R / Rib_F 差距过大（>2.2×），常由级间削波、伪差分关断饥饿或过驱动 Vov 过低引起。",
        "impact": "PAM-4 水平眼宽和线性度 RLM 急剧恶化。",
        "advice": "打回窗口 P 按五步法医流程做逐级 Vpp/RLM 解剖并重分配电流/紧凑指宽（切忌盲目加宽末级 nf）。",
    },
    "A_ERC_REAL_HAZARD": {
        "title": "ERC 检出真实电学隐患（Soft-Connect / 浮空阱 / 缺失 Tap）",
        "meaning": "版图存在衬底/阱浮空、软连接、NWELL/PWELL/DNW 偏置冲突或浮空栅极。",
        "impact": "流片后可能引发 Latch-up（闩锁效应）、漏电激增或器件失效。",
        "advice": "必须打回窗口 A 补齐护环/Tap 与隔离阱连接，严禁直接豁免。",
    },
    "A_CPRE_BOUNDARY_ERR": {
        "title": "单模块后仿误删 C_PRE_* 占位电容",
        "meaning": "提取单模块后仿网表时，把未铺版模块或差分对称臂的占位电容 C_PRE_* 一并删掉了。",
        "impact": "会制造“后仿带宽比前仿还高”的假象（假后仿）。",
        "advice": "仅删已铺版模块自身的 C_PRE_*，100% 保留对称臂和未铺版块的占位电容。",
    },
    "A_PARAM_DRIFT_LOCKED": {
        "title": "提取网表器件数量/尺寸与 01_LOCKED_PARAMS.json 不一致（P2 熔断）",
        "meaning": "版图提取出的 MOS 指数量与前仿锁定的总指数量不一致。",
        "impact": "意味着版图端私自改动了电路定版尺寸，图板契约已被破坏。",
        "advice": "已触发 P2 人工拍板：请确认是还原版图尺寸（↺ 归零重做），还是授权更新锁定参数。",
    },
    "B_PASSIVITY_FAIL": {
        "title": "EMX 无源器件 .sNp 非无源（Passivity 失败）",
        "meaning": "提取出的 S 参数矩阵在部分频点奇异值 > 1.01（相当于无源电感变成了“有源放大器”）。",
        "impact": "带入 Spectre 瞬态仿真极易诱发不收敛或虚假高频振荡。",
        "advice": "打回窗口 B 检查 EMX 端口参考面、去嵌设置或网格精度重抽。",
    },
    "C_STALE_ARTIFACT_INCLUDE": {
        "title": "顶层后仿网表引用了旧版 .spf / .sNp",
        "meaning": "窗口 C 顶层网表 include 的路径与当前 A/B 最新发布版本不一致。",
        "impact": "整轮顶层回归跑的是过时版图/电感，结论无效。",
        "advice": "自动打回窗口 C 更新网表 include 路径后重跑回归。",
    },
    "C_ANOMALY_BW_JUMP": {
        "title": "物理反常：后仿带宽较前仿反升 >5%（P2 熔断）",
        "meaning": "加上了版图寄生电阻电容后，带宽反而莫名其妙涨了 5% 以上，违背一般物理直觉。",
        "impact": "高度怀疑漏提了关键耦合电容、某条高容负载支路断开了、或电感过峰虚高。",
        "advice": "不要直接放行！建议先让 C 跑一轮 C_ONLY / R_ONLY 寄生消融核查物理成因，确认无误再人工拍板放行。",
    },
    "DRIFT_TIA_VERSION": {
        "title": "本地工程看板存在版本漂移（v46 vs v48m）",
        "meaning": "v19_project_state.json 里旧字段 post_codesign_v20 还停在 v46，而 v20_v48_signoff 已更新到 v48m。",
        "impact": "人工看面板容易看错功耗和面积口径。",
        "advice": "同步 PROJECT_BUS 真理看板并统一以最新签核数据为准。",
    },
    "PROJECT_BUS_SYNC": {
        "title": "什么是「同步总线 (PROJECT_BUS)」？",
        "meaning": "PROJECT_BUS 是放在远程 Linux 服务器工作目录下的“共享公告板”文件夹，里面存着 00_CURRENT_STATE.md（全局唯一真相看板）、01_LOCKED_PARAMS.json（锁定器件参数）、02_PEX_SURROGATE.scs（寄生反哺模型）、03_WINDOW_LOCKS.md（谁在写哪个库的互斥锁）、04_GATE_STATUS.json（四段门禁状态）和 05_ROLE_CONTRACTS.json（角色分工契约）。",
        "impact": "点「同步总线」就是以【只读】方式把服务器最新这批共享文件拉回本机看板，并自动核对本地界面有没有版本落后（漂移）或多人写锁冲突——绝不会改动服务器上的主力 OA 库。",
        "advice": "每当你切回来看进度、或者其他窗口刚刚跑完前仿/版图/EMX 交卷时，点一次「🔄 同步」就能看到最新真实状态。",
    },
    "BUS_INIT_CONCEPT": {
        "title": "什么是「初始化总线 (00~05 协议)」？",
        "meaning": "在本地缓存目录一键生成标准的 00~05 总线模板文件与 P/A/B/C/D 五角色行为契约（05_ROLE_CONTRACTS.json），给新项目打好协作规矩。",
        "impact": "只补充缺失的协议模板，不会覆盖已有的工程数据或服务器 OA 库。",
        "advice": "新项目第一次使用时点一次「📦 初始化」即可。",
    },
    "CIRCUIT_BREAKER_CONCEPT": {
        "title": "什么是「2 轮熔断」机制？",
        "meaning": "独立第三方监理（窗口 D）发现某个板块交卷不合规时会先自动打回给原窗口返工；但如果同一板块连续被打回 2 轮仍未过关，或者检出 P2 级电路参数漂移/物理反常，系统会立刻停手锁定（熔断），不再无限烧 token 空转。",
        "impact": "彻底避免 AI 反复原地打转或私自放宽标准凑通过，把关键拍板权交还给工程师。",
        "advice": "触发熔断后看一眼三段式简报，决定是「✅ 人工拍板放行」还是「↺ 归零重做」。",
    },
    "AUTO_TIGHTEN_PRESIM": {
        "title": "阶段 1 · 画布 Auto 收紧 + 零提取前仿等效 RC",
        "meaning": "设计师先在画布按端口流向大致摆好模块，点击工具栏「🧲 Auto收紧+前仿RC」，程序按工艺间距和对称轴自动把模块向中心收紧对齐（支持 Ctrl+Z 撤销），并立即按收紧后的几何跨度折算出前仿可开关占位寄生网表（pex_surrogate.scs）。",
        "impact": "还没跑耗时的 StarRC 提取，就能在前仿里第一时间感知带宽损耗、有效 gm 退化与群延时变化。",
        "advice": "摆完骨架点一次「🧲 Auto收紧+前仿RC」，或打开「⚡ 前仿试算台」拖动走线长度/间距与等积 (m, nf) 拆指实时看曲线。",
    },
    "DESIGN_INTENT_LOOP": {
        "title": "阶段 2 · 设计师电路偏好（人在环方向盘）",
        "meaning": "位于右侧「🤖 AI审批」页最顶部的「🎯 设计师电路偏好与物理底线」卡片。人可以直接勾选高 -3 dB 带宽、保有效 gm/增益、压平通带群延时 ΔGD、锁死原理图总宽长比（0 mW 增量），以及是否允许等总宽缩单指宽 W_f。",
        "impact": "点击「💾 保存意图」后会写入全局状态与 PROJECT_BUS/06_DESIGN_INTENT.json，并自动附带进后续每张 AI 优化任务单，杜绝国模脱离电路意图瞎改。",
        "advice": "给模块开放 AI 权限前，先在顶部勾好你的电路偏好和五条物理底线再派单。",
    },
    "FIVE_PHYSICAL_BOTTOMLINES": {
        "title": "阶段 3 · 老工程师五条 BeyondDRC 物理底线",
        "meaning": "① 全行等宽砖墙零黑洞且方形度 AR ≤ 1.25；② 四边零交叠端口就近直入（高速输入禁跨尾流区）；③ 内圈安静 PGR + 隔断 + 外圈规整矩形 NGR 双护环与全有源电学 Dummy；④ 多点叠层低阻汇流 + 脏/净地仅在端口根部星形分离；⑤ 0-nm 齐平多过孔阵列（0 单孔）+ EM 载流加宽 + Calibre 0 DRC / 0 ERC / LVS CORRECT。",
        "impact": "把老工程师的物理审美前置到第 1 轮约束里，防止“过了 DRC/LVS 却性能坍塌”的假过关版图。",
        "advice": "在右侧「设计师电路偏好」卡片里默认 5/5 全开，落片前自动写进 AI 派单合同。",
    },
    "DOUBLE_GUARD_RING": {
        "title": "为什么要加两层 Guard Ring（内 PGR + 外 NGR）？",
        "meaning": "内圈 PGR（P+ 接干净 VSS）负责吸收本地多数载流子（空穴）衬底电流、锁死 NMOS 体电位；外圈 NGR（N-Well + N+ 接 VDD）形成反偏 PN 结隔离沟，吸收外部数字/ESD 注入的少数载流子（电子）防 Latch-up，同时形成规整矩形阱边界消除 WPE 失配。",
        "impact": "在混合信号/全芯片顶层中显著提高高频衬底隔离度并杜绝闩锁，且外环结电容挂在 VDD 上几乎不增加信号节点电容。",
        "advice": "模块放进混合信号顶层或按流片标准交付时建议双环标配；若整体已放进 DNW 深阱隔离岛内则按岛内需求配置。",
    },
    "SURROGATE_11ELEM_COMPRESS": {
        "title": "阶段 4 · 万颗 StarRC .spf 反标压缩成紧凑分布 RC 回代前仿",
        "meaning": "版图抽出成千上万颗碎 RC 后，点击「⚡ 一键反标前仿RC」，平台按端口网络把完整 .spf 的等效串联阻与对地/耦合电容压缩拟合为约 11 颗非负分布开关 RC（pex_surrogate.scs），一键复制回前仿原理图。",
        "impact": "前端后续扫百轮偏置/带宽/眼图时无需每次背着上万颗寄生元件慢跑，实测在 APS conservative 下瞬态求解可提速百倍以上，定稿后再切回全量 .spf 签核。",
        "advice": "在「🔥 全套RCC」页拖入真实 .spf（或直接基于当前画布热点）点击「⚡ 一键反标前仿RC」即可导出。",
    },
    "APS_CONSERVATIVE_RULE": {
        "title": "为什么默认严锁 Spectre APS conservative 最高精度？",
        "meaning": "启用 `spectre -64 +aps=conservative` 且瞬态 `errpreset=conservative`（自动收紧至 reltol=1e-4, maxstep=1p，零后仿 RC 裁剪），禁止为凑速度偷偷把 reltol 放到 1e-2 或开高损 postlayout 裁剪。",
        "impact": "保证高频宽带 25G+ 眼高、过冲、抖动与群延时零数值假象；多工艺角全量签核建议用 `/dev/shm + nutbin + ahdllibdir` 并行调度（避开 APS 下 altergroup 切模型段的重展开开销）。",
        "advice": "监理门禁会自动核查 reltol 与假后仿，保持默认的 APS conservative 锁定即可。",
    },
    "PDK_BASIS_ZERO_SHOT": {
        "title": "进阶 · AI 1-Shot 工艺基底标定与跨电路零样本泛化（M0 → T1–T5 实测验证）",
        "meaning": "AI 先通读工艺库，自主构建 1 个覆盖全部高速原语（LVT N/P MOS、尾流管、低阻/高阻多晶硅电阻与 MOM 电容）的唯一标定母模（M0 CTLE），按双柱 BeyondDRC 落片过 0-DRC/0-ERC/LVS 后抽一次 StarRC RCMAX（-hcell + SKIP_PCELLS 杜绝 MOM 重复计容），通过精确 *|NET 子节点归并 + 独立 1 A 图拓扑 BFS（max_hops=3）+ 两点线性回归（R_via=1.09 Ω + 1.234 Ω/µm）直接反演工艺单位物理基底，再配合 100% Schematic-Only 自动线长估算（auto_span）零样本外推至全新电路。",
        "impact": "在 28nm APS conservative 下，3 套横向校验（T1 +4.5% / T2 -3.5% / T3 -4.3%）+ 2 套先锁预测后落片的完全独立盲测（T4 两级 Cherry-Hooper -1.2% BW / +0.1% GD；T5 互补电流复用差分级 +2.2% BW / -1.9% GD），将 5 路理想前仿平均 38.6% 带宽误差压至 3.1%（两套盲测均值 1.7%）、群延时均误 2.1%。",
        "advice": "点击顶部「⚡ 前仿试算台」切到「🧬 跨电路基底泛化」，可直接粘贴任意母模 .spf 实时反演 V3 拆层基底，并在 Custom 模式下勾选自动算线长（auto_span）一键导出 LPE=0 前仿网表。",
    },
    "INDUCTOR_25D_APPLET": {
        "title": "阶段 5 · 内嵌 2.5D 电感逐层预演小程序与一键并回主画布",
        "meaning": "在右侧「🧲 电感/T-Coil」页内置交互式 2.5D 分层渲染画布，实时按目标电感量 L、最大电流 Imax、频率与屏蔽选项逐层展示 ①开槽地屏蔽(PGS/MESH) → ②底层穿桥 → ③0-nm 齐平多过孔阵列(0单孔) → ④顶层八角主线圈，支持 4 步播放与旋转视角。",
        "impact": "点击「📥 一键并回主画布 (Ctrl+Z)」后，综合出的八角电感会直接写入全片主画布并自动挑选无重叠坐标、立即刷新全片两两磁耦合表（r/OD 与隔离度），随时支持 Ctrl+Z 撤回。",
        "advice": "先选「160pH差分峰化(28nm)」等推荐预设看 2.5D 分层结构，再点「📥 一键并回主画布」即可在主画布直观检查片上摆放与磁隔离。",
    },
    "FAST_4CORNER_SIGNOFF": {
        "title": "多工艺角签核加速 · /dev/shm + nutbin + ahdllibdir 并发模板",
        "meaning": "针对 Spectre APS conservative 满精度签核，在「⚡ 服务器算力」重型闭环卡片内置「④ 4 工艺角 /dev/shm + nutbin 并发加速签核」流水线：把临时读写放入 /dev/shm 内存盘（退出自动 trap 清理）、统一二进制 -format nutbin 与共享 -ahdllibdir，并以 <=4 路独立进程并发跑 tt/ss/ff/sf，彻底避开 APS 下 altergroup 切模型段的重展开拖慢。",
        "impact": "在不放松 reltol=1e-4 / APS conservative 任何一丝精度的前提下，大幅压缩多角后仿与磁盘 I/O 等待时间。",
        "advice": "在「🔌 连接服务器」页保持勾选「🛡️ 安全干跑预览 (Dry-Run)」点击按钮 ④ 即可先审查完整脚本，确认无误再取消勾选实跑。",
    },
    "PDK_V2_THREE_PATH_TESTKEY": {
        "title": "V2.4.0 单路径统一物理模型 + 三路自适应建库 + 8 区正交 Test-Key + Y 树分流与 GBW/EM 顾问",
        "meaning": "先按「是否加密（含 #beginHide / use_encryption 半加密拦截）/ 文件格式 / 6 域覆盖率 / 可解释性」自动分流并原生识别 7 类规则文件（ITF、iRCX、EMX .proc、Quantus .ict、Assura procfile+p2lvsfile、Calibre xRC rules 及 RC 表），支持多工艺角同载分角实读（零二次放大）；加密节点生成升级版 8 区正交 Test-Key（新增 3 线宽 Kelvin OLS R²、非标准 2×L_min/减鳍双线性缩放、MOM 零双计引线去嵌）并附带 LOO 留一法防偷看校验。V2.4.0 新增单路径无分段代数公式、C∞ 连续优化器平滑模式（消除 N=132→134 整数干线阶跃悬崖）、推挽互补 Y 树纯 AC 输出干线分流（28 mA 免除 246 mV 虚假 DC 压降）、4 类混合温漂 TCR、0 mW 额外功耗 GBW τ_Σ 选型顾问与 110°C EM↔IR压降↔电容联动红线。",
        "impact": "彻底将纯工艺物理参数（Φ_PDK）与具体电路布线几何（G_Layout）解耦；在 180nm 真实 Calibre xRC R+C+CC 闭环中，零版图运放 6 组负载×温度 f_-3dB 误差 -0.34% ~ -0.01%、GBW 误差 -0.89% ~ -0.49%；并可直接为梯度/夹逼自动寻优器与大电流推挽驱动级提供无跳变、无假压降的宽带物理模型。",
        "advice": "点下方卡片直达「🏗️ 新工艺建库 & 任意电路预测 (V2.4)」，即可体验双角同载建库、推挽 Y 树分流、GBW τ_Σ 选型顾问、110°C EM↔电容红线与 169 点连续性扫参。",
    },
    "V24_UNIFIED_PHYSICS_ADVISOR": {
        "title": "V2.4.0 新增：推挽 Y 树分流 / 0mW GBW τ_Σ 顾问 / 110°C EM↔电容红线 / C∞ 连续优化器模式",
        "meaning": "① 推挽互补输出自动拆出纯 AC 共享干线（R_ytrunk，净直流 0 mA），彻底解决大电流驱动核把共享干线误串在直流支路导致的假 V_DS 坍塌；② GBW 顾问在锁死总宽长比（0 mW 额外功耗）下，依据前级驱动内阻 R_drv 自动在 ALL_DG / PM_DG_NM_SG / ALL_SG 间找到最小 τ_Σ 几何方案；③ EM 顾问核算 110°C 载流裕度并同步给出加宽后的 IR 压降收益与 ΔC_gnd 电容代价；④ continuous_solver_mode 用软连续松弛消除整数分栏在 N=132→134 处的 17% 阶跃悬崖。",
        "impact": "打通「零版图寄生预估」与「自动梯度优化 / 高速大电流流片设计」之间的最后一道物理障碍。",
        "advice": "打开「⚡ 前仿试算台 → 🏗️ 新工艺建库 (V2.5)」拉到页面底部即可直接运行 V2.4/V2.5 物理工具箱，或命令行运行 python examples/run_v25_showcase.py 一键复现 8 大工程实例。",
    },
    "V25_BARVIA_NFIN_DUALTEMP_TCR": {
        "title": "V2.5.0 新增：Bar-Via 接入构型轴 / 双温 MOL-vs-Cu TCR 解耦 / 非对称多 nfin (2/4/6/8) / 中心虚地负载 / 纯净性守卫",
        "meaning": "① 把有源区「水平梳状 (HORIZONTAL_COMB, LAD=0.72)」与「竖直通孔条 (VERTICAL_BAR_VIA, LAD=0.93)」显式纳入物理参数轴，0 mW 额外功耗即可评估局部 R_d/R_g 降幅与 +7.55% 带宽增益；② 支持 25→110°C 双温 Test-Key 自动分离低阻温漂 MOL/通孔 (~0.000375/°C) 与上层铜 (~0.001965/°C, 5.2×)；③ 等总鳍数 (0 mW) 非对称 P/N 多 nfin 扫参：互补 CMOS 因 PMOS R_g 陡增锁定 nfin=4，纯 NMOS CML 凭 -15% 外围容减免在 nfin=6 胜出；④ 闭环 110°C EM 自动扩宽干线回算 ΔC_out、中心虚地单开关差分负载 RLOAD_VG_DIFF (+31.4% 省容，含 2× 奇模耦合) 与 PoisonLegacyDict 旧表拦截守卫。",
        "impact": "从“单一静态版图风格假设”跃升为“接入构型 × 温漂解耦 × 多鳍数 × 闭环 EM × 差分虚地负载”的全维度零功耗架构寻优引擎。",
        "advice": "点击下方直达「🏗️ V2.5.0 新工艺建库与物理工具箱」，可一键对比 Bar-Via 构型、CMOS/CML 多 nfin 扫参、RLOAD_VG_DIFF 与双温 TCR 解耦。",
    },
    "SILICON_180NM_CLOSED_LOOP": {
        "title": "180nm 实测闭环与「为什么不能拿功能电路直接跨模块反提」",
        "meaning": "我们在真实 180nm 两颗电路（42-MOS 折叠共源共栅运放 AMP_2ND 与 29-MOS 动态比较器 COMP）上完成了 LVS=CORRECT + 真 R+C+CC Calibre xRC 后提（关化简、含电源地）+ Spectre APS conservative 闭环：直接读 PDK 规则时，零版图运放 6 组负载×温度带宽误差 < 0.4%、GBW 误差 < 0.9%、直流工作点偏差 < 0.01%。而如果故意拿比较器 COMP 的真实 .spf 走传统 1-Shot 反推工艺参数再套给运放，程序会先亮红灯告警「布线污染风险高」，强行迁移后电容中位误差会从 31.8% 飙升至 421.3%。",
        "impact": "实证普通功能电路 .spf 里混入了该电路特有的绕线耦合，不能直接当成纯工艺参数跨拓扑迁移；明文 PDK 直读或加密 PDK 的 6 合 1 正交 Test-Key 才是稳健路线。",
        "advice": "跨新工艺或异构电路预测时，请始终走「🏗️ 新工艺建库 & 任意电路预测」标签页（明文规则直读或 6 合 1 正交 Test-Key），切勿直接忽略布线混叠红灯。",
    },
}


def _match_knowledge_hits(question: str, ui_context: Dict[str, Any]) -> List[Dict[str, str]]:
    blob = " ".join([
        question,
        str(ui_context.get("selected_id", "")),
        str(ui_context.get("selected_rule_id", "")),
        str(ui_context.get("focused_finding_id", "")),
    ]).upper()

    hits: List[Dict[str, str]] = []
    for code, info in KNOWLEDGE_BASE.items():
        if code in blob:
            hits.append({"code": code, **info})

    # Fuzzy keyword matching if no exact error code matched
    keyword_map = [
        (["MAESTRO", "ACTIVE.STATE", "变量回退"], "P_MAESTRO_DESYNC"),
        (["STB", "断环", "1G"], "P_STB_INDUCTOR_IN_TRAN"),
        (["ERC", "SOFT", "FLOATING", "浮空", "TAP"], "A_ERC_REAL_HAZARD"),
        (["C_PRE", "占位"], "A_CPRE_BOUNDARY_ERR"),
        (["PASSIV", "无源性", "SNP", "S2P"], "B_PASSIVITY_FAIL"),
        (["旧版", "STALE", "INCLUDE", "假后仿"], "C_STALE_ARTIFACT_INCLUDE"),
        (["带宽反升", "异常好看", "反常"], "C_ANOMALY_BW_JUMP"),
        (["V46", "V48", "漂移"], "DRIFT_TIA_VERSION"),
        (["不对称", "眼图", "RIB"], "P_EYE_EDGE_ASYMMETRY"),
        (["同步总线", "PROJECT_BUS", "共享总线", "总线"], "PROJECT_BUS_SYNC"),
        (["初始化总线", "05_ROLE"], "BUS_INIT_CONCEPT"),
        (["熔断", "2轮", "两轮"], "CIRCUIT_BREAKER_CONCEPT"),
        (["AUTO", "收紧", "紧缩", "前仿试算", "试算台"], "AUTO_TIGHTEN_PRESIM"),
        (["偏好", "意图", "方向盘", "人在环", "宽长比"], "DESIGN_INTENT_LOOP"),
        (["五条", "底线", "砖墙", "BEYONDDRC", "单孔"], "FIVE_PHYSICAL_BOTTOMLINES"),
        (["护环", "GUARD", "PGR", "NGR", "两层"], "DOUBLE_GUARD_RING"),
        (["11颗", "反标", "压缩", "代理网表", "SURROGATE"], "SURROGATE_11ELEM_COMPRESS"),
        (["APS", "CONSERVATIVE", "RELTOL", "精度"], "APS_CONSERVATIVE_RULE"),
        (["基底", "标定", "母模", "零样本", "泛化", "跨电路", "古法", "LPE=0", "BFS", "CTLE", "TIA", "CASCODE", "T4", "T5", "盲测", "CHERRY", "AUTO_SPAN", "自动线长"], "PDK_BASIS_ZERO_SHOT"),
        (["2.5D", "电感", "并回", "主画布", "开槽", "PGS", "峰化", "T-COIL", "TCOIL", "八角"], "INDUCTOR_25D_APPLET"),
        (["DEV/SHM", "SHM", "NUTBIN", "AHDLLIBDIR", "ALTERGROUP", "4工艺角", "四工艺角", "并发加速", "多角加速"], "FAST_4CORNER_SIGNOFF"),
        (["三路", "TEST-KEY", "TESTKEY", "测试结构", "正交", "ITF", "ICT", "IRCX", "ASSURA", "PROCFILE", "P2LVS", "EMX", ".PROC", "LAYERMAP", "温漂", "TC1", "RCMAX", "工艺角", "加密", "BEGINHIDE", "混合标定", "精度验证", "串联", "共扩散", "DUMMY", "0个参数", "0 参数", "任意网表", "CALIBRE XRC", "XRC", "新工艺建库", "8区", "LOO"], "PDK_V2_THREE_PATH_TESTKEY"),
        (["Y树", "Y-TREE", "推挽", "GBW顾问", "TAU_SUM", "PM_DG", "单端栅", "连续优化", "CONTINUOUS", "132", "EM红线", "电迁移", "多电源塔", "R_FLOOR", "MOM零双计", "V2.4"], "V24_UNIFIED_PHYSICS_ADVISOR"),
        (["BAR-VIA", "BARVIA", "竖直通孔", "水平梳", "LAD", "双温", "MOL", "NFIN", "多鳍", "虚地", "RLOAD_VG", "VG_DIFF", "POISON", "纯净守卫", "自动扩宽", "V2.5"], "V25_BARVIA_NFIN_DUALTEMP_TCR"),
        (["180NM", "421%", "421.3", "布线混叠", "布线污染", "跨模块反提", "比较器", "AMP_2ND", "闭环实测"], "SILICON_180NM_CLOSED_LOOP"),
    ]
    if not hits:
        for kws, code in keyword_map:
            if any(k in blob for k in kws):
                hits.append({"code": code, **KNOWLEDGE_BASE[code]})
    return hits[:4]


def _extract_target_module(question: str, state: Dict[str, Any], ui_context: Dict[str, Any]) -> str:
    q_up = question.upper()
    for m in state.get("modules") or []:
        mid = str(m.get("id", ""))
        if mid and mid.upper() in q_up:
            return mid
    sel_id = str(ui_context.get("selected_id", "")).strip()
    if sel_id and any(m.get("id") == sel_id for m in (state.get("modules") or [])):
        return sel_id
    return sel_id


def _extract_target_block(question: str, ui_context: Dict[str, Any]) -> str:
    q_up = question.upper()
    for bid, hints in (
        ("P_PRE_SIM", ["P_PRE_SIM", "前仿", "窗口P", "板块P", "TB"]),
        ("A_ACTIVE_LAYOUT", ["A_ACTIVE_LAYOUT", "有源版图", "窗口A", "板块A", "PEX"]),
        ("B_EMX_PASSIVE", ["B_EMX_PASSIVE", "EMX", "无源", "电感", "窗口B", "板块B"]),
        ("C_TOP_POSTSIM", ["C_TOP_POSTSIM", "顶层后仿", "后仿", "窗口C", "板块C"]),
    ):
        if any(h.upper() in q_up for h in hints):
            return bid
    return str(ui_context.get("focused_block_id", "")).strip()


def answer_platform_question(
    question: str,
    ui_context: Dict[str, Any],
    project_state: Dict[str, Any],
    supervisor_status: Dict[str, Any],
    audit_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Interpret user question + live UI context into:
      - answer_md: clear plain-Chinese answer backed by live data
      - knowledge_hits: matched engineering rule cards
      - proposed_actions: whitelisted platform actions (READ_ONLY or CONFIRM_REQUIRED)
    """
    q = (question or "").strip()
    q_low = q.lower()
    ctx = ui_context or {}

    hits = _match_knowledge_hits(q, ctx)
    proposed_actions: List[Dict[str, Any]] = []
    sections: List[str] = []

    drifts = supervisor_status.get("drifts") or []
    gate_blocks = (supervisor_status.get("gate_status") or {}).get("blocks") or {}
    briefing = supervisor_status.get("briefing") or {}
    contracts = (supervisor_status.get("role_contracts") or {}).get("roles") or {}
    target_mod = _extract_target_module(q, project_state, ctx)
    target_block = _extract_target_block(q, ctx)

    # 1. Guard against unsafe direct-OA-edit requests
    if any(k in q for k in ("直接改版图", "直接修改oa", "跳过监理", "删cdslck", "强删锁")):
        sections.append(
            "⛔ **安全边界提醒**：可爱的哈基咪（平台小助手）不会直接修改远端 Virtuoso OA 库，也严禁强删活跃的 `.cdslck` 锁或绕过监理 D 门禁。\n"
            "正确做法是：通过平台白名单给对应模块授权并下发标准化返工任务单，由专属窗口（P/A/B/C）在沙盒重画后交由监理 D 验真。"
        )

    # 2. Knowledge hits explanation
    if hits:
        for h in hits:
            sections.append(
                f"### 🔎 {h['title']} (`{h['code']}`)\n"
                f"- **大白话解释**：{h['meaning']}\n"
                f"- **真实影响**：{h['impact']}\n"
                f"- **处理建议**：{h['advice']}"
            )

    # 3. Intent: Status / Drift / What's wrong right now
    if any(k in q for k in ("状态", "进展", "报错", "漂移", "怎么了", "什么情况", "问题", "熔断", "简报")):
        escalated = [bid for bid, b in gate_blocks.items() if b.get("state") == "ESCALATED_TO_USER"]
        rejected = [bid for bid, b in gate_blocks.items() if b.get("state") == "AUDIT_REJECT"]
        signed = [bid for bid, b in gate_blocks.items() if b.get("state") == "SIGNED_OFF"]
        aud_sum = (audit_summary or {}).get("summary") or {}
        sections.append(
            f"### 📊 当前平台实时状态\n"
            f"- **四段门禁**：已放行 `{len(signed)}/4` | 打回修复中 `{len(rejected)}` | 熔断待拍板 `{len(escalated)}`\n"
            f"- **总线漂移告警**：`{len(drifts)}` 条"
            + (f"（含 `{drifts[0]['summary']}`）" if drifts else "（无漂移）")
            + (f"\n- **PDK 规则体检**：PASS `{aud_sum.get('pass', '-')}` / WARN `{aud_sum.get('warn', '-')}` / FAIL `{aud_sum.get('fail', '-')}`" if aud_sum else "")
        )
        if escalated:
            sections.append(f"- ⚠️ **需要你拍板的板块**：`{', '.join(escalated)}`")
        if ctx.get("active_tab") != "gate":
            proposed_actions.append({
                "action_id": "ui_nav_gate",
                "type": "ui_navigate",
                "risk": "READ_ONLY",
                "label": "🛡️ 切换到监理看板查看明细",
                "params": {"tab": "gate"},
            })

    # 4. Intent: Role contracts / Who does what
    if any(k in q for k in ("分工", "契约", "规矩", "权限", "前仿", "谁负责", "打架")):
        if contracts:
            lines = ["### 📜 P / A / B / C / D 五角色职责与免纠结边界"]
            for rk in ("P_PRE_SIM", "A_ACTIVE_LAYOUT", "B_EMX_PASSIVE", "C_TOP_POSTSIM", "D_SUPERVISOR"):
                r = contracts.get(rk)
                if not r:
                    continue
                lines.append(f"- **{r.get('title', rk)}**：可写 `{(r.get('exclusive_write_scope') or ['-'])[0]}`；自主决策 `{(r.get('auto_decide_without_asking') or ['-'])[0]}`")
            sections.append("\n".join(lines))

    # 5. Intent: Explain currently selected canvas item / module / net
    if any(k in q for k in ("当前", "选中", "热点", "这个模块", "这里", "解释")) and (ctx.get("selected_id") or target_mod):
        sid = target_mod or str(ctx.get("selected_id", ""))
        stype = str(ctx.get("selected_type", "item"))
        mod_obj = next((m for m in (project_state.get("modules") or []) if m.get("id") == sid), None)
        net_obj = next((n for n in (project_state.get("rcc_nodes") or []) if n.get("net", "").lower() == sid.lower()), None)
        if mod_obj:
            sections.append(
                f"### 🧩 模块 `{sid}` 现场档案\n"
                f"- **当前状态**：`{mod_obj.get('status')}` | **AI 权限**：`{mod_obj.get('agent_permission')}` | **人工验收**：`{mod_obj.get('human_approved')}`\n"
                f"- **建议动作**：如需 AI 在该模块绘版，请先将其权限设为 `FULL_EDIT` 或 `ROUTE_ONLY`，再在画布目检批准。"
            )
        elif net_obj:
            sections.append(
                f"### 🔥 寄生热点 `{net_obj.get('net')}` 解读\n"
                f"- **实测参数**：`C_tot = {net_obj.get('c_tot_ff')} fF`（对地 `{net_obj.get('c_gnd_ff')} fF` + 耦合 `{net_obj.get('c_cpl_ff')} fF`），`R_tot = {net_obj.get('r_tot_ohm')} Ω`\n"
                f"- **影响判断**：若该节点位于高敏高速主链，耦合电容与串联电阻会直接吃掉高频带宽并增大群延时纹波；可点击飞焦定位后派发专属优化单给窗口 A。"
            )
        elif ctx.get("diag_text"):
            sections.append(f"### 📌 当前诊断栏内容解读\n{ctx['diag_text']}")

    # 6. Action Planning (Whitelisted Platform Commands)
    if any(k in q for k in ("初始化总线", "生成总线", "建总线", "05_role")):
        proposed_actions.append({
            "action_id": "act_init_bus",
            "type": "init_bus",
            "risk": "CONFIRM_REQUIRED",
            "label": "📦 初始化本地 00~05 总线协议与角色契约",
            "params": {},
        })

    is_concept_question = any(k in q for k in ("啥意思", "什么意思", "是什么", "干嘛", "干什么", "有什么用", "含义", "原理", "解释一下"))

    if any(k in q for k in ("同步总线", "同步", "拉取总线")):
        proposed_actions.append({
            "action_id": "act_sync_bus",
            "type": "sync_bus",
            "risk": "READ_ONLY",
            "label": "🔄 同步 PROJECT_BUS 总线并检测漂移",
            "params": {},
        })
        if is_concept_question and not any(h.get("code") == "PROJECT_BUS_SYNC" for h in hits):
            info = KNOWLEDGE_BASE["PROJECT_BUS_SYNC"]
            sections.append(
                f"### 🔎 {info['title']}\n"
                f"- **大白话解释**：{info['meaning']}\n"
                f"- **真实作用**：{info['impact']}\n"
                f"- **使用建议**：{info['advice']}"
            )

    if any(k in q for k in ("审计", "审查", "检查", "跑一下门禁", "验一下")) and target_block:
        proposed_actions.append({
            "action_id": f"act_audit_{target_block}",
            "type": "run_gate_audit",
            "risk": "CONFIRM_REQUIRED",
            "label": f"🔍 对 {target_block} 执行独立硬证据门禁审计",
            "params": {"block_id": target_block, "evidence": ctx.get("staged_evidence") or {}},
        })

    if any(k in q for k in ("放行", "批准", "通过")) and target_block:
        proposed_actions.append({
            "action_id": f"act_resolve_waiver_{target_block}",
            "type": "resolve_gate",
            "risk": "CONFIRM_REQUIRED",
            "label": f"✅ 人工拍板放行 {target_block}",
            "params": {"block_id": target_block, "decision": "APPROVE_WAIVER", "comment": "经小助手核对后人工拍板放行"},
        })

    if any(k in q for k in ("重做", "打回", "重置")) and target_block:
        proposed_actions.append({
            "action_id": f"act_resolve_reset_{target_block}",
            "type": "resolve_gate",
            "risk": "CONFIRM_REQUIRED",
            "label": f"↺ 将 {target_block} 归零打回重做",
            "params": {"block_id": target_block, "decision": "RETRY_RESET", "comment": "人工通过小助手退回重做"},
        })

    if any(k in q for k in ("推微信", "发微信", "通知我", "推送简报", "微信发", "发到微信", "传到微信", "发给我")):
        push_kind = "briefing"
        push_label = "📱 推送最新三段式《监理审计简报》到微信"
        if any(k in q for k in ("快照", "snapshot", "html", "网页")):
            push_kind = "snapshot"
            push_label = "🌐 发送《AnalogCoSim 离线工程快照 HTML》文件卡片到微信"
        elif any(k in q for k in ("分享包", "zip", "打包", "同事")):
            push_kind = "share_zip"
            push_label = "📦 发送《AnalogCoSim 脱敏可移植分享包 ZIP》到微信"
        elif any(k in q for k in ("报告", "md", "markdown", "pdf")):
            push_kind = "report_md"
            push_label = "📝 发送《AnalogCoSim 全流程审查报告》附件到微信"
        proposed_actions.append({
            "action_id": "act_push_wechat",
            "type": "push_wechat",
            "risk": "CONFIRM_REQUIRED",
            "label": push_label,
            "params": {"kind": push_kind},
        })

    if any(k in q for k in ("开放", "授权", "允许ai", "full_edit", "route_only")) and target_mod:
        perm = "ROUTE_ONLY" if "route" in q_low or "绕线" in q else "FULL_EDIT"
        proposed_actions.append({
            "action_id": f"act_perm_{target_mod}",
            "type": "set_module_permission",
            "risk": "CONFIRM_REQUIRED",
            "label": f"🔓 将模块 {target_mod} AI 权限设为 {perm}",
            "params": {"module_id": target_mod, "agent_permission": perm},
        })

    if any(k in q for k in ("派单", "让ai修", "优化任务", "下发任务")) and (target_mod or ctx.get("selected_id")):
        tgt = target_mod or str(ctx.get("selected_id"))
        inst = str(ctx.get("ai_prompt") or f"请按规整模拟版图规范优化 {tgt} 寄生与匹配并重提审计。")
        proposed_actions.append({
            "action_id": f"act_task_{tgt}",
            "type": "create_ai_task",
            "risk": "CONFIRM_REQUIRED",
            "label": f"📌 向 {tgt} 下发 AI 规范优化任务单",
            "params": {"target": tgt, "source": "PlatformAssistant", "instruction": inst},
        })

    if any(k in q for k in ("撤销", "回退", "ctrl+z")):
        sections.append(
            "### ↩️ 如何撤销操作\n"
            "- 平台支持连续 **30 步** 安全撤销：直接按键盘 `Ctrl + Z` 或点击顶栏 `↩` 按钮即可回退（`Ctrl + Y` 重做）。\n"
            "- 本网页浏览远端 OA 库全程只读，不会破坏服务器实际版图。"
        )

    # 7. Beginner Onboarding Q&A: SSH Server / Multi-PDK / HTTP 403 / 18 Modules vs 4 Gates
    if any(k in q_low for k in ("服务器", "ssh", "密钥", "eda-new", "连不上")):
        sections.append(
            "### 🖥️ 如何连接远程 Linux EDA 服务器\n"
            "- 点击顶栏最左侧服务器下拉框旁的 **`🖥️管理`**，可一键导入本机 `~/.ssh/config`（如 `eda-new`），或填入 IP/端口/用户名与工作目录。\n"
            "- 平台默认使用免密 SSH Key（`BatchMode=yes`），若尚未配置密钥，管理弹窗会给出单行 `ssh-copy-id` 命令。\n"
            "- 没有服务器时，切到 **`💻 纯本地模式`** 仍可查看版图、拖入 `.spf/.sum` 与跑本地门禁审计。"
        )
        proposed_actions.append({
            "action_id": "ui_open_srv",
            "type": "ui_navigate",
            "risk": "READ_ONLY",
            "label": "🖥️ 打开服务器管理弹窗",
            "params": {"modal": "server"},
        })

    if any(k in q_low for k in ("pdk", "工艺", "28nm", "65nm", "180nm", "换工艺", "切换工艺")):
        sections.append(
            "### ⚙️ 如何切换其他晶圆厂 / 工艺节点 PDK\n"
            "- 点击顶栏 **`⚙️PDK:`** 旁的 **`➕换新`**，可直接选择预置模板（如 130nm、28nm、45nm、180nm），或点 **自动扫描服务器 `.layermap / .drc / .lvs / .nxtgrd`** 零代码导入新工艺。\n"
            "- 切换 PDK 后，EM 电流密度与 T-Coil 线宽计算会自动按新工艺规则重新校验。"
        )
        proposed_actions.append({
            "action_id": "ui_open_pdk",
            "type": "ui_navigate",
            "risk": "READ_ONLY",
            "label": "⚙️ 打开更换/导入 PDK 弹窗",
            "params": {"modal": "pdk"},
        })

    if any(k in q_low for k in ("403", "权限不足", "锁死", "只读", "点不了", "为什么不能")):
        sections.append(
            "### 🔐 为什么提示权限被拒 (HTTP 403) 或模块只读？\n"
            "- 这是平台保护主力库的安全锁：模块默认处于 `READ_ONLY`（仅读）或 `LOCKED`（锁死）。\n"
            "- 需要让 AI 画某块版图时，只需在左侧该模块卡片把权限下拉框改成 **`ROUTE_ONLY`（仅绕线）** 或 **`FULL_EDIT`（准AI绘版）** 即可；改完也可随时按 `Ctrl+Z` 撤回。"
        )

    if any(k in q_low for k in ("新手", "怎么用", "第一步", "18个模块", "什么关系", "怎么开始", "引导", "四阶段", "闭环", "向导", "下一步", "怎么操作", "流程")):
        intent = project_state.get("design_intent") or {}
        has_tighten = bool(project_state.get("last_auto_tighten"))
        has_intent = bool(intent.get("updated_at"))
        has_spf = bool(project_state.get("live_spf_overlay"))
        has_surr = bool(project_state.get("last_surrogate_export"))
        sections.append(
            "### 🚀 四阶段人机协同闭环 · 实操向导（点击下方卡片即可直达）\n"
            f"- **{'✅' if has_tighten else '①'} 阶段 1 · 人摆骨架 → Auto 收紧 + 零提取前仿 RC**：按 `M` 拖动模块排大致位置，点「🧲 Auto收紧+前仿RC」自动紧缩对齐并折算前仿等效 RC，也可点「⚡ 前仿试算台」实时调 `(m, nf)` 拆指。\n"
            f"- **{'✅' if has_intent else '②'} 阶段 2 · 设计师勾选电路偏好（人在环方向盘）**：在右侧「🤖 AI审批」顶部勾好带宽 / 保 `gm` / 平 `ΔGD` / 锁 `0 mW` 宽长比与五条物理底线，点「💾 保存意图」自动注入后续 AI 派单。\n"
            "- **③ 阶段 3 · 授权精优落片 + 第三方监理签核**：左侧给目标模块选 `ROUTE_ONLY/FULL_EDIT`，AI 按意图与五条底线落片，右侧「🛡️ 监理」严锁 `APS conservative` 与 2 轮熔断。\n"
            f"- **{'✅' if has_surr else '④'} 阶段 4 · 真提取 `.spf` 反标压缩成紧凑前仿 RC**：在「🔥 全套RCC」{'（已载入实测 .spf）' if has_spf else '拖入 .spf 或直接按当前热点'}点「⚡ 一键反标前仿RC」，瞬间导出开关代理网表回代前仿提速（多工艺角全量签核可在服务器页点按钮 ④ 用 `/dev/shm + nutbin` 并发跑 `APS conservative`）。\n"
            "- **⑤ 阶段 5 · 同画布 2.5D 电感/T-Coil 小程序**：切到「🧲 电感/T-Coil」可实时逐层预演 2.5D 开槽地屏蔽 + 八角主线圈，点「📥 一键并回主画布 (Ctrl+Z)」直接落入全片画布并刷新磁耦合表。\n"
            "- **⑥ 进阶 · V2.3.1 新工艺建库 & 任意电路预测（推荐）**：打开顶部「⚡ 前仿试算台 → 🏗️ 新工艺建库 & 任意电路预测」，原生直读 7 类 PDK 规则（含 EMX `.proc` / Assura `procfile+p2lvsfile` / Calibre xRC `rules` / Quantus `.ict` / `.ircx` / `.itf`）或生成 6 合 1 正交 Test-Key，支持 5 角温漂与 Spectre 零报错可运行子电路导出（180nm 真实闭环 6 工况带宽误差 `< 0.4%`）。"
        )
        proposed_actions.extend([
            {
                "action_id": "guide_step_v2db",
                "type": "ui_navigate",
                "risk": "READ_ONLY",
                "label": "🏗️ 打开「V2.3.1 新工艺建库 & 任意电路预测 (Test-Key / EMX)」",
                "params": {"modal": "presim", "presim_tab": "v2db"},
            },
            {
                "action_id": "guide_step1_tighten",
                "type": "auto_tighten_floorplan",
                "risk": "CONFIRM_REQUIRED",
                "label": "① 阶段 1：执行画布 Auto 收紧并折算前仿 RC（支持 Ctrl+Z）",
                "params": {"min_gap_um": 4.0, "keep_symmetry": True},
            },
            {
                "action_id": "guide_step2_intent",
                "type": "ui_navigate",
                "risk": "READ_ONLY",
                "label": "② 阶段 2：跳转到「设计师电路偏好与五条底线」面板",
                "params": {"tab": "ai", "focus_id": "designIntentCard"},
            },
            {
                "action_id": "guide_step4_backannotate",
                "type": "backannotate_surrogate",
                "risk": "READ_ONLY",
                "label": "④ 阶段 4：一键反标生成前仿开关 RC 代理 (.scs)",
                "params": {},
            },
            {
                "action_id": "guide_step5_inductor",
                "type": "ui_navigate",
                "risk": "READ_ONLY",
                "label": "⑤ 阶段 5：打开同画布「电感 / T-Coil」综合小程序",
                "params": {"tab": "tcoil"},
            },
        ])

    if any(k in q_low for k in ("偏好", "意图", "方向盘", "五条底线", "怎么打开", "在哪设置")):
        if not any(a.get("action_id") == "guide_step2_intent" for a in proposed_actions):
            proposed_actions.append({
                "action_id": "nav_design_intent",
                "type": "ui_navigate",
                "risk": "READ_ONLY",
                "label": "🎯 直达右侧「设计师电路偏好与五条物理底线」卡片",
                "params": {"tab": "ai", "focus_id": "designIntentCard"},
            })
        proposed_actions.append({
            "action_id": "apply_preset_intent_hs",
            "type": "save_design_intent",
            "risk": "CONFIRM_REQUIRED",
            "label": "✅ 一键套用「高频宽带推荐偏好（保带宽+保gm+平ΔGD+0mW+5/5底线+APS）」",
            "params": {
                "goals": {"high_bw": True, "preserve_gm": True, "flat_gd": True, "lock_wl_zero_mw": True},
                "physical_bottomlines": {
                    "brick_wall_square": True, "four_side_ports": True,
                    "double_guard_ring_dummy": True, "split_dirty_clean_vss": True, "zero_single_via_em": True,
                },
                "sim_precision": "APS_CONSERVATIVE",
            },
        })

    if any(k in q_low for k in ("test-key", "testkey", "新工艺建库", "三路", "emx", ".proc", "assura", "procfile", "xrc", "ircx", "ict", "温漂", "工艺角", "421", "布线混叠", "布线污染", "任意网表", "闭环", "y树", "y-tree", "推挽", "gbw顾问", "tau_sum", "连续优化", "em红线", "多电源塔", "v2.4", "v2.5", "8区", "bar-via", "barvia", "nfin", "虚地", "rload_vg", "双温", "poison")):
        proposed_actions = [a for a in proposed_actions if (a.get("params") or {}).get("presim_tab") != "v2db"]
        proposed_actions.insert(0, {
            "action_id": "nav_presim_v2db",
            "type": "ui_navigate",
            "risk": "READ_ONLY",
            "label": "🏗️ 直达「V2.5.0 新工艺建库 / Bar-Via·多 nfin·虚地负载·双温 TCR 工具箱」",
            "params": {"modal": "presim", "presim_tab": "v2db"},
        })

    if any(k in q_low for k in ("auto", "收紧", "紧缩", "试算台", "前仿试算", "预估寄生")):
        if not any(a.get("type") == "auto_tighten_floorplan" for a in proposed_actions):
            proposed_actions.append({
                "action_id": "act_auto_tighten",
                "type": "auto_tighten_floorplan",
                "risk": "CONFIRM_REQUIRED",
                "label": "🧲 立即执行画布 Auto 收紧 + 零提取前仿 RC 预估",
                "params": {"min_gap_um": 4.0, "keep_symmetry": True},
            })
        proposed_actions.append({
            "action_id": "nav_presim_modal",
            "type": "ui_navigate",
            "risk": "READ_ONLY",
            "label": "⚡ 打开交互式「前仿即见后仿 · 寄生与 (m, nf) 试算台」",
            "params": {"modal": "presim"},
        })

    if any(k in q_low for k in ("11颗", "反标", "压缩", "代理", "surrogate", "回代前仿")):
        if not any(a.get("type") == "backannotate_surrogate" for a in proposed_actions):
            proposed_actions.append({
                "action_id": "act_backannotate_surr",
                "type": "backannotate_surrogate",
                "risk": "READ_ONLY",
                "label": "⚡ 立即将当前 .spf / 画布热点反标压缩成前仿开关 RC (.scs)",
                "params": {},
            })
        proposed_actions.append({
            "action_id": "nav_rcc_surr",
            "type": "ui_navigate",
            "risk": "READ_ONLY",
            "label": "🔥 切换到「全套 RCC & 反标代理」面板查看明细",
            "params": {"tab": "rcc", "focus_id": "surrogateBackannotateCard"},
        })

    if any(k in q_low for k in ("电感", "峰化", "t-coil", "tcoil", "线圈")):
        if not any((a.get("params") or {}).get("tab") == "tcoil" for a in proposed_actions):
            proposed_actions.append({
                "action_id": "nav_tcoil_tab",
                "type": "ui_navigate",
                "risk": "READ_ONLY",
                "label": "🧲 切换到同画布「电感 / T-Coil 自动化小程序」面板",
                "params": {"tab": "tcoil"},
            })

    if not sections and not proposed_actions:
        sections.append(
            "我已接入当前平台的实时状态、四阶段人机协同闭环与 `P/A/B/C/D` 监理总线。你可以直接这样问我或使唤我：\n"
            "- **走全流程向导**：如 *“带我走一遍四阶段闭环”*、*“怎么设置设计师电路偏好？”*、*“如何 Auto 收紧并算前仿寄生？”*\n"
            "- **反标与电感**：如 *“一键反标成 11 颗前仿 RC 代理”*、*“打开片上峰化电感小程序”*、*“为什么加两层 Guard Ring？”*\n"
            "- **查状态与代操**：如 *“现在平台什么状态？”*、*“同步总线”*、*“推一份最新简报到我微信”*、*“解释我当前选中的热点”*"
        )

    return {
        "ok": True,
        "mode": "LOCAL_INSTANT",
        "answer_md": "\n\n".join(sections) if sections else "已为你规划好可执行操作，请确认下方卡片：",
        "knowledge_hits": hits,
        "proposed_actions": proposed_actions,
        "context_echo": {
            "selected_id": ctx.get("selected_id", ""),
            "active_tab": ctx.get("active_tab", ""),
            "overall_gate": briefing.get("overall", ""),
        },
    }


def execute_assistant_actions(
    actions: List[Dict[str, Any]],
    handlers: Dict[str, Callable[[Dict[str, Any]], Any]],
) -> Dict[str, Any]:
    """Execute ONLY whitelisted platform actions after explicit confirmation."""
    results: List[Dict[str, Any]] = []
    for act in actions[:8]:
        atype = str(act.get("type", "")).strip()
        params = act.get("params") or {}
        if atype == "ui_navigate":
            results.append({"type": atype, "ok": True, "ui_effect": params, "message": f"前端跳转至 {params}"})
            continue
        fn = handlers.get(atype)
        if not fn:
            results.append({"type": atype, "ok": False, "message": f"拒绝执行未授权动作类型: {atype}"})
            continue
        try:
            out = fn(params)
            results.append({"type": atype, "ok": True, "result": out})
        except Exception as exc:
            results.append({"type": atype, "ok": False, "message": str(exc)})
    return {"ok": all(r["ok"] for r in results), "results": results}
