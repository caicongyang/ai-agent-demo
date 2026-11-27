"""
企业级数据分析 Agent 工具调用链：硬熔断与数据质量断言校验 Demo（LangChain + LangGraph）
=====================================================================================
解决核心生产痛点：
当数据分析 Agent 连续调用 4~5 个查询工具做归因分析，第 2 步因上游埋点延迟返回了残缺数据，
模型却没报错、顺着残缺数据一本正经编出整套归因结论（Silent Hallucination）。

本 Demo 无需外部 LLM API Key，基于真实 LangChain (@tool / ToolMessage / Pydantic) 与
LangGraph (StateGraph / Command / Checkpointer) 完整演示生产级五层防御体系：

1. 标准化工具返回信封（ToolResponseEnvelope）：
   - 强制将「业务数据 payload」与「数据质量元数据 meta（水位线、分区完整率、埋点延迟、ETL 状态、空值率）」分离；
   - 使用 LangChain `response_format="content_and_artifact"`，机器校验读完整 artifact，LLM 仅看受控摘要。
2. 确定性数据质量断言引擎（DataQualityGate，完全独立于 LLM）：
   - L1 Schema & 契约断言：字段完整性、数值合法性（非负、非 NaN）。
   - L2 新鲜度 & 完整性断言：ETL 状态、埋点延迟分钟数、分区完整率、关键维度空值率。
   - L3 跨步骤守恒对账（Cross-Step Invariant）：第 2 步各渠道 GMV 之和 vs 第 1 步大盘 GMV 对账，
     以及漏斗单调性（paid_orders <= orders <= uv <= pv），哪怕上游没报延迟也能当场抓包！
3. 分级熔断路由（LangGraph Command 物理切断）：
   - PASS           -> 放行，进入下一步工具调用或归因总结；
   - WARN_DEGRADE   -> 允许继续，但由编排层在最终报告顶部「硬注入」数据质量警示，不靠模型自觉；
   - RETRY_FALLBACK -> 实时表延迟时自动降级切换到已就绪的 T-1 离线数仓分区重试（带最大重试次数防死循环）；
   - HARD_TRIP      -> 物理切断推理链，直接 `Command(goto="circuit_breaker_abort")`，
                       残缺数据绝不进入 LLM 总结节点，后续查询工具 0 次执行！
4. 完整演示 4 大生产场景并内置自动化断言验证：
   - 场景 A：全链路数据健康 -> 4 步正常执行并生成归因报告；
   - 场景 B：第 2 步上游埋点延迟 75 分钟 + 仅完整 50% + 跨步对账偏差 48% -> 触发 HARD_TRIP 硬熔断；
   - 场景 C：第 2 步实时表延迟，但存在已就绪离线快照 -> 触发 RETRY_FALLBACK 自动降级并完成归因；
   - 场景 D：第 2 步轻度缺失（完整率 93%）-> 触发 WARN_DEGRADE，继续分析并硬注入警示横幅。

运行方式：
    python3 langgraph_demos/data_analysis_circuit_breaker_demo.py
"""

from __future__ import annotations

import json
import math
import operator
from enum import Enum
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import BaseModel, Field


# ==============================================================================
# 1. 契约层：标准化工具返回信封（业务数据 + 数据质量元数据）
# ==============================================================================
class EtlStatus(str, Enum):
    READY = "READY"
    RUNNING = "RUNNING"
    DELAYED = "DELAYED"
    FAILED = "FAILED"


class DataQualityMeta(BaseModel):
    """上游数据质量元数据：由数据服务/数仓网关随查询结果一并返回，绝不让 LLM 靠猜。"""

    source_table: str = Field(..., description="上游查询表名")
    data_tier: Literal["realtime_dwd", "offline_dwd"] = Field(
        default="realtime_dwd", description="数据分层：实时流表 / 离线数仓表"
    )
    partition_dt: str = Field(..., description="数据分区日期")
    etl_status: EtlStatus = Field(..., description="上游 ETL 任务状态")
    delay_minutes: int = Field(..., ge=0, description="埋点/数仓延迟分钟数")
    expected_partitions: int = Field(..., gt=0, description="期望小时分区数，例如 24")
    actual_partitions: int = Field(..., ge=0, description="实际已就绪小时分区数")
    null_rate_key_dim: float = Field(
        default=0.0, ge=0.0, le=1.0, description="核心归因维度空值率"
    )
    fallback_available: bool = Field(
        default=False, description="是否存在已就绪的离线降级数据源"
    )

    @property
    def completeness_ratio(self) -> float:
        return round(self.actual_partitions / self.expected_partitions, 4)


class ToolResponseEnvelope(BaseModel):
    """所有数据分析工具的统一返回信封。"""

    step_name: str
    payload: dict[str, Any]
    meta: DataQualityMeta


class GateDecision(str, Enum):
    PASS = "PASS"
    WARN_DEGRADE = "WARN_DEGRADE"
    RETRY_FALLBACK = "RETRY_FALLBACK"
    HARD_TRIP = "HARD_TRIP"


class AssertionFailure(BaseModel):
    level: Literal["L1_SCHEMA", "L2_QUALITY", "L3_CROSS_STEP"]
    rule_id: str
    severity: Literal["WARN", "FALLBACK", "CRITICAL"]
    message: str
    observed: Any
    threshold: Any


# ==============================================================================
# 2. 模拟数据仓库与故障注入器（复现生产常见埋点延迟场景）
# ==============================================================================
class MockDataWarehouse:
    """模拟企业数仓，支持按场景注入埋点延迟、分区缺失、离线降级等状态。"""

    def __init__(self) -> None:
        self.scenario: str = "healthy"
        self.call_log: list[str] = []

    def reset(self, scenario: str) -> None:
        self.scenario = scenario
        self.call_log = []

    def query_topline(self, dt: str) -> ToolResponseEnvelope:
        self.call_log.append(f"query_topline_gmv(dt={dt})")
        return ToolResponseEnvelope(
            step_name="step1_topline_gmv",
            payload={
                "dt": dt,
                "total_gmv": 1_000_000.0,
                "gmv_dod_change": -0.18,  # 大盘环比下跌 18%，触发归因分析
                "total_orders": 5_000,
            },
            meta=DataQualityMeta(
                source_table="ads_trade_topline_di",
                data_tier="offline_dwd",
                partition_dt=dt,
                etl_status=EtlStatus.READY,
                delay_minutes=2,
                expected_partitions=24,
                actual_partitions=24,
                null_rate_key_dim=0.001,
            ),
        )

    def query_channel_metrics(
        self, dt: str, use_offline_fallback: bool = False
    ) -> ToolResponseEnvelope:
        tier_tag = "offline_fallback" if use_offline_fallback else "realtime"
        self.call_log.append(f"query_channel_attribution(dt={dt}, tier={tier_tag})")

        # 离线降级兜底分支：数据完整、已就绪
        if use_offline_fallback:
            return ToolResponseEnvelope(
                step_name="step2_channel_attribution",
                payload={
                    "dt": dt,
                    "channels": [
                        {"channel": "search_ad", "pv": 120_000, "uv": 42_000, "orders": 1_800, "gmv": 360_000.0},
                        {"channel": "feed_ad", "pv": 200_000, "uv": 65_000, "orders": 2_100, "gmv": 420_000.0},
                        {"channel": "organic", "pv": 95_000, "uv": 33_000, "orders": 1_050, "gmv": 210_000.0},
                    ],
                },
                meta=DataQualityMeta(
                    source_table="dwd_channel_funnel_offline_di",
                    data_tier="offline_dwd",
                    partition_dt=f"{dt} (T-1 离线校准版)",
                    etl_status=EtlStatus.READY,
                    delay_minutes=0,
                    expected_partitions=24,
                    actual_partitions=24,
                    null_rate_key_dim=0.005,
                    fallback_available=False,
                ),
            )

        # 场景 B：上游埋点延迟 75 分钟，只到了 12/24 个小时分区（50%），渠道 GMV 加总只有 51.8 万！
        if self.scenario == "hard_trip_delay":
            return ToolResponseEnvelope(
                step_name="step2_channel_attribution",
                payload={
                    "dt": dt,
                    "channels": [
                        {"channel": "search_ad", "pv": 60_000, "uv": 21_000, "orders": 900, "gmv": 180_000.0},
                        {"channel": "feed_ad", "pv": 98_000, "uv": 31_000, "orders": 1_040, "gmv": 208_000.0},
                        {"channel": "organic", "pv": 51_000, "uv": 18_000, "orders": 650, "gmv": 130_000.0},
                    ],
                },
                meta=DataQualityMeta(
                    source_table="dwd_channel_funnel_rt",
                    data_tier="realtime_dwd",
                    partition_dt=dt,
                    etl_status=EtlStatus.DELAYED,
                    delay_minutes=75,
                    expected_partitions=24,
                    actual_partitions=12,  # 仅 50% 分区就绪
                    null_rate_key_dim=0.14,  # 渠道维度空值率飙升至 14%
                    fallback_available=False,
                ),
            )

        # 场景 C：实时表延迟，但支持降级到已就绪的离线数仓表
        if self.scenario == "fallback_to_offline":
            return ToolResponseEnvelope(
                step_name="step2_channel_attribution",
                payload={
                    "dt": dt,
                    "channels": [
                        {"channel": "search_ad", "pv": 72_000, "uv": 25_000, "orders": 1_050, "gmv": 210_000.0},
                        {"channel": "feed_ad", "pv": 115_000, "uv": 39_000, "orders": 1_250, "gmv": 250_000.0},
                        {"channel": "organic", "pv": 60_000, "uv": 21_000, "orders": 700, "gmv": 140_000.0},
                    ],
                },
                meta=DataQualityMeta(
                    source_table="dwd_channel_funnel_rt",
                    data_tier="realtime_dwd",
                    partition_dt=dt,
                    etl_status=EtlStatus.DELAYED,
                    delay_minutes=45,
                    expected_partitions=24,
                    actual_partitions=15,  # 62.5%
                    null_rate_key_dim=0.04,
                    fallback_available=True,  # 允许自动降级！
                ),
            )

        # 场景 D：轻度延迟（完整率 91.7%，延迟 12 分钟），触发 WARN_DEGRADE
        if self.scenario == "warn_degrade":
            return ToolResponseEnvelope(
                step_name="step2_channel_attribution",
                payload={
                    "dt": dt,
                    "channels": [
                        {"channel": "search_ad", "pv": 114_000, "uv": 40_000, "orders": 1_720, "gmv": 344_000.0},
                        {"channel": "feed_ad", "pv": 192_000, "uv": 62_000, "orders": 2_010, "gmv": 402_000.0},
                        {"channel": "organic", "pv": 91_000, "uv": 31_500, "orders": 1_020, "gmv": 204_000.0},
                    ],
                },
                meta=DataQualityMeta(
                    source_table="dwd_channel_funnel_rt",
                    data_tier="realtime_dwd",
                    partition_dt=dt,
                    etl_status=EtlStatus.READY,
                    delay_minutes=12,
                    expected_partitions=24,
                    actual_partitions=22,  # 91.67% -> 介于 90% 和 95% 之间
                    null_rate_key_dim=0.015,
                    fallback_available=False,
                ),
            )

        # 场景 A：完全健康
        return ToolResponseEnvelope(
            step_name="step2_channel_attribution",
            payload={
                "dt": dt,
                "channels": [
                    {"channel": "search_ad", "pv": 122_000, "uv": 43_000, "orders": 1_820, "gmv": 364_000.0},
                    {"channel": "feed_ad", "pv": 205_000, "uv": 66_000, "orders": 2_130, "gmv": 426_000.0},
                    {"channel": "organic", "pv": 96_000, "uv": 33_500, "orders": 1_040, "gmv": 208_000.0},
                ],
            },
            meta=DataQualityMeta(
                source_table="dwd_channel_funnel_rt",
                data_tier="realtime_dwd",
                partition_dt=dt,
                etl_status=EtlStatus.READY,
                delay_minutes=3,
                expected_partitions=24,
                actual_partitions=24,
                null_rate_key_dim=0.002,
            ),
        )

    def query_campaign(self, dt: str) -> ToolResponseEnvelope:
        self.call_log.append(f"query_campaign_breakdown(dt={dt})")
        return ToolResponseEnvelope(
            step_name="step3_campaign_breakdown",
            payload={
                "dt": dt,
                "top_drop_campaign": "double11_warmup_feed",
                "roi_drop_pct": -0.24,
                "budget_spent_ratio": 0.98,
            },
            meta=DataQualityMeta(
                source_table="dwd_campaign_effect_di",
                data_tier="offline_dwd",
                partition_dt=dt,
                etl_status=EtlStatus.READY,
                delay_minutes=1,
                expected_partitions=24,
                actual_partitions=24,
            ),
        )

    def query_cohort_retention(self, dt: str) -> ToolResponseEnvelope:
        self.call_log.append(f"query_user_cohort_retention(dt={dt})")
        return ToolResponseEnvelope(
            step_name="step4_cohort_retention",
            payload={
                "dt": dt,
                "new_user_cvr_change": -0.21,
                "returning_user_cvr_change": -0.03,
            },
            meta=DataQualityMeta(
                source_table="dws_user_cohort_di",
                data_tier="offline_dwd",
                partition_dt=dt,
                etl_status=EtlStatus.READY,
                delay_minutes=1,
                expected_partitions=24,
                actual_partitions=24,
            ),
        )


warehouse = MockDataWarehouse()


# ==============================================================================
# 3. LangChain 工具层：使用 response_format="content_and_artifact"
#    - content: 给 LLM 看的精简文本摘要
#    - artifact: 给确定性 Gate 节点校验的完整 ToolResponseEnvelope
# ==============================================================================
@tool(response_format="content_and_artifact")
def query_topline_gmv(dt: str) -> tuple[str, dict[str, Any]]:
    """查询指定日期大盘 GMV 及环比波动。"""
    env = warehouse.query_topline(dt)
    summary = (
        f"[step1_topline_gmv] dt={dt}, total_gmv={env.payload['total_gmv']:,.0f}, "
        f"dod={env.payload['gmv_dod_change']:.1%}, orders={env.payload['total_orders']}"
    )
    return summary, env.model_dump(mode="json")


@tool(response_format="content_and_artifact")
def query_channel_attribution(
    dt: str, use_offline_fallback: bool = False
) -> tuple[str, dict[str, Any]]:
    """查询各流量渠道（搜索广告/信息流/自然流量）的漏斗与 GMV 归因明细。"""
    env = warehouse.query_channel_metrics(dt, use_offline_fallback=use_offline_fallback)
    total_ch_gmv = sum(c["gmv"] for c in env.payload["channels"])
    summary = (
        f"[step2_channel_attribution] dt={dt}, tier={env.meta.data_tier}, "
        f"channels={len(env.payload['channels'])}, sum_gmv={total_ch_gmv:,.0f}"
    )
    return summary, env.model_dump(mode="json")


@tool(response_format="content_and_artifact")
def query_campaign_breakdown(dt: str) -> tuple[str, dict[str, Any]]:
    """查询核心营销活动的投放 ROI 与预算消耗明细。"""
    env = warehouse.query_campaign(dt)
    summary = (
        f"[step3_campaign_breakdown] top_drop={env.payload['top_drop_campaign']}, "
        f"roi_drop={env.payload['roi_drop_pct']:.1%}"
    )
    return summary, env.model_dump(mode="json")


@tool(response_format="content_and_artifact")
def query_user_cohort_retention(dt: str) -> tuple[str, dict[str, Any]]:
    """查询新老客转化率与留存分群表现。"""
    env = warehouse.query_cohort_retention(dt)
    summary = (
        f"[step4_cohort_retention] new_user_cvr={env.payload['new_user_cvr_change']:.1%}, "
        f"returning_cvr={env.payload['returning_user_cvr_change']:.1%}"
    )
    return summary, env.model_dump(mode="json")


TOOLS_BY_NAME = {
    t.name: t
    for t in [
        query_topline_gmv,
        query_channel_attribution,
        query_campaign_breakdown,
        query_user_cohort_retention,
    ]
}


# ==============================================================================
# 4. 断言校验引擎（L1 Schema + L2 数据质量 + L3 跨步守恒对账）
# ==============================================================================
class DataQualityPolicy(BaseModel):
    """可配置的断言阈值策略（生产中可按业务域/表级从配置中心下发）。"""

    max_delay_minutes_hard: int = 30
    max_delay_minutes_warn: int = 10
    min_completeness_hard: float = 0.85
    min_completeness_warn: float = 0.95
    max_null_rate_hard: float = 0.10
    max_cross_step_gmv_diff_hard: float = 0.10  # 跨步总分对账误差上限 10%
    max_cross_step_gmv_diff_warn: float = 0.05  # 跨步总分对账警告阈值 5%


def evaluate_tool_envelope(
    envelope: ToolResponseEnvelope,
    collected_metrics: dict[str, dict[str, Any]],
    policy: DataQualityPolicy,
    fallback_retry_count: int,
    max_fallback_retries: int = 1,
) -> tuple[GateDecision, list[AssertionFailure]]:
    """确定性数据质量断言引擎：不依赖任何 LLM，纯代码硬校验。"""
    failures: list[AssertionFailure] = []
    meta = envelope.meta
    payload = envelope.payload

    # --- L1: Schema 与基础数值合法性断言 ---
    if not payload:
        failures.append(
            AssertionFailure(
                level="L1_SCHEMA",
                rule_id="non_empty_payload",
                severity="CRITICAL",
                message="工具返回业务数据为空",
                observed=payload,
                threshold="non-empty dict",
            )
        )

    if envelope.step_name == "step2_channel_attribution":
        channels = payload.get("channels", [])
        if not channels:
            failures.append(
                AssertionFailure(
                    level="L1_SCHEMA",
                    rule_id="channels_non_empty",
                    severity="CRITICAL",
                    message="渠道明细列表为空",
                    observed=0,
                    threshold=">= 1",
                )
            )
        for ch in channels:
            pv, uv, orders, gmv = ch.get("pv", -1), ch.get("uv", -1), ch.get("orders", -1), ch.get("gmv", -1)
            if any(math.isnan(v) or v < 0 for v in (pv, uv, orders, gmv)):
                failures.append(
                    AssertionFailure(
                        level="L1_SCHEMA",
                        rule_id="non_negative_metrics",
                        severity="CRITICAL",
                        message=f"渠道 {ch.get('channel')} 出现负数或 NaN 指标",
                        observed=ch,
                        threshold=">= 0",
                    )
                )
            # 漏斗单调性守恒：orders <= uv <= pv
            if not (orders <= uv <= pv):
                failures.append(
                    AssertionFailure(
                        level="L3_CROSS_STEP",
                        rule_id="funnel_monotonicity",
                        severity="CRITICAL",
                        message=f"渠道 {ch.get('channel')} 违反漏斗单调性 (orders <= uv <= pv)",
                        observed={"pv": pv, "uv": uv, "orders": orders},
                        threshold="orders <= uv <= pv",
                    )
                )

    # --- L2: 上游新鲜度 & 完整性断言（埋点延迟克星） ---
    if meta.etl_status in (EtlStatus.DELAYED, EtlStatus.FAILED):
        sev: Literal["FALLBACK", "CRITICAL"] = (
            "FALLBACK"
            if (meta.fallback_available and fallback_retry_count < max_fallback_retries)
            else "CRITICAL"
        )
        failures.append(
            AssertionFailure(
                level="L2_QUALITY",
                rule_id="etl_status_ready",
                severity=sev,
                message=f"上游表 {meta.source_table} ETL 状态异常 ({meta.etl_status.value})",
                observed=meta.etl_status.value,
                threshold=EtlStatus.READY.value,
            )
        )

    if meta.delay_minutes > policy.max_delay_minutes_hard:
        sev = (
            "FALLBACK"
            if (meta.fallback_available and fallback_retry_count < max_fallback_retries)
            else "CRITICAL"
        )
        failures.append(
            AssertionFailure(
                level="L2_QUALITY",
                rule_id="max_tracking_delay",
                severity=sev,
                message=f"上游埋点延迟 {meta.delay_minutes} 分钟，超出硬熔断阈值",
                observed=f"{meta.delay_minutes}m",
                threshold=f"<= {policy.max_delay_minutes_hard}m",
            )
        )
    elif meta.delay_minutes > policy.max_delay_minutes_warn:
        failures.append(
            AssertionFailure(
                level="L2_QUALITY",
                rule_id="warn_tracking_delay",
                severity="WARN",
                message=f"上游埋点轻微延迟 {meta.delay_minutes} 分钟",
                observed=f"{meta.delay_minutes}m",
                threshold=f"<= {policy.max_delay_minutes_warn}m",
            )
        )

    comp = meta.completeness_ratio
    if comp < policy.min_completeness_hard:
        sev = (
            "FALLBACK"
            if (meta.fallback_available and fallback_retry_count < max_fallback_retries)
            else "CRITICAL"
        )
        failures.append(
            AssertionFailure(
                level="L2_QUALITY",
                rule_id="partition_completeness_hard",
                severity=sev,
                message=(
                    f"分区完整率仅 {comp:.1%} "
                    f"({meta.actual_partitions}/{meta.expected_partitions} 小时分区)"
                ),
                observed=f"{comp:.1%}",
                threshold=f">= {policy.min_completeness_hard:.0%}",
            )
        )
    elif comp < policy.min_completeness_warn:
        failures.append(
            AssertionFailure(
                level="L2_QUALITY",
                rule_id="partition_completeness_warn",
                severity="WARN",
                message=(
                    f"分区轻度缺失：完整率 {comp:.1%} "
                    f"({meta.actual_partitions}/{meta.expected_partitions} 小时分区)"
                ),
                observed=f"{comp:.1%}",
                threshold=f">= {policy.min_completeness_warn:.0%}",
            )
        )

    if meta.null_rate_key_dim > policy.max_null_rate_hard:
        failures.append(
            AssertionFailure(
                level="L2_QUALITY",
                rule_id="key_dim_null_rate",
                severity="CRITICAL",
                message=f"核心归因维度空值率飙升至 {meta.null_rate_key_dim:.1%}",
                observed=f"{meta.null_rate_key_dim:.1%}",
                threshold=f"<= {policy.max_null_rate_hard:.0%}",
            )
        )

    # --- L3: 跨步骤业务守恒对账（Cross-Step Reconciliation） ---
    if (
        envelope.step_name == "step2_channel_attribution"
        and "step1_topline_gmv" in collected_metrics
    ):
        topline_gmv = collected_metrics["step1_topline_gmv"]["total_gmv"]
        channel_sum_gmv = sum(c["gmv"] for c in payload.get("channels", []))
        diff_ratio = abs(channel_sum_gmv - topline_gmv) / max(topline_gmv, 1e-9)

        if diff_ratio > policy.max_cross_step_gmv_diff_hard:
            sev = (
                "FALLBACK"
                if (meta.fallback_available and fallback_retry_count < max_fallback_retries)
                else "CRITICAL"
            )
            failures.append(
                AssertionFailure(
                    level="L3_CROSS_STEP",
                    rule_id="topline_vs_channel_gmv_reconciliation",
                    severity=sev,
                    message=(
                        f"跨步总分对账失败！Step2 各渠道 GMV 之和 ({channel_sum_gmv:,.0f}) "
                        f"与 Step1 大盘 GMV ({topline_gmv:,.0f}) 偏差达 {diff_ratio:.1%}"
                    ),
                    observed=f"{diff_ratio:.1%}",
                    threshold=f"<= {policy.max_cross_step_gmv_diff_hard:.0%}",
                )
            )
        elif diff_ratio > policy.max_cross_step_gmv_diff_warn:
            failures.append(
                AssertionFailure(
                    level="L3_CROSS_STEP",
                    rule_id="topline_vs_channel_gmv_reconciliation_warn",
                    severity="WARN",
                    message=(
                        f"跨步总分存在轻度偏差 ({diff_ratio:.1%})："
                        f"渠道汇总 {channel_sum_gmv:,.0f} vs 大盘 {topline_gmv:,.0f}"
                    ),
                    observed=f"{diff_ratio:.1%}",
                    threshold=f"<= {policy.max_cross_step_gmv_diff_warn:.0%}",
                )
            )

    # --- 综合熔断决策（按最严重等级聚合） ---
    severities = {f.severity for f in failures}
    if "CRITICAL" in severities:
        return GateDecision.HARD_TRIP, failures
    if "FALLBACK" in severities:
        return GateDecision.RETRY_FALLBACK, failures
    if "WARN" in severities:
        return GateDecision.WARN_DEGRADE, failures
    return GateDecision.PASS, []


# ==============================================================================
# 5. LangGraph 状态机定义（Planner -> ToolExecutor -> DataQualityGate -> Route）
# ==============================================================================
ANALYSIS_PLAN = [
    ("query_topline_gmv", "step1_topline_gmv"),
    ("query_channel_attribution", "step2_channel_attribution"),
    ("query_campaign_breakdown", "step3_campaign_breakdown"),
    ("query_user_cohort_retention", "step4_cohort_retention"),
]


class AnalysisAgentState(TypedDict):
    dt: str
    user_query: str
    messages: Annotated[list[BaseMessage], operator.add]
    current_step_idx: int
    # 已通过校验的中间指标（供后续 L3 跨步对账与最终报告使用）
    collected_metrics: dict[str, dict[str, Any]]
    # 最近一次工具调用返回的完整信封
    last_envelope: dict[str, Any] | None
    # 熔断与降级状态控制
    use_offline_fallback: bool
    fallback_retry_count: int
    circuit_broken: bool
    gate_decision: str
    warnings: Annotated[list[str], operator.add]
    audit_trail: Annotated[list[dict[str, Any]], operator.add]
    # 最终输出与可观测计数器
    llm_synthesis_called: bool
    final_report: str


POLICY = DataQualityPolicy()


def planner_node(state: AnalysisAgentState) -> Command[Literal["tool_executor", "synthesis_report"]]:
    """
    模拟 Agent 决策节点（生产中替换为绑定 tools 的 LLM 节点）。
    负责按归因分析计划依次发出 tool_call，或全部工具完成后转入总结节点。
    """
    # 双重防线：如果状态已被标记熔断，绝对不允许继续规划工具调用
    if state.get("circuit_broken"):
        raise RuntimeError("Invariant violated: planner_node invoked after circuit_broken=True")

    idx = state["current_step_idx"]
    if idx >= len(ANALYSIS_PLAN):
        return Command(goto="synthesis_report")

    tool_name, step_name = ANALYSIS_PLAN[idx]
    args: dict[str, Any] = {"dt": state["dt"]}
    if tool_name == "query_channel_attribution" and state.get("use_offline_fallback"):
        args["use_offline_fallback"] = True

    ai_msg = AIMessage(
        content=f"执行第 {idx + 1} 步归因查询：{tool_name}({args})",
        tool_calls=[
            {
                "id": f"call_{step_name}_{state.get('fallback_retry_count', 0)}",
                "name": tool_name,
                "args": args,
            }
        ],
    )
    return Command(
        update={"messages": [ai_msg]},
        goto="tool_executor",
    )


def tool_executor_node(state: AnalysisAgentState) -> dict[str, Any]:
    """
    工具执行节点：执行 LangChain @tool，将 content 写入 ToolMessage，
    将完整 artifact（含数据质量元数据）存入 State 供 Gate 节点硬校验。
    """
    last_ai = state["messages"][-1]
    assert isinstance(last_ai, AIMessage) and last_ai.tool_calls
    tc = last_ai.tool_calls[0]
    tool_fn = TOOLS_BY_NAME[tc["name"]]

    # 调用 LangChain tool（返回 ToolMessage，包含 content 与 artifact）
    tool_msg: ToolMessage = tool_fn.invoke(tc)
    return {
        "messages": [tool_msg],
        "last_envelope": tool_msg.artifact,
    }


def data_quality_gate_node(
    state: AnalysisAgentState,
) -> Command[Literal["planner", "circuit_breaker_abort"]]:
    """
    核心护栏：确定性数据质量校验与熔断路由节点（0 LLM 参与）。
    通过 LangGraph Command 实现物理级路由控制：
      - HARD_TRIP      -> 直接跳到 circuit_breaker_abort，彻底切断 LLM 推理路径；
      - RETRY_FALLBACK -> 不推进步骤索引，开启 offline_fallback 标志，退回 planner 重查；
      - WARN_DEGRADE   -> 记录硬警告，保存指标并推进到下一步；
      - PASS           -> 保存指标并推进到下一步。
    """
    raw_env = state["last_envelope"]
    assert raw_env is not None
    envelope = ToolResponseEnvelope.model_validate(raw_env)

    decision, failures = evaluate_tool_envelope(
        envelope=envelope,
        collected_metrics=state["collected_metrics"],
        policy=POLICY,
        fallback_retry_count=state["fallback_retry_count"],
    )

    audit_entry = {
        "step_idx": state["current_step_idx"] + 1,
        "step_name": envelope.step_name,
        "source_table": envelope.meta.source_table,
        "completeness": envelope.meta.completeness_ratio,
        "delay_minutes": envelope.meta.delay_minutes,
        "decision": decision.value,
        "failures": [f.model_dump() for f in failures],
    }

    # 1) 硬熔断：物理切断！残缺数据不入 collected_metrics，不回流给 LLM 总结
    if decision == GateDecision.HARD_TRIP:
        return Command(
            update={
                "circuit_broken": True,
                "gate_decision": decision.value,
                "audit_trail": [audit_entry],
            },
            goto="circuit_breaker_abort",
        )

    # 2) 自动降级重试：实时表延迟 -> 自动切离线表重查本步
    if decision == GateDecision.RETRY_FALLBACK:
        warn_msg = (
            f"[自动降级] 步骤 {envelope.step_name} 实时表 `{envelope.meta.source_table}` "
            f"存在延迟/缺失（延迟 {envelope.meta.delay_minutes}m，完整率 {envelope.meta.completeness_ratio:.1%}），"
            f"系统已自动切换至已就绪的 T-1 离线校准表重查。"
        )
        return Command(
            update={
                "use_offline_fallback": True,
                "fallback_retry_count": state["fallback_retry_count"] + 1,
                "gate_decision": decision.value,
                "warnings": [warn_msg],
                "audit_trail": [audit_entry],
            },
            goto="planner",  # current_step_idx 保持不变，重查当前步
        )

    # 3) PASS 或 WARN_DEGRADE：接收数据并推进到下一步
    updated_metrics = dict(state["collected_metrics"])
    updated_metrics[envelope.step_name] = envelope.payload

    new_warnings = [
        f"[数据质量提示/{f.rule_id}] {f.message}（观测值={f.observed}, 阈值={f.threshold}）"
        for f in failures
        if f.severity == "WARN"
    ]

    return Command(
        update={
            "collected_metrics": updated_metrics,
            "current_step_idx": state["current_step_idx"] + 1,
            "use_offline_fallback": False,  # 重置单步降级开关
            "gate_decision": decision.value,
            "warnings": new_warnings,
            "audit_trail": [audit_entry],
        },
        goto="planner",
    )


def circuit_breaker_abort_node(state: AnalysisAgentState) -> dict[str, Any]:
    """
    确定性熔断终止节点（纯模板生成，不调用 LLM 防止二次编造）：
    向用户与监控系统输出结构化故障报告，精准定位哪一步、哪条断言失败。
    """
    last_audit = state["audit_trail"][-1]
    lines = [
        "🛑 【分析已硬熔断 | 数据质量断言未通过】",
        f"- 中断位置：第 {last_audit['step_idx']} 步 `{last_audit['step_name']}`",
        f"- 上游数据表：`{last_audit['source_table']}`"
        f"（分区完整率={last_audit['completeness']:.1%}，埋点延迟={last_audit['delay_minutes']} 分钟）",
        "- 触发熔断的断言失败项：",
    ]
    for f in last_audit["failures"]:
        lines.append(
            f"  * [{f['level']}/{f['rule_id']}] {f['message']} "
            f"(观测值={f['observed']}, 阈值={f['threshold']})"
        )
    lines.extend(
        [
            "- 安全处置：已物理终止后续步骤查询与 LLM 归因总结，避免基于残缺数据产出错误结论。",
            "- 建议动作：等待上游埋点补齐或联系数据值班（已自动附带 Trace 审计日志）。",
        ]
    )
    report = "\n".join(lines)
    return {
        "final_report": report,
        "messages": [AIMessage(content=report)],
    }


def synthesis_report_node(state: AnalysisAgentState) -> dict[str, Any]:
    """
    最终归因总结节点（生产中由 LLM 基于 collected_metrics 生成报告）。
    关键设计：所有 WARN_DEGRADE / 自动降级横幅均由编排层「代码硬注入」到报告顶部，
    不依赖 LLM 自觉声明免责信息。
    """
    metrics = state["collected_metrics"]
    top = metrics["step1_topline_gmv"]
    channels = metrics["step2_channel_attribution"]["channels"]
    camp = metrics["step3_campaign_breakdown"]
    cohort = metrics["step4_cohort_retention"]

    header_blocks: list[str] = []
    if state["warnings"]:
        header_blocks.append("⚠️ 【系统硬注入 · 数据质量与降级说明】")
        for w in state["warnings"]:
            header_blocks.append(f"  - {w}")
        header_blocks.append("-" * 60)

    body = [
        f"✅ 【归因分析报告 | 日期: {state['dt']}】",
        f"1. 大盘概览：总 GMV {top['total_gmv']:,.0f}（环比 {top['gmv_dod_change']:.1%}），订单数 {top['total_orders']}。",
        f"2. 渠道贡献：共校验通过 {len(channels)} 个渠道，明细 GMV 汇总 {sum(c['gmv'] for c in channels):,.0f}（与大盘对账通过）。",
        f"3. 活动归因：主跌活动 `{camp['top_drop_campaign']}` ROI 下降 {camp['roi_drop_pct']:.1%}。",
        f"4. 人群归因：新客转化率变动 {cohort['new_user_cvr_change']:.1%}，老客变动 {cohort['returning_user_cvr_change']:.1%}。",
    ]
    report = "\n".join(header_blocks + body)
    return {
        "llm_synthesis_called": True,
        "final_report": report,
        "messages": [AIMessage(content=report)],
    }


def build_data_analysis_graph():
    builder = StateGraph(AnalysisAgentState)
    builder.add_node("planner", planner_node)
    builder.add_node("tool_executor", tool_executor_node)
    builder.add_node("data_quality_gate", data_quality_gate_node)
    builder.add_node("circuit_breaker_abort", circuit_breaker_abort_node)
    builder.add_node("synthesis_report", synthesis_report_node)

    builder.add_edge(START, "planner")
    builder.add_edge("tool_executor", "data_quality_gate")
    builder.add_edge("circuit_breaker_abort", END)
    builder.add_edge("synthesis_report", END)

    return builder.compile(checkpointer=InMemorySaver())


# ==============================================================================
# 6. 运行 4 大生产场景并执行自动化断言验证
# ==============================================================================
def run_scenario(graph, scenario_name: str, thread_id: str) -> dict[str, Any]:
    warehouse.reset(scenario_name)
    initial_state: AnalysisAgentState = {
        "dt": "2026-11-25",
        "user_query": "帮我归因分析昨天大盘 GMV 下跌 18% 的核心原因",
        "messages": [HumanMessage(content="帮我归因分析昨天大盘 GMV 下跌 18% 的核心原因")],
        "current_step_idx": 0,
        "collected_metrics": {},
        "last_envelope": None,
        "use_offline_fallback": False,
        "fallback_retry_count": 0,
        "circuit_broken": False,
        "gate_decision": "",
        "warnings": [],
        "audit_trail": [],
        "llm_synthesis_called": False,
        "final_report": "",
    }
    print("\n" + "=" * 76)
    print(f"🚀 运行场景: {scenario_name}")
    print("=" * 76)
    result = graph.invoke(initial_state, config={"configurable": {"thread_id": thread_id}})
    print(f"📞 实际执行的工具调用序列 ({len(warehouse.call_log)} 次): {warehouse.call_log}")
    print(f"🧾 Gate 审计轨迹: {json.dumps([{k: v for k, v in a.items() if k != 'failures'} for a in result['audit_trail']], ensure_ascii=False)}")
    print("\n📄 最终输出：")
    print(result["final_report"])
    return result


def main() -> None:
    graph = build_data_analysis_graph()

    # 场景 A：全链路健康
    res_a = run_scenario(graph, "healthy", "thread-healthy")
    assert res_a["circuit_broken"] is False
    assert res_a["llm_synthesis_called"] is True
    assert len(warehouse.call_log) == 4
    assert len(res_a["warnings"]) == 0

    # 场景 B：第 2 步埋点延迟 75m + 50% 完整率 + 跨步对账偏差 48% -> 硬熔断
    res_b = run_scenario(graph, "hard_trip_delay", "thread-hard-trip")
    assert res_b["circuit_broken"] is True
    assert res_b["gate_decision"] == GateDecision.HARD_TRIP.value
    # 关键验证：Step 3 和 Step 4 绝对没有执行，LLM 总结节点绝对没有被调用！
    assert res_b["llm_synthesis_called"] is False
    assert len(warehouse.call_log) == 2
    assert "step2_channel_attribution" not in res_b["collected_metrics"]
    b_rule_ids = {f["rule_id"] for f in res_b["audit_trail"][-1]["failures"]}
    assert {
        "etl_status_ready",
        "max_tracking_delay",
        "partition_completeness_hard",
        "key_dim_null_rate",
        "topline_vs_channel_gmv_reconciliation",
    }.issubset(b_rule_ids)

    # 场景 C：第 2 步实时表延迟，但支持自动降级到离线校准表 -> 自动重试并完成归因
    res_c = run_scenario(graph, "fallback_to_offline", "thread-fallback")
    assert res_c["circuit_broken"] is False
    assert res_c["llm_synthesis_called"] is True
    assert res_c["fallback_retry_count"] == 1
    # Step1 + Step2(realtime失败) + Step2(offline降级成功) + Step3 + Step4 = 5 次调用
    assert len(warehouse.call_log) == 5
    assert "系统硬注入 · 数据质量与降级说明" in res_c["final_report"]

    # 场景 D：第 2 步轻度缺失（完整率 91.7%）-> 软降级继续分析并硬注入警示
    res_d = run_scenario(graph, "warn_degrade", "thread-warn")
    assert res_d["circuit_broken"] is False
    assert res_d["llm_synthesis_called"] is True
    assert len(warehouse.call_log) == 4
    assert len(res_d["warnings"]) >= 2
    assert "系统硬注入 · 数据质量与降级说明" in res_d["final_report"]

    print("\n" + "=" * 76)
    print("🎉 全部 4 个生产场景的断言验证通过（PASS / HARD_TRIP / RETRY_FALLBACK / WARN_DEGRADE）！")
    print("=" * 76)


if __name__ == "__main__":
    main()
