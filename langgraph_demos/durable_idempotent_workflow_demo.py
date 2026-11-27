"""
企业级多 Agent 工作流：断点恢复 + 外部副作用幂等 + 状态版本防并发冲突 Demo
========================================================================
无需外部 LLM API Key，直接运行即可完整复现以下生产级故障与防御机制：

1. LangGraph Checkpointer + interrupt() / Command(resume=...)：
   - 保留完整多 Agent 上下文状态，支持人工审批挂起与恢复。
2. LangGraph @task（Durable Execution）：
   - 节点因 interrupt() 挂起恢复后会从节点开头重跑；用 @task 包裹节点内已完成
     的子步骤，恢复时直接命中 Checkpoint 缓存，不重复执行。
3. 确定性幂等键（Deterministic Idempotency Key）+ 外部写工具幂等表：
   - 模拟生产最致命的「双写窗口故障」：外部写工具已成功落库，但在返回给编排框架
     前网络超时断连，导致 Checkpoint 未标记该节点完成。
   - 重连恢复后，节点必然重跑；借助基于 (thread_id, step, business_id) 生成的
     确定性幂等键，外部写工具识别重放并返回原结果，保证副作用严格 Exactly-Once。
4. 乐观锁（checkpoint_id / state_version CAS）+ thread_id 互斥锁：
   - 模拟高并发场景下“人工审批回调重发”与“超时重连”同时恢复同一个 thread_id，
     拦截过期/重复的恢复请求，防止状态分叉与脏写。

运行方式：
    python3 langgraph_demos/durable_idempotent_workflow_demo.py
"""

from __future__ import annotations

import hashlib
import operator
import threading
import time
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.func import task
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt


# ==============================================================================
# 1. 模拟外部写系统（带幂等表，生产中对应下游微服务/数据库唯一约束表）
# ==============================================================================
class ExternalOrderSystem:
    """模拟外部订单/支付写服务，内置幂等记录表与可控的「落库后超时」故障注入。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 真实业务表：记录所有实际产生的副作用（用于最终断言：严格只有 1 条）
        self.orders_table: list[dict[str, Any]] = []
        # 幂等表：idempotency_key -> response（生产中对应 DB UNIQUE KEY / Redis）
        self.idempotency_store: dict[str, dict[str, Any]] = {}
        # 故障注入：控制第 1 次调用在“写库成功后、返回响应前”抛超时
        self.fail_after_commit_once: bool = True
        self.api_call_attempts: int = 0

    def create_purchase_order(
        self,
        *,
        idempotency_key: str,
        business_id: str,
        amount: float,
        approver: str,
    ) -> dict[str, Any]:
        with self._lock:
            self.api_call_attempts += 1
            attempt = self.api_call_attempts

            # 1) 幂等检查：若已执行过，直接返回历史结果，绝不重复写入
            if idempotency_key in self.idempotency_store:
                cached = self.idempotency_store[idempotency_key]
                print(
                    f"  [ExternalAPI] 第 {attempt} 次调用命中幂等键 "
                    f"{idempotency_key[:12]}... -> 跳过写库，直接返回原订单 {cached['order_id']}"
                )
                return cached

            # 2) 执行真实外部副作用（写库）
            order_id = f"PO-{len(self.orders_table) + 1:04d}"
            record = {
                "order_id": order_id,
                "business_id": business_id,
                "amount": amount,
                "approver": approver,
                "idempotency_key": idempotency_key,
            }
            self.orders_table.append(record)
            self.idempotency_store[idempotency_key] = record
            print(
                f"  [ExternalAPI] 第 {attempt} 次调用真实写库成功 -> {order_id} "
                f"(当前订单表总数: {len(self.orders_table)})"
            )

            # 3) 注入「双写窗口故障」：外部已提交，但网络超时未返回给 LangGraph
            if self.fail_after_commit_once:
                self.fail_after_commit_once = False
                print(
                    "  [ExternalAPI] ⚠️ 模拟网络超时！外部写库已提交，"
                    "但响应丢失（LangGraph Checkpoint 尚未记录本节点完成）"
                )
                raise TimeoutError("Upstream gateway timeout after DB commit")

            return record


# 全局模拟外部系统与风控计数器
external_system = ExternalOrderSystem()
risk_check_real_executions = 0


def make_idempotency_key(thread_id: str, step: str, business_id: str) -> str:
    """生成确定性幂等键：严禁使用 uuid4() 或当前时间戳！"""
    raw = f"{thread_id}:{step}:{business_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ==============================================================================
# 2. 定义多 Agent 共享状态（带 Reducer 与版本号）
# ==============================================================================
class WorkflowState(TypedDict):
    thread_id: str
    business_id: str
    request_text: str
    amount: float
    # 使用 Annotated + operator.add 作为 Reducer，确保多步上下文日志只增不丢
    audit_log: Annotated[list[str], operator.add]
    risk_score: int
    approval_status: str
    approver: str
    external_order_id: str
    # 业务状态版本号：每次节点推进递增，用于乐观锁校验
    state_version: int


# ==============================================================================
# 3. LangGraph @task：保护节点内“interrupt 之前”的子任务不被重放
# ==============================================================================
@task
def run_risk_assessment_task(business_id: str, amount: float) -> dict[str, Any]:
    """
    使用 @task 包装的风控子任务。
    当所属节点因 interrupt() 挂起、后续 resume 从头重跑该节点时，
    LangGraph 会直接从 Checkpoint 返回此 task 的缓存结果，而不会再次执行函数体。
    """
    global risk_check_real_executions
    risk_check_real_executions += 1
    print(
        f"  [@task risk_assessment] 实际执行风控评估 "
        f"(累计真实执行次数: {risk_check_real_executions})"
    )
    score = 85 if amount > 10000 else 20
    return {"risk_score": score, "need_human_approval": score >= 50}


# ==============================================================================
# 4. 多 Agent 串行节点定义
# ==============================================================================
def agent1_planner(state: WorkflowState) -> dict[str, Any]:
    """Agent 1：需求解析与方案规划"""
    print(f"\n[Agent 1 - Planner] 解析需求: {state['request_text']}")
    return {
        "audit_log": [f"Agent1: 解析完成，business_id={state['business_id']}, amount={state['amount']}"],
        "state_version": state.get("state_version", 0) + 1,
    }


def agent2_risk_and_approval(state: WorkflowState) -> dict[str, Any]:
    """
    Agent 2：风控评估 + 人工审批挂起
    注意：interrupt() 恢复时会重新进入本函数开头！
    - 风控评估因为包在 @task 里，恢复时不会重复执行；
    - 审批通过后才流转到 Agent 3，绝不把外部写操作和 interrupt() 混在同一个无保护块里。
    """
    print("\n[Agent 2 - Risk & Approval] 进入节点...")

    # 子步骤 2a：受 @task 保护，resume 时直接读缓存
    risk_result = run_risk_assessment_task(
        state["business_id"], state["amount"]
    ).result()

    if risk_result["need_human_approval"]:
        print("  [Agent 2] 触发高金额风控，调用 interrupt() 挂起等待人工审批...")
        # 子步骤 2b：挂起等待外部通过 Command(resume=...) 注入审批结果
        human_decision = interrupt(
            {
                "reason": "高金额采购需要人工审批",
                "business_id": state["business_id"],
                "amount": state["amount"],
                "risk_score": risk_result["risk_score"],
            }
        )
        print(f"  [Agent 2] 收到人工审批恢复指令: {human_decision}")
        approved = human_decision.get("approved", False)
        approver = human_decision.get("approver", "unknown")
    else:
        approved = True
        approver = "auto-system"

    status = "APPROVED" if approved else "REJECTED"
    return {
        "risk_score": risk_result["risk_score"],
        "approval_status": status,
        "approver": approver,
        "audit_log": [f"Agent2: 风控分={risk_result['risk_score']}, 审批={status}({approver})"],
        "state_version": state["state_version"] + 1,
    }


def route_after_approval(state: WorkflowState) -> str:
    return "agent3_executor" if state["approval_status"] == "APPROVED" else END


def agent3_external_executor(state: WorkflowState) -> dict[str, Any]:
    """
    Agent 3：调用外部写工具（带确定性幂等键）
    即使上次调用在“外部落库后、Checkpoint 保存前”超时崩溃，
    重跑本节点时生成的 idempotency_key 完全一致，确保外部副作用不重复。
    """
    print("\n[Agent 3 - External Executor] 准备调用外部写工具创建采购单...")
    idem_key = make_idempotency_key(
        thread_id=state["thread_id"],
        step="agent3_create_purchase_order",
        business_id=state["business_id"],
    )

    order = external_system.create_purchase_order(
        idempotency_key=idem_key,
        business_id=state["business_id"],
        amount=state["amount"],
        approver=state["approver"],
    )

    return {
        "external_order_id": order["order_id"],
        "audit_log": [
            f"Agent3: 外部写工具完成 order_id={order['order_id']}, idem_key={idem_key[:12]}..."
        ],
        "state_version": state["state_version"] + 1,
    }


# ==============================================================================
# 5. 构建编译工作流图
# ==============================================================================
def build_workflow():
    builder = StateGraph(WorkflowState)
    builder.add_node("agent1_planner", agent1_planner)
    builder.add_node("agent2_risk_and_approval", agent2_risk_and_approval)
    builder.add_node("agent3_executor", agent3_external_executor)

    builder.add_edge(START, "agent1_planner")
    builder.add_edge("agent1_planner", "agent2_risk_and_approval")
    builder.add_conditional_edges(
        "agent2_risk_and_approval",
        route_after_approval,
        {"agent3_executor": "agent3_executor", END: END},
    )
    builder.add_edge("agent3_executor", END)

    # 生产环境替换为 PostgresSaver（底层基于 PostgreSQL 持久化 Checkpoint）
    checkpointer = InMemorySaver()
    return builder.compile(checkpointer=checkpointer)


# ==============================================================================
# 6. 生产级恢复网关：乐观锁（checkpoint_id CAS）+ 线程级互斥锁
# ==============================================================================
class OptimisticLockError(RuntimeError):
    """当并发恢复携带的 checkpoint_id / state_version 已过期时抛出。"""


class SafeResumeGateway:
    """
    生产环境中不要把 graph.invoke() 直接裸露给审批回调或重试队列！
    必须通过网关层做两件事：
    1. 按 thread_id 加互斥锁（生产用 Redis Redlock / DB SELECT FOR UPDATE）
    2. 校验 expected_checkpoint_id（乐观锁 CAS），拦截重复回调或并发分叉恢复
    """

    def __init__(self, graph) -> None:
        self.graph = graph
        self._thread_locks: dict[str, threading.Lock] = {}
        self._meta_lock = threading.Lock()

    def _get_lock(self, thread_id: str) -> threading.Lock:
        with self._meta_lock:
            if thread_id not in self._thread_locks:
                self._thread_locks[thread_id] = threading.Lock()
            return self._thread_locks[thread_id]

    def resume_with_cas(
        self,
        *,
        thread_id: str,
        expected_checkpoint_id: str,
        payload: Any,
        caller: str,
    ) -> dict[str, Any]:
        lock = self._get_lock(thread_id)
        with lock:
            config = {"configurable": {"thread_id": thread_id}}
            snapshot = self.graph.get_state(config)
            current_ckpt_id = snapshot.config["configurable"].get("checkpoint_id")

            if current_ckpt_id != expected_checkpoint_id:
                raise OptimisticLockError(
                    f"[{caller}] 拒绝恢复！期望 checkpoint={expected_checkpoint_id}, "
                    f"但当前最新 checkpoint={current_ckpt_id}（已被其他请求推进）"
                )

            print(
                f"\n[Gateway] [{caller}] CAS 校验通过 "
                f"(checkpoint={current_ckpt_id[:12]}...)，开始恢复执行..."
            )
            return self.graph.invoke(payload, config=config)


# ==============================================================================
# 7. 完整演练主流程
# ==============================================================================
def main() -> None:
    graph = build_workflow()
    gateway = SafeResumeGateway(graph)
    thread_id = "workflow-thread-20261126-001"
    config = {"configurable": {"thread_id": thread_id}}

    print("=" * 72)
    print("阶段 1：启动多 Agent 工作流（将在 Agent 2 触发人工审批挂起）")
    print("=" * 72)
    graph.invoke(
        {
            "thread_id": thread_id,
            "business_id": "REQ-9981",
            "request_text": "采购 2 台 GPU 服务器",
            "amount": 50000.0,
            "audit_log": [],
            "risk_score": 0,
            "approval_status": "PENDING",
            "approver": "",
            "external_order_id": "",
            "state_version": 0,
        },
        config=config,
    )

    paused_state = graph.get_state(config)
    paused_ckpt_id = paused_state.config["configurable"]["checkpoint_id"]
    print(f"\n>>> 工作流已挂起！当前等待节点: {paused_state.next}")
    print(f">>> 当前 Checkpoint ID: {paused_ckpt_id}")
    print(f">>> 当前 state_version: {paused_state.values['state_version']}")

    print("\n" + "=" * 72)
    print("阶段 2：审批通过恢复 -> Agent 2 重跑(@task命中缓存) -> Agent 3 写库后超时！")
    print("=" * 72)
    try:
        gateway.resume_with_cas(
            thread_id=thread_id,
            expected_checkpoint_id=paused_ckpt_id,
            payload=Command(resume={"approved": True, "approver": "VP-Zhang"}),
            caller="ApprovalCallback-1",
        )
    except TimeoutError as e:
        print(f"\n>>> 捕获预期超时异常: {e}")

    # 此时查看图状态：Agent 2 已落盘，图停在等待重跑 Agent 3
    after_timeout_state = graph.get_state(config)
    after_timeout_ckpt_id = after_timeout_state.config["configurable"]["checkpoint_id"]
    print(f">>> 超时后图停留在节点: {after_timeout_state.next}")
    print(f">>> 超时后最新 Checkpoint ID: {after_timeout_ckpt_id}")
    print(f">>> 此时外部订单表已有记录数: {len(external_system.orders_table)}")

    print("\n" + "=" * 72)
    print("阶段 3：模拟并发冲突 —— 过期审批回调重发（携带旧 checkpoint_id）")
    print("=" * 72)
    try:
        gateway.resume_with_cas(
            thread_id=thread_id,
            expected_checkpoint_id=paused_ckpt_id,  # 故意传旧的 checkpoint_id
            payload=Command(resume={"approved": True, "approver": "VP-Zhang"}),
            caller="DuplicateCallback-2",
        )
    except OptimisticLockError as e:
        print(f">>> 乐观锁成功拦截脏恢复: {e}")

    print("\n" + "=" * 72)
    print("阶段 4：超时重连恢复（传入 None 从 Checkpoint 断点续跑 Agent 3）")
    print("=" * 72)
    # LangGraph 断点续跑：向 invoke 传入 None 即可从最后一个未完成节点继续执行
    final_result = gateway.resume_with_cas(
        thread_id=thread_id,
        expected_checkpoint_id=after_timeout_ckpt_id,
        payload=None,
        caller="TimeoutReconnectWorker",
    )

    print("\n" + "=" * 72)
    print("阶段 5：最终一致性验收断言")
    print("=" * 72)
    assert risk_check_real_executions == 1, "风控 @task 不应重复执行！"
    assert len(external_system.orders_table) == 1, "外部写副作用必须严格为 1 条！"
    assert external_system.api_call_attempts == 2, "外部 API 应被调用 2 次（第 2 次走幂等命中）"
    assert final_result["external_order_id"] == "PO-0001"
    assert len(final_result["audit_log"]) == 3, "三步 Agent 上下文日志必须完整无丢失！"
    assert final_result["state_version"] == 3

    print("✅ 所有生产级一致性断言全部通过！")
    print(f"  - 风控 @task 实际执行次数 : {risk_check_real_executions} 次（节点重跑 2 次，第 2 次命中缓存）")
    print(f"  - 外部写 API 调用次数     : {external_system.api_call_attempts} 次（第 1 次写库后超时，第 2 次命中幂等键）")
    print(f"  - 外部真实订单表记录数    : {len(external_system.orders_table)} 条（零重复副作用）")
    print(f"  - 最终状态版本号          : v{final_result['state_version']}")
    print("  - 完整上下文审计日志      :")
    for line in final_result["audit_log"]:
        print(f"      * {line}")


if __name__ == "__main__":
    main()
