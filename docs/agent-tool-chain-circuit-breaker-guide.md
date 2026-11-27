# 企业级数据分析 Agent 工具调用链：硬熔断与数据质量断言校验实战指南

> **场景背景**：当数据分析 Agent 连续调用 4~5 个查询工具做归因分析，第 2 步拿到的中间指标其实已经因为上游埋点延迟缺失了一半，模型却没有报错、直接顺着残缺数据一本正经往下编出一整套归因结论（Silent Hallucination）。
>
> **核心结论**：在生产环境中，**绝不能把数据完整性校验寄托在 Prompt 和大模型的“自觉”上**。必须把数据质量校验从“概率性的 Prompt 约束”下沉为“确定性的代码护栏（Deterministic Harness）”——通过 **工具契约信封 + 独立断言引擎 + LangGraph 物理路由熔断**，在残缺数据污染推理链之前一刀切断。

---

## 一、为什么“在提示词里写发现异常就停止”在生产必然翻车？

很多候选人会回答：“我们在 System Prompt 里写了‘如果发现数据异常请主动停止分析并提示用户’”。这套方案在 Demo 里看似能跑，一上生产就是隐形事故，原因有三点：

| 失效维度 | 根因分析 | 生产后果 |
| :--- | :--- | :--- |
| **1. 缺乏基准真相（No Ground Truth）** | 工具只返回裸业务 JSON（如 `{"feed_ad_gmv": 208000}`），不带上游 ETL 状态、分区就绪数、埋点延迟水位。模型根本无法判断“少了一半”是**业务真暴跌**还是**埋点只到了 12 小时**。 | 模型把数据采集故障当成真实业务暴跌来归因。 |
| **2. 概率性服从与“自圆其说”倾向** | LLM 本质是下一个 Token 的概率预测器，在指令冲突（“完成归因” vs “遇异常停止”）下，天然倾向于顺着已有数字编造逻辑闭环（Post-hoc Rationalization）。 | 产出逻辑严密、措辞专业、但结论完全错误的“精致废话”。 |
| **3. 级联污染与成本浪费（Error Cascading）** | 第 2 步残缺数据直接回流进 Context，驱动第 3、4、5 步基于错误方向继续下钻查询。 | 不仅浪费 Token 和数仓算力，还会让业务方基于错误归因做出错误决策（如误停投放）。 |

---

## 二、生产级五层防御架构（LangChain + LangGraph）

在生产级数据分析 Agent 中，我们采用 **“数据与元数据分离 + 确定性 Gate 校验 + 物理路由熔断”** 的五层防御架构：

```mermaid
flowchart TD
    U["用户提问: 归因昨日 GMV 下跌 18%"] --> P["Planner 节点 (LLM 决策下一步工具)"]
    P --> T["Tool Executor 节点 (LangChain @tool)"]
    T -->|"content_and_artifact<br/>分离摘要与完整元数据信封"| G{"DataQualityGate 节点<br/>(0 LLM 参与 · 纯代码确定性断言)"}

    G -->|"L1/L2/L3 全通过<br/>PASS"| NEXT["写入已验证指标<br/>推进到下一步"]
    NEXT --> P

    G -->|"轻度缺失 90%~95%<br/>WARN_DEGRADE"| WARN["记录硬警告<br/>写入指标并推进"]
    WARN --> P

    G -->|"实时表延迟且有离线快照<br/>RETRY_FALLBACK (受限重试)"| FB["切 offline_dwd 标志<br/>不推进步骤 · 原步重查"]
    FB --> P

    G -->|"严重延迟/缺失/对账失败<br/>HARD_TRIP (物理熔断)"| ABORT["CircuitBreakerAbort 节点<br/>(纯模板输出结构化故障单)"]
    ABORT --> END1(["END · 后续工具 0 执行 · LLM 总结 0 调用"])

    P -->|"所有步骤通过校验"| SYN["SynthesisReport 节点<br/>(代码硬注入警示横幅 + 归因结论)"]
    SYN --> END2(["END · 返回可信归因报告"])
```

### 第 1 层：契约层 —— 标准化工具返回信封（Tool Response Envelope）

**铁律：禁止数据工具只返回裸业务数据。** 每一个查询工具都必须强制返回 `ToolResponseEnvelope`，把 **业务数据（`payload`）** 与 **数据质量元数据（`meta`）** 绑定在一起：

- `source_table` / `data_tier`：来源表及分层（`realtime_dwd` / `offline_dwd`）
- `etl_status`：上游调度任务状态（`READY` / `RUNNING` / `DELAYED` / `FAILED`）
- `delay_minutes`：埋点/数据链路延迟分钟数（来自数据质量平台/水位线表）
- `expected_partitions` & `actual_partitions`：期望分区数 vs 实际就绪分区数（计算 `completeness_ratio`）
- `null_rate_key_dim`：关键归因维度（如 `channel`、`campaign_id`）的空值率
- `fallback_available`：是否存在已就绪的离线兜底表

在 **LangChain** 中，最佳实践是使用 `@tool(response_format="content_and_artifact")`：
- **`content`**：精简文本摘要，进入消息历史供 LLM 理解；
- **`artifact`**：完整的结构化 `ToolResponseEnvelope`，存入 Graph State 专供确定性 Gate 校验。**既不浪费 LLM Context，又能让校验层拿到 100% 精确元数据。**

### 第 2 层：断言引擎 —— L1 / L2 / L3 三级确定性校验（0 LLM 参与）

在 `ToolExecutor` 和 `Planner` 之间插入独立的 `DataQualityGate` 节点，执行三类硬断言：

1. **L1 Schema & 契约断言（基础合法性）**
   - 非空校验、必填字段存在性、类型与单位一致（避免元/分混用）、禁止出现 `NaN` / `Inf` / 非法负数。
2. **L2 新鲜度 & 完整性断言（上游埋点延迟克星）**
   - `etl_status` 必须为 `READY`；
   - `delay_minutes <= max_delay_minutes_hard`（例如硬阈值 30 分钟，警告阈值 10 分钟）；
   - `completeness_ratio >= min_completeness_hard`（例如硬阈值 85%，警告阈值 95%）；
   - `null_rate_key_dim <= max_null_rate_hard`（防止埋点字段丢失导致归因全落入 `unknown`）。
3. **L3 跨步骤守恒对账（Cross-Step Invariant — 最致命的兜底防线）**
   - **总分守恒对账**：第 1 步拿到大盘 GMV = 100 万，第 2 步各渠道明细 GMV 加总只有 51.8 万，偏差高达 **48.2%**（远超 10% 容忍度）。**即使上游元数据误报了 `READY`，跨步守恒也能当场抓包！**
   - **漏斗单调性守恒**：严格校验 `paid_orders <= orders <= uv <= pv`。
   - **采集心跳交叉验证（进阶）**：当指标突降 > 40% 时，联动检查前端埋点上报心跳/日志量，区分“业务真跌”与“采集挂了”。

### 第 3 层：分级熔断策略（避免“一刀切”）

生产系统不能只有“放行”和“崩溃”，必须按故障严重度分级处置：

| 决策等级 | 触发条件示例 | 编排层处置动作 |
| :--- | :--- | :--- |
| **`PASS`** | L1/L2/L3 全部达标 | 写入 `collected_metrics`，推进 `current_step_idx + 1` |
| **`WARN_DEGRADE`** | 轻度延迟（12m）或轻度缺失（完整率 91.7%） | 允许继续分析，但将告警写入 `state["warnings"]`，**最终由代码硬注入报告顶部** |
| **`RETRY_FALLBACK`** | 实时表延迟，但 `fallback_available=True` 且未超重试上限 | 不推进步骤索引，自动切换 `use_offline_fallback=True` 重查当前步（防死循环限次） |
| **`HARD_TRIP`** | 埋点严重延迟（75m）、完整率仅 50%、或跨步对账偏差 48% | 置位 `circuit_broken=True`，**物理切断**后续调用与 LLM 总结，直达终止节点 |

### 第 4 层：LangGraph 物理切断与“硬注入”原则

为什么必须用 **LangGraph** 的状态机与 `Command(goto=...)`，而不是普通的 ReAct Loop？

1. **物理切断，绝不把残缺数据交给 LLM 自由发挥**
   - 当 `DataQualityGate` 判定 `HARD_TRIP` 时，直接返回 `Command(update={"circuit_broken": True}, goto="circuit_breaker_abort")`；
   - 残缺数据**不写入** `collected_metrics`，Step 3 / Step 4 **0 次执行**，LLM 归因总结节点 **0 次调用**；
   - `circuit_breaker_abort` 节点采用**确定性模板**直接渲染结构化故障单（中断步骤、上游表、失败断言、观测值 vs 阈值、排查建议），杜绝 LLM 在解释报错时二次幻觉。
2. **降级警示由编排层“代码硬注入”**
   - 触发 `WARN_DEGRADE` 或 `RETRY_FALLBACK` 后，最终报告顶部的 `⚠️ 【系统硬注入 · 数据质量与降级说明】` 由 `synthesis_report_node` 用确定性代码拼接，绝不指望 LLM 在 Prompt 提醒下自己写免责声明。

### 第 5 层：可观测性、告警联动与 HITL（人工介入）

- **全链路审计轨迹（`audit_trail`）**：每一步记录 `step_idx`、`source_table`、`completeness`、`delay_minutes`、`decision` 和 `failures`，上报 LangSmith / OpenTelemetry，方便事后复盘与指标监控（如监控每日熔断率）。
- **可选人工介入（Human-in-the-Loop）**：对于高价值分析任务，当没有自动 Fallback 时，也可以结合 LangGraph `interrupt()` 暂停图执行，弹窗询问分析师：“实时表仅完整 50%，是否改用昨日离线快照继续？”待用户确认后 `Command(resume=...)` 恢复。

---

## 三、可运行 Demo 与实测效果

配套完整可运行代码位于：[data_analysis_circuit_breaker_demo.py](../langgraph_demos/data_analysis_circuit_breaker_demo.py)（基于项目中的 `langchain-core` 与 `langgraph`，**无需外部 LLM API Key** 即可直接运行并执行自动化断言）。

### 运行命令

```bash
python3 langgraph_demos/data_analysis_circuit_breaker_demo.py
```

### 4 大生产场景验证一览

| 场景 | 注入故障 | Gate 决策 | 实际工具调用次数 | LLM 归因总结是否执行 | 最终行为 |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **A. `healthy`** | 无 | 全程 `PASS` | 4 次 | 是 | 正常输出 4 步归因报告 |
| **B. `hard_trip_delay`** | 第 2 步埋点延迟 75m、完整率 50%、空值率 14%、总分对账偏差 48.2% | **`HARD_TRIP`** | **仅 2 次**（Step 3/4 被物理阻断） | **否（0 次）** | 直接输出确定性熔断报告，列出全部 5 条失败断言 |
| **C. `fallback_to_offline`** | 第 2 步实时表延迟 45m，但离线快照就绪 | **`RETRY_FALLBACK`** -> `PASS` | 5 次（Step 2 自动切离线重查） | 是 | 自动切离线表重查通过，报告顶部**硬注入**降级横幅 |
| **D. `warn_degrade`** | 第 2 步轻度缺失（完整率 91.7%、延迟 12m） | **`WARN_DEGRADE`** | 4 次 | 是 | 继续分析，报告顶部**硬注入**数据质量警告 |

---

## 四、生产落地 5 条避坑指南

1. **校验逻辑必须放在 Tool 外部的 Gate 节点，且与 LLM 解耦**：不能把校验结果仅作为一段文本塞回给 LLM 自己决定，否则模型可能“忽略警告继续分析”。
2. **元数据必须来自真实数据血缘/调度系统（如 DataWorks / Airflow / Iceberg 水位线）**：不要让查询 SQL 自己 `COUNT(*)` 拍脑袋估计完整率，应由数据网关统一查元数据表注入信封。
3. **跨步对账一定要设置合理的业务容忍度（Tolerance）**：实时表与离线表由于去重、退款口径差异，往往存在 1%~3% 的天然误差，阈值设成 0% 会导致大面积误熔断。
4. **`RETRY_FALLBACK` 必须严格限制最大重试次数（如 `max_fallback_retries=1`）**：防止“实时表挂了 -> 切离线表也挂了 -> 无限循环重试”。
5. **区分“系统熔断”和“业务异常”**：如果上游元数据 `READY`、完整率 100%、总分对账一致，但 GMV 确实暴跌 50%，这是**真实的业务事故**，不应该熔断，而应该放行并标红预警。

---

## 五、面试高分回答模板（2 分钟结构化版）

如果面试官追问这道题，可以按以下 4 步结构化作答，直接拉满工程区分度：

1. **先定性（破题）**：
   > “在生产中，数据完整性校验绝对不能靠 Prompt 让模型自觉。因为工具只返回裸数字时模型没有基准真相，且 LLM 天生倾向于顺着残缺数据自圆其说，产生高置信度的静默幻觉。”
2. **讲契约（数据底座）**：
   > “第一，我们强制改造所有查询工具的返回契约，使用标准信封（如 LangChain 的 `content_and_artifact`），将业务指标与上游数据质量元数据（ETL 状态、埋点延迟分钟数、小时分区完整率、核心维度空值率）强制分离并透传。”
3. **讲校验（三层硬断言）**：
   > “第二，在编排层（LangGraph）的 Tool 节点之后插入确定性的 `DataQualityGate` 节点，0 LLM 参与，做三层硬校验：L1 Schema 与合法性、L2 新鲜度与分区完整率、以及最关键的 **L3 跨步守恒对账**（例如第 2 步各渠道明细加总必须与第 1 步大盘总值在容差内对齐，以及漏斗单调性校验）。”
4. **讲处置（分级熔断 + 物理切断）**：
   > “第三，Gate 输出四级决策：`PASS` 放行、`WARN_DEGRADE` 软降级并由代码硬注入免责横幅、`RETRY_FALLBACK` 自动切换已就绪离线表重查（限次）、以及 **`HARD_TRIP` 硬熔断**——通过 LangGraph `Command` 物理切断后续工具调用与 LLM 总结节点，直接走确定性模板输出故障定位报告并打通告警/审计轨迹。”

### 面试官常见连环追问（提前准备）
- **追问 1**：如果上游埋点延迟了，但数仓调度平台没有暴露延迟元数据怎么办？
  - **答**：靠 **L3 跨步守恒对账**（总分误差拦截）+ **历史同期基线/环比波动交叉校验**（对比最近 7 天同小时段数据量分布，例如数据量突降且伴随采集心跳下跌）。
- **追问 2**：实时分析场景本身就是“当天未过完”，小时分区本来就不满 24 小时怎么校验？
  - **答**：`expected_partitions` 不能写死 24，而是动态计算：`min(24, floor((now - watermark_sla) / 1h))`，即校验“截至当前 SLA 水位线**应当**就绪的分区数”与实际就绪数之比。
- **追问 3**：硬熔断后用户体验会不会太生硬？
  - **答**：结合分层策略——有离线兜底表就 `RETRY_FALLBACK` 自动降级；无自动兜底时，可用 LangGraph `interrupt()` 触发 HITL，把选择权交给用户（“当前数据仅完整 50%，点击确认切换昨日完整数据继续，或等待埋点恢复”）。
