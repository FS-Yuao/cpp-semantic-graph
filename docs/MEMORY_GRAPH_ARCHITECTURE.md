# 记忆图谱架构设计（doc-graph + cppsg）

> 版本：V2.0 ｜ 日期：2026-12-01 ｜ 状态：现行基线（对应提交 `b4b636f`）
> 工程仓库：FS-Yuao/cpp-semantic-graph
> 定位：共享记忆图谱子系统的现行技术架构——组件、数据模型、检索与预算管线、写入与治理管线、生命周期、接口与运维。

## 变更履历

| 版本 | 日期 | 修订内容 | 依据 |
|---|---|---|---|
| V1.0 | 2026-10-23 | 初版：从 HARNESS_OPTIMIZATION_HLD V1.x 的记忆子系统章节独立扩展成册，补架构图、检索管线图、生命周期状态图与接口表 | `doc_graph` 初版与 2026-10-23 评审修复 |
| V2.0 | 2026-12-01 | 升级至 `project-memory-v1` 与分层预算现行架构：补齐跨项目记忆层 5 表与审计双表、单事务重建机制、L0/L1/L2 渐进披露与 `max_chars` 硬预算、`superseded` 生命周期、同库 CLI 及 2026-12-01 实测基线 | 提交 `0d35fa3`、`b4b636f` 与 `memory-governance-v0.1` 验收基线 |

## 1 引言

### 1.1 范围

覆盖当前共享知识图谱体系的三层组件：**doc-graph**（文档图谱与跨项目工程记忆主库，承载 `project-memory-v1` 与历史 ADC4 文档索引）、**cppsg**（C++ 代码语义图谱，代码影响面与符号存在性校验）及 **clangd LSP**（全项目 C++ 符号兜底）。不含客户端独立会话转录或纯本地瞬时运行状态。

### 1.2 术语

| 术语 | 定义 |
|---|---|
| `project-memory-v1` | 建立在 `doc_graph.db` 内的跨项目文档快照与结论记忆层，按 `project_id` 隔离并显式区分 `scope="project"` 与 `scope="portable"` |
| `memory_document` / `memory_chunk` | 通过 `capture` 落盘的 UTF-8 文档全文快照（绑定整文件 SHA256 与 `revision`）及其按标题/80 行切分的检索切片 |
| `finding` | 结构化工程结论条目：`fact`/`constraint`/`decision`/`lesson`/`risk` 五型，支持符号锚定、修订历史（`finding_revision`）与去重证据（`finding_evidence`） |
| `document` / `knowledge` 节点 | 历史 ADC4 文档图谱层中由 `parser.py` 解析 Markdown 生成的文档节点与 `##` 章节知识点节点 |
| `mentions_symbol` | 文档/知识点到代码符号的桥接边，连接 `doc-graph` 与 `cppsg` |
| `source_state` / `reuse_state` | 召回或读取结论时实时比对磁盘源文件 SHA256 与版本后计算的来源新鲜度与复用建议状态 |
| 三级按需披露（L0 / L1 / L2） | L0（`memory_recall(view="index")` 受 `max_chars` 预算控制的 11 键短索引）→ L1（`memory_get(finding:...)` 单条完整结论卡，不内联源文档全文）→ L2（`memory_get(memory-doc:...)` 分页读取原始来源切片） |

## 2 总体架构

```mermaid
flowchart TB
    subgraph CALLER["调用方（多客户端共享同一知识源）"]
        AG["Antigravity / CodeBuddy / Codex<br/>（检索决策在调用侧，按历史相关性触发）"]
        CLI["memory_cli.py<br/>（stdin JSON 同库 CLI 兜底）"]
    end

    subgraph MCP["MCP 与语言服务层"]
        DG["doc-graph MCP<br/>HTTP 单例 127.0.0.1:8930/mcp<br/>systemd user unit（Restart=always）"]
        CS["cppsg MCP<br/>代码符号 / 关系 / 影响面"]
        CL["clangd LSP<br/>compile_commands 全项目兜底"]
    end

    subgraph STORE[" "]
        DDB["doc_graph.db（WAL 模式）<br/>跨项目记忆层：memory_* 5 表<br/>在线结论层：finding* 5 表<br/>派生文档索引：node / edge / doc_fts"]
        SDB["semantic_graph_full.db<br/>代码符号 / 调用边 / include 依赖<br/>ap-aa/app 业务模块"]
    end

    subgraph PROD["数据生产与维护层"]
        MEM["memory_store<br/>register / capture / remember / supersede"]
        REC["record_finding / doc_admin<br/>旧写入口与 freshness / revoke"]
        PAR["parser.py<br/>单事务重建派生索引<br/>原地保留在线表与 inode"]
        CRON["cppsg 增量更新<br/>滚动续传"]
    end

    AG -->|"L0/L1/L2 分层召回与写入"| DG
    AG -->|"代码影响面查询"| CS
    CS -->|"SDK/BSW 查空降级"| CL
    CLI -->|"直连同库（DOC_GRAPH_DB）"| DDB
    DG --> DDB
    CS --> SDB
    MEM --> DDB
    REC --> DDB
    PAR --> DDB
    CRON --> SDB
    DG -.->|"mentions_symbol 桥接<br/>+ freshness 符号比对"| SDB
```

（图中底部无标题框为 SQLite 持久化存储层：`doc_graph.db` 承载跨项目记忆、在线结论与派生文档索引，`semantic_graph_full.db` 承载代码语义图谱。）

组件职责：

| 组件 | 职责 | 关键设计 |
|---|---|---|
| `mcp_server.py`（doc-graph MCP） | 暴露跨项目记忆工具与旧图谱工具，记录工具级遥测 | `DOC_GRAPH_TRANSPORT=http` 单例模式，由 `~/.config/systemd/user/doc-graph-mcp.service` 托管；每次调用向 `doc_graph_telemetry.jsonl` 追加耗时与结果数 |
| `knowledge_memory.py` | 跨项目项目登记、文档快照切片、结论溯源、分层召回与分页读取 | 按 `project_id` 先过滤再截断；实时校验磁盘源文件 SHA256 计算 `source_state`/`reuse_state`；强制执行 `view="index"` 11 键投影与 `max_chars` 整条边界预算 |
| `finding_store.py` | 结论主表、FTS5 词法路、可选本地向量排序增强与生命周期衰减 | 同 `(project_id, title)` 幂等合并；修改正文留存 `finding_revision` 并重置 `suspected`；`confirmed` 须显式 `source + evidence_key`；向量路依赖本地 `fastembed`（`BAAI/bge-small-zh-v1.5`），仅在词法有命中时参与 RRF 排序增强 |
| `memory_cli.py` | 无 MCP 刷新时的同库 JSON CLI 入口 | 从 stdin 读取单个 JSON 请求并直接调用 `knowledge_memory` 函数，支持 `register`/`capture`/`remember`/`recall`/`get`/`supersede`/`status` |
| `parser.py` / `query.py` | 历史 ADC4 文档索引重建与旧全图 BFS 检索 | `write_sqlite` 在单事务内替换 `node`/`edge`/`doc_fts`，不删库、不换 inode，保留在线 `finding` 与 `memory_*` 表；失败自动回滚旧索引 |
| `cppsg` MCP / `clangd LSP` | C++ 代码符号定义、调用链、影响面及全仓兜底 | `cppsg` 覆盖 `ap-aa/app` 业务模块；`SDK`/`BSW` 符号查空时降级 `clangd` 与仓库级 `grep` |

## 3 数据模型

### 3.1 `doc_graph.db`（WAL 模式单库分层存储）

`doc_graph.db` 在同一 SQLite 文件中按生命周期职责划分为三组表，派生索引重建不破坏在线记忆与结论表：

| 分组 | 表名 | 核心字段与索引 | 职责与约束 |
|---|---|---|---|
| **跨项目记忆层**（`project-memory-v1`） | `memory_project` | `project_id(PK)`, `root(UNIQUE)`, `created_at` | 登记稳定项目 ID 与真实绝对根目录，同一根目录禁止重复登记 |
| 跨项目记忆层 | `memory_document` | `id(PK)`, `project_id`, `path`, `title`, `content`, `content_hash`, `revision`, `created_at`, `current`, `status` | 保存 UTF-8 文档全文快照（单份 ≤2 MiB），`UNIQUE(project_id,path,content_hash,revision)`；归档目录或 frontmatter 标为 `archived`/`revoked`/`superseded`/`deprecated` 时自动标记非活跃状态 |
| 跨项目记忆层 | `memory_chunk` | `id(PK)`, `document_id`, `start_line`, `end_line`, `heading`, `content` | 按 Markdown 标题边界与 80 行窗口切分的文档切片，保留原始起止行号 |
| 跨项目记忆层 | `memory_fts` | FTS5（`chunk_id`, `title`, `heading`, `content`, `unicode61`） | 对文档标题、章节标题与切片正文建立 CJK 逐字 + 驼峰/下划线拆分全文索引 |
| 跨项目记忆层 | `memory_edge` | `src`, `dst`, `relation`, `reason`, `created_at`（联合主键） | 记录 `derived_from`、`previous_snapshot`、`supersedes` 等溯源与演进导航边 |
| **在线结论与审计层** | `finding` | `id(PK)`, `ftype`, `title`, `detail`, `symbols`, `source`, `status`, `confidence`, `tags`, `created_at`, `updated_at`, `embedding`, `evidence_count`, `last_confirmed`, `project_id`, `scope`, `revision`, `conditions`, `source_document_id` | 经验结论主表；旧库记录默认 `project_id='adc4'`、`scope='project'`；`scope='portable'` 强制要求非空 `conditions` 与 `source` |
| 在线结论与审计层 | `finding_symbol` / `finding_fts` | 符号反查表（`finding_id`, `symbol_name`）；FTS5（`finding_id`, `title`, `detail`, `tags`） | 支持符号精确补召回（兼容 `Class::Method` 拆类名前缀）与词法全文检索 |
| 在线结论与审计层 | `finding_revision` | `finding_id`, `snapshot_hash`, `snapshot`, `saved_at` | 结论正文实质变更时自动留存修改前完整 JSON 快照，支持 `memory_get(snapshot_hash=...)` 历史回溯 |
| 在线结论与审计层 | `finding_evidence` | `finding_id`, `evidence_key`, `content_hash`, `source`, `confirmed_at` | 按 `(finding_id, evidence_key, content_hash)` 去重，防止同次验证重试虚增 `evidence_count` |
| **派生文档索引层**（历史 ADC4） | `node` / `edge` / `doc_fts` | `document`/`knowledge`/`symbol` 节点；`has_knowledge`/`relates_to`/`mentions_symbol` 边；FTS5 索引 | 由 `parser.py` 全量扫描文档目录后在单事务内重建，服务旧 `doc_search`/`doc_graph_search_tool` |

### 3.2 `semantic_graph_full.db`（cppsg）

包含 `node`（`class`/`struct`/`function` 等代码符号，含 `parent_class`/`file_path`）、`edge`（`calls`、继承、关联等关系边）、`include_dep`（头文件包含依赖）、`parse_status` 与 `incremental_state`（增量解析断点）。覆盖域为 `ap-aa/app` 业务模块；`SDK`/`BSW`/工具链符号不在库中属常态，`freshness` 据此设计三层判定（§6.2）。

## 4 检索管线

### 4.1 跨项目分层记忆主路径（`memory_recall` + `memory_get`）

```mermaid
flowchart LR
    Q["memory_recall<br/>project_id + keyword + view + max_chars"] --> VAL["参数与项目校验<br/>排除 bool/非正数<br/>校验已登记 project_id"]
    VAL --> FPATH["结论路（search_findings_with_total）<br/>SQL 按 project_id / portable / status 预过滤<br/>FTS5 词法 + 可选向量 RRF + 生命周期加成"]
    VAL --> SPATH["符号补召回（not include_history）<br/>get_findings_by_symbols_with_total<br/>去重并集计算 total_matched"]
    FPATH --> STATE["实时状态标注（_annotate_finding_state）<br/>磁盘 SHA256 比对 → source_state / reuse_state"]
    SPATH --> STATE
    STATE --> VSW{"view 模式?"}
    VSW -->|"index（L0，默认 max_chars=4000）"| L0["11 键短索引投影（剥离 detail/symbols/边）<br/>SELECT COUNT(DISTINCT d.id) → matched_documents<br/>按 json.dumps 长度整条边界装填"]
    VSW -->|"full（默认无上限；传 max_chars 时三列表裁剪）"| FULL["返回 findings + memory_fts 文档切片<br/>+ 关联 memory_edge（上限 100）"]
    L0 -->|"命中相关 finding ID"| L1["L1：memory_get(finding:...)<br/>完整 detail/conditions/symbols/history<br/>+ 动态 source_state/reuse_state（无源文档全文）"]
    L0 -->|"findings 为空且 matched_documents > 0"| FULL
    L1 -->|"需核对原始上下文"| L2["L2：memory_get(memory-doc:..., offset, max_chars)<br/>按起止偏移分页读取原文快照"]
```

核心设计要点：

1. **项目隔离前置**：结论路与文档切片路均在 `LIMIT` 之前执行 `project_id` 过滤；其他项目的 `scope="project"` 条目在任何视图、任何 `include_history` 取值下均不可见，也不计入 `total_matched`。
2. **精确预算与诚实截断**：
   - `view="index"` 每条固定保留 11 键（`id`/`ftype`/`project_id`/`scope`/`confidence`/`status`/`title`/`conditions`/`conditions_truncated`/`reuse_state`/`source_state`），默认 `conditions_max_chars=240`、`max_chars=4000`。
   - 序列化长度统一以 `json.dumps(payload, ensure_ascii=False, indent=2)` 的真实字符数逐条试算，按整条边界停止追加，绝不产生半截非法 JSON；预算小于空信封长度 `E_min` 时确定性退化返回空列表最小合法信封并保留真实 `total_matched` 与 `truncated`。
   - `view="index"` 顶层返回非列表整数字段 `matched_documents`（不拉切片正文，不污染遥测 `_count_results` 列表求和）；`view="full"` 显式传入 `max_chars` 时，若 `findings`、`documents` 或 `edges` 任一列表发生裁剪，`truncated` 置为 `true`。
3. **排序策略保持已验证组合**：词法路（同义表扩展 + CJK 逐字及驼峰/下划线拆分）为主力；本地 `fastembed` 向量仅在词法路有命中时参与 RRF（`k=60`）排序增强，词法零命中不触发向量召回；终排叠加生命周期权重 `1.0 + 0.5 * _lifecycle_boost`。

### 4.2 历史 ADC4 全图检索路径（`doc_search` / `doc_graph_search_tool`）

面向旧 ADC4 文档语料（`node`/`edge`/`doc_fts`），采用“FTS5 全文 + LIKE 子串 + 符号反查”三路 RRF 融合定位起始文档，随后沿 `has_knowledge`/`relates_to`/`mentions_symbol` 执行 `depth=2` 的 BFS 遍历，并关联 `finding` 与 `cppsg` 代码节点；通过 `include_detail=false`（目录级）与 `include_detail=true`（全量）实现旧两步渐进披露。该路径不含 `project_id` 隔离，新项目统一使用 §4.1 的 `memory_*` 接口。

## 5 写入管线与治理纪律

```mermaid
flowchart LR
    DOC["可维护项目文档<br/>优先单编号短文件<br/>（docs/decisions/NNNN-*.md）"] --> REG["1. register<br/>绑定 project_id + 绝对 root"]
    REG --> CAP["2. capture<br/>校验路径在 root 内、UTF-8 ≤2 MiB<br/>算整文件 SHA256 + 切分 memory_chunk/fts<br/>同 path 新快照自动置旧 finding 为 stale"]
    CAP --> REM["3. remember<br/>必带 detail + conditions + document_id<br/>缺省 suspected；confirmed 须显式 evidence_key<br/>建立 derived_from 边与 finding_symbol"]
    REM --> EVO{"已有结论需演进/推翻?"}
    EVO -->|"同题修正"| REV["自动写入 finding_revision 快照<br/>正文变化重置 confidence=suspected<br/>evidence_count 清零，不刷新 last_confirmed"]
    EVO -->|"新结论替代旧结论"| SUP["4. supersede<br/>旧条 status→superseded<br/>写入 supersedes 边，退出默认召回"]
```

治理边界（遵循 `决策 0002` 与 `决策 0003`）：

- **档案与记忆分离**：凭据、秘密与私有运行状态既不入 Git 也不入图谱；常规任务流水、测试计数与临时交接留在文件系统或 Git，优先提炼能改变下次判断的排障因果（`lesson`）、硬边界（`constraint`/`risk`）与工程取舍（`decision`）。
- **单编号短文件防连坐**：现行 `capture` 绑定整份文件 SHA256，新增重要决定或独立经验采用单编号短文件，演进时新建编号并 `supersede`，避免向合订本末尾追加无关记录导致旧结论连坐变为 `stale`。
- **置信度与证据诚实性**：未经工程验证的共识或设想标 `suspected`；`confirmed` 仅为调用方提交的验证声明（由 `evidence_key` 去重），MCP 工具本身不代替独立验证。

## 6 `finding` 生命周期

### 6.1 状态机

```mermaid
stateDiagram-v2
    [*] --> active : remember / record_finding 新建（缺省 suspected）
    active --> active : 同 title 幂等更新（正文变则存 finding_revision 并重置 suspected）
    active --> stale : 同路径源文档重 capture 新快照 / freshness 判锚定符号全失
    stale --> active : 同 title 绑定新快照更新 / 符号回归或域外豁免矫正
    active --> superseded : memory_store(action="supersede") 被新结论替代
    active --> revoked : doc_admin(action="revoke") 人工撤销错误结论
    stale --> revoked : doc_admin(action="revoke") 人工撤销错误结论
    superseded --> [*]
    revoked --> [*]
```

说明：默认 `memory_recall(include_history=False)` 仅召回 `status='active'`；若源文档在磁盘已修改但尚未重跑 `capture`，对应 `active` 条目仍被召回，但实时 `source_state` 为 `"changed"`（或 `"missing_or_unreadable"`）且 `reuse_state` 被强制覆盖为 `"source_requires_revalidation"`。`superseded` 与 `revoked` 禁止同标题静默复活，仅可通过 `include_history=True` 或 `memory_get` 追溯审计。

### 6.2 `freshness` 三层判定（仅作用于旧无快照 ADC4 结论）

`check_freshness` 仅检查 `project_id='adc4'` 且无 `source_document_id` 的存量结论，采用“宁漏标不误标”三层判定：

1. **域外豁免**：非 C++ 代码符号（含 `.` 的文件名/服务名）及命中 `_OUT_OF_DOMAIN_RE` 的 MCU 芯片/日志标识跳过检测；历史误标 `stale` 自动恢复 `active`。
2. **cppsg 存在性比对**：在 `semantic_graph_full.db` 按精确名 → `Class::Method` 拆分 → 短名 `LIKE` 三级宽松匹配。
3. **仓库级 `grep` 兜底**：仅当全部锚定符号在 `cppsg` 查空时，在 `adc4.0`、`cpp_semantic_graph` 与 `~/.codebuddy` 源码根做兜底搜索，全部消失才迁为 `stale`。

### 6.3 衰减排序刹车

`_lifecycle_boost` 取值 `0~1`：`0.4 * min(evidence_count, 10) / 10 + 0.6 * max(0, 1 - days_since_last_confirmed / 180)`。纯编辑更新时间（`updated_at`）与符号存在性检测均不刷新 `last_confirmed`，避免未验证修改稀释新鲜度排序。

## 7 接口表（MCP 工具与同库 CLI）

| 工具 / 入口 | 核心参数 | 适用场景 | 备注 |
|---|---|---|---|
| `memory_store` | `action` (`register`/`capture`/`remember`/`supersede`/`status`), `project_id`, `root`/`path`/`document_id`/`title`/`detail`/`conditions`/`scope`/`ftype`/`confidence`/`evidence_key`/`symbols`/`old_id`/`replacement_id`/`reason` | 跨项目知识写入、状态查看与结论替代 | `status` 为只读；其余写操作需先核对源文件与条件 |
| `memory_recall` | `project_id`, `keyword`, `revision=""`, `include_portable=True`, `include_history=False`, `limit=10`, **`view="full"\|"index"`**, **`max_chars=None`**, **`conditions_max_chars=240`** | 跨项目分层检索（L0 索引与完整召回） | `view="index"` 默认 `max_chars=4000` 并返回 `matched_documents`、`returned_count`、`total_matched`、`truncated`；无新参调用 100% 向后兼容 |
| `memory_get` | `project_id`, `memory_id`, `offset=0`, `max_chars=12000`, `snapshot_hash=""`, **`revision=""`** | L1 单条结论卡与 L2 源文档分页切片读取 | 读 `finding:...` 不内联源文档全文，返回实时 `source_state`/`reuse_state` 与 `history`；传 `snapshot_hash` 可读历史修订 |
| `memory_cli.py` | stdin 单条 JSON（`action` + 同名函数参数），`DOC_GRAPH_DB` 指定库路径 | 未刷新 MCP Schema 或离线脚本调用同库记忆 | `action="status"` 容忍空 `project_id`；输出格式与 MCP 逐字节一致 |
| `doc_search` / `doc_graph_search_tool`（deprecated） | `keyword`, `scope="all"\|"findings"`, `include_detail`, `depth`, `bridge_to_code`, `limit` | 旧 ADC4 全图文档/知识点/符号检索 | 无 `project_id` 隔离，不用于新项目记忆召回 |
| `record_finding_tool` / `search_findings_tool`（deprecated） | `title`/`detail`/`ftype`/`symbols`/`confidence`/`project_id`/`scope`/`conditions`/`evidence_key` | 旧直接写入或直查 `finding` 表 | 新项目优先走 `memory_store(capture + remember)` |
| `doc_admin` / `list_documents` / `get_doc_stats` / `check_finding_freshness_tool` | `action="stats"\|"list"\|"freshness"\|"revoke"`, `finding_id`, `reason` | 旧图谱统计、文档清单、时效检查与人工撤销 | `revoke` 追加审计尾注并将 `status` 置为 `revoked` |
| `cppsg` MCP / `clangd` LSP | `cpp_symbol_lookup` / `cpp_relationship` / `cpp_traverse_graph` / `cpp_get_include_impact` 等 | C++ 代码符号定义、调用链与影响面分析 | `cppsg` 查空自动降级 `clangd` |

## 8 运维与安全边界

| 事项 | 命令 / 机制 | 注意事项 |
|---|---|---|
| 服务管理 | `systemctl --user status\|restart doc-graph-mcp` | 单例 HTTP 服务（`127.0.0.1:8930/mcp`）；**禁止使用 `pkill -f` 按路径清理**（会误杀常驻守护进程） |
| 一致性热备 | Python `sqlite3.Connection.backup()`（源端 `mode=ro`） | 完整涵盖 WAL 已提交页；生产备份与验收清单存于仓库外私有目录（如 `~/.local/state/harness/memory-governance-v0.1/`），禁止提交入 Git |
| 离线测试隔离 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python3 -B -m unittest discover -s doc_graph -p test_memory.py -v` | `test_memory.py` 全程使用 `TemporaryDirectory` 隔离库；**禁止在在线生产库上直接运行硬编码连接 `doc_graph.db` 的 `test_memory_layer.py` / `test_integration.py`** |
| 受控回退 | 先核对 `git status --short` 为空，再 `git revert --no-edit <commit>` + `systemctl --user restart doc-graph-mcp` | 严禁不经工作区状态检查强行 `git reset --hard`；重启后用 `engineering-health/scripts/health.py --probe-doc-graph` 核验服务存活 |
| 旧索引全量重建 | `python3 doc_graph/parser.py <docs_root> --db doc_graph.db` | 单事务替换 `node`/`edge`/`doc_fts`，原地保留 `finding` 与 `memory_*` 表及文件 inode |
| 遥测日志 | `doc_graph/doc_graph_telemetry.jsonl`、`query_telemetry.jsonl` | 记录每次工具调用耗时、截断参数与 `n_results`，遥测异常不影响主查询 |

## 附录 A 数据基线（2026-12-01）

以下数据来自 2026-12-01 对在线 `http://127.0.0.1:8930/mcp`（`b4b636f`）及只读备份库（`immutable=1`）的实测统计：

- **`project-memory-v1`（跨项目记忆层）**：已登记 `12` 个项目、`514` 篇当前活跃文档快照（`memory_document` 含历史版本共 `703` 条、`memory_chunk` 约 `8,530+` 切片）、`2,770` 条 `memory_edge`。
- **`finding`（在线结论层）**：总计 `408` 条，其中 `active` `306` 条（`scope="project"` `303` 条、`scope="portable"` `3` 条；`confirmed` `279` 条、`suspected` `27` 条）、`stale` `94` 条、`superseded` `6` 条、`revoked` `2` 条；`finding_symbol` `1,323` 条、`finding_revision` `12` 条、`finding_evidence` `276` 条。
- **历史 ADC4 文档索引层（`doc_graph.db`）**：`node` `2,948` 个（`document` `293` / `knowledge` `1,915` / `symbol` `740`）、`edge` `3,960` 条。
- **代码语义图谱（`semantic_graph_full.db`）**：`node` `5,929` 个、`edge` `27,918` 条。
- **分层预算实测收益（M03 14 组真实工程查询盲测）**：有结论命中查询的单次返回字符数从改前 `8,231`—`66,508` 字符压缩至 L0 缺省预算下 `697`—`3,943` 字符（缩减 `88.94%`—`94.17%`），前排结论 ID 顺序 100% 保持，跨项目 `scope="project"` 零泄露。

## 附录 B 评审驱动的修复记录（2026-10-23 第二轮循环）

干净上下文审查子代理抓出 1 P0 + 12 P1 + 14 P2，当日止血 6 项：

| 编号 | 问题 | 修复 |
|---|---|---|
| P0-1 | 幂等更新不带 symbols 会静默清空历史锚点；"100% 锚定"宣称失实 | 空/None symbols 保留旧锚点；宣称改实测口径 |
| P1-2 | 更新整行覆盖致真实丢数据（BUG-025 detail 被空参抹空）；"v2 增量追加模式"不存在 | 空参不覆盖（detail/source/ftype/confidence/tags） |
| P1-1 | revoked 状态全接口不可达，错误结论只进不出（B110 互斥对实证） | doc_admin action=revoke 落地 |
| P1-4 | 主检索入口 findings 按 updated_at 升序排（最新在最后），衰减排序没覆盖 | 终排统一 (_lifecycle_boost, updated_at) 降序 |
| P1-3 | freshness"自净"实为手动工具（历史仅 2 次调用） | 挂入 21:40 cppsg 增量 cron 自动跑 |
| P1-8 | 词法零命中也付向量计算（含首次 20s 模型加载） | 惰性 embedding：仅词法有命中才算 |
| P2-4 | 重复/重试调用虚增 evidence_count | 内容实质变化才 +1 |

验证：DB 副本冒烟五项全过（空参更新锚点保留 2/detail 保留/重复调用计数不增/revoke 生效且默认召回排除/排序键单调递减）。

**已知未修（历史遗留，部分已于后续版本解决）**：P1-5 include_symbols 参数缺失（已补 caps 缓解）、P1-6 检索质量反馈闭环（rerank 重评触发条件结构性死循环——需轻量 thumbs-down 遥测）、P1-7 写耗时双峰（中位 0.2s/3 离群点贡献 79%，O-4 需先 profile 三成分再动）、P1-9 重建与在线写无锁协调（已由 `parser.py` 单事务重建 + WAL 解决）、P1-10 接口合并治理失败（新工具 0 使用）、P1-11 写入校验零强制（新 `memory_store` 路径已强制校验 `detail`/`conditions`/`evidence_key`）、P1-12 title 碎片化（B110 一主题 8 条）、P2 全量（CJK 单字 OR/同义表 15 组/BFS N+1/遥测无轮转等）——完整清单见本附录评审报告原文。
