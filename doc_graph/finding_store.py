#!/usr/bin/env python3
"""
经验结论存储层（finding store）

设计依据：tasks/memory_upgrade/01_design.md §4.1-4.2

功能：
  1. finding / finding_symbol / finding_fts 三表 schema（幂等迁移）
  2. record_finding：写入 + 同 title 幂等合并
  3. search_findings：FTS5 关键词 + 符号反查 + 类型过滤（生命周期衰减排序）
  4. get_findings_by_symbols：符号交集查询（供 query.py 的 doc_graph_search join）
  5. export_findings / import_findings：parser 全量重建时的防丢失通道
  6. 生命周期机制（2026-10-10，借鉴 Hindsight observations 证据模型）：
     evidence_count 证据计数 + last_confirmed 最近确认时间，召回时衰减排序，
     解决"结论只进不出、库自我污染"

与 node/edge 表的关系：完全独立。node/edge/doc_fts 由 parser.py 全量重建管理，
finding 三表由本模块在线写入管理，parser 重建时通过 export/import 保留。
"""

from __future__ import annotations
import os, sys, json, sqlite3, re, hashlib, subprocess, threading
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(SCRIPT_DIR, "doc_graph.db")
# cppsg 代码图谱：与 query.py 同默认（上级目录 semantic_graph_full.db）
CPPSG_DB = os.environ.get("CPP_GRAPH_DB",
                          os.path.join(SCRIPT_DIR, "..", "semantic_graph_full.db"))

# ftype 合法值（工程语义裁剪自 TencentDB-Agent-Memory 的 L1 atom 分类）
FTYPES = ("fact", "constraint", "decision", "lesson", "risk")
STATUSES = ("active", "stale", "revoked")
CONFIDENCES = ("confirmed", "suspected")

# 中英技术同义表：查询自动扩展（2026-08-18 LLM 路线决策的落地——语义理解分层：
# 调用侧 AI 负责自由改写（工具描述引导），服务端同义表覆盖高频技术口语对照，
# 均为零成本确定性方案；云 LLM API 不引入，因为 MCP 调用方本身就是 LLM）
SYNONYMS = {
    "崩溃": ["crash", "abort", "panic", "崩", "挂", "挂掉", "异常退出"],
    "挂": ["崩溃", "crash", "挂掉"],
    "失败": ["fail", "failure", "错误", "error"],
    "报错": ["错误", "error", "失败", "fail"],
    "超时": ["timeout", "超时时间"],
    "阻塞": ["block", "卡死", "卡住", "hang"],
    "升级": ["upgrade", "update", "刷写", "flash", "更新"],
    "回滚": ["rollback", "回退", "恢复"],
    "重启": ["reboot", "restart", "重新启动"],
    "校验": ["验证", "verify", "check", "检查"],
    "签名": ["signature", "验签"],
    "冲突": ["conflict", "碰撞"],
    "覆盖": ["overwrite", "覆写"],
    "误报": ["false", "正报", "错误告警"],
    "生命周期": ["lifecycle", "状态机", "state"],
    "架构": ["architecture", "设计", "结构"],
}
# 反向索引：值 → 键（"crash" 查询也扩展出 "崩溃"）
_SYNONYM_INDEX: dict[str, list[str]] = {}
for _k, _vs in SYNONYMS.items():
    for _v in _vs:
        _SYNONYM_INDEX.setdefault(_v, []).append(_k)


def expand_synonyms(keyword: str) -> str:
    """关键词同义扩展：命中同义表的词补出对照词（大小写不敏感）。

    只扩展，不替换——原词保底命中，同义词增加召回面。
    """
    extra: list[str] = []
    lowered = (keyword or "").lower()
    for word, alts in {**SYNONYMS, **_SYNONYM_INDEX}.items():
        if word.lower() in lowered:
            for alt in alts:
                if alt.lower() not in lowered:
                    extra.append(alt)
    return extra


def _preprocess_cjk_for_fts(text: str) -> str:
    """FTS 写入预处理：CJK 逐字 + camelCase/snake_case 标识符拆分。

    拆分让子串词可命中（存 "kApplicationErrorMap" 后查 "application" 能找到）。
    查询侧 _fts_tokens 做同样的拆分，保证写入/查询对称。
    """
    text = text or ""
    # snake_case → 空格
    text = text.replace("_", " ")
    # camelCase 边界插入空格（kApplicationErrorMap → k Application Error Map）
    text = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', text)
    # CJK 字符间插入空格（unicode61 逐字分词）
    return re.sub(r'([\u4e00-\u9fff])(?=[\u4e00-\u9fff])', r'\1 ', text)


def _ensure_schema(conn: sqlite3.Connection):
    """幂等建表：finding 三表不存在则创建（parser 重建后/老库升级均安全）"""
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS finding (
            id          TEXT PRIMARY KEY,
            ftype       TEXT NOT NULL,
            title       TEXT NOT NULL,
            detail      TEXT DEFAULT '',
            symbols     TEXT DEFAULT '[]',
            source      TEXT DEFAULT '',
            status      TEXT DEFAULT 'active',
            confidence  TEXT DEFAULT 'confirmed',
            tags        TEXT DEFAULT '[]',
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS finding_symbol (
            finding_id  TEXT NOT NULL,
            symbol_name TEXT NOT NULL,
            PRIMARY KEY (finding_id, symbol_name)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_fs_symbol ON finding_symbol(symbol_name)")
    try:
        c.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS finding_fts USING fts5(
                finding_id, title, detail, tags,
                tokenize='unicode61'
            )
        """)
    except Exception as e:
        print(f"[finding_store] finding_fts 创建跳过: {e}", file=sys.stderr)
    conn.commit()


def _ensure_memory_metadata(conn):
    """Additive migration: legacy findings belong to the original ADC4 corpus."""
    conn.execute("BEGIN IMMEDIATE")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(finding)")}
    for name, spec in {
        "project_id": "TEXT NOT NULL DEFAULT 'adc4'",
        "scope": "TEXT NOT NULL DEFAULT 'project'",
        "revision": "TEXT NOT NULL DEFAULT ''",
        "conditions": "TEXT NOT NULL DEFAULT ''",
        "source_document_id": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE finding ADD COLUMN {name} {spec}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_finding_project ON finding(project_id, status)")
    conn.execute("""CREATE TABLE IF NOT EXISTS finding_revision (
        finding_id TEXT NOT NULL, snapshot_hash TEXT NOT NULL, snapshot TEXT NOT NULL,
        saved_at TEXT NOT NULL, PRIMARY KEY(finding_id,snapshot_hash))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS finding_evidence (
        finding_id TEXT NOT NULL, evidence_key TEXT NOT NULL, content_hash TEXT NOT NULL,
        source TEXT NOT NULL, confirmed_at TEXT NOT NULL,
        PRIMARY KEY(finding_id, evidence_key, content_hash))""")
    conn.commit()


def _project(project_id=None):
    return project_id or os.environ.get("DOC_GRAPH_PROJECT", "adc4")


_INIT_LOCK = threading.Lock()
_REQUIRED_FINDING_TABLES = (
    "finding",
    "finding_symbol",
    "finding_fts",
    "finding_revision",
    "finding_evidence",
)
_REQUIRED_FINDING_COLUMNS = (
    "embedding",
    "evidence_count",
    "last_confirmed",
    "project_id",
    "scope",
    "revision",
    "conditions",
    "source_document_id",
)


def _open_readonly_conn(db_path: str = DEFAULT_DB) -> sqlite3.Connection:
    """打开短连接只读 SQLite（mode=ro + query_only=ON，不用 immutable）。"""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        return conn
    except Exception:
        conn.close()
        raise


def _finding_schema_ready(conn: sqlite3.Connection) -> bool:
    """只读校验 finding 必需表、FTS 与迁移列是否已就绪。"""
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if not all(t in tables for t in _REQUIRED_FINDING_TABLES):
        return False
    columns = {r[1] for r in conn.execute("PRAGMA table_info(finding)").fetchall()}
    return all(c in columns for c in _REQUIRED_FINDING_COLUMNS)


def _get_readonly_conn(db_path: str = DEFAULT_DB) -> sqlite3.Connection:
    """成熟库走只读连接免写锁；仅缺库或旧结构经进程锁调原写工厂初始化。"""
    if os.path.exists(db_path):
        conn = _open_readonly_conn(db_path)
        try:
            if _finding_schema_ready(conn):
                return conn
        except Exception:
            conn.close()
            raise
        conn.close()
    with _INIT_LOCK:
        if os.path.exists(db_path):
            conn = _open_readonly_conn(db_path)
            try:
                if _finding_schema_ready(conn):
                    return conn
            except Exception:
                conn.close()
                raise
            conn.close()
        init_conn = _get_conn(db_path)
        init_conn.close()
        return _open_readonly_conn(db_path)


def _get_conn(db_path: str = DEFAULT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    # WAL：降低 MCP 在线写入与 parser 重建的锁冲突
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    _ensure_schema(conn)
    _ensure_embedding_column(conn)
    _ensure_lifecycle_columns(conn)
    _ensure_memory_metadata(conn)
    return conn


def _make_id(title: str) -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    h = hashlib.md5(title.encode("utf-8")).hexdigest()[:4]
    return f"finding:{ts}-{h}"


def _fts_tokens(keyword: str) -> str:
    """关键词 → FTS5 MATCH 表达式（与写入预处理 _preprocess_cjk_for_fts 对称：
    CJK 逐字 + camelCase/snake_case 拆分后 OR 连接）"""
    keyword = (keyword or "").replace("_", " ")
    keyword = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', keyword)
    tokens = re.findall(r'[A-Za-z]+|\d+|[\u4e00-\u9fff]+', keyword)
    parts = []
    for t in tokens:
        if re.match(r'^[\u4e00-\u9fff]+$', t):
            parts.extend(list(t))
        else:
            parts.append(t.lower())
    return " OR ".join(parts)


def record_finding(title: str, detail: str = "", ftype: str | None = None,
                   symbols: list[str] | None = None, source: str = "",
                   tags: list[str] | None = None, confidence: str | None = None,
                   db_path: str = DEFAULT_DB, *, project_id: str | None = None,
                   scope: str | None = None, revision: str | None = None,
                   conditions: str | None = None, evidence_key: str = "",
                   source_document_id: str | None = None) -> dict:
    """Idempotent per-project record. Editing is not independent validation.

    Explicit confirmed requires a source plus a caller-supplied evidence key;
    keys deduplicate retries for the same content. Claims remain caller reports.
    """
    import uuid
    title = (title or "").strip()
    if not title:
        return {"error": "title 不能为空"}
    if ftype is not None and ftype not in FTYPES:
        return {"error": "invalid ftype"}
    if confidence is not None and confidence not in CONFIDENCES:
        return {"error": "invalid confidence"}
    if scope is not None and scope not in ("project", "portable"):
        return {"error": "scope must be project or portable"}
    project_id = _project(project_id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = _get_conn(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM finding WHERE project_id=? AND title=?",
                           (project_id, title)).fetchone()
        if old and old["status"] in ("revoked", "superseded"):
            return {"error": "historical finding cannot be silently revived; use a new title"}
        def prior(key, value, default):
            return value if value is not None else (old[key] if old else default)
        new_detail = detail or (old["detail"] if old else "")
        new_source = source or (old["source"] if old else "")
        new_symbols = sorted(set(symbols or (json.loads(old["symbols"] or "[]") if old else [])))
        new_tags = prior("tags", tags, [])
        if isinstance(new_tags, str):
            new_tags = json.loads(new_tags or "[]")
        new_scope = prior("scope", scope, "project")
        new_revision = prior("revision", revision, "")
        new_conditions = prior("conditions", conditions, "")
        new_doc = prior("source_document_id", source_document_id, "")
        if new_scope == "portable" and (not new_conditions or not new_source):
            return {"error": "portable knowledge requires conditions and source"}
        payload = json.dumps([title, new_detail, new_symbols, new_revision, new_conditions, new_doc],
                             ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        old_payload = (json.dumps([old["title"], old["detail"], json.loads(old["symbols"] or "[]"),
                                  old["revision"], old["conditions"], old["source_document_id"]], ensure_ascii=False, sort_keys=True)
                       if old else None)
        changed = old_payload != payload
        new_confidence = confidence or ((old["confidence"] if not changed else "suspected")
                                        if old else "suspected")
        if confidence == "confirmed" and (not evidence_key.strip() or not source.strip()):
            return {"error": "confirmed requires source and an explicit evidence_key"}
        fid = old["id"] if old else "finding:" + uuid.uuid4().hex
        count = (old["evidence_count"] or 0) if old and not changed else 0
        last = old["last_confirmed"] if old and not changed else None
        if confidence == "confirmed":
            conn.execute("INSERT OR IGNORE INTO finding_evidence VALUES(?,?,?,?,?)",
                         (fid, evidence_key, digest, source, now))
            count = conn.execute("SELECT COUNT(*) FROM finding_evidence WHERE finding_id=? AND content_hash=?",
                                 (fid, digest)).fetchone()[0]
            last = now
        values = (ftype or (old["ftype"] if old else "fact"), title, new_detail,
                  json.dumps(new_symbols, ensure_ascii=False), new_source,
                  new_confidence, json.dumps(new_tags, ensure_ascii=False), now,
                  count, last, project_id, new_scope, new_revision, new_conditions, new_doc)
        if old:
            if changed:
                snapshot = dict(old)
                snapshot.pop("embedding", None)
                snapshot = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
                conn.execute("INSERT OR IGNORE INTO finding_revision VALUES(?,?,?,?)",
                             (fid, hashlib.sha256(snapshot.encode()).hexdigest(), snapshot, now))
            conn.execute("""UPDATE finding SET ftype=?,title=?,detail=?,symbols=?,source=?,
                confidence=?,tags=?,updated_at=?,evidence_count=?,last_confirmed=?,project_id=?,
                scope=?,revision=?,conditions=?,source_document_id=?,embedding=CASE WHEN ? THEN NULL ELSE embedding END,
                status=CASE WHEN ? THEN 'active' ELSE status END
                WHERE id=?""", (*values, changed, bool(new_doc and changed), fid))
        else:
            conn.execute("""INSERT INTO finding(ftype,title,detail,symbols,source,confidence,tags,
                updated_at,evidence_count,last_confirmed,project_id,scope,revision,conditions,source_document_id,id,created_at,status)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active')""", (*values, fid, now))
        conn.execute("DELETE FROM finding_symbol WHERE finding_id=?", (fid,))
        conn.executemany("INSERT INTO finding_symbol VALUES(?,?)", [(fid, x) for x in new_symbols])
        conn.execute("DELETE FROM finding_fts WHERE finding_id=?", (fid,))
        conn.execute("INSERT INTO finding_fts VALUES(?,?,?,?)", (fid,
                     _preprocess_cjk_for_fts(title), _preprocess_cjk_for_fts(new_detail),
                     _preprocess_cjk_for_fts(json.dumps(new_tags, ensure_ascii=False))))
        conn.commit()
        return {"action": "updated" if old else "created", "id": fid,
                "project_id": project_id, "scope": new_scope, "confidence": new_confidence,
                "evidence_count": count, "symbols_anchored": len(new_symbols),
                "evidence_semantics": "caller-reported validation, not independently verified by MCP"}
    finally:
        conn.close()


def _row_to_finding(r: sqlite3.Row) -> dict:
    d = dict(r)
    d.pop("embedding", None)  # BLOB 不外发
    for k in ("symbols", "tags"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except (json.JSONDecodeError, TypeError):
            d[k] = []
    return d


def backfill_embeddings(db_path: str = DEFAULT_DB) -> int:
    """给存量无向量的 finding 补算 embedding（升级部署时跑一次）。"""
    conn = _get_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT id, title, detail FROM finding WHERE embedding IS NULL").fetchall()
        n = 0
        for r in rows:
            emb = _embed_one(f"{r['title']}。{r['detail']}" if r["detail"] else r["title"])
            if emb is not None:
                conn.execute("UPDATE finding SET embedding=? WHERE id=?", (emb, r["id"]))
                n += 1
        conn.commit()
        return n
    finally:
        conn.close()


def search_findings_with_total(
    keyword: str = "", symbol: str = "", ftype: str = "",
    status: str = "active",
    limit: int = 10, db_path: str = DEFAULT_DB, *,
    project_id: str | None = None, include_portable: bool = False,
) -> tuple[list[dict], set[str]]:
    """检索经验结论并返回 (top_limit_items, all_matched_ids_in_scope)。"""
    conn = _get_readonly_conn(db_path)
    try:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        ph = ",".join("?" * len(statuses))
        sql = f"SELECT * FROM finding WHERE status IN ({ph})"
        params: list = list(statuses)
        sql += " AND (project_id=?" + (" OR scope='portable'" if include_portable else "") + ")"
        params.append(_project(project_id))

        if ftype:
            sql += " AND ftype = ?"
            params.append(ftype)

        if symbol:
            sql += """ AND id IN (
                SELECT finding_id FROM finding_symbol WHERE symbol_name LIKE ?)"""
            params.append(f"%{symbol}%")

        rows = conn.execute(sql, params).fetchall()

        if not keyword:
            # 生命周期衰减排序：加成（证据+新鲜度）优先，同分再看更新时间
            rows = sorted(rows, key=lambda r: (_lifecycle_boost(r), r["updated_at"] or ""),
                          reverse=True)
            return [_row_to_finding(r) for r in rows[:limit]], {r["id"] for r in rows}

        # ── 词法路：finding_fts MATCH 命中 id 集合（含同义表扩展）──
        expanded = " ".join([keyword] + expand_synonyms(keyword))
        match = _fts_tokens(expanded)
        lexical_ids: set[str] = set()
        lexical_scores = {}
        if match:
            try:
                fts_rows = conn.execute(
                    "SELECT finding_id,bm25(finding_fts) AS relevance FROM finding_fts WHERE finding_fts MATCH ? ORDER BY relevance",
                    (match,)).fetchall()
                lexical_ids = {r["finding_id"] for r in fts_rows}
                lexical_scores = {r["finding_id"]: r["relevance"] for r in fts_rows}
            except Exception as e:
                print(f"[finding_store] 词法路异常（跳过该路）: {e}", file=sys.stderr)

        # ── 向量路：查询向量 vs 候选行 embedding 余弦 ──
        # 实测边界（2026-08-18, bge-small-zh-v1.5）：对"短中文查询 vs 短技术结论"，
        # 绝对相似度与负例校准 margin 均无判别力（无关词 0.457 vs "程序挂了" 0.488，
        # 排序对但无法设阈值分离，详见 04_phase2_plan.md 实测数据）。故向量路定位为
        # 【排序增强】而非独立召回源：仅在词法路有命中时对命中集做语义加权排序；
        # 词法零命中时不召回，避免"最不相关里挑最相关"的垃圾结果。
        # finding 库规模化后换 bge-m3/bge-base 可重新评估独立召回。
        vector_candidates = [r for r in rows if r["id"] in lexical_ids and r["embedding"]]
        qblob = _embed_one(keyword, mode="query") if vector_candidates else None
        vec_scored: list[tuple[float, str]] = []
        if qblob is not None:
            for r in vector_candidates:
                sim = _cos_blob(qblob, r["embedding"])
                vec_scored.append((sim, r["id"]))
            vec_scored.sort(reverse=True)
        vector_ids = [fid for _, fid in vec_scored[:limit * 2]]

        # ── RRF 融合（词法命中为基础，向量增强排序；两路皆空则无结果）──
        if not lexical_ids and not vector_ids:
            return [], set()
        by_id = {r["id"]: r for r in rows}
        matched_ids = {fid for fid in lexical_ids if fid in by_id}
        if not matched_ids:
            return [], set()
        lexical_ranked = [r["id"] for r in
                          sorted((r for r in rows if r["id"] in lexical_ids),
                                 key=lambda r: (0 if keyword.lower() in (r["title"] + " " + r["detail"]).lower() else 1,
                                                lexical_scores.get(r["id"], 0), -_lifecycle_boost(r)))]
        fused = _rrf_merge(lexical_ranked, vector_ids, limit=limit)

        # 生命周期衰减：RRF 分乘 (1 + 0.5*加成)——证据充分/新鲜者接近名次内上浮，
        # 不改变 RRF 大名次格局（RRF 分差远大于 0.5 加成的量级差异被限制在邻名次）
        scored = [(s * (1.0 + 0.5 * _lifecycle_boost(by_id[fid])), fid)
                  for fid, s in fused if fid in by_id]
        scored.sort(reverse=True)
        return [_row_to_finding(by_id[fid]) for _, fid in scored], matched_ids
    finally:
        conn.close()


def search_findings(keyword: str = "", symbol: str = "", ftype: str = "",
                    status: str = "active",
                    limit: int = 10, db_path: str = DEFAULT_DB, *,
                    project_id: str | None = None, include_portable: bool = False) -> list[dict]:
    """检索经验结论：关键词（FTS5 词法 + 向量语义 RRF 融合）/ 符号锚定 / 类型 可组合。

    词法路命中字面词（符号名/崩溃），向量路命中同义改述（"程序挂了"→"崩溃"）。
    向量依赖 fastembed，不可用时自动降级为纯词法，不硬失败。
    """
    items, _ = search_findings_with_total(
        keyword=keyword, symbol=symbol, ftype=ftype, status=status,
        limit=limit, db_path=db_path, project_id=project_id,
        include_portable=include_portable,
    )
    return items


def get_findings_by_symbols_with_total(
    symbol_names: list[str],
    limit_per_symbol: int = 3,
    db_path: str = DEFAULT_DB, *,
    project_id: str | None = None,
    max_items: int | None = None,
) -> tuple[list[dict], set[str]]:
    """按符号名集合批量取锚定的 findings 并返回 (capped_items, all_matched_ids)。"""
    if not symbol_names:
        return [], set()
    names = set()
    for s in symbol_names:
        if not s:
            continue
        base = s[7:] if s.startswith("symbol:") else s
        names.add(base)
        names.add(base.split("::")[0])  # ClassName::Method → 也匹配 ClassName 锚定
    if not names:
        return [], set()

    conn = _get_readonly_conn(db_path)
    try:
        ph = ",".join("?" * len(names))
        rows = conn.execute(f"""
            SELECT f.* FROM finding f
            JOIN finding_symbol fs ON fs.finding_id = f.id
            WHERE fs.symbol_name IN ({ph}) AND f.status='active' AND f.project_id=?
            ORDER BY f.updated_at DESC
        """, list(names) + [_project(project_id)]).fetchall()
        # 去重（一个 finding 锚定多个符号时 join 出多行）
        seen, uniq = set(), []
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                uniq.append(r)
        # 生命周期衰减排序：加成优先，同分再看更新时间
        uniq.sort(key=lambda r: (_lifecycle_boost(r), r["updated_at"] or ""), reverse=True)
        cap = max_items if max_items is not None else max(limit_per_symbol * len(names), 10)
        return [_row_to_finding(r) for r in uniq[:cap]], seen
    finally:
        conn.close()


def get_findings_by_symbols(symbol_names: list[str],
                            limit_per_symbol: int = 3,
                            db_path: str = DEFAULT_DB, *,
                            project_id: str | None = None) -> list[dict]:
    """按符号名集合批量取锚定的 findings（供 doc_graph_search join 用）。

    匹配规则：finding_symbol.symbol_name 与传入名相等，或互为 ClassName::Method
    的同类前缀（如 finding 锚定 QueryBootChain，BFS 收集到同名符号）。
    """
    items, _ = get_findings_by_symbols_with_total(
        symbol_names, limit_per_symbol=limit_per_symbol,
        db_path=db_path, project_id=project_id,
    )
    return items


def revoke_finding(finding_id: str, reason: str = "",
                   db_path: str = DEFAULT_DB) -> dict:
    """撤销一条经验结论（status → revoked）。

    2026-10-23 评审修复（P1-1）：状态机一直画着 active→revoked 转移但全系统
    无任何可达路径——错误结论（如被后续实证推翻的推断）只能靠新结论对冲，
    旧错误条目永远 active 可召回（B110 互斥结论对实证）。

    revoked 不进默认召回（search 默认 status="active,stale"），但保留审计入口
    （status="revoked" 显式查询可回溯），与"只进不出"治理目标闭环。
    """
    conn = _get_conn(db_path)
    try:
        row = conn.execute("SELECT id, status, title FROM finding WHERE id=?",
                           (finding_id,)).fetchone()
        if not row:
            return {"error": f"finding 不存在: {finding_id}"}
        if row["status"] == "revoked":
            return {"action": "noop", "id": finding_id, "note": "已是 revoked"}
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        marker = f"\n\n======【revoked {now}】{reason or '人工撤销'}======"
        conn.execute("UPDATE finding SET status='revoked', updated_at=?, "
                     "detail=detail || ? WHERE id=?", (now, marker, finding_id))
        conn.commit()
        return {"action": "revoked", "id": finding_id,
                "title": row["title"], "reason": reason}
    finally:
        conn.close()


# ─── stale 自动检测（T7）──────────────────────────────────────

def _is_code_symbol(name: str) -> bool:
    """锚定是否为 C++ 代码符号（而非服务名/文件名/工具名等运维对象）。

    判据：含 '.'（.service/.sh/.py 文件/服务名特征）→ 非代码符号，跳过 stale 检测。
    C++ 标识符特征：字母数字 + :: + _ + ~。
    """
    return bool(name) and "." not in name and re.match(r'^[A-Za-z_][\w:~]*$', name)


# 域外锚定注册表（2026-10-22 定）：这些模式是 MCU 串口/芯片/寄存器日志标识符，
# 永远不会出现在任何代码库里，cppsg 存在性判据对它们无效——freshness 误标 14 条
# findings 的根因之一。命中即整体豁免 stale 检测（无法判定 ≠ 已失效）。
_OUT_OF_DOMAIN_RE = re.compile(
    r"^(TLF\d+|MucRst|SocPwrCtrl\w*|DUS_ERR_VSC|dusIOWrite|hvrtos_vscdlib)$"
)

# 仓库级兜底检索根（2026-10-22 定）：cppsg 只覆盖 ap-aa/app 业务模块，
# BSW（dm/DoIP 栈，如 Conversation/UDPHandler）、SDK、工具链脚本符号全部查空——
# "不在 cppsg" ≠ "已删除"。仅在全部锚定符号 cppsg 查空时才逐符号兜底 grep。
_REPO_SEARCH_ROOTS = [
    "/mnt/code1/adc4.0",
    "/mnt/code1/cpp_semantic_graph",
    os.path.expanduser("~/.codebuddy"),
]
_REPO_GREP_ARGS = (
    ["grep", "-rlF", "-m1", "--no-messages",
     "--include=*.h", "--include=*.hpp", "--include=*.cpp",
     "--include=*.cc", "--include=*.py", "--include=*.sh",
     "--exclude-dir=.git", "--exclude-dir=out", "--exclude-dir=toolchains",
     "--exclude-dir=build_logs", "--exclude-dir=node_modules"]
)


def _symbol_exists_in_repo(symbol_name: str, cache: dict) -> bool:
    """仓库级兜底存在性判据：符号字符串出现在任一检索根的源码文件里即视为存在。

    全名（Class::method）优先精确匹配定义/调用点；全名查空再用短名（method）
    兜底——短名命中偏宽松，但 stale 误标的代价（AI 无视有效结论）高于漏标，
    与 _symbol_exists_in_cppsg 的宽松原则一致。仅 check_freshness 在
    cppsg 全查空时调用，单次运行经 cache 去重。
    """
    base = symbol_name[7:] if symbol_name.startswith("symbol:") else symbol_name
    if base in cache:
        return cache[base]
    found = False
    for probe in dict.fromkeys([base, base.split("::")[-1]]):
        if not probe:
            continue
        try:
            r = subprocess.run(_REPO_GREP_ARGS + [probe] + _REPO_SEARCH_ROOTS,
                               capture_output=True, timeout=60)
            if r.stdout.strip():
                found = True
                break
        except (subprocess.TimeoutExpired, OSError):
            continue  # 单符号检索失败按未找到处理，交由上层 all_gone 判定
    cache[base] = found
    return found


def _symbol_exists_in_cppsg(symbol_name: str, cppsg_conn: sqlite3.Connection) -> bool:
    """符号在 cppsg 代码图谱中是否存在（宽松判定，三级匹配）。

    宽松原则：LIKE 短名也算存在——stale 误标的代价（AI 无视有效结论）
    高于漏标（过期结论多留一会儿），宁可漏标。
    """
    base = symbol_name[7:] if symbol_name.startswith("symbol:") else symbol_name
    short = base.split("::")[-1]

    # Level 1: 精确匹配
    if cppsg_conn.execute(
            "SELECT 1 FROM node WHERE name = ? AND type IN ('class','struct','function') LIMIT 1",
            (short,)).fetchone():
        return True
    # Level 2: ClassName::Method 拆分
    if "::" in base:
        cls, method = base.rsplit("::", 1)
        if cppsg_conn.execute(
                "SELECT 1 FROM node WHERE name = ? AND parent_class = ? LIMIT 1",
                (method, cls)).fetchone():
            return True
    # Level 3: 短名 LIKE（宽松兜底）
    if cppsg_conn.execute(
            "SELECT 1 FROM node WHERE name LIKE ? LIMIT 1",
            (f"%{short}%",)).fetchone():
        return True
    return False


def check_freshness(db_path: str = DEFAULT_DB, cppsg_db_path: str = CPPSG_DB) -> dict:
    """检测 finding 锚定符号在 cppsg 的存在性，幂等双向状态迁移。

    三层判定（2026-10-22 起，修正"BSW/日志域符号误标 stale"缺陷）：
      0. 域外豁免：锚定全部命中域外注册表（MCU 日志/芯片标识）→ 无法判定，
         不标 stale；已是 stale 的恢复 active（历史误标矫正路径）
      1. cppsg 存在性（原逻辑）：全部锚定符号消失 → active → stale
      2. 仓库级兜底：cppsg 全查空时逐符号 grep 检索根（BSW/SDK/工具链域），
         任一符号在仓库源码中出现 → 视为存在，不标 stale
    stale 且任一符号回归（1/2 层任一判活）→ stale → active（自动恢复）

    Returns:
        {"checked": n, "stale_marked": n, "recovered": n,
         "detail": [{id, title, from, to, missing_symbols, reason}]}
    """
    if not os.path.exists(cppsg_db_path):
        return {"error": f"cppsg 数据库不存在: {cppsg_db_path}"}

    conn = _get_conn(db_path)
    cppsg_conn = sqlite3.connect(cppsg_db_path)
    cppsg_conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("""
            SELECT f.id, f.title, f.status, f.symbols
            FROM finding f WHERE f.status IN ('active', 'stale') AND f.project_id=? AND COALESCE(f.source_document_id,'')=''
        """, (_project(),)).fetchall()

        result = {"checked": len(rows), "stale_marked": 0, "recovered": 0, "detail": []}
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        repo_cache: dict = {}
        for r in rows:
            try:
                symbols = json.loads(r["symbols"] or "[]")
            except (json.JSONDecodeError, TypeError):
                symbols = []
            # 只检测代码符号锚定；服务名/文件名等运维锚定不适用 cppsg 存在性判据
            # 域外注册表命中的（MCU 日志/芯片标识）同样豁免——它们不在任何代码库里
            symbols = [s for s in symbols
                       if _is_code_symbol(s) and not _OUT_OF_DOMAIN_RE.match(s)]
            if not symbols:
                # 全部锚定在判据适用域外 → 无法判定时效，不标 stale；
                # 已是 stale 的必为历史误标（本逻辑下不可能标出），恢复 active
                if r["status"] == "stale":
                    conn.execute("UPDATE finding SET status='active', updated_at=? WHERE id=?",
                                 (now, r["id"]))
                    result["recovered"] += 1
                    result["detail"].append({"id": r["id"], "title": r["title"],
                                             "from": "stale", "to": "active",
                                             "missing_symbols": [],
                                             "reason": "out_of_domain"})
                continue  # 无可判定锚定的结论跳过

            missing = [s for s in symbols if not _symbol_exists_in_cppsg(s, cppsg_conn)]
            if len(missing) == len(symbols):
                # cppsg 全查空 ≠ 已删除：BSW/SDK/工具链域符号做仓库级兜底确认
                missing = [s for s in missing
                           if not _symbol_exists_in_repo(s, repo_cache)]
            all_gone = len(missing) == len(symbols)

            if all_gone and r["status"] == "active":
                conn.execute("UPDATE finding SET status='stale', updated_at=? WHERE id=?",
                             (now, r["id"]))
                result["stale_marked"] += 1
                result["detail"].append({"id": r["id"], "title": r["title"],
                                         "from": "active", "to": "stale",
                                         "missing_symbols": missing,
                                         "reason": "symbols_gone"})
            elif not all_gone and r["status"] == "stale":
                # 恢复 active = 锚定符号回归 = 一次证据支持：计数+1 并刷新确认时间
                conn.execute("UPDATE finding SET status='active', updated_at=? WHERE id=?",
                             (now, r["id"]))
                result["recovered"] += 1
                result["detail"].append({"id": r["id"], "title": r["title"],
                                         "from": "stale", "to": "active",
                                         "missing_symbols": missing,
                                         "reason": "symbol_back"})
        conn.commit()
        return result
    finally:
        conn.close()
        cppsg_conn.close()


# ─── 向量语义检索（T8，fastembed 可选依赖，不可用时自动降级）───

_EMBED_MODEL = None          # lazy 单例（HTTP 常驻进程只加载一次）
_EMBED_MODEL_STATE = "uninit"  # uninit | ready | unavailable
# 模型可配置（默认 bge-small-zh：向量仅做排序增强，小模型排序可靠且省 10 倍资源。
# 实验结论 2026-08-18：e5-large(560M) 校准 margin -0.041 仍不可分离且排序反而出错——
# "短查询 vs 短结论"的语义判别不是 encoder 量级问题，需 LLM 查询改写路线，见 04_phase2_plan.md）
EMBED_MODEL_NAME = os.environ.get("DOC_GRAPH_EMBED_MODEL", "BAAI/bge-small-zh-v1.5")
EMBED_DIM = int(os.environ.get("DOC_GRAPH_EMBED_DIM", "512"))
# bge 系列不需要前缀；切 e5 系列时设 DOC_GRAPH_EMBED_QUERY_PREFIX="query: " 等
EMBED_QUERY_PREFIX = os.environ.get("DOC_GRAPH_EMBED_QUERY_PREFIX", "")
EMBED_DOC_PREFIX = os.environ.get("DOC_GRAPH_EMBED_DOC_PREFIX", "")
# 模型缓存固定到家目录（fastembed 0.8 默认在 /tmp，重启即丢，需联网重下——不可接受）
EMBED_CACHE_DIR = os.environ.get("DOC_GRAPH_MODEL_CACHE",
                                 os.path.expanduser("~/.cache/fastembed"))
os.makedirs(EMBED_CACHE_DIR, exist_ok=True)


def _get_embed_model():
    if os.environ.get("DOC_GRAPH_EMBED_ENABLED", "1") == "0":
        return None
    """lazy 加载 embedding 模型。失败标记 unavailable，后续调用直接跳过。"""
    global _EMBED_MODEL, _EMBED_MODEL_STATE
    if _EMBED_MODEL_STATE == "ready":
        return _EMBED_MODEL
    if _EMBED_MODEL_STATE == "unavailable":
        return None
    try:
        from fastembed import TextEmbedding
        _EMBED_MODEL = TextEmbedding(model_name=EMBED_MODEL_NAME, cache_dir=EMBED_CACHE_DIR)
        _EMBED_MODEL_STATE = "ready"
        return _EMBED_MODEL
    except Exception as e:
        _EMBED_MODEL_STATE = "unavailable"
        print(f"[finding_store] fastembed 不可用，向量检索降级关闭: {e}", file=sys.stderr)
        return None


def _embed_one(text: str, mode: str = "doc") -> bytes | None:
    """文本 → 归一化向量（float32 序列化为 BLOB）。失败返回 None。

    mode: "doc"（结论入库，passage 前缀）| "query"（检索查询，query 前缀）。
    e5 系列模型规范要求区分前缀；bge 系列前缀设为空串即可。
    """
    model = _get_embed_model()
    if model is None or not text:
        return None
    prefix = EMBED_QUERY_PREFIX if mode == "query" else EMBED_DOC_PREFIX
    try:
        import struct
        vec = next(iter(model.embed([prefix + text[:1024]])))  # 截断防长文本（m3/e5 上限 512k token）
        # L2 归一化 → 余弦相似退化为点积
        norm = sum(x * x for x in vec) ** 0.5
        if norm == 0:
            return None
        return struct.pack(f'{len(vec)}f', *[x / norm for x in vec])
    except Exception as e:
        print(f"[finding_store] embed 失败: {e}", file=sys.stderr)
        return None


def _cos_blob(blob_a: bytes, blob_b: bytes) -> float:
    """两个归一化向量 BLOB 的点积（即余弦相似度）。长度不等返回 0。"""
    import struct
    n = min(len(blob_a), len(blob_b)) // 4
    if n == 0:
        return 0.0
    a = struct.unpack(f'{n}f', blob_a[:n * 4])
    b = struct.unpack(f'{n}f', blob_b[:n * 4])
    return sum(x * y for x, y in zip(a, b))


def _ensure_embedding_column(conn: sqlite3.Connection):
    """finding 表幂等追加 embedding 列（存量行为 NULL，检索时跳过）。"""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(finding)")]
    if "embedding" not in cols:
        conn.execute("ALTER TABLE finding ADD COLUMN embedding BLOB")
        conn.commit()


# ─── 生命周期机制（evidence_count / last_confirmed，2026-10-10）───
# 动机：finding 只进不出 → 库越大噪音召回越多（自我污染），且无时间衰减刹车。
# 借鉴 Hindsight observations 模型：新证据不覆盖旧信念，而是强化（计数）+ 记录确认时间。
# 三个"被证据支持"事件刷新 last_confirmed：①record 同 title 幂等更新（再验证）
# ②freshness 检测 stale→active 恢复（锚定符号回归）③新建（初建即 1 次证据）。
# 纯检测（check_freshness 确认 active 不变）不刷新，避免周期任务稀释语义。

_LIFECYCLE_EVIDENCE_CAP = 10   # 证据计数封顶（防老结论无限加权）
_LIFECYCLE_DECAY_DAYS = 180    # 新鲜度线性衰减窗口（天）


def _ensure_lifecycle_columns(conn: sqlite3.Connection):
    """finding 表幂等追加 evidence_count / last_confirmed 列（照 embedding 列先例）。"""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(finding)")]
    changed = False
    if "evidence_count" not in cols:
        conn.execute("ALTER TABLE finding ADD COLUMN evidence_count INTEGER DEFAULT 0")
        changed = True
    if "last_confirmed" not in cols:
        conn.execute("ALTER TABLE finding ADD COLUMN last_confirmed TEXT")
        changed = True
    if changed:
        conn.commit()


def _parse_db_time(s: str | None) -> "datetime | None":
    """解析 DB 时间字段（兼容历史多种格式），失败返回 None。"""
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            continue
    return None


def _lifecycle_boost(row) -> float:
    """生命周期排序加成，范围 0~1：0.4*证据归一 + 0.6*新鲜度。

    证据：min(evidence_count, cap)/cap；新鲜度：max(0, 1 - 距最近确认天数/180)，
    "最近确认"取 max(last_confirmed, updated_at)。被反复验证的结论浮上来，
    长期未确认的自然沉底——排序层面实现"库自我污染"的刹车。
    """
    ev = row["evidence_count"] if "evidence_count" in row.keys() else 0
    try:
        ev = min(int(ev or 0), _LIFECYCLE_EVIDENCE_CAP)
    except (TypeError, ValueError):
        ev = 0
    lc = _parse_db_time(row["last_confirmed"] if "last_confirmed" in row.keys() else None)
    ua = _parse_db_time(row["updated_at"] if "updated_at" in row.keys() else None)
    latest = lc  # Editing or symbol existence is not validation.
    if latest is None:
        recency = 0.0
    else:
        days = (datetime.now() - latest).total_seconds() / 86400.0
        recency = max(0.0, 1.0 - max(0.0, days) / _LIFECYCLE_DECAY_DAYS)
    return 0.4 * (ev / _LIFECYCLE_EVIDENCE_CAP) + 0.6 * recency


def _vector_search(conn: sqlite3.Connection, keyword: str,
                   top_k: int = 8) -> list[tuple[str, float]]:
    """向量路检索：查询向量 vs 库存 embedding 余弦 top-K。

    Returns: [(finding_id, similarity)]，不可用/无数据返回 []
    """
    qblob = _embed_one(keyword)
    if qblob is None:
        return []
    rows = conn.execute(
        "SELECT id, embedding FROM finding WHERE embedding IS NOT NULL").fetchall()
    scored = [(r["id"], _cos_blob(qblob, r["embedding"])) for r in rows]
    scored.sort(key=lambda x: -x[1])
    return scored[:top_k]


def _rrf_merge(lexical_ids: list[str], vector_ids: list[str],
               k: int = 60, limit: int = 10) -> list[tuple[str, float]]:
    """FTS 词法路 + 向量路 RRF 融合排序，返回 [(finding_id, rrf_score)] 按分降序。

    返回分数而非仅 id 列表：供调用方叠加生命周期衰减权重后重排。
    """
    scores: dict[str, float] = {}
    for rank, fid in enumerate(lexical_ids):
        scores[fid] = scores.get(fid, 0.0) + 1.0 / (k + rank + 1)
    for rank, fid in enumerate(vector_ids):
        scores[fid] = scores.get(fid, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores.items(), key=lambda x: -x[1])[:limit]


# ─── parser 重建防丢失通道 ─────────────────────────────────────

def export_findings(db_path: str = DEFAULT_DB) -> dict:
    """导出 finding 三表全部行（内存快照），供 parser 重建后回写。"""
    if not os.path.exists(db_path):
        return {"finding": [], "finding_symbol": []}
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        has = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='finding'"
        ).fetchone()
        if not has:
            return {"finding": [], "finding_symbol": []}
        findings = [dict(r) for r in conn.execute("SELECT * FROM finding")]
        anchors = [dict(r) for r in conn.execute("SELECT * FROM finding_symbol")]
        return {"finding": findings, "finding_symbol": anchors}
    finally:
        conn.close()


def import_findings(snapshot: dict, db_path: str = DEFAULT_DB) -> int:
    """回写 export_findings 的快照（在 parser 重建完 node/edge 后调用）。"""
    findings = snapshot.get("finding") or []
    anchors = snapshot.get("finding_symbol") or []
    if not findings:
        return 0
    conn = _get_conn(db_path)
    try:
        c = conn.cursor()
        for f in findings:
            c.execute("""
                INSERT OR REPLACE INTO finding
                (id, ftype, title, detail, symbols, source, status, confidence, tags,
                 created_at, updated_at, embedding, evidence_count, last_confirmed)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (f["id"], f["ftype"], f["title"], f.get("detail", ""),
                  f.get("symbols", "[]"), f.get("source", ""),
                  f.get("status", "active"), f.get("confidence", "confirmed"),
                  f.get("tags", "[]"), f["created_at"], f["updated_at"],
                  f.get("embedding"),
                  f.get("evidence_count", 0), f.get("last_confirmed")))
            c.execute("""
                INSERT INTO finding_fts (finding_id, title, detail, tags)
                VALUES (?,?,?,?)
            """, (f["id"], _preprocess_cjk_for_fts(f["title"]),
                  _preprocess_cjk_for_fts(f.get("detail", "")),
                  _preprocess_cjk_for_fts(f.get("tags", "[]"))))
        for a in anchors:
            c.execute("INSERT OR IGNORE INTO finding_symbol (finding_id, symbol_name) VALUES (?,?)",
                      (a["finding_id"], a["symbol_name"]))
        conn.commit()
        return len(findings)
    finally:
        conn.close()


# ─── CLI（调试用）─────────────────────────────────────────────

def main():
    import argparse
    p = argparse.ArgumentParser(description='经验结论存储层（调试 CLI）')
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("record")
    pr.add_argument("title")
    pr.add_argument("--detail", default="")
    pr.add_argument("--ftype", default="fact", choices=FTYPES)
    pr.add_argument("--symbols", nargs="*", default=[])
    pr.add_argument("--source", default="")
    ps = sub.add_parser("search")
    ps.add_argument("keyword", nargs="?", default="")
    ps.add_argument("--symbol", default="")
    ps.add_argument("--ftype", default="")
    pg = sub.add_parser("get")
    pg.add_argument("--symbols", nargs="*", default=[])
    args = p.parse_args()

    if args.cmd == "record":
        print(json.dumps(record_finding(args.title, args.detail, args.ftype,
                                        args.symbols, args.source), ensure_ascii=False, indent=2))
    elif args.cmd == "search":
        for f in search_findings(args.keyword, args.symbol, args.ftype):
            print(f"[{f['ftype']}] {f['title']}  ({','.join(f['symbols']) or '-'})")
    elif args.cmd == "get":
        for f in get_findings_by_symbols(args.symbols):
            print(f"[{f['ftype']}] {f['title']}")


if __name__ == '__main__':
    main()
