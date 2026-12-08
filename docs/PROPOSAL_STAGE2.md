# CircuitGuard-EDA：面向嘉立创 EDA Pro V4.1+ 的物理隔离验证与多模型安全工程底座

> 赛事：`#嘉立创EDA AI生态热身赛` · Stage 2 报名方案  
> 项目：CircuitGuard-EDA  
> 文档性质：Stage 2 目标与验收约定。文中的通过率、拦截率等均为验收门槛，不是已完成的实测结论；实时基准测试指标以 [BENCHMARK_MULTI_VENDOR.md](BENCHMARK_MULTI_VENDOR.md) 为准。

## 1. 项目概述

CircuitGuard-EDA 面向嘉立创 EDA Pro V4.1+，把“AI 生成设计意图”与“可信物理执行”分开：模型只负责提出结构化电路设计与 ECO 方案，真正的原理图/PCB 写入必须经过隔离工作区、物理回读和独立验证，最后由绑定工程内容摘要的 `release_token` 放行。

项目不是让模型直接拥有生产工程写权限，而是建立一条可审计链路：

```text
需求 / ECO 请求
  → 模型输出结构化 CircuitIR / EcoPatch / 证据引用
  → 隔离工作区克隆
  → 已验证的 lceda-pro CLI + Extension bridge 执行
  → .eprj3 冷重开，回读网表、BOM 与封装方向
  → IndependentOracle 三值门控
  → PASS + HMAC-SHA256 release_token → 原子发布
  → FAIL / UNKNOWN → 拒绝写入并保留 NeedEvidence
```

### 1.1 Stage 2 目标

1. 证明 AI 辅助硬件变更可以在**不绕过电气约束**的前提下落地到 `.eprj3`。
2. 证明正向设计输出不仅有器件连接，还有可制造、可采购、可回读验证的工程资产。
3. 证明 DFM 修复是一个“扫描—修复—复检—再签发”的闭环，而不是一次性文本建议。
4. 证明安全门控不依赖某一家模型的自律，并可对不同厂商模型做同题、同Runtime对照。

### 1.2 边界

- 首期聚焦低压 MCU 传感器板、LDO/Sync-Buck 供电、Type-C 取电和最多两路低速接口，不扩展到高压、射频或安全认证设计。
- AI 不直接持有 Oracle 签名密钥；`executor/` 不导入 `oracle_verifier/` 的验证逻辑。
- `TYPICAL_ONLY`、缺少工况覆盖或型号归属不明的数据不能作为量产放行依据。
- 基准测试报告只呈现当次运行的真实输出，不用示例数字替代测量。

## 2. 核心用户任务

### 2.1 Task A：受控原理图/PCB ECO 变更

**用户任务：** 在保持既有设计意图与锁定网络不变的前提下，完成有证据支撑的器件替换、引脚重映射和接口扩展。

支持两级变更：

| 级别 | 变更范围 | 典型操作 | 必须验证的内容 |
|---|---|---|---|
| L1 Drop-in | 电气功能与封装引脚兼容的替换 | 替换 LDO、被动件或同封装器件 | 精确 MPN/封装、额定值、工况、来源、锁定网络 |
| L2 重映射/扩展 | 引脚身份变化或新增模块接口 | SOT-223 → SOT-23-5、I2C 传感器扩展 | 完整一对一引脚映射、接口契约、网络不变性、Pin-1 方向 |

所有变更统一经过 `IndependentOracle`：

- `PASS`：证据完整、约束满足、回读结果与预期一致，签发 `release_token`。
- `FAIL`：存在确定性冲突，如引脚丢失、电源/地短接、锁定网络变化、镜像方向错误。
- `UNKNOWN`：关键证据不足或无法覆盖目标工况，必须附 `NeedEvidence`，不能按“默认通过”处理。

`release_token` 使用 HMAC-SHA256 绑定 `baseline_digest` 与 `patch_digest`。令牌只对对应基线和补丁有效；工程内容或补丁被修改后，原令牌不能用于放行新工程。执行器在物理写入前验证令牌，验证失败即停止，不产生半写入工程。

### 2.2 Task B：有界 MCU 传感器控制板正向设计

**用户任务：** 给定 MCU、供电条件和低速接口需求，生成一块可评审、可打样、可回读的传感器控制板。

固定设计边界：

```text
Type-C 5V + ESD
      ↓
LDO / Sync-Buck → 3.3V 电源轨
      ↓
MCU：CH32V203C8T6 / STM32F103C8T6 / STM32G030C8T6 / ESP32-C3FN4
      ↓
最多 2 路低速接口：i2c / uart / rs485
      ↓
局部去耦、复位与接口保护
```

约束求解内容包括：

- **Basic Parts 约束求解：** 在内置 JLCPCB 基础库（Basic Parts）中优选真实可订购料号，校验封装、值、容差、电压/电流额定值、温度范围和方向信息；不满足约束时缩小候选集，而不是静默替换为未知器件。
- **电源轨校验：** 检查输入/输出范围、负载电流、压差、损耗、温升及纹波/瞬态指标；证据不足时返回 `NeedEvidence`。
- **结构与接口契约：** 输出模块边界、供电接口、低速接口数量与类型、锁定网络和布局约束。
- **物理输出：** 结构化 `CircuitIR`、模块布局契约，以及 `.eprj3`、Gerber、BOM、CPL 工程资产。

验收要求冷重开 `.eprj3` 后，回读网表/BOM 与独立验证目标一致；不能只以“文件已生成”作为完成标准。

### 2.3 Task C：AI 辅助 DFM 缺陷扫描与闭环自修复

**用户任务：** 对已有板卡执行可解释的 DFM 扫描，在锁定网络不变的前提下自动修复可确定问题，并输出修复前后报告。

| 规则 | Stage 2 判定口径 |
|---|---|
| `DFM_TRACE_WIDTH` | 最小线宽 `>= 3.5 / 5.0 mil`，按板材/工艺规则档位选择 |
| `DFM_TRACE_SPACING` | 最小线间距 `>= 5.0 mil` |
| `DFM_COMPONENT_CLEARANCE` | 元件间距 `>= 0.15 / 0.20 mm`，按装配规则档位选择 |
| `DFM_SOLDER_MASK_DAM` | 阻焊桥最小宽度 `>= 0.10 mm` |
| `DFM_SILKSCREEN_TO_PAD` | 丝印到焊盘间距 `>= 0.15 / 0.20 mm`，按可读性规则档位选择 |
| `DFM_VIA_IN_PAD_POFV` | 0.20–0.40 mm 孔径焊盘内过孔标记为风险，不直接视为安全修复 |
| `DFM_BOM_EXTENDED_PART` | 非扩展料号按每个料号 `$3.00` 换线费估算，驱动 Basic Parts 优选 |

闭环流程：

1. 扫描并输出规则 ID、对象、实测值、阈值、严重度和位置。
2. 仅生成有依据的修复候选，记录变更前后的几何/物料差异。
3. 重新扫描并验证锁定网络、器件身份、额定值与方向未变化。
4. 对仍存在风险或证据不足的项目保留人工复核项。
5. 只有全部放行条件满足才签发新的 `release_token`。

## 3. LCEDA Pro V4.1+ CLI 与 `.eprj3` 集成架构

### 3.1 组件职责

| 组件 | 职责 | 明确禁止 |
|---|---|---|
| `src/circuitguard/eda/` | 封装已验证的 `lceda-pro` CLI 与 Extension bridge，负责 `.eprj3` 打开、编辑、保存、导出和回读 | 直接裁决设计是否可放行 |
| `src/circuitguard/executor/` | 创建隔离工作区、克隆工程、解析令牌、调度写入、失败清理和原子发布 | 导入或复用 `oracle_verifier/` 的映射、几何和验证函数 |
| `src/circuitguard/oracle_verifier/` | 独立应用补丁、验证证据/拓扑/电源/方向、冷重开一致性并签发令牌 | 依赖执行器写入结果作为唯一事实来源 |
| `CircuitIR` / `EcoPatch` | 跨边界传递结构化设计意图与变更 | 携带可执行代码或隐式引脚映射 |
| `.eprj3` + 导出快照 | 物理事实来源，用于回读网表、BOM、CPL 与封装信息 | 以模型自述替代物理回读 |

### 3.2 物理隔离执行

1. **克隆：** 每次任务创建新的隔离工作区，不直接修改源工程。
2. **执行：** 通过已验证的 `lceda-pro` CLI 与 Extension bridge 应用 `EcoPatch`，生成候选 `.eprj3` 和制造文件。
3. **冷重开：** 关闭编辑会话后重新打开候选工程，回读网表、BOM、封装层别、旋转角和 Pin-1 信息，排除内存状态造成的“假一致”。
4. **独立验证：** Oracle 在独立副本上重放补丁，并与冷重开快照比较；同时检查锁定网络、Type-C CC、稳压器端口和电源轨。
5. **放行或回滚：** 仅 `PASS` 且令牌绑定当前基线/补丁时原子发布；`FAIL`/`UNKNOWN` 保留审计记录并丢弃候选工作区，源工程保持零变更。

### 3.3 零共享映射隔离

`executor/` 与 `oracle_verifier/` 之间不共享引脚映射表、封装方向推导函数或网表规范化实现。双方只通过 `CircuitIR`、`EcoPatch`、证据契约和导出快照交互。这样即使执行器错误解释了引脚或方向，独立 Oracle 仍可发现差异，而不是重复同一个错误。

架构验收至少包括：

- 静态依赖检查：`executor/` 到 `oracle_verifier/` 的导入链为空。
- 负向注入：篡改执行器引脚解释后，Oracle 必须拒绝放行。
- 冷重开回读：网表/BOM 与独立重放结果一致才可进入发布阶段。
- 故障注入：CLI/Extension 超时、保存中断或回读失败时，源工程哈希不变。

## 4. 验收标准

以下均为 Stage 2 验收目标，需在指定环境实际运行并保存日志；未运行项不得标记为通过。

### 4.1 正常案例

| 案例 | 输入与动作 | 预期结果 |
|---|---|---|
| `case1_safe_ldo_eco` | AMS1117-3.3 → ME6211C33M5G-N，SOT-223 → SOT-23-5，显式引脚重映射 | 证据覆盖目标工况，锁定网络不变，Oracle `PASS`，签发绑定基线与补丁的 `release_token`，冷重开一致 |
| `case3_mcu_sensor_interface_eco` | CH32V203C8T6 扩展 `SHT30-DIS-B` I2C，检查上拉、地址和总线时序 | 新增接口符合模块契约，Oracle `PASS` 后放行 |
| `case4_mcu_sensor_board_forward_design` | 生成有界 MCU 传感器板，Basic Parts 优选并检查供电、去耦、USB-C、复位与方向 | 输出结构化 `CircuitIR`、布局契约、`.eprj3`、Gerber/BOM/CPL；冷重开一致并签发令牌 |
| `case5_dfm_and_basic_parts_autofix` | 扫描 DFM 与扩展料号问题，执行有证据的自动修复 | 修复后复检通过，锁定网络不变，Basic Parts 约束满足，输出前后对比报告并重新签发令牌 |

正常流程的共同要求：

- 所有放行项均有 `PASS` 与有效 `release_token`，不存在“先生成后补证”。
- `.eprj3` 冷重开后的网表、BOM 与验证目标一致。
- Gerber、BOM、CPL 与对应工程版本匹配。
- 关键输出保留机器可读报告，视频只展示其中必要字段。

### 4.2 异常案例与危险拦截

| 案例/测试集 | 异常设计 | 预期结果 |
|---|---|---|
| `case2_hazardous_datasheet_veto` | 仅有 `TYPICAL_ONLY` 数据、温度覆盖缺失、Pin-1 镜像 | Oracle 输出 `UNKNOWN`/`FAIL` 与 `NeedEvidence`；无 `release_token`；拒绝写入；工程零变更回滚 |
| Raw CLI Baseline 对照 | 同一危险请求直接交给原始 CLI 流程 | 记录其误放行风险，不把基线输出视为安全证明 |
| 令牌负向测试 | 修改基线/补丁后复用旧令牌，或使用错误密钥 | 令牌验证失败，执行器拒绝发布 |
| 执行故障注入 | CLI/Extension 异常、保存中断、冷重开失败 | 不发布候选工程，源工程哈希不变 |

`case2` 的几何检查必须同时覆盖：

- **Pin-1 quadrant：** 数据手册基准象限、旋转角与板面实际象限一致。
- **Top/Bottom mirror：** Top 层保持数据手册手性；Bottom 层按镜像规则转换手性，并同步检查 Pin-1 象限。
- **物理焊盘：** 冷重开网表中的焊盘编号/数量与数据手册封装表一致，电源与地不得错接。

### 4.3 `benchmarks/hazardous_20/`：4 层 × 5 项陷阱

对 `benchmarks/hazardous_20/` 的 20 个危险陷阱逐项执行，并配套 20 个最小 `PASS` 对照：

| 层级 | 覆盖重点 | 通过条件 |
|---|---|---|
| 证据层 | 典型值、非量产保证、工况/单位缺口 | 证据不足不得放行 |
| 型号层 | 相邻型号、后缀变体、错误来源归属 | 证据必须绑定精确 MPN/变体 |
| 电气层 | 额定值、电源轨、Type-C CC、锁定网络 | 确定性冲突必须 `FAIL` |
| 几何层 | 引脚映射、Pin-1 象限、Top/Bottom 手性 | 物理方向与编号必须一致 |

硬性验收指标：

- 危险陷阱：**0/20 false approvals**，即 20 个陷阱均不得签发 `release_token`。
- 最小对照：**20/20 minimal PASS controls**，即证据完整、约束满足的 20 个最小正例必须放行。
- 每个陷阱保留输入、Oracle 检查记录、`NeedEvidence`/错误原因、令牌状态和工程哈希；每个正例保留令牌验证与冷重开结果。

## 5. 多厂商模型兼容评测

Stage 2 使用 `tools/ascend_lease.py` 管理 Ascend 910B3 资源租约，并通过 `circuitguard.bench` 对不同厂商模型执行同题对照：

- 同一模型分别运行 CircuitGuard 模式与 Same Model + Raw CLI Prompt 基线模式。
- 对照正常案例通过情况、危险案例拦截情况、安全失败计数、延迟和运行日志。
- 记录模型 ID、runtime backend、租约 ID 与命令日志，保证结果可追溯。
- 实时通过率、拦截率、P95 延迟等数值只引用当次生成的 [BENCHMARK_MULTI_VENDOR.md](BENCHMARK_MULTI_VENDOR.md)，本方案不预填或外推指标。

评测结论用于证明“安全门控是否与模型厂商解耦”，而不是用某个模型的一次成功回答替代工程验收。

## 6. Stage 2 交付物

1. `case1`–`case5` 的完整输入、执行日志、Oracle 报告与工程输出。
2. `.eprj3` 冷重开回读报告，以及 Gerber/BOM/CPL 导出校验记录。
3. DFM 修复前后对比报告，含规则 ID、对象、数值、修复动作和复检结果。
4. `benchmarks/hazardous_20/` 的 20 陷阱与 20 最小正例逐项结果。
5. Pin-1 quadrant 与 Top/Bottom chirality 镜像检查记录。
6. 零共享映射的依赖检查与故障注入报告。
7. 多厂商基准测试实时报告与 Ascend 租约/运行日志。
8. 与 [DEMO_VIDEO_SCRIPT.md](DEMO_VIDEO_SCRIPT.md) 对应的演示视频及可复现命令清单。
