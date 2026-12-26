#!/usr/bin/env python3
"""
文档知识图谱 MCP Server

暴露 doc_graph_search 工具，让 Agent 通过 MCP 查询文档图谱。

注册到 CodeBuddy (~/.codebuddy/mcp.json):
  {
    "mcpServers": {
      "doc-graph": {
        "command": "python3",
        "args": ["/path/to/doc_graph/mcp_server.py"],
        "env": {
          "DOC_GRAPH_DB": "/path/to/doc_graph.db",
          "CPP_GRAPH_DB": "/path/to/semantic_graph_full.db"
        }
      }
    }
  }
"""

from __future__ import annotations
import os, sys, json

# 确保 query.py 可导入
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP
from query import doc_graph_search
from finding_store import (record_finding, search_findings, check_freshness,
                           backfill_embeddings, revoke_finding, FTYPES)

# ─── 配置 ─────────────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(SCRIPT_DIR, "doc_graph.db")

mcp = FastMCP("doc-graph")


# ─── 服务端遥测（2026-09-22 加，照 cppsg mcp_server/server.py 的 _telemetry 模式）───
# 目的：工具级用量/耗时/空结果统计不依赖客户端会话转录（09-08 起已停摆）。
# 记录追加到本目录 doc_graph_telemetry.jsonl：ts/tool/args(截断)/n_results/duration_ms。
# n_results = 返回 JSON 顶层 list 元素数（或 dict 的 list 值元素数之和），0=空结果，-1=异常。
# 遥测自身异常绝不影响查询。

TELEMETRY_PATH = os.path.join(SCRIPT_DIR, "doc_graph_telemetry.jsonl")


def _count_results(out, *, allow_zero_list: bool = True) -> int:
    """数返回 JSON 里的条目数；非 JSON/解析失败记 -1。

    allow_zero_list=True：dict 存在 list 值时直接返回各 list 长度之和（含 0），
    无 list 值时保留旧回退 len(d)。单对象工具传 allow_zero_list=False 避免辅助
    空列表被误报为 0。
    """
    try:
        d = json.loads(out) if isinstance(out, str) else out
    except Exception:
        return -1
    if isinstance(d, list):
        return len(d)
    if isinstance(d, dict):
        lists = [v for v in d.values() if isinstance(v, list)]
        if lists:
            n = sum(len(v) for v in lists)
            if allow_zero_list:
                return n
            return n if n else (len(d) if d else 0)
        return len(d) if d else 0
    return -1


def _telemetry(tool_name: str, *, allow_zero_list: bool = False,
               include_recall_meta: bool = False):
    import functools
    import time as _time

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            t0 = _time.monotonic()
            error_type = None
            recall_meta: dict = {}
            try:
                out = fn(*args, **kwargs)
                n = _count_results(out, allow_zero_list=allow_zero_list)
                if include_recall_meta:
                    try:
                        d = json.loads(out) if isinstance(out, str) else out
                        if isinstance(d, dict):
                            for k in ("matched_documents", "total_matched"):
                                v = d.get(k)
                                if isinstance(v, int) and not isinstance(v, bool):
                                    recall_meta[k] = v
                            tv = d.get("truncated")
                            if isinstance(tv, bool):
                                recall_meta["truncated"] = tv
                    except Exception:
                        pass
                return out
            except Exception as exc:
                n = -1
                error_type = type(exc).__name__
                raise
            finally:
                try:
                    rec = {
                        "ts": _time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "tool": tool_name,
                        "args": {k: str(v)[:60] for k, v in kwargs.items() if v},
                        "n_results": n,
                        "duration_ms": round((_time.monotonic() - t0) * 1000, 1),
                    }
                    if recall_meta:
                        rec.update(recall_meta)
                    if error_type is not None:
                        rec["error_type"] = error_type
                    with open(TELEMETRY_PATH, "a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                except Exception:
                    pass
        return wrapper
    return deco


# ─── 工具定义 ─────────────────────────────────────────────────

@mcp.tool()
@_telemetry("doc_graph_search_tool", allow_zero_list=True)
def doc_graph_search_tool(
    keyword: str,
    depth: int = 2,
    bridge_to_code: bool = True,
    include_detail: bool = False,
    edge_filter: list[str] | None = None,
) -> str:
    """[deprecated → doc_search(scope=all)] 搜索文档知识图谱（渐进披露：默认目录级，两步查询）。

    当用户问关于文档关联、任务历史、决策追溯、设计方案等问题时使用此工具。

    两步查询法（渐进披露，2026-10-23 起）：
    ① 默认（include_detail=false）返回目录级：文档 title/path/一句话摘要、
       知识点标题索引、符号名列表、findings 精简（id/title/状态）；
    ② 从目录判断哪些相关后，带 include_detail=true 重查同一关键词，
       返回文档/知识点全文摘要、符号对象与 cppsg 桥接节点（callers/callees）。

    Args:
        keyword: 搜索关键词（中文或英文，如"分区"、"GNSS"、"UpdateManager"）
        depth: BFS 遍历深度，默认 2（1=直接关联，2=关联的关联）
        bridge_to_code: 是否桥接到 cppsg 代码图谱，默认 true（仅 detail 模式生效）
        include_detail: 是否返回全量详情，默认 false（目录级）
        edge_filter: 限定边类型，可选值: has_knowledge, relates_to, mentions_symbol

    示例:
        # 第一步：目录级定位相关文档
        doc_graph_search_tool("串口让渡")

        # 第二步：确认相关后取全文详情
        doc_graph_search_tool("串口让渡", include_detail=true)
    """
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    result = doc_graph_search(
        keyword=keyword,
        depth=depth,
        edge_filter=edge_filter,
        bridge_to_code=bridge_to_code,
        include_detail=include_detail,
        db_path=db_path,
    )
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)


@mcp.tool()
@_telemetry("list_documents", allow_zero_list=True)
def list_documents(doc_type: str = "", status: str = "") -> str:
    """[deprecated → doc_admin(action=list)] 列出文档图谱中的所有文档，可按类型和状态过滤。

    Args:
        doc_type: 文档类型过滤，可选: task, diary, review, design, link, requirement, report
        status: 状态过滤，如: 已完成, 待评审, 通过

    Returns:
        JSON 格式的文档列表，含 doc_id, title, summary, doc_type, status, date, path
    """
    import sqlite3
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        query = "SELECT id, title, summary, doc_type, status, date, path FROM node WHERE type = 'document'"
        params = []
        if doc_type:
            query += " AND doc_type = ?"
            params.append(doc_type)
        if status:
            query += " AND status LIKE ?"
            params.append(f"%{status}%")
        query += " ORDER BY date DESC"

        rows = conn.execute(query, params).fetchall()
        docs = [dict(r) for r in rows]
        return json.dumps({
            "total": len(docs),
            "documents": docs,
        }, ensure_ascii=False, indent=2)
    finally:
        conn.close()


@mcp.tool()
@_telemetry("record_finding_tool")
def record_finding_tool(
    title: str,
    detail: str = "",
    ftype: str | None = None,
    symbols: list[str] | None = None,
    source: str = "",
    tags: list[str] | None = None,
    confidence: str | None = None,
    project_id: str = "adc4",
    scope: str | None = None,
    revision: str | None = None,
    conditions: str | None = None,
    evidence_key: str = "",
) -> str:
    """沉淀一条经验结论到文档图谱（会话产出可复用结论时调用，防止下个会话重新推导）。

    什么时候该调用：分析/调试/评审得出【可复用结论】时——
    - 约束：如"QueryBootChain 不能用 SetError（IDL 未声明 application error）"
    - 教训：如"改数据模型后过时断言会误报，要同步校正"
    - 决策：如"重载区分签名选更通用方案"
    - 事实/风险：影响后续决策的代码事实或潜在风险

    不要调用：只与当前任务相关的临时信息、未验证的猜测（除非标 suspected）。

    Args:
        title: 一句话结论（必填，检索的主要命中面，写清楚主语+断言）
        detail: 展开：证据、出处、推理链（可选）
        ftype: 结论类型: fact(事实) | constraint(约束) | decision(决策) | lesson(教训) | risk(风险)
        symbols: 锚定的代码符号名列表（如 ["QueryBootChain", "SessionManager::TryStart"]，
                 符号被查询时会自动带出本条结论，强烈建议填写）
        source: 来源（会话日期/任务名/文档路径）
        tags: 自由标签
        confidence: 缺省新建为 suspected，更新保留；confirmed 必须显式提供 source+evidence_key。
        project_id: 来源项目，默认 adc4（旧库）；新项目不得继续使用该默认。
        scope: project 或 portable；portable 必须有适用条件和出处。
        revision: 适用源码/文档版本。
        conditions: 适用条件与例外。
        evidence_key: 一次实际验证的稳定标识；重复提交不增加证据数。

    Returns:
        JSON：{"action": "created"|"updated", "id": ..., "symbols_anchored": n}
        同 title 重复调用为幂等更新，不会产生重复记录。
    """
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    result = record_finding(title=title, detail=detail, ftype=ftype,
                            symbols=symbols, source=source, tags=tags,
                            confidence=confidence, db_path=db_path, project_id=project_id,
                            scope=scope, revision=revision, conditions=conditions,
                            evidence_key=evidence_key)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
@_telemetry("search_findings_tool", allow_zero_list=True)
def search_findings_tool(
    keyword: str = "",
    symbol: str = "",
    ftype: str = "",
    limit: int = 10,
) -> str:
    """[deprecated → doc_search(scope=findings)] 检索已沉淀的经验结论（上次关于 X 的结论/教训/约束是什么）。

    与 doc_graph_search_tool 的区别：本工具只查经验结论（finding）表，不遍历文档图，
    适合"之前得出过什么结论"的直查。doc_graph_search_tool 的结果里也会附带 findings。

    Args:
        keyword: 关键词（匹配标题/详情，中英文均可）。**建议附带同义词提升召回**：
                 口语化查询请自行改写为关键词组合，如"程序挂了"传"崩溃 crash 挂 掉"，
                 "刷不了"传"刷写 flash 失败 fail"。服务端也有常用技术词中英对照表自动扩展。
        symbol: 代码符号名（返回锚定到该符号的所有结论）
        ftype: 类型过滤: fact | constraint | decision | lesson | risk
        limit: 最多返回条数，默认 10

    Returns:
        JSON 格式的结论列表，每条含 id/ftype/title/detail/symbols/status/confidence/source
    """
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    result = search_findings(keyword=keyword, symbol=symbol, ftype=ftype,
                             limit=limit, db_path=db_path)
    return json.dumps({"total": len(result), "findings": result},
                      ensure_ascii=False, indent=2, default=str)


@mcp.tool()
@_telemetry("check_finding_freshness_tool")
def check_finding_freshness_tool() -> str:
    """[deprecated → doc_admin(action=freshness)] 检测经验结论的时效性：锚定符号在 cppsg 代码图谱中是否还存在。

    代码重构/删除后，结论可能已失效。三层判定（2026-10-22 起）：
    0. 域外豁免：MCU 日志/芯片标识类锚定不适用代码存在性判据，跳过；
    1. 锚定符号与 cppsg 当前节点比对（宽松匹配），全部消失才进入下一层；
    2. 仓库级兜底 grep（BSW/SDK/工具链检索根），符号在仓库源码中仍存在则不判 stale。
    自动做幂等状态迁移：
    - 全部锚定符号在仓库中消失 → active → stale（查询时会带 ⚠️ 提示）
    - stale 结论的符号回归 → stale → active（自动恢复）

    建议在 cppsg 重建后调用一次。

    Returns:
        JSON：{"checked": n, "stale_marked": n, "recovered": n, "detail": [...]}
    """
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    result = check_freshness(db_path=db_path)
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)


@mcp.tool()
@_telemetry("get_doc_stats")
def get_doc_stats() -> str:
    """[deprecated → doc_admin(action=stats)] 获取文档知识图谱的统计信息。

    Returns:
        JSON 格式的统计信息，含节点数、边数、文档类型分布、边类型分布等。
    """
    import sqlite3
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        node_total = conn.execute("SELECT COUNT(*) FROM node").fetchone()[0]
        edge_total = conn.execute("SELECT COUNT(*) FROM edge").fetchone()[0]

        doc_types = conn.execute("""
            SELECT doc_type, COUNT(*) as cnt
            FROM node WHERE type = 'document' GROUP BY doc_type ORDER BY cnt DESC
        """).fetchall()

        edge_types = conn.execute("""
            SELECT rel, COUNT(*) as cnt, SUM(manual) as manual_cnt
            FROM edge GROUP BY rel ORDER BY cnt DESC
        """).fetchall()

        legacy = conn.execute("""
            SELECT COUNT(*) FROM node WHERE type = 'document' AND legacy = 1
        """).fetchone()[0]

        isolated = conn.execute("""
            SELECT COUNT(*) FROM node n
            WHERE n.type = 'document'
              AND n.id NOT IN (SELECT src FROM edge WHERE src LIKE 'doc:%')
              AND n.id NOT IN (SELECT dst FROM edge WHERE dst LIKE 'doc:%')
        """).fetchone()[0]

        top_symbols = conn.execute("""
            SELECT dst, COUNT(*) as cnt
            FROM edge WHERE rel = 'mentions_symbol'
            GROUP BY dst ORDER BY cnt DESC LIMIT 10
        """).fetchall()

        has_fm = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='document' AND manual=1"
        ).fetchone()[0]

        doc_total = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='document'"
        ).fetchone()[0]

        # summary 覆盖率
        doc_with_summary = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='document' AND summary IS NOT NULL AND summary != ''"
        ).fetchone()[0]
        know_with_summary = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='knowledge' AND summary IS NOT NULL AND summary != ''"
        ).fetchone()[0]
        know_total = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='knowledge'"
        ).fetchone()[0]

        # 经验结论（finding）统计：表不存在时视为 0（老库兼容）
        finding_total = finding_active = finding_stale = anchor_total = 0
        finding_types: list[dict] = []
        has_finding = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='finding'"
        ).fetchone()
        if has_finding:
            finding_total = conn.execute("SELECT COUNT(*) FROM finding").fetchone()[0]
            finding_active = conn.execute(
                "SELECT COUNT(*) FROM finding WHERE status='active'").fetchone()[0]
            finding_stale = conn.execute(
                "SELECT COUNT(*) FROM finding WHERE status='stale'").fetchone()[0]
            anchor_total = conn.execute(
                "SELECT COUNT(*) FROM finding_symbol").fetchone()[0]
            finding_types = [dict(r) for r in conn.execute(
                "SELECT ftype, COUNT(*) as cnt FROM finding GROUP BY ftype ORDER BY cnt DESC")]

        return json.dumps({
            "nodes": node_total,
            "edges": edge_total,
            "documents_with_frontmatter": has_fm,
            "document_summary_coverage": f"{doc_with_summary}/{doc_total}",
            "document_summary_pct": round(100.0 * doc_with_summary / max(1, doc_total), 1),
            "knowledge_summary_coverage": f"{know_with_summary}/{know_total}",
            "knowledge_summary_pct": round(100.0 * know_with_summary / max(1, know_total), 1),
            "legacy_documents": legacy,
            "isolated_documents": isolated,
            "doc_type_distribution": [dict(r) for r in doc_types],
            "edge_type_distribution": [dict(r) for r in edge_types],
            "top_symbols": [dict(r) for r in top_symbols],
            "findings": finding_total,
            "findings_active": finding_active,
            "findings_stale": finding_stale,
            "finding_symbol_anchors": anchor_total,
            "finding_type_distribution": finding_types,
        }, ensure_ascii=False, indent=2)
    finally:
        conn.close()


# ─── 主函数 ───────────────────────────────────────────────────

# ============ 场景化打包工具（2026-09-03，与 cppsg tool_consolidation_design 同型）============
# 6→3：doc_search（检索合并）/ record_finding_tool（写，保留）/ doc_admin（管理合并）。
# 旧工具 docstring 标 deprecated 保留兜底，usage 归零后删除。

@mcp.tool()
@_telemetry("doc_search", allow_zero_list=True)
def doc_search(
    keyword: str = "",
    scope: str = "all",
    symbol: str = "",
    ftype: str = "",
    depth: int = 2,
    bridge_to_code: bool = True,
    include_detail: bool = False,
    limit: int = 10,
) -> str:
    """场景化检索文档知识图谱（渐进披露）。scope="all"（默认）= 全图检索（文档+知识点+符号+findings，BFS 关联，默认目录级返回，include_detail=true 取全文详情）；scope="findings" = 直查经验结论表（"之前关于 X 的结论/教训/约束"）。

    Args:
        keyword: 关键词（中英文均可，建议附带同义词提升召回，如"崩溃 crash 挂"）
        scope: "all"（默认，全图）/ "findings"（只查经验结论）
        symbol: scope="findings" 时可按代码符号过滤（返回锚定该符号的所有结论）
        ftype: scope="findings" 时类型过滤: fact | constraint | decision | lesson | risk
        depth: scope="all" 时 BFS 遍历深度（默认 2）
        bridge_to_code: scope="all" 时是否桥接 cppsg 代码节点（默认 true，仅 detail 模式生效）
        include_detail: scope="all" 时是否返回全量详情（默认 false 目录级：文档一句话摘要/知识点标题索引/符号名列表）
        limit: scope="findings" 时最大返回条数（默认 10）
    """
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    if scope == "findings":
        result = search_findings(keyword=keyword, symbol=symbol, ftype=ftype,
                                 limit=limit, db_path=db_path)
        return json.dumps({"total": len(result), "findings": result},
                          ensure_ascii=False, indent=2, default=str)
    result = doc_graph_search(
        keyword=keyword, depth=depth, edge_filter=None,
        bridge_to_code=bridge_to_code, include_detail=include_detail, db_path=db_path,
    )
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)


@mcp.tool()
@_telemetry("doc_admin")
def doc_admin(action: str = "stats", doc_type: str = "", status: str = "",
              finding_id: str = "", reason: str = "") -> str:
    """场景化管理查询：action="stats"（图谱统计：节点/边/类型分布/覆盖率）、"list"（文档清单，可按类型/状态过滤）、"freshness"（finding 时效检查：三层判定——域外豁免/cppsg 比对/仓库兜底 grep，重建后调用）、"revoke"（撤销经验结论：finding_id+reason，status→revoked 不再进默认召回，2026-10-23 新增）。

    Args:
        action: "stats"（默认）/ "list" / "freshness" / "revoke"
        doc_type: action="list" 时类型过滤: task, diary, review, design, link, requirement, report
        status: action="list" 时状态过滤（如: 已完成, 待评审）
        finding_id: action="revoke" 时必填（如 "finding:20261022-150438-1526"）
        reason: action="revoke" 时撤销原因（追加进 detail 审计）
    """
    import sqlite3
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if action == "freshness":
            return json.dumps(check_freshness(db_path=db_path),
                              ensure_ascii=False, indent=2, default=str)
        if action == "revoke":
            result = revoke_finding(finding_id=finding_id, reason=reason,
                                    db_path=db_path)
            return json.dumps(result, ensure_ascii=False, indent=2, default=str)
        if action == "list":
            query = ("SELECT id, title, summary, doc_type, status, date, path "
                     "FROM node WHERE type = 'document'")
            params = []
            if doc_type:
                query += " AND doc_type = ?"
                params.append(doc_type)
            if status:
                query += " AND status LIKE ?"
                params.append(f"%{status}%")
            query += " ORDER BY date DESC"
            docs = [dict(r) for r in conn.execute(query, params).fetchall()]
            return json.dumps({"total": len(docs), "documents": docs},
                              ensure_ascii=False, indent=2)
        node_total = conn.execute("SELECT COUNT(*) FROM node").fetchone()[0]
        edge_total = conn.execute("SELECT COUNT(*) FROM edge").fetchone()[0]
        doc_types = conn.execute(
            "SELECT doc_type, COUNT(*) as cnt FROM node WHERE type='document' "
            "GROUP BY doc_type ORDER BY cnt DESC").fetchall()
        edge_types = conn.execute(
            "SELECT rel, COUNT(*) as cnt, SUM(manual) as manual_cnt FROM edge "
            "GROUP BY rel ORDER BY cnt DESC").fetchall()
        doc_total = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='document'").fetchone()[0]
        legacy = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='document' AND legacy=1").fetchone()[0]
        manual = conn.execute(
            "SELECT COUNT(*) FROM node WHERE type='document' AND manual=1").fetchone()[0]
        return json.dumps({
            "nodes": node_total, "edges": edge_total,
            "documents": doc_total, "legacy_documents": legacy,
            "manual_documents": manual,
            "doc_type_distribution": [dict(r) for r in doc_types],
            "edge_type_distribution": [dict(r) for r in edge_types],
        }, ensure_ascii=False, indent=2, default=str)
    finally:
        conn.close()


# Durable cross-session/project memory, sharing the original database/findings.
import knowledge_memory as memory


@mcp.tool()
@_telemetry("memory_store")
def memory_store(action: str, project_id: str, root: str = "", path: str = "",
                 revision: str = "", title: str = "", detail: str = "",
                 document_id: str = "", conditions: str = "", scope: str = "project",
                 ftype: str = "lesson", confidence: str = "suspected", evidence_key: str = "",
                 symbols: list[str] | None = None, old_id: str = "", replacement_id: str = "",
                 reason: str = "") -> str:
    """保存可复用文档/结论，避免以后重复推导；按项目隔离，保留全文、来源哈希和版本。

    action=register: 首次登记稳定 project_id + 绝对 root；同 root 不登记第二个 ID。
    action=capture: 保存该项目内 UTF-8 文档 path 的完整快照和章节索引，revision 写实际基线。
    action=remember: 从已 capture 的 document_id 提炼 title/detail/conditions，保留证据边。
      缺省 suspected；confirmed 要有实际验证的 evidence_key（工具不代替验证）。
      scope=portable 明确标为可跨项目的经验，必须写条件，不直接升级为其他项目事实。
    action=supersede: 新结论替代同项目旧结论，传 old_id/replacement_id/reason，旧结论退出默认召回。
    action=status: 查看已登记项目、来源目录、文档/结论规模。
    先回忆后分析；形成有复用价值的文档后 capture+remember。不要保存临时聊天/未经区分的推测。
    """
    db_path = os.environ.get("DOC_GRAPH_DB", DEFAULT_DB)
    if action == "register":
        out = memory.register_project(project_id, root, db_path)
    elif action == "capture":
        out = memory.capture_document(project_id, path, revision, db_path)
    elif action == "remember":
        out = memory.remember(project_id, title, detail, document_id, conditions, db_path,
                              revision, scope, ftype, confidence, evidence_key, symbols)
    elif action == "supersede":
        out = memory.supersede(project_id, old_id, replacement_id, reason, db_path)
    elif action == "status":
        out = memory.status(db_path)
    else:
        raise ValueError("unknown memory_store action")
    return json.dumps(out, ensure_ascii=False, indent=2)


@mcp.tool()
@_telemetry("memory_recall", allow_zero_list=True, include_recall_meta=True)
def memory_recall(project_id: str, keyword: str, revision: str = "",
                  include_portable: bool = True, include_history: bool = False,
                  limit: int = 10, view: str = "full",
                  max_chars: int | None = None,
                  conditions_max_chars: int = 240) -> str:
    """遇到相似问题先查历史结论和文档全文，按项目+通用经验召回，返回证据/适用条件/替代关系。

    project_id 从 memory_store(action=status) 找与当前工作目录对应的注册项目，不能猜用 adc4。
    keyword 用主题/症状/符号，可附同义词；revision 写当前真实基线（不知道则留空）。
    view="full"（默认）返回结论、文档切片和关联边；view="index" 返回 L0 检索索引（剥离长 detail/文档切片/边，
      受 max_chars 总字符预算限制，缺省 4000），并附带同 project_id 匹配文档篇数 matched_documents：
      当 findings 未命中但 matched_documents > 0 时，可转调 view="full" 查阅匹配的文档切片。
    默认不返回其他项目的专用事实和已撤销/被替代结论；include_history 用于追溯。
    返回 source_state/reuse_state，变更或版本不符时须重新验证，不可直接沿用。
    无命中不证明从未发生；可改写查询或检查文档是否已 capture。
    """
    return json.dumps(
        memory.recall(
            project_id, keyword, os.environ.get("DOC_GRAPH_DB", DEFAULT_DB),
            revision, include_portable, include_history, limit,
            view, max_chars, conditions_max_chars,
        ),
        ensure_ascii=False, indent=2,
    )


@mcp.tool()
@_telemetry("memory_get")
def memory_get(project_id: str, memory_id: str, offset: int = 0, max_chars: int = 12000,
               snapshot_hash: str = "", revision: str = "") -> str:
    """按 memory_recall 返回的 document/finding ID 分页读取保存的完整原文与证据边。
    读 finding 返回 L1 结论卡（含完整 detail、conditions、symbols、source_document_id、source_state/reuse_state，不内联源文档全文）；
    读 memory-doc 返回 L2 源文档分页切片。返回 total_chars/next_offset 和结论 history；传 snapshot_hash 可读改写前结论，不冒充当前事实。
    """
    return json.dumps(
        memory.get_memory(
            memory_id, project_id, os.environ.get("DOC_GRAPH_DB", DEFAULT_DB),
            offset, max_chars, snapshot_hash, revision,
        ),
        ensure_ascii=False, indent=2,
    )


if __name__ == "__main__":
    # 传输模式：默认 stdio（向后兼容）；DOC_GRAPH_TRANSPORT=http 跑单例 HTTP 服务
    # http 模式配合 systemd user unit（~/.config/systemd/user/doc-graph-mcp.service），
    # 多客户端共享单进程，避免 stdio 模式每连接一个进程的资源浪费与孤儿堆积。
    # 端点：http://127.0.0.1:8930/mcp
    if os.environ.get("DOC_GRAPH_TRANSPORT", "").lower() == "http":
        mcp.settings.host = "127.0.0.1"
        mcp.settings.port = int(os.environ.get("DOC_GRAPH_PORT", "8930"))
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
