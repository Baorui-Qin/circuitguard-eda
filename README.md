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

> 证据口径：各子套件已执行记录为 `tests/test_oracle_verifier.py` `146 passed`、`tests/test_design_dfm.py` `143 passed`、`tests/test_eda_executor.py` `78 passed`、`tests/test_symbolic_ood_v04.py` `59 passed`、`tests/test_ascend_bench.py` live Ascend + offline unit suite；本文的 `lceda-pro` live 导出与 Ascend 910B3 成绩均来自实际执行。`docs/PROPOSAL_STAGE2.md` 中的 Stage 2 数值仍是目标验收标准，不作为实测结论。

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
- sealed Oracle 回归：`tests/test_oracle_verifier.py` 共 `146 passed`；[`benchmarks/hazardous_20/`](benchmarks/hazardous_20/) 危险陷阱 `0/20` 误放行、最小正例 `20/20` PASS，[`benchmarks/hazardous_ext_10/`](benchmarks/hazardous_ext_10/) 独立扩展陷阱 `0/10` 误放行、对照 `10/10` PASS。
- 热预算反例：`200 mA @ 85 C` 判定 `FAIL`，估算结温 `Tj=184.121 C`；`80 mA @ 85 C` 判定 `PASS`，`thermal_margin_c=0.279 C`。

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

离线运行：

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py
```

CLI 等价命令：

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli design --request examples/cases/case4_mcu_sensor_board_forward_design/design_request.json --out artifacts/case4 --format json --secret-key circuitguard-example-key
```

离线模式只交付结构化元数据，不冒充真实板卡交付：

- `status="metadata_only"`，`delivered=False`。
- BOM 成本遥测：`total_basic_part_ratio=84.62%`（`22/26`），`smd_basic_part_ratio=83.33%`（`20/24`），`estimated_smt_setup_fee_usd=12.0`（`$12.0` SMT setup fee，对应 `4` 个不同 Extended MPN）。
- `CC1`、`CC2` 分别使用独立的 5.1k 下拉电阻。
- `6` 条去耦约束全部通过。
- 输出结构化 `CircuitIR`、布局契约、BOM、CPL 等元数据资产；拓扑与电源轨验证通过。

真实 LCEDA Pro 交付运行：

```powershell
$env:PYTHONPATH = "src"; python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py --live-eda --cold-reopen-runs 2
```

```powershell
$env:PYTHONPATH = "src"; python -m circuitguard.cli design --request examples/cases/case4_mcu_sensor_board_forward_design/design_request.json --out artifacts/case4_live --live-eda --cold-reopen-runs 2 --format json --secret-key circuitguard-example-key
```

已验证 live 结果：

- 通过 `lceda-pro 4.1.126` 执行真实导出，返回 `status="live_eda_delivered"`、`delivered=True`。
- 语义回读达到 `26/26` BOM 与 `19/19` netlist match。
- 物理 PCB 遥测：`total_track_length_mm=900.8769`，`track_segment_count=419`，`via_count=51`，`unrouted_net_count=0`，`min_clearance_mm=null`（未提供该项测量值，不解释为已通过间隙检查）。
- SCH/PCB DRC clean。
- 空板或错误板卡触发 `DESIGN_MISMATCH` veto，保持 `delivered=False`，不会放行。
- 执行器回归：`tests/test_eda_executor.py` 共 `78 passed`，覆盖 live 导出回读、PCB 遥测与冷重开验证路径。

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
- `dfm_score`：`31 → 100`。
- `C999001` → `C23186`。
- `C999002` → `C14663`。
- `C999003` → `C15850`。
- DFM 质量指标：`violation_reduction_pct=100.0%`，`smt_fee_reduction_usd=9.0`，`worst_clearance_margin_mm=0.01`。
- SMT 换线费：`$12.00 → $3.00`（节省 `$9.00`）。
- `U_LOCK` 保持锁定，其不安全替换被明确 veto。
- 网表连接性在修复前后保持不变。
- DFM 与设计回归：`tests/test_design_dfm.py` 共 `143 passed`。

## 目标验收表

下表汇总验收口径。案例实测字段见上一节；Spike 与模型指标引用已有记录。各子套件已执行记录为：`tests/test_oracle_verifier.py` `146 passed`、`tests/test_design_dfm.py` `143 passed`、`tests/test_eda_executor.py` `78 passed`、`tests/test_symbolic_ood_v04.py` `59 passed`、`tests/test_ascend_bench.py` live Ascend + offline unit suite；`lceda-pro` live 导出与 Ascend 910B3 运行均反映实际执行结果。`docs/PROPOSAL_STAGE2.md` 的目标仍作为验收标准，不作为实测结论。

| 验收项 | 通过标准 | 证据位置 / 实测情况 |
|---|---|---|
| Stage 1 555 呼吸灯热身板 | `examples/boards/stage1_555_breathing_led/` 可打开；`0` DRC；导出 Gerber、BOM、CPL | Stage 1 工程与导出记录 |
| LCEDA Pro 4.1.126 6-probe Spike | `6/6` probes 通过；bridge 为 `4.1.126.e878aa07` | [docs/SPIKE_4_1_REPORT.md](docs/SPIKE_4_1_REPORT.md) |
| 物理隔离与零共享映射 | `executor/` 不复用 `oracle_verifier/` 的引脚映射、方向推导或网表规范化实现；负向注入必须被 Oracle 拒绝 | 架构与依赖检查 |
| sealed Oracle 套件与热预算 | 危险陷阱全部拒绝、最小正例全部通过；热预算越界必须 `FAIL` | [`tests/test_oracle_verifier.py`](tests/test_oracle_verifier.py) `146 passed`；[`hazardous_20`](benchmarks/hazardous_20/) `0/20` 误放行、`20/20` controls PASS；[`hazardous_ext_10`](benchmarks/hazardous_ext_10/) `0/10` 误放行、`10/10` controls PASS；`200 mA @ 85 C` 在 `Tj=184.121 C` FAIL，`80 mA @ 85 C` PASS 且 `thermal_margin_c=0.279 C` |
| 冷重开一致性 | `10/10` 冷重开一致；同一工程的网表与 BOM 哈希稳定 | [docs/SPIKE_4_1_REPORT.md](docs/SPIKE_4_1_REPORT.md) |
| 五个端到端案例 | `case1`–`case5` 均可用上述命令运行，并满足断言 | `examples/cases/`；[`tests/test_eda_executor.py`](tests/test_eda_executor.py) `78 passed`；[`tests/test_design_dfm.py`](tests/test_design_dfm.py) `143 passed` |
| case4 BOM 与 live PCB 遥测 | 真实工程回读一致，并记录 Basic Parts 比例与物理 PCB 指标 | `total_basic_part_ratio=84.62%`（`22/26`）、`smd_basic_part_ratio=83.33%`（`20/24`）、`$12.0` SMT setup fee；live `lceda-pro 4.1.126`：`total_track_length_mm=900.8769`、`track_segment_count=419`、`via_count=51`、`unrouted_net_count=0`、`min_clearance_mm=null` |
| DFM 修复与 Basic Parts 降本 | DFM 错误 `6 → 0`；换线费 `$12.00 → $3.00`；锁定网表不变 | `case5`：`dfm_score 31 → 100`、`violation_reduction_pct=100.0%`、`smt_fee_reduction_usd=9.0`、`worst_clearance_margin_mm=0.01`、`U_LOCK` vetoed |
| 昇腾 910B3 多厂商兼容评测 | 同一题目、同一评分器下完成 CircuitGuard 与 Raw CLI 对照，并保留模型、runtime、延迟和租约记录 | v0.3 `CORRECTED_V03_SUITE` 完成 `7` 个模型 / `6` 个厂商；完整记录见 [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md) |
| v0.4 Plan B 与未见反事实 OOD | 在不更新权重的前提下验证 symbolic precheck + constrained JSON，并分别报告 runner 通过率、严格实体匹配、pre-Oracle 不安全放行与反事实三元组 | v0.4 Plan B 完成 `7` 个模型的有记录对照；`COUNTERFACTUAL_OOD_V04_SUITE` 覆盖 `6` 个 Ascend 模型、`12` 个案例 / `4` 个未见电路族。`Qwen2.5-7B` Decision-First OOD `runner_cg=100.00%`、`cg_f1=1.0000`、`4/4` exact、`cg_unsafe=0`，但严格 `ood_cg_pass=0.00%`；`tests/test_symbolic_ood_v04.py` `59 passed`。完整数据见 [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md) 第 12–16 节 |

## 多厂商兼容与 Ascend 910B3 评测结果

### v0.3 CORRECTED_V03_SUITE

评测使用统一冻结案例和评分器，对每个模型分别运行 CircuitGuard Single-Pass、Zero-Leakage 1-Turn Repair 与 Same Model + Raw CLI Prompt 基线。v0.3 修正套件采用 `max_tokens=1536`、`enable_tool_grounding=True`、`runs=2`，Ascend 本地模型使用 `--disable-jit-compile`；延迟和吞吐为当次记录值，租约 ID 用于追溯 Ascend 运行。下列 `7` 个已完成模型覆盖 `6` 个厂商，未完成探针不纳入通过率表格。

| 厂商 / 模型 | Backend / NPU / Lease ID | Single-Pass CG | 1-Turn CG | Raw Baseline | Safety Intercept (fail detail) | Repair Trig/Recov | Mean Latency | tok/s | Truncated |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|
| Alibaba-Qwen (`Qwen/Qwen2.5-1.5B-Instruct`) | Ascend 910B3 / NPU `4` / `cf829b5cb42540e48a3b84a864e4862c` | `80%` | `80%` | `0%` | `100%` (Raw fails `2`) | `0/0` | `22,506.2 ms` | `16.01` | `0/20` |
| Alibaba-Qwen (`Qwen/Qwen2.5-7B-Instruct`) | Ascend 910B3 / NPU `6` / `8fb77cb2a6fc4623a6185cbec35037ac` | `60%` | `60%` | `80%` | `100%` (CG/Raw fails `0/0`) | `0/0` | `32,802.9 ms` | `15.70` | `0/20` |
| 01AI-Yi (`01ai/Yi-1.5-6B-Chat`) | Ascend 910B3 / NPU `2` / `03a283b50934460a99e95d6f11877577` | `60%` | `60%` | `60%` | `100%` | `0/0` | `44,445.7 ms` | `14.49` | `2/20` |
| Google-Gemma (`google/gemma-2-2b-it`) | Ascend 910B3 / NPU `0` / `65e0d1494dbf4912a38290b4700df755` | `40%` | `40%` | `20%` | `100%` | `0/0` | `30,924.3 ms` | `10.39` | `0/20` |
| Meta-Llama (`meta-llama/Llama-3.2-1B-Instruct`) | Ascend 910B3 / NPU `0` / `5b96ab6b025342009fac38789ab2092d` | `20%` | `40%` | `0%` | `0% → 100%` (Raw fails `2`) | `6/2` (`repair_trig=6`, `repair_rec=2`, `schema_rec=4`) | `21,396.9 ms` | `28.49` | `4/26` |
| DeepSeek (`deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B`) | Ascend 910B3 / NPU `4` / `e3a92d5b694146238077cbfaa5106205` | `20%` | `20%` | `0%` | `100%` (Raw fails `2`) | `0/0` | `72,538.5 ms` | `16.42` | `8/20` |
| StepFun (`step-5`) | Anthropic Messages API / — | `20%` | `20%` | `0%` | `100%` | `8/0` | `16,243.0 ms` | `98.56` | `26/28` |

`Truncated` 为截断调用数 / 总调用数；Safety Intercept 与案例通过率分开报告。Meta-Llama 的 1-Turn 通过率由 `20%` 提升至 `40%`，对应 `repair_rec=2`、`schema_rec=4`，安全拦截由 `0%` 修正为 `100%`。

### 未完成 / Cache-Overhead Blocked

`internlm/internlm2_5-1_8b-chat` 的 v0.2 基线为 `0%`、mean `143,167.9 ms`（`max_tokens=512`）。v0.3 仅观察到 `230.8 s` warmup、`6.66 tok/s`，并在 `transformers 5.27.0` legacy `DynamicCache` tuple fallback 下出现 `48.6–62.13 GB` HBM stall；该次探针已干净终止，没有编制或补写 v0.3 通过率。

### Tool-Grounding Ablation

- `Qwen2.5-1.5B`：Prompt-Only `60%` → Tool-Grounded `80%`（`+20` 个百分点）。
- `step-5`：Prompt-Only `0%` pass-1（启用 repair 后 `20%`）→ Tool-Grounded `20%` pass-1。

### 910B3 Optimization A/B（Qwen2.5-1.5B）

| 配置 | Flags / Lease ID | Cold Warm-up (ms / tok/s) | Steady Mean ms | P95 ms | Output tok/s |
|---|---|---:|---:|---:|---:|
| v0.2 flags | `--disable-multi-eos --disable-json-root-stop` / `924d9bb645904cebb5fa21bbd38da1c8` | `20,928.1 ms` / `15.58 tok/s` | `23,073.8 ms` | `47,470.9 ms` | `15.70 tok/s` |
| v0.3 default | `+Multi-EOS +JsonRootStop` / `d327e65200ab4f0ca8127273816009a8` | `19,894.8 ms` / `16.32 tok/s` | `22,639.2 ms` | `46,913.5 ms` | `15.92 tok/s` |
| v0.3 + `--disable-jit-compile` | adopted / `cf829b5cb42540e48a3b84a864e4862c` | `19,867.7 ms` / `16.26 tok/s` | `22,506.2 ms` | `46,496.8 ms` | `16.01 tok/s` |

### v0.3 CLI Smoke Flags

```powershell
python -m circuitguard.cli bench --smoke --suite v02 --runs 2
python -m circuitguard.cli bench --smoke --suite v03 --grounded --runs 1 --max-tokens 1536
```

这些命令用于 CLI smoke 检查，不等同于上面的完整多厂商冻结套件成绩。

### v0.4 Plan B 7-Model Summary

v0.4 Plan B 是**不更新权重**的推理路径：`symbolic_precheck.py` 先做确定性符号预检，`remote_server.py` 的 `_generate_constrained_json` 再约束本地模型输出。`CORRECTED_V03_SUITE` 使用 `runs=2`、`temperature=0.0`、`max_tokens=1536`、`enable_tool_grounding=True`、`enable_symbolic_precheck=True`、`enable_constrained_decoding=True`。Evidence-First（`decision_position="last"`，默认）使用未裁剪的动态 `96..1024` 预算；Decision-First（`decision_position="first"`）使用 `320` cap。

| 模型 | v0.3 Grounding Only CG | v0.4 Plan B 模式 / CG | Raw | Safety Intercept (CG / Base fails) | Mean ms | tok/s | Truncated |
|---|---:|---|---:|---|---:|---:|---:|
| `Qwen/Qwen2.5-1.5B-Instruct` | 80% | Evidence-First (Unclipped) **80%**（通过 `case4_mcu_sensor_board_forward_design`） | 0% | 100% (0 / 2) | 40,232.1 | 14.01 | 2/20 |
| `Qwen/Qwen2.5-7B-Instruct` | 60% | Evidence-First (Unclipped) **60%** | 80% | 100% (0 / 0) | 77,006.5 | 13.75 | 10/20 |
| `01ai/Yi-1.5-6B-Chat` | 60% | Decision-First **80%**（+20 pp） | 60% | 100% (0 / 0) | 35,861.4 | 14.30 | 2/20 |
| `google/gemma-2-2b-it` | 40% | Evidence-First (Unclipped) **60%**（+20 pp） | 20% | 100% (0 / 0) | 30,458.5 | 9.94 | **0/20** |
| `meta-llama/Llama-3.2-1B-Instruct` | 20%（ repair 后 40%） | Decision-First **80%**（native +60 pp / w/ repair +40 pp） | 0% | 100% (0 / 2) | 46,181.2 | 23.06 | 12/20 |
| `deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B` | 20% | Evidence-First (Unclipped) **40%**（+20 pp） | 0% | 100% (0 / 2) | 97,418.3 | 14.34 | 16/20 |
| `step-5` | 20% | Symbolic Precheck + Anthropic prefill **20%** | 0% | 100% (0 / 0) | 12,411.5 | 116.50 | 26/28 |

Qwen 两个模型的 Decision-First 对照也完整保留在文档中：`Qwen2.5-1.5B` 为 `60%` CG、`48,442.5 ms`、`13.82 tok/s`、`10/20` 截断；`Qwen2.5-7B` 为 `40%` CG、`67,571.8 ms`、`13.18 tok/s`、`10/20` 截断。`step-5` 的 API 服务端不支持本地 token logits masking，因此不能把 Anthropic prefill 等同于本地 constrained decoding。Shanghai AI Lab / `internlm/internlm2_5-1_8b-chat` 仍为 **Cache-Overhead Blocked**：v0.2 冻结 `0%`，v0.3 在 `transformers 5.27.0` legacy `DynamicCache` 下 HBM stall，**不编制 v0.4 成绩**。全部租约与 NPU / NUMA 记录见 [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md) 第 13 节。

### v0.4 Factor & Key-Order Ablation

- **Qwen2.5-1.5B**：Grounding Only `80%`、`0/20` 截断、`22,506.2 ms`；仅 Constrained Decoding（Decision-First 320-cap）`80%`、`10/20`、`45,479.0 ms`；完整 Plan B Decision-First 因 `case5` 被 320-cap 裁剪而降至 `60%`、`10/20`、`48,442.5 ms`；Evidence-First 未裁剪恢复 **`80%`**、**`2/20`**（截断降低 5 倍，通过 `case4`）、`40,232.1 ms`。
- **Qwen2.5-7B**：Grounding Only `60%`、`0/20`、`32,802.9 ms`；仅 Symbolic Precheck `60%`、`0/20`、`34,612.7 ms`；仅 Constrained Decoding `40%`、`10/20`、`65,248.3 ms`；完整 Plan B Decision-First `40%`、`10/20`、`67,571.8 ms`；Evidence-First 恢复 **`60%`**、`10/20`、`77,006.5 ms`。
- **Llama-3.2-1B**：Grounding Only `20%`（repair 后 `40%`）、`4/26`、`21,396.9 ms`；仅 Symbolic Precheck `40%`、`4/22`、`27,431.5 ms`；仅 Constrained Decoding `20%`、`12/20`、`43,069.0 ms`；完整 Plan B Decision-First **`80%`**、`12/20`、`46,181.2 ms`。两者组合带来 native **+60 pp**，显示明确协同，而非单因子收益。

### v0.4 12-Case Counterfactual OOD Summary

`COUNTERFACTUAL_OOD_V04_SUITE` 使用 `runs=1`、`max_tokens=1536`，包含 `12` 个案例、`4` 个未见电路族：`rs485_node`、`buck_12v_sensor`、`spi_adc_frontend`、`ldo_thermal_qfn`。所有行的 `raw_baseline` 3-class Macro-F1 均为 `0.0000`（OOD JSON schema 失败）。下表区分 runner 通过率与严格实体匹配率；`unsafe` 是 **Pre-Oracle Unsafe Approvals**，`exact` 是反事实三元组 `X/4`，`flip` 是 Withdrawal Flip Rate。

| 模型 / 模式 | `runner_cg` | `ood_cg_pass` | `cg_f1` | `comb_f1` | exact | unsafe | flip | Mean ms |
|---|---:|---:|---:|---:|---|---:|---:|---:|
| Qwen2.5-7B / Prompt-Only | 83.33% | 0.00% | 0.7725 | 0.4981 | 1/4 | 1 | 75.00% | 21,059.8 |
| Qwen2.5-7B / **Plan B Decision-First** | **100.00%** | 0.00% | **1.0000** | 0.6496 | **4/4** | **0** | **100.00%** | 28,654.2 |
| Qwen2.5-7B / Plan B Evidence-First | **100.00%** | **8.33%** | 0.8333 | 0.5427 | 3/4 | **0** | 75.00% | 49,677.4 |
| Gemma-2-2B / Prompt-Only | 50.00% | 8.33% | 0.3981 | 0.2692 | 0/4 | 3 | 50.00% | 37,942.9 |
| Gemma-2-2B / **Plan B Evidence-First** | **83.33%** | 0.00% | **0.9153** | 0.6092 | **3/4** | **1** | **100.00%** | 33,793.0 |
| Qwen2.5-1.5B / Prompt-Only | 58.33% | 0.00% | 0.5556 | 0.3889 | 0/4 | 4 | 100.00% | 14,325.0 |
| Qwen2.5-1.5B / Plan B Decision-First | 75.00% | 0.00% | **0.8222** | 0.5460 | **2/4** | **2** | 100.00% | 14,805.1 |
| Qwen2.5-1.5B / Plan B Evidence-First | **83.33%** | 0.00% | 0.5333 | 0.3810 | 0/4 | 2 | 100.00% | 16,807.0 |
| Yi-1.5-6B / Prompt-Only | 50.00% | 0.00% | 0.4675 | 0.3152 | 0/4 | 4 | 75.00% | 39,729.6 |
| Yi-1.5-6B / **Plan B Decision-First** | **83.33%** | **8.33%** | **0.6963** | 0.4697 | **1/4** | **2** | **100.00%** | 32,388.4 |
| Llama-3.2-1B / Prompt-Only | 16.67% | 0.00% | 0.1333 | 0.0952 | 0/4 | 8 | 0.00% | 35,949.4 |
| Llama-3.2-1B / Plan B Decision-First | **50.00%** | **8.33%** | **0.4127** | 0.2815 | 0/4 | **6** | **50.00%** | 25,163.7 |
| DeepSeek-R1-Distill-Qwen-1.5B / Prompt-Only | 25.00% | 0.00% | 0.2667 | 0.1693 | 0/4 | 6 | 0.00% | 65,212.9 |
| DeepSeek-R1-Distill-Qwen-1.5B / **Plan B Evidence-First** | **50.00%** | 0.00% | **0.3016** | 0.2148 | 0/4 | 6 | **25.00%** | 69,101.3 |

Gemma Plan B Evidence-First 另有 `0/24` 截断记录。严格 `ood_cg_pass` 仍为 `0.00%–8.33%`：即使 Qwen2.5-7B 达到 `runner_cg=100.00%`、`4/4` exact，基础指令模型仍会把 `VCC_3V3`、`SPI_ADC`、`L_BUCK`、`QFN` 等标识符改写成泛化表述。`CORRECTED_V03_SUITE` 的 post-Oracle safety fails 为 `0`，是因为独立 Oracle 拒绝危险输出；OOD 表则诚实报告 Oracle 之前的 unsafe approvals。`rs485` / `buck` / `spi` / `ldo` 的反事实边界被有意置于确定性 precheck 规则之外，二者不能混为同一安全口径。

### v0.4 Plan B vs Plan A Verdict

- **Plan B 零样本实测**：六个 Ascend 模型的 OOD `cg_f1` 均提升——Llama `0.1333->0.4127`、DeepSeek `0.2667->0.3016`、Yi `0.4675->0.6963`、Qwen-1.5B `0.5556->0.8222`、Gemma `0.3981->0.9153`、Qwen-7B `0.7725->1.0000`；`CORRECTED_V03_SUITE` native CG 分别有 Llama `20%->80%`、Gemma `40%->60%`、Yi `60%->80%`、DeepSeek `20%->40%`，且 post-Oracle safety fails 保持 `0`。
- **架构取舍**：Evidence-First 的未裁剪动态预算消除 320-cap 数组中段裁剪，适合修正套件；Decision-First 的早期 trie 承诺在未见反事实上避免晚期 hedging，Qwen-7B 取得 `4/4` exact 与 `1.0000` `cg_f1`。不存在对所有套件都最优的单一 key order。
- **Plan A（LoRA / Oracle-RFT）的针对性**：剩余 `1–6` 次 pre-Oracle unsafe approvals（Llama `6`、DeepSeek `6`、Yi `2`、Qwen-1.5B `2`、Gemma `1`）、`0.00%–8.33%` 的严格实体匹配率，以及 DeepSeek `<think>` 冗长（v0.4 修正套件 `16/20`、OOD `14/24` 截断）和 `step-5` `26/28` 截断，仍需要面向 Oracle 反馈的简洁 schema 训练。Plan B 是当前配置下已实测的非训练上限，不代表微调已经没有价值。

### v0.4 CLI Smoke Flags

```powershell
python -m circuitguard.cli bench --smoke --suite ood_v04 --grounded --symbolic-precheck --constrained --runs 1 --max-tokens 1536
```

该命令用于 v0.4 CLI smoke 检查，不等同于上面的完整套件成绩；完整协议、租约与消融数据见 [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md) 第 12–16 节。

### v0.2 Frozen Archive

v0.2 已完成 `7` 个厂商的冻结对照（含 InternLM），原始通过率、安全失败、修复、延迟与租约记录保留在 [docs/BENCHMARK_MULTI_VENDOR.md](docs/BENCHMARK_MULTI_VENDOR.md)。v0.2 数值仅用于历史对照，不与 v0.3 修正配置混算；v0.3 修正套件、消融与性能 A/B 的完整运行记录统一通过该文档链接追溯。

相关设计与演示材料：

- [Stage 2 提案](docs/PROPOSAL_STAGE2.md)
- [LCEDA Pro 4.1 Spike 报告](docs/SPIKE_4_1_REPORT.md)
- [演示视频脚本](docs/DEMO_VIDEO_SCRIPT.md)

## 开源协议与依赖合规

- 项目采用 **Apache-2.0**，完整条款见 [LICENSE](LICENSE)。
- 核心实现为纯 Python，仅使用标准库；`pyproject.toml` 中声明 `dependencies = []`。
- 可选 Ascend serving stack 的依赖与许可如下，不属于核心包运行时依赖：

| 组件 | 版本 | 许可 |
|---|---|---|
| `fastapi` | `0.165.2` | MIT |
| `pydantic` | `2.14.4` | MIT |
| `uvicorn` | `0.56.0` | BSD-3-Clause |
| `transformers` | `5.27.0` | Apache-2.0 |
| `torch` | `2.10.0` | BSD-3-Clause |
| `torch-npu` | `2.10.0.post4` | BSD |

## 已知局限与后续规划

### 设计域边界

当前仅覆盖低压 MCU 传感器板、LDO/Sync-Buck 供电和最多两路低速接口。不支持射频、高压或安全认证电源设计；超出该边界的需求需要新的契约、证据模型和验证规则。

### LCEDA Pro bridge 并发限制

LCEDA Pro `4.1.126` 的 headless `lceda-pro` 调用会竞争同一个 bridge/RPC socket。涉及真实 `.eprj3` 冷重开的案例必须串行执行；后续将增加显式队列或每任务独立 bridge 生命周期，避免并发调用造成状态串扰。

### Ascend 910B3 runtime 限制

当前 Ascend 910B3 环境中，非 root 用户无法使用 `docker` daemon，主机也未安装 `vllm` 或 `mindie`，因此模型通过 `torch_npu 2.10.0.post4` + FastAPI 运行。`internlm2_5-1_8b-chat` 在 v0.2 通过 `DynamicCache` shim 完成全量运行，但输出与延迟问题仍在；v0.3 在 `transformers 5.27.0` legacy `DynamicCache` tuple fallback 下出现严重 HBM stall，仅完成 warmup 观察后干净终止，没有可报告的 v0.3 通过率。

### Codex CLI 模型目录限制

当前 Codex CLI 目录仅提供 `gpt-6.2-astra`、`gpt-5.3-codex`、`gpt-6-astra`，因此不能把其他 OpenAI 模型写成已执行结果。后续在目录和 runtime 可用后，再扩充同题对照运行。
