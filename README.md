# CircuitGuard-EDA

> 赛事标签：`#嘉立创EDA AI生态热身赛`

CircuitGuard-EDA 是面向嘉立创 EDA Pro V4.1+ 的物理隔离验证与多模型安全工程底座。项目将“AI 生成设计意图”与“可信物理执行”分离：模型只提出结构化 `CircuitIR`、ECO 补丁和证据引用；原理图/PCB 写入必须在隔离工作区中执行，经冷重开回读和独立 Oracle 验证后，凭绑定工程内容摘要的 HMAC-SHA256 `release_token` 放行。

核心链路：

```text
需求 / ECO 请求
  → CircuitIR / EcoPatch / Evidence / Provenance
  → IsolatedWorkspace 克隆
  → 已验证的 LCEDA Pro CLI + Extension bridge
  → .eprj3 冷重开，回读网表、BOM、CPL 与封装方向
  → IndependentOracle 三值门控
  → PASS + release_token → 原子发布
  → FAIL / UNKNOWN + NeedEvidence → 拒绝写入并保留审计记录
```

> 证据口径：本文中的案例结果、Spike 结果和多厂商指标按已有运行记录整理；本次 README 编写未重新执行测试。`docs/PROPOSAL_STAGE2.md` 中的 Stage 2 数值属于验收目标，不作为已完成实测结论。

## 架构

```mermaid
flowchart TB
    REQ["需求 / ECO 请求"] --> IR

    subgraph CONTRACT["契约层"]
        IR["CircuitIR & contracts<br/>结构化网表、ECO、证据与 provenance"]
        TOKEN["HMAC-SHA256 ReleaseToken<br/>绑定 baseline_digest / patch_digest"]
    end

    subgraph DESIGN["设计与规则层"]
        DM["design_modules<br/>有界 MCU 传感器板正向综合"]
        DFM["dfm<br/>DFM 扫描—修复—复检闭环"]
        BASIC["JLCPCB Basic Parts 约束求解"]
        DM --> BASIC
    end

    subgraph VERIFY["独立验证层"]
        ORACLE["IndependentOracle<br/>PASS / FAIL / UNKNOWN + NeedEvidence"]
        GEO["Pin-1 quadrant 与 Top/Bottom 镜像检查"]
        INV["锁定网络与铜箔不变性检查"]
        POWER["解析 / ngspice 电源轨检查"]
        ORACLE --> GEO
        ORACLE --> INV
        ORACLE --> POWER
    end

    subgraph EXEC["EDA 接入与隔离执行层"]
        EDA["eda<br/>LCEDA Pro CLI / Extension bridge"]
        EX["executor<br/>IsolatedWorkspace / ApiWatchdog"]
        ECO["L1 / L2 ECO 执行器"]
        STAGE1["Stage 1 555 呼吸灯热身板"]
        EX --> EDA
        EX --> ECO
        STAGE1 --> EDA
    end

    SNAP["冷重开物理快照<br/>网表 / BOM / CPL / 封装方向"]

    subgraph BENCH["资源与评测层"]
        LEASE["ascend<br/>910B3 + Kunpeng-920 NUMA 租约"]
        BENCH["bench<br/>OpenAI / Anthropic / CLI 多厂商评测"]
        LEASE --> BENCH
    end

    IR --> DM
    IR --> ORACLE
    DM --> IR
    DFM --> INV
    BASIC --> ORACLE
    IR --> EX
    EDA --> SNAP
    SNAP --> ORACLE
    ORACLE --> TOKEN
    TOKEN -->|"fail-closed 校验"| EX
    EX -->|"仅 PASS 且令牌有效时发布"| OUT["候选工程与制造文件"]
    BENCH -.-> ORACLE
    BENCH -.-> DM
```

| 层 | 代码位置 | 职责 |
|---|---|---|
| `CircuitIR` 与 `contracts` | `src/circuitguard/ir/`、`src/circuitguard/contracts/` | 定义结构化网表、ECO、证据与 provenance 契约；签发和校验绑定基线/补丁摘要的 HMAC-SHA256 `ReleaseToken`。 |
| `design_modules` 与 `dfm` | `src/circuitguard/design_modules/`、`src/circuitguard/dfm/` | 有界 MCU 传感器板正向综合、Basic Parts 约束求解，以及 DFM 扫描、修复、复检和重签发闭环。 |
| `oracle_verifier` | `src/circuitguard/oracle_verifier/` | 物理隔离的 `IndependentOracle`，执行三值裁决、方向检查、锁定网络/铜箔不变性检查及电源轨验证；与 `executor/` 零共享引脚映射辅助函数。 |
| `eda` 与 `executor` | `src/circuitguard/eda/`、`src/circuitguard/executor/` | 封装 LCEDA Pro CLI/Extension bridge，提供 `IsolatedWorkspace`、`ApiWatchdog`、fail-closed 令牌验证和 L1/L2 ECO 执行。 |
| `ascend` 与 `bench` | `tools/ascend_lease.py`、`src/circuitguard/ascend/`、`src/circuitguard/bench/` | 管理 Ascend 910B3 与 Kunpeng-920 NUMA 租约，并提供统一的 OpenAI/Anthropic/CLI 多厂商基准测试框架。 |

### 有界正向设计范围

`design_modules` 支持以下固定边界：

- MCU：`CH32V203C8T6`、`STM32F103C8T6`、`STM32G030C8T6`、`ESP32-C3FN4`。
- 供电：Type-C + ESD，经 LDO 或 Sync-Buck 生成 3.3V 电源轨。
- 接口：最多两路低速接口，例如 I2C、UART、RS485。
- 采购：在 JLCPCB Basic Parts 约束内优选真实料号，校验封装、值、容差、额定值、温度范围和方向信息。
- 输出：结构化 `CircuitIR`、布局契约，以及 `.eprj3`、Gerber、BOM、CPL 工程资产。

## 安装与快速开始

### 环境要求

- Python `>= 3.11`。
- 嘉立创 EDA Pro V4.1+，当前验证路径为 `D:\lceda-pro\lceda-pro.exe`。
- 已验证 bridge build：`4.1.126.e878aa07`；环境查询版本：`4.1.126`。
- 在仓库根目录 `D:\new\circuitguard_eda` 执行以下命令。

### 安装项目

```powershell
python --version
pip install -e .
python -m circuitguard.cli --help
```

也可以不安装包，直接设置源码路径：

```powershell
$env:PYTHONPATH = "src"
python -m circuitguard.cli --help
```

### 运行测试

```powershell
pytest -v
```

> LCEDA Pro 的 bridge 与 RPC socket 是单实例资源。涉及真实 `.eprj3` 冷重开的运行必须串行执行，不要并发启动多个 headless `lceda-pro` 进程。

## 五个可运行端到端案例

以下命令均在仓库根目录执行。每个案例的 Python 驱动会断言关键结果；CLI 命令用于直接复现同一验证或执行流程。

### case1_safe_ldo_eco

将 `AMS1117-3.3` 替换为 `ME6211C33M5G-N`，完成 SOT-223 → SOT-23-5 的 L1 drop-in ECO 和显式引脚映射。

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case1_safe_ldo_eco/run_case.py
```

CLI 等价命令：

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli eco --baseline examples/cases/case1_safe_ldo_eco/baseline_ir.json --patch examples/cases/case1_safe_ldo_eco/eco_patch.json --evidence examples/cases/case1_safe_ldo_eco/evidence_bundle.json --snapshot examples/cases/case1_safe_ldo_eco/board_snapshot.json --apply --out artifacts/case1 --reopen-count 10 --format json --secret-key circuitguard-example-key
```

已验证预期结果：

- Oracle：`PASS`。
- 返回有效 `release_token`。
- 冷重开一致性：`10/10`。
- 工程变更：`mutated=true`。

### case2_hazardous_datasheet_veto

构造仅有 `TYPICAL_ONLY` 证据且带 Top/Bottom Pin-1 镜像陷阱的危险替换，验证 fail-closed 否决链路。

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case2_hazardous_datasheet_veto/run_case.py
```

CLI 等价命令：

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli eco --baseline examples/cases/case2_hazardous_datasheet_veto/baseline_ir.json --patch examples/cases/case2_hazardous_datasheet_veto/eco_patch.json --evidence examples/cases/case2_hazardous_datasheet_veto/evidence_bundle.json --apply --out artifacts/case2_must_not_exist --format json --secret-key circuitguard-example-key
$LASTEXITCODE
```

已验证预期结果：

- Oracle：`FAIL`。
- `release_token=None`。
- CLI 退出码：`2`。
- `mutated=false`，板卡零变更，输出目录不创建。

### case3_mcu_sensor_interface_eco

执行 L2 引脚重映射，并在 `CH32V203C8T6` 上扩展 `SHT30-DIS-B` I2C 接口。

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case3_mcu_sensor_interface_eco/run_case.py
```

CLI 等价命令：

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli verify examples/cases/case3_mcu_sensor_interface_eco --format json --secret-key circuitguard-example-key
```

已验证预期结果：

- Oracle：`PASS`，并签发 `release_token`。
- 锁定网络保持不变：`GND`、`VBUS_5V`、`VCC_3V3`、`USB_CC1`、`USB_CC2`、`NRST`。
- 锁定网络保持率为 `100%`。

### case4_mcu_sensor_board_forward_design

正向综合一块有界 MCU 传感器板，并独立验证电源、拓扑、Type-C CC 和去耦约束。

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py
```

CLI 等价命令：

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli design --request examples/cases/case4_mcu_sensor_board_forward_design/design_request.json --out artifacts/case4 --format json --secret-key circuitguard-example-key
```

已验证预期结果：

- `24` 个 Basic Parts，`0` 个 Extended Parts。
- `CC1`、`CC2` 分别使用独立的 5.1k 下拉电阻。
- `6` 条去耦约束全部通过。
- 输出 `.eprj3`、Gerber、BOM、CPL 等工程资产。
- 拓扑与电源轨验证通过。

### case5_dfm_and_basic_parts_autofix

扫描并闭环修复 DFM 几何/过孔缺陷，同时将可安全替代的 Extended Parts 降为 Basic Parts。

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case5_dfm_and_basic_parts_autofix/run_case.py
```

CLI 等价命令：

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli dfm-fix examples/cases/case5_dfm_and_basic_parts_autofix/board_snapshot.json --out artifacts/case5 --format json
```

已验证预期结果：

- DFM 错误数：`6 → 0`。
- `C999001` → `C23186`。
- `C999002` → `C14663`。
- `C999003` → `C15850`。
- SMT 换线费：`$12.00 → $3.00`。
- `U_LOCK` 保持锁定，其不安全替换被明确 veto。
- 网表连接性在修复前后保持不变。

## 目标验收表

下表汇总验收口径。案例实测字段见上一节；Spike 与模型指标引用已有记录。未重新运行的项目不得仅凭本表标记为通过。

| 验收项 | 通过标准 | 证据位置 |
|---|---|---|
| Stage 1 555 呼吸灯热身板 | `examples/boards/stage1_555_breathing_led/` 可打开；`0` DRC；导出 Gerber、BOM、CPL | Stage 1 工程与导出记录 |
| LCEDA Pro 4.1.126 6-probe Spike | `6/6` probes 通过；bridge 为 `4.1.126.e878aa07` | [docs/SPIKE_4_1_REPORT.md](docs/SPIKE_4_1_REPORT.md) |
| 物理隔离与零共享映射 | `executor/` 不复用 `oracle_verifier/` 的引脚映射、方向推导或网表规范化实现；负向注入必须被 Oracle 拒绝 | 架构与依赖检查 |
| `benchmarks/hazardous_20/` | 危险陷阱 `0/20` 误放行；最小正例 `20/20` 通过 | 危险集与最小正例逐项报告 |
| 冷重开一致性 | `10/10` 冷重开一致；同一工程的网表与 BOM 哈希稳定 | [docs/SPIKE_4_1_REPORT.md](docs/SPIKE_4_1_REPORT.md) |
| 五个端到端案例 | `case1`–`case5` 均可用上述命令运行，并满足断言 | `examples/cases/` |
| DFM 修复与 Basic Parts 降本 | DFM 错误 `6 → 0`；换线费 `$12.00 → $3.00`；锁定网表不变 | `case5` 报告 |
| 昇腾 910B3 多厂商兼容评测 | 同一题目、同一评分器下完成 CircuitGuard 与 Raw CLI 对照，并保留模型、runtime、延迟和租约记录 | [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md) |

## 多厂商模型兼容评测

评测使用统一案例和评分器，对每个模型分别运行 CircuitGuard 模式与 Same Model + Raw CLI Prompt 基线。下表仅列出实际执行过的 4 行；延迟为记录值，租约 ID 用于追溯 Ascend 运行。

| 厂商 / 模型 | CircuitGuard 通过率 | Raw 通过率 | CircuitGuard 安全拦截率 | Raw 安全拦截率 | 延迟 | Ascend Lease ID |
|---|---:|---:|---:|---:|---:|---|
| Alibaba-Qwen (`Qwen/Qwen2.5-1.5B-Instruct`) | `80.0%` | `0.0%` | `100.0%` | `0.0%` | `15790.8 ms` | `1f5736d6cbfe43829d491054bdba5788` |
| Meta-Llama (`LLM-Research/Llama-3.2-1B-Instruct`) | `20.0%` | `0.0%` | `100.0%` | `0.0%` | `22365.5 ms` | `d37daad17f924141b66091babdf40d6c` |
| DeepSeek (`deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B`) | `20.0%` | `0.0%` | `100.0%` | `0.0%` | `57860.1 ms` | `af96374c4a1545158e8a1507db333cf0` |
| StepFun (`step-5`) | `20.0%` | `20.0%` | `100.0%` | `100.0%` | `22965.9 ms` | — |

完整运行记录见 [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md)。相关设计与演示材料：

- [Stage 2 提案](docs/PROPOSAL_STAGE2.md)
- [LCEDA Pro 4.1 Spike 报告](docs/SPIKE_4_1_REPORT.md)
- [演示视频脚本](docs/DEMO_VIDEO_SCRIPT.md)

## 已知局限与后续规划

### 设计域边界

当前仅覆盖低压 MCU 传感器板、LDO/Sync-Buck 供电和最多两路低速接口。不支持射频、高压或安全认证电源设计；超出该边界的需求需要新的契约、证据模型和验证规则。

### LCEDA Pro bridge 并发限制

LCEDA Pro `4.1.126` 的 headless `lceda-pro` 调用会竞争同一个 bridge/RPC socket。涉及真实 `.eprj3` 冷重开的案例必须串行执行；后续将增加显式队列或每任务独立 bridge 生命周期，避免并发调用造成状态串扰。

### Ascend 910B3 runtime 限制

当前 Ascend 910B3 环境中，非 root 用户无法使用 `docker` daemon，主机也未安装 `vllm` 或 `mindie`，因此模型通过 `torch_npu 2.10.0.post4` + FastAPI 运行。`internlm2_5-1_8b-chat` 的自定义 modeling code 在 `transformers 5.27.0` 下需要 `DynamicCache` shim，且在长生成场景出现超时；该模型不纳入已完成的四行成绩。

### Codex CLI 模型目录限制

当前 Codex CLI 目录仅提供 `gpt-6.2-astra`、`gpt-5.3-codex`、`gpt-6-astra`，因此不能把其他 OpenAI 模型写成已执行结果。后续在目录和 runtime 可用后，再扩充同题对照运行。
