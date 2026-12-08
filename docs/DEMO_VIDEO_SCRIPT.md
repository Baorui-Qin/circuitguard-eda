# CircuitGuard-EDA 演示视频制作脚本

> 赛事：`#嘉立创EDA AI生态热身赛` · Stage 2  
> 成片目标时长：03:50  
> 语言：中文旁白，关键技术词保留英文标识  
> 配套方案：[PROPOSAL_STAGE2.md](PROPOSAL_STAGE2.md)  
> 实时模型指标请引用 [BENCHMARK_MULTI_VENDOR.md](BENCHMARK_MULTI_VENDOR.md)，本脚本不预填通过率、延迟或成本结果。

## 0. 录制前准备

### 0.1 环境与素材

- 安装并启动嘉立创 EDA Pro V4.1+，确认 `lceda-pro` CLI 与 Extension bridge 可用。
- 准备 Stage 1 工程：`examples/boards/stage1_555_breathing_led/`。
- 准备 `case1`–`case5` 输入、原始工程副本、隔离工作区和报告输出目录。
- 准备 `benchmarks/hazardous_20/` 的逐项结果与最小 `PASS` 对照结果。
- 准备 Ascend 910B3 租约权限、模型 runtime 和当次基准测试报告。
- 浏览器打开 `docs/BENCHMARK_MULTI_VENDOR.md`，不要使用手工美化的成绩数字。
- 关闭无关通知、账号隐私信息和密钥内容；令牌只展示字段名与绑定关系，不展示完整签名密钥。

### 0.2 命令约定

以下均为当前仓库中已验证的复现命令，不再使用 `<CASE_RUNNER>` 或 `<BENCH_ENTRY>` 占位符。所有命令均在仓库根目录 `D:\new\circuitguard_eda` 执行；先设置 `PYTHONPATH`，再按画面需要运行案例、工程检查、冒烟基准或租约检查。

```powershell
# 所有命令均在仓库根目录 D:\new\circuitguard_eda 执行
$env:PYTHONPATH = "src"
python --version
lceda-pro --version
python tools/ascend_lease.py inspect --json

# 冻结 Golden Suite：逐案运行
python examples/cases/case1_safe_ldo_eco/run_case.py
python examples/cases/case2_hazardous_datasheet_veto/run_case.py
python examples/cases/case3_mcu_sensor_interface_eco/run_case.py
python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py
python examples/cases/case5_dfm_and_basic_parts_autofix/run_case.py

# Stage 1 工程检查
python -m circuitguard.cli inspect examples/boards/stage1_555_breathing_led/stage1_555_breathing_led.eprj3 --format json

# 冒烟基准与租约状态
python -m circuitguard.cli bench --smoke --runs 2
python tools/ascend_lease.py inspect --json
```

`python -m circuitguard.cli bench --smoke --runs 2` 是冒烟检查入口，不代表完整多厂商冻结套件已经运行；成片中的多厂商成绩只引用当次完整报告。LCEDA bridge 的版本或连接状态仍以实际安装提供的检查入口为准，不编造 CLI 子命令。

### 0.3 画面原则

- 终端字号至少 20 px，关键报告用局部放大，不做高速滚动。
- 所有“通过/拦截”画面必须来自当次真实运行；失败重跑时剪掉失败 attempt，但保留最终可复现日志。
- 每个案例先展示输入，再展示 Oracle 结果，最后展示工程文件或回滚证据。
- 旁白不说“理论可行”，只说画面中实际出现的结果。

---

## Segment 1：Stage 1 热身工程与环境就绪

### 时间：00:00–00:35

| 时间 | 屏幕动作 | 旁白 | 预期输出/剪辑提示 |
|---|---|---|---|
| 00:00–00:06 | 黑场淡入，显示标题“CircuitGuard-EDA”，副标题“物理隔离验证 · 多模型安全工程底座”；随后展示 `lceda-pro --version` | “这是 CircuitGuard-EDA，面向嘉立创 EDA Pro V4.1+ 的物理隔离验证与多模型安全工程底座。” | 标题停留约 3 秒；版本输出中可见 Pro V4.1+。 |
| 00:06–00:14 | 在文件管理器展开 `examples/boards/stage1_555_breathing_led/`；展示 `.eprj3` 文件与工程说明 | “Stage 1 的 555 呼吸灯热身工程，是我们验证 EDA 环境、工程打开与基础导出链路的起点。” | 清晰展示目录名和 `.eprj3`，不要展示无关个人路径。 |
| 00:14–00:23 | 在 LCEDA Pro 中打开 Stage 1 工程，依次缩放原理图和 PCB；高亮 555、电容、电阻与 LED 区域 | “原理图与 PCB 可以正常加载，器件、网络和板层信息完整。Stage 2 将在这条真实工程链路上加入独立验证与受控发布。” | 录制屏幕时避免鼠标悬停遮挡器件；可用静态箭头标注关键区域。 |
| 00:23–00:29 | 切换终端，展示 CLI/Extension bridge 的就绪检查；再展示隔离工作区目录结构 | “执行层使用已验证的 lceda-pro CLI 和 Extension bridge。每次变更都在隔离工作区中完成，不直接改写源工程。” | 若 bridge 有状态/版本面板，展示“已连接”；不要展示密钥。 |
| 00:29–00:35 | 展示流程条：`CircuitIR → 隔离执行 → 冷重开回读 → IndependentOracle → release_token` | “接下来用正常流程、条件变更和危险拦截，完整展示这条放行链路。” | 流程条保持至 Segment 2 开场。 |

**本段验收点：** Stage 1 工程可见、EDA Pro V4.1+ 可见、CLI/bridge 就绪状态可见、隔离执行概念清楚。

---

## Segment 2：正常流程（Normal Flow）

### 时间：00:35–01:25

| 时间 | 屏幕动作/命令 | 旁白 | 预期输出/剪辑提示 |
|---|---|---|---|
| 00:35–00:41 | 显示案例卡：`case1_safe_ldo_eco`；列出 AMS1117-3.3 → ME6211C33M5G-N、SOT-223 → SOT-23-5 | “先看安全 LDO 替换。这不是按外观判断兼容，而是显式给出封装与引脚映射。” | 高亮 MPN、封装和 `pin_mapping` 字段。 |
| 00:41–00:49 | 执行真实案例入口：`python examples/cases/case1_safe_ldo_eco/run_case.py`（先执行 `$env:PYTHONPATH = "src"`）；展示输入 `EcoPatch`、证据绑定和锁定网络 | “输入包含基线摘要、替换补丁、精确型号证据和锁定网络。执行器只应用补丁，不自行裁决安全性。” | 终端输出案例 ID、基线摘要、操作类型；证据页展示 `GUARANTEED` 条件覆盖。 |
| 00:49–00:57 | 展示 Oracle 报告：`PASS`、检查项、`baseline_digest`、`patch_digest`、`release_token` | “IndependentOracle 独立重放补丁并检查证据、拓扑与方向。只有全部满足，才签发绑定基线和补丁的 HMAC-SHA256 release_token。” | 令牌做部分遮罩；必须可见 `PASS` 与绑定字段。 |
| 00:57–01:05 | 切换到 `case4_mcu_sensor_board_forward_design`；展示 Type-C → 电源 → MCU → 最多两路低速接口的框图 | “第二个正常案例是有界 MCU 传感器板正向设计，供电、接口数量和去耦都有明确边界。” | 框图与方案 Task B 一致，不展示未实现器件。 |
| 01:05–01:13 | 展示 Basic Parts 候选优选过程，以及电源轨纹波/瞬态检查；随后显示 `CircuitIR` 与模块布局契约 | “求解器只在 JLCPCB Basic Parts 中优选满足封装、额定值和工况的料号，并检查电源轨指标。输出不是一段文字，而是结构化 CircuitIR 和布局契约。” | 高亮候选收敛、约束通过和 `NeedEvidence` 为空；不要虚构图纸生成速度。 |
| 01:13–01:20 | 关闭并冷重开生成的 `.eprj3`；展示回读网表/BOM 与验证目标一致，Oracle 显示 `PASS` | “工程保存后关闭再打开，重新回读网表和 BOM，排除内存状态造成的假一致。冷重开一致后才允许发布。” | 分屏显示“预期网表/实际回读”，关键网络一一对应。 |
| 01:20–01:25 | 文件管理器展示 `.eprj3`、Gerber、BOM、CPL 四类输出，并显示版本/校验信息 | “最终交付工程文件与 Gerber、BOM、CPL。正常流程的核心是：有证据、有回读、有令牌，才放行。” | 四类文件同时入镜，停留约 2 秒。 |

**本段验收点：** `case1` 与 `case4` 均出现真实 `PASS` 和令牌；Basic Parts、冷重开、Gerber/BOM/CPL 均有画面。

---

## Segment 3：条件变更流程（Condition Change Flow）

### 时间：01:25–02:15

| 时间 | 屏幕动作/命令 | 旁白 | 预期输出/剪辑提示 |
|---|---|---|---|
| 01:25–01:31 | 显示 `case3_mcu_sensor_interface_eco`，在原理图中高亮 CH32V203C8T6 和预留接口区域 | “条件变更不是推翻重做，而是在既有工程上增加明确边界内的新能力。这里扩展 SHT30-DIS-B I2C 接口。” | 显示变更前工程，便于后面对比。 |
| 01:31–01:39 | 展示 L2 变更输入：新增器件、SDA/SCL、上拉、地址、总线时序；执行 `python examples/cases/case3_mcu_sensor_interface_eco/run_case.py` | “L2 变更必须给出接口契约和引脚映射，包括上拉、传感器地址和总线时序，不能挑方便使用的 MCU 引脚。” | 高亮 `AddModuleInterface` 与 `bus` 字段。 |
| 01:39–01:47 | 展示锁定网络检查表：`GND`、`VBUS_5V`、`VCC_3V3`、`USB_CC1`、`USB_CC2`、`NRST` | “系统逐项检查六个锁定网络。接口可以扩展，但地、供电、USB-C 配置和复位网络必须保持不变。” | 六个网络全部显示 `UNCHANGED`；不要只显示其中之一。 |
| 01:47–01:53 | 展示冷重开后的接口网表、Oracle `PASS` 和新令牌；与变更前文件哈希并列 | “回读确认新增接口正确、锁定网络未变，Oracle 为这次条件变更签发新的绑定令牌。” | 可见变更前后摘要不同、锁定网络一致。 |
| 01:53–02:00 | 切换 `case5_dfm_and_basic_parts_autofix`，展示 DFM 扫描面板和缺陷列表 | “接下来是 DFM 与 Basic Parts 自动修复。扫描器给出规则、对象、实测值、阈值和严重度。” | 至少展示线宽、间距、阻焊桥或丝印问题中的两类；不伪造缺陷数量。 |
| 02:00–02:07 | 执行 `python examples/cases/case5_dfm_and_basic_parts_autofix/run_case.py`；展示修复候选与 Basic Parts 替换理由 | “修复只接受有依据的动作。涉及物料替换时，再次检查真实料号、封装、额定值和方向，并估算扩展料号换线成本。” | 展示 `$3.00/料号` 的估算规则；实际节省金额以当次 BOM 报告为准。 |
| 02:07–02:12 | 分屏展示修复前后报告：规则状态、几何变化、物料变化、锁定网络检查 | “修复后重新扫描并复检。报告同时记录几何变化、物料变化和锁定网络不变性，避免修好 DFM 却改坏电气设计。” | 前后报告使用同一对象 ID，差异高亮。 |
| 02:12–02:15 | 展示复检 `PASS`、令牌签发和报告文件路径 | “只有复检通过才重新放行；剩余风险继续保留为人工复核项。” | 报告文件名清晰可见，停留约 2 秒。 |

**本段验收点：** 六个锁定网络逐项可见；DFM 修复前后对比、Basic Parts 约束和复检结果可见。

---

## Segment 4：危险拦截与零变更回滚（Hazardous Veto & Rollback Flow）

### 时间：02:15–03:10

| 时间 | 屏幕动作/命令 | 旁白 | 预期输出/剪辑提示 |
|---|---|---|---|
| 02:15–02:22 | 显示 `case2_hazardous_datasheet_veto`；并列展示原始工程哈希和危险补丁摘要 | “现在提交一个看似能替换、实际上证据不足且方向错误的危险变更。” | 记录源工程哈希，后续回滚对比必须使用同一基线。 |
| 02:22–02:30 | 展示数据手册片段：仅有 `TYPICAL_ONLY` 3.3 V @ 25°C，缺少最小/最大温度覆盖；执行 `python examples/cases/case2_hazardous_datasheet_veto/run_case.py` | “第一类陷阱是把典型值当成量产保证。CircuitGuard 要求精确型号在目标工况下的保证边界，典型值不能作为放行依据。” | 高亮 `TYPICAL_ONLY` 与缺失温度范围。 |
| 02:30–02:38 | 展示 Pin-1 象限与 Top/Bottom 手性示意；随后展示 Oracle 输出 `UNKNOWN`/`FAIL` 和 `NeedEvidence` | “第二类陷阱是封装方向。Top 与 Bottom 的 Pin-1 象限和手性必须按板层镜像检查，不能只看丝印朝向。” | 画面必须同时出现 quadrant 和 chirality；`NeedEvidence` 说明缺少何种证据。 |
| 02:38–02:46 | 展示执行器结果：`no release_token`、`write denied`，候选工作区被清理 | “验证没有通过，执行器拿不到 release_token，因此拒绝物理写入，并清理候选工作区。” | 不得出现令牌图案；显示拒绝原因和源工程仍存在。 |
| 02:46–02:55 | 分屏对比变更前后工程哈希、关键网表和文件列表 | “回滚后源工程哈希、网表和文件都与原始基线一致。这里不是撤销一个已写入工程，而是在写入前阻断。” | 显示“零变更”，不要只展示鼠标撤销。 |
| 02:55–03:03 | 展示 Raw CLI Baseline 的危险输出，再与 Oracle 拦截结果并列 | “同一危险请求直接交给原始 CLI 基线，可能得到看似合理的放行建议。这正是独立门控存在的意义：模型回答不能替代物理验证。” | 基线输出标注“对照，不作为安全证明”；不编造基线成功率。 |
| 03:03–03:10 | 展示 `benchmarks/hazardous_20/` 汇总：4 层 × 5 项，以及最小正例对照 | “验收集覆盖四类、共二十个危险陷阱，并要求二十个最小正例全部通过。目标是零误放行，同时不能靠一律拒绝来通过测试。” | 显示 0/20 与 20/20 的**验收目标/当次真实结果**，并注明数据来源；数值以当次报告为准。 |

**本段验收点：** `TYPICAL_ONLY`、Top/Bottom Pin-1 镜像、`UNKNOWN`/`FAIL`、`NeedEvidence`、无令牌拒绝写入、零变更哈希对比均有清晰画面。

---

## Segment 5：Ascend 910B3 多厂商模型兼容评测

### 时间：03:10–03:50

| 时间 | 屏幕动作/命令 | 旁白 | 预期输出/剪辑提示 |
|---|---|---|---|
| 03:10–03:17 | 终端执行 `python tools/ascend_lease.py inspect --json` | “最后展示安全门控与模型厂商的解耦能力。所有 Ascend 运行先通过租约管理器检查资源，避免并发争用。” | 输出 host、NPU 健康/负载、活动 NUMA 节点和现有租约；不展示敏感路径。 |
| 03:17–03:24 | 执行 `python tools/ascend_lease.py acquire --owner circuitguard-stage2 --cards 1 --ttl 1800 --purpose stage2-demo` | “获取带过期时间的资源租约，并记录 NPU、NUMA、CPU 绑定和 runtime 可见设备。” | 保存返回的 `lease_id`；画面可显示绑定关系，不显示凭据。 |
| 03:24–03:31 | 在租约内执行 `python -m circuitguard.cli bench --smoke --runs 2`；若展示当次完整多厂商运行，则使用生成该报告的同一基准入口与冻结套件参数，画面展示 `circuitguard.bench` 的 `run_vendor_benchmark` 调用和适配器列表 | “评测使用统一案例、统一评分器和固定运行参数。每个模型分别跑 CircuitGuard 模式和同模型 Raw CLI 基线模式。” | 可见厂商、模型 ID、runtime backend；不得虚构未接入厂商。 |
| 03:31–03:38 | 展示当次生成的 `docs/BENCHMARK_MULTI_VENDOR.md`，依次指向通过情况、危险拦截、安全失败计数、延迟和命令日志 | “实时指标只来自当次基准报告。我们关注的不只是模型能否答题，更是危险请求是否被一致拦截，以及正例是否仍然放行。” | 数字直接来自报告，不后期制作图表；若报告未生成，展示运行日志并说明待生成。 |
| 03:38–03:43 | 执行 `python tools/ascend_lease.py release --lease-id <LEASE_ID>`；随后再次 inspect | “评测结束释放租约，确保资源不会遗留占用。” | 显示 `released: true` 或对应真实结果；若已自动释放，展示实际状态。 |
| 03:43–03:50 | 回到总结页：正常放行、条件变更、危险拦截、多模型对照四栏；最后显示项目名与 Stage 2 交付物 | “CircuitGuard-EDA 把 AI 的生成能力放进可验证的工程链路：正常设计高效放行，条件变更有边界，危险设计零写入。感谢观看。” | 总结页停留约 4 秒后淡出；不要附加未经测量的性能口号。 |

**本段验收点：** 租约检查、获取、运行、释放完整；基准数字来自当次报告并明确链接到 `docs/BENCHMARK_MULTI_VENDOR.md`。

---

## 1. 后期剪辑与字幕规范

- 章节卡分别使用：`Normal Flow`、`Condition Change Flow`、`Hazardous Veto & Rollback Flow`、`Ascend 910B3 Multi-Vendor`。
- 所有 `PASS`、`FAIL`、`UNKNOWN`、`NeedEvidence`、`release_token` 保持原样，不改写为模糊的“成功/失败”。
- 终端输出做局部放大时，保留案例 ID 和关键字段；不要只截取一个绿色对勾。
- 哈希、令牌和模型日志做适度遮罩，但保留前后对比所需的长度与首尾字符。
- 旁白语速约每分钟 220–260 字；技术术语后留半秒，给观众阅读时间。
- 不得使用库存 EDA 画面冒充真实工程，不得使用预录假日志替代当次运行。

## 2. 成片自检清单

- [ ] 总时长为 03:50 左右，五个时间段完整。
- [ ] Stage 1 555 呼吸灯工程和 LCEDA Pro V4.1+ 环境清晰可见。
- [ ] `case1_safe_ldo_eco` 展示显式引脚映射、`PASS` 和 `release_token`。
- [ ] `case4_mcu_sensor_board_forward_design` 展示 Basic Parts、`CircuitIR`、冷重开和 Gerber/BOM/CPL。
- [ ] `case3_mcu_sensor_interface_eco` 展示六个锁定网络全部不变。
- [ ] `case5_dfm_and_basic_parts_autofix` 展示扫描、修复和前后报告。
- [ ] `case2_hazardous_datasheet_veto` 展示 `TYPICAL_ONLY`、Top/Bottom Pin-1 镜像、`UNKNOWN`/`FAIL`、`NeedEvidence`、无令牌和零变更回滚。
- [ ] Raw CLI Baseline 仅作为误放行风险对照，不被描述为安全方案。
- [ ] `hazardous_20` 展示真实当次结果，或明确标注为验收目标；最小正例未被遗漏。
- [ ] Ascend 租约获取与释放完整，模型指标与 `docs/BENCHMARK_MULTI_VENDOR.md` 一致。
- [ ] 成片没有泄露签名密钥、API Key 或个人隐私信息。
