# 从百兆静态 Demo 到千万级活数据：企业级 RAG 跨页表格保真与秒级版本切换工程指南

> **面试现场还原**：
> “当用户上传了一百页包含跨页合并单元格的财务报表 PDF，或者业务部门凌晨刚更新了产品价格表，你的系统怎么保证切分不丢上下文、且检索能秒级剔除旧版本？”
>
> 绝大多数“简历写着千万级 RAG 架构”的候选人，在白板前都会暴露同一个断层：**他们只跑通了静态文档的 Demo（`PyPDFLoader + RecursiveCharacterTextSplitter + 凌晨全量重建索引`），从未真正面对过企业里高频变动、结构破碎的活数据。**

本文结合本项目的 **LangChain Core + LangGraph** 框架，完整拆解这两个核心工程难题的生产级架构方案，并提供可直接本地运行验证的端到端代码：[rag/production_rag_demo.py](../rag/production_rag_demo.py)。

---

## 一、为什么“静态 Demo 方案”在生产环境必然翻车？

| 维度 | 静态 Demo 方案（面试常见踩坑） | 企业级生产方案（活数据工程实践） |
| :--- | :--- | :--- |
| **PDF 表格解析** | `PyPDFLoader` 纯文本抽取，行列错乱、合并单元格变空白 | 版面分析（Layout Detection）+ 表格结构识别（TSR），保留 `rowspan/colspan` 坐标 |
| **跨页表格处理** | 按页孤立切分，第 N+1 页丢表头、丢章节、丢计量单位 | 跨页边界检测 + 重复表头去重 + 逻辑表缝合（Cross-Page Stitching） |
| **切分策略** | `RecursiveCharacterTextSplitter(chunk_size=500)` 拦腰截断行 | **合并单元格展开（Unmerge & Forward-Fill）** + 按行组切分 + 每块注入表头与面包屑 |
| **检索粒度与上下文** | 切片即上下文，切小了丢全局，切大了向量稀释 | **父子索引（Parent-Child / Small-to-Big）**：子块做高精度召回，父块还原完整逻辑表 |
| **数据更新机制** | 凌晨定时全量删库重建（T+1 生效，算力浪费，删库期不可用） | **事件驱动 CDC + 内容指纹增量 Diff + Copy-on-Write 原子切换** |
| **旧版本剔除时效** | 依赖向量库异步物理删除，存在分钟级脏读或检索真空期 | **先写新版本 -> 原子切指针 -> 检索前置过滤 + 实时版本门禁（<1ms 剔除）-> 异步 GC** |

---

## 二、难题一：100 页跨页合并单元格财报 PDF，如何切分不丢上下文？

### 2.1 痛点解剖

真实财报 PDF 中同时存在四个“上下文杀手”：
1. **页眉/页脚噪声**：每页顶部有“XX集团 2025 年度审计报告”、底部有“第 12 页 / 共 100 页”，硬插在表格两页之间，打断连续性。
2. **跨页断表**：一张 80 行的分区域营收表横跨 P12–P14，P13 可能重复表头，也可能直接续行且不带表头、不带“单位：万元”。
3. **多级横向合并表头（`colspan`）**：如 `2025年Q4` 横跨 `营业收入` 与 `同比增速` 两列；纯文本抽取后完全看不出哪一列属于哪个季度。
4. **纵向合并单元格（`rowspan`）**：如 `华东大区` 纵向合并了上海、苏州、杭州 3 行子公司；朴素解析后，苏州和杭州两行的“大区”列是空的，一旦被切到下一个 Chunk，模型根本不知道“苏州分公司”归属哪个大区。

### 2.2 生产级处理流水线

```mermaid
flowchart LR
    A["原始 PDF (100页)"] --> B["版面分析 & 噪声清洗\n(去页眉/页脚/页码)"]
    B --> C["跨页表格缝合\n(Cross-Page Stitcher)"]
    C --> D["合并单元格展开\n(colspan扁平表头 + rowspan向下填充)"]
    D --> E["上下文注入行组切分\n(面包屑 + 单位 + 表头 + N行)"]
    E --> F["子块向量化入库\n(Child Chunks -> VectorStore)"]
    D --> G["完整逻辑表落盘\n(Parent Table -> DocStore)"]
    F -.->|"parent_id 关联"| G
```

核心四步设计：

1. **版面还原与噪声剥离**：生产环境使用 `Docling` / `MinerU` / `PaddleOCR PP-Structure` / `Unstructured(hi_res)`，输出带语义类型（`Heading` / `Paragraph` / `Table` / `Header` / `Footer`）和单元格行列跨度的结构化对象，**先剥离 Header/Footer** 再做跨页判断。
2. **跨页表格缝合（Cross-Page Table Stitching）**：
   - 判定规则：若第 $P$ 页最后一个有效块是 `Table`，第 $P+1$ 页第一个有效块也是 `Table`，且**列数一致**（或列 X 坐标对齐容差在阈值内），则判定为同一逻辑表的跨页延续。
   - 重复表头去重：若第 $P+1$ 页首行与前表表头语义/文本一致，自动去重后拼接数据行，并记录 `page_range = "P12-P13"`。
3. **合并单元格语义展开（Unmerge & Forward-Fill）**：
   - **`colspan` 多级表头扁平化**：将父表头与子表头拼合为自解释列名，例如 `2025年Q4/营业收入`、`2025年Q4/同比增速`。
   - **`rowspan` 向下前向填充（Forward-Fill）**：将 `华东大区` 显式回填到它跨越的每一行，保证**任意单行都是独立完整的语义事实**。
4. **保真行组切分 + 父子索引（Small-to-Big）**：
   - **绝不在行中间切断**，按 `max_rows_per_chunk`（如每 5~10 行）切分子块。
   - 每个子块头部强制注入：**文档名 + 章节路径 + 计量单位 + 页码范围 + 完整扁平表头**。
   - **父子索引**：子块用于高精度检索（避免大表向量语义被稀释）；检索命中子块后，通过 `parent_id` 从 `DocStore` 召回完整缝合后的父表（或相邻上下文），彻底杜绝大模型算错合计数或漏看表注。

---

## 三、难题二：凌晨产品价格表刚更新，如何秒级（甚至毫秒级）剔除旧版本？

### 3.1 为什么不能“先删后插”或“直接依赖向量库删除”？

- **凌晨全量重建**：24 小时脏数据窗口，价格表凌晨 00:05 改完，白天销售和客服全天报旧价，直接造成资损。
- **先删旧 Chunk、再插新 Chunk**：在重新解析 + 调 Embedding API 的几秒到几分钟里，该文档处于**检索真空期（Blackout Window）**，线上查不到任何价格。
- **仅靠向量库物理删除**：分布式向量库（Milvus / Qdrant / Elasticsearch）的 `DELETE` 往往是软删打标（Tombstone）或段合并异步生效，存在秒级到分钟级的**最终一致性延迟**，期间旧版本切片仍可能被召回。

### 3.2 生产级架构：增量指纹 + 写新切指针 + 双层版本门禁

```mermaid
sequenceDiagram
    participant Biz as 业务系统/价格表更新
    participant Pipe as 增量入库流水线 (CDC)
    participant Vec as 向量数据库 (VectorStore)
    participant Reg as 活跃版本注册表 (Redis/KV)
    participant Ret as LangGraph 检索节点

    Biz->>Pipe: 推送 doc_id=price_list, v2 新内容
    Pipe->>Pipe: 1. 内容指纹 Diff (chunk_hash)，未变切片免重新向量化
    Pipe->>Vec: 2. Copy-on-Write 写入 v2 切片 (此时 v1 仍在线服务，零真空期)
    Pipe->>Reg: 3. 原子切换指针 active_version[price_list] = v2 (<1ms)
    Note over Vec,Reg: 即使向量库尚未物理删除 v1 (存在最终一致性延迟)
    Ret->>Vec: 4. 带 Metadata Pre-Filter 检索 Top-K
    Vec-->>Ret: 返回候选切片 (可能仍混有未 GC 的 v1)
    Ret->>Reg: 5. 实时版本门禁校验 chunk.version == active_version
    Ret-->>Ret: 毫秒级拦截并剔除所有 v1 脏切片，仅放行 v2
    Pipe->>Vec: 6. 异步 GC 物理清理 v1 切片 (可按需保留用于审计/时间旅行)
```

关键工程落地点：

1. **Copy-on-Write（先写新版本，再切流量）**：新版本切片携带唯一 `doc_id` + 单调递增 `version` 先行写入向量库；在写入完成并校验通过前，线上查询依然命中 `v1`，**彻底消除检索真空期**。
2. **内容指纹增量 Diff（Content-Hash Deduplication）**：对每个逻辑行/切片计算 `sha256(normalized_content)`。若价格表有 500 个 SKU，凌晨只改了 3 个 SKU 的价格，**其余 497 个切片可直接复用已有向量，仅重算 3 个切片的 Embedding**，极大降低更新延迟与算力成本（生产中也可结合 LangChain `RecordManager` 或自研 Hash 映射表）。
3. **双层版本隔离（保证毫秒级绝对不漏旧版本）**：
   - **第一层（向量库前置过滤 Pre-Filter）**：查询时下推过滤条件（如 `is_latest == True` 或 `doc_version`），减少无效候选。
   - **第二层（检索器实时版本门禁 ActiveVersionRegistry）**：在应用层/LangGraph 检索节点中，用 Redis 维护 `doc_id -> active_version` 的强一致映射。哪怕向量库物理删除有 3 秒延迟、或者旧索引分片还没完成 Refresh，只要门禁检查发现 `chunk.version != active_version`，**在 1 毫秒内直接丢弃**，同时自动做 Top-K 补召回（Over-fetch `k * 3` 再过滤截断 `k`），确保最终结果数不缩水。
4. **异步 GC 与秒级回滚**：
   - 切换指针后，由异步 Worker 清理旧版本向量。
   - 若业务方凌晨误操作传错了价格表，只需把 Redis 里的 `active_version` 原子切回 `v1`（在 GC 延迟窗口内），即可**秒级回滚**，无需重新 Embedding！

---

## 四、基于本项目框架（LangChain Core + LangGraph）的完整 Demo

本项目已内置可零依赖运行的完整验证脚本：[rag/production_rag_demo.py](../rag/production_rag_demo.py)。

它基于项目核心技术栈 **`langchain_core` (`Document`, `InMemoryVectorStore`, `Embeddings`) + `langgraph` (`StateGraph`)** 实现，无需配置外部 API Key，直接运行即可验证：

```bash
python3 rag/production_rag_demo.py
```

Demo 包含两大实景演练与自动化断言：
- **场景 1（100 页跨页合并单元格财报 PDF）**：
  - 直观对比「朴素字符切分」如何丢失 `华东大区`、`2025年Q4` 和 `单位：万元`，导致问答幻觉；
  - 演示「跨页缝合 -> 合并单元格展开 -> 上下文注入行组切分 -> 父子索引」完整入库，并通过 LangGraph 检索节点同时召回精准子块与完整跨页父表（`P12-P13`）。
- **场景 2（凌晨产品价格表更新与秒级旧版本剔除）**：
  - 演示 `v1 -> v2` 更新时的**内容指纹增量 Diff**（未变更 SKU 跳过重算 Embedding）；
  - **刻意注入“向量库物理删除延迟”故障**（`v1` 切片仍留在向量库中），验证在 `ActiveVersionRegistry` 原子切指针后，LangGraph 检索门禁 **0ms 延迟彻底剔除所有 `v1` 旧价**，绝不向 LLM 泄露一条过期价格；
  - 演示异步 GC 物理回收旧切片，以及 GC 前的秒级版本回滚能力。

---

## 五、附：面试 AI 工程师，最能把候选人“从概念拉回现实”的 5 道实操白板题

把“背八股/跑通 Demo”和“真正做过企业级 AI 工程”区分开来，关键在于**把问题放到脏数据、高并发、强一致性和失败恢复的边界条件里**：

1. **RAG 活数据题（本文原型）**：
   > “100 页跨页合并单元格 PDF + 凌晨高频更新的价格表，如何保证切分不丢上下文且秒级剔除旧版本？”
   - **考察点**：版面还原与结构化切分、父子索引、Copy-on-Write 原子切换、向量库最终一致性兜底。
2. **多 Agent 断点恢复与副作用幂等题**（详见本项目 [durable_idempotent_workflow_demo.py](../langgraph_demos/durable_idempotent_workflow_demo.py)）：
   > “多 Agent 审批流执行到第 3 步调用外部下单接口，下游已经写库成功但响应超时断连，框架自动重试时怎么保证不重复下单、且不跟人工审批回调撞车？”
   - **考察点**：Durable Execution、确定性幂等键、双写窗口故障、乐观锁 CAS 防并发分叉。
3. **权限隔离（ACL）与多租户检索题**：
   > “HR 部门和研发部门共用一个千万级知识库，某员工今天刚调岗或离职，怎么保证检索时**绝对不越权召回**薪资文档，且不出现‘Top-5 召回后被权限过滤掉 5 条导致返回空结果’？”
   - **考察点**：检索前置过滤（Pre-Filtering）vs 后置过滤（Post-Filtering）的召回率塌陷、ACL 扁平化索引、权限变更与向量索引解耦。
4. **幻觉归因与可观测评测题**：
   > “线上用户投诉 RAG 回答胡说八道，给你 10 分钟定位：到底是**没召回（Retrieval）**、**重排挤掉了（Rerank）**、**切片断义（Chunking）**还是**模型没按上下文答（Generation）**？你的评测集怎么建，如何防止改完一个 Case 破坏另外 50 个 Case？”
   - **考察点**：全链路 Trace、分阶段指标（Recall@K / MRR / Faithfulness / Answer Relevancy）、Golden Dataset 回归测试门禁。
5. **长上下文与成本延迟博弈题**：
   > “业务方要求把 20 份合同扔给 Agent 做交叉比对，单次输入逼近 100K Token，P99 延迟飙到 45 秒、单次成本超标 8 倍。怎么在不掉准确率的前提下，把延迟压到 8 秒以内、成本砍掉 70%？”
   - **考察点**：Prompt Caching（前缀缓存命中设计）、上下文压缩与分层路由（小模型初筛/提取 + 大模型终审）、流式并发 Map-Reduce。
