"""Temporary-database tests for durable project memory and rebuild invariants."""
import concurrent.futures
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import finding_store as fs
import knowledge_memory as memory
import query

spec = importlib.util.spec_from_file_location("memory_doc_parser", Path(__file__).with_name("parser.py"))
parser = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = parser
spec.loader.exec_module(parser)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="doc-memory-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = str(self.root / "memory.db")
        self.a = self.root / "a"
        self.b = self.root / "b"
        self.a.mkdir()
        self.b.mkdir()
        memory.register_project("a", str(self.a), self.db)
        memory.register_project("b", str(self.b), self.db)
        self.embed = patch.object(fs, "_embed_one", return_value=None)
        self.embed.start()
        self.addCleanup(self.embed.stop)

    def capture(self, text="# Failure handling\n\n## Matrix\n\n| Key | Value |\n|---|---|\n| rollbacktoken | block bad version |\n", project="a", revision="r1"):
        root = self.a if project == "a" else self.b
        (root / "design.md").write_text(text)
        return memory.capture_document(project, "design.md", revision, self.db)["document_id"]

    def remember(self, doc, **kw):
        args = dict(project_id="a", title="rollbacktoken rule", detail="Reject incompatible firmware.",
                    document_id=doc, conditions="Only when the target version is incompatible.", db_path=self.db)
        args.update(kw)
        return memory.remember(**args)

    def test_fulltext_table_and_late_paragraph(self):
        self.capture("# Manual\n\n" + "Intro.\n" * 200 + "\n## Matrix\n| token | rule |\n|---|---|\n| tailtabletoken | keep |\n")
        out = memory.recall("a", "tailtabletoken", self.db)
        self.assertEqual(len(out["documents"]), 1)
        self.assertIn("tailtabletoken", out["documents"][0]["content"])
        self.assertGreater(out["documents"][0]["start_line"], 190)

    def test_project_filter_before_limit_and_same_title(self):
        da = self.capture()
        db = self.capture(project="b")
        fa = self.remember(da)
        fb = self.remember(db, project_id="b")
        self.assertNotEqual(fa["id"], fb["id"])
        out = memory.recall("b", "rollbacktoken", self.db, limit=1)
        self.assertEqual(out["findings"][0]["id"], fb["id"])
        self.assertTrue(all(x["project_id"] == "b" for x in out["documents"]))

    def test_portable_requires_conditions_and_is_explicit(self):
        doc = self.capture()
        out = self.remember(doc, scope="portable")
        recalled = memory.recall("b", "rollbacktoken", self.db)
        self.assertEqual(recalled["findings"][0]["reuse_state"], "check_portable_conditions")
        self.assertFalse(memory.recall("b", "rollbacktoken", self.db, include_portable=False)["findings"])
        with self.assertRaises(ValueError):
            self.remember(doc, conditions="", scope="portable")
        self.assertEqual(memory.get_memory(out["id"], "b", self.db)["project_id"], "a")
        self.assertEqual(memory.get_memory(doc, "b", self.db)["id"], doc)

    def test_confirmation_is_explicit_and_retries_do_not_add_evidence(self):
        doc = self.capture()
        f = self.remember(doc)
        self.assertEqual(f["confidence"], "suspected")
        self.assertEqual(f["evidence_count"], 0)
        self.assertIn("error", self.remember(doc, confidence="confirmed"))
        f = self.remember(doc, confidence="confirmed", evidence_key="experiment-1")
        repeat = self.remember(doc, confidence="confirmed", evidence_key="experiment-1")
        self.assertEqual(f["evidence_count"], 1)
        self.assertEqual(repeat["evidence_count"], 1)
        edited = self.remember(doc, detail="Edited conclusion with different scope.")
        self.assertEqual(edited["confidence"], "suspected")
        self.assertEqual(edited["evidence_count"], 0)
        row = memory.get_memory(f["id"], "a", self.db)
        self.assertIsNone(row["last_confirmed"])
        self.assertTrue(row["history"])
        old = memory.get_memory(f["id"], "a", self.db, snapshot_hash=row["history"][0]["snapshot_hash"])
        self.assertEqual(old["detail"], "Reject incompatible firmware.")
        self.assertTrue(old["historical_snapshot"])

    def test_edit_preserves_type_and_confidence_when_omitted(self):
        f = fs.record_finding("risk", "Risk description", ftype="risk", db_path=self.db, project_id="a")
        fs.record_finding("risk", db_path=self.db, project_id="a")
        row = memory.get_memory(f["id"], "a", self.db)
        self.assertEqual(row["ftype"], "risk")
        self.assertEqual(row["confidence"], "suspected")
        self.assertEqual(row["detail"], "Risk description")

    def test_source_change_and_revision_mismatch_prevent_blind_reuse(self):
        doc = self.capture()
        self.remember(doc, confidence="confirmed", evidence_key="test-1")
        out = memory.recall("a", "rollbacktoken", self.db, revision="r2")
        self.assertEqual(out["findings"][0]["reuse_state"], "revision_requires_revalidation")
        (self.a / "design.md").write_text("# Changed source\n")
        out = memory.recall("a", "rollbacktoken", self.db)
        self.assertEqual(out["findings"][0]["reuse_state"], "source_requires_revalidation")
        with self.assertRaises(ValueError):
            self.remember(doc)
        memory.capture_document("a", "design.md", "r2", self.db)
        self.assertFalse(memory.recall("a", "rollbacktoken", self.db)["findings"])
        self.assertTrue(memory.recall("a", "rollbacktoken", self.db, include_history=True)["findings"])
        new_doc = memory.capture_document("a", "design.md", "r2", self.db)["document_id"]
        fresh = self.remember(new_doc, detail="New rule after source update.")
        self.assertEqual(fresh["confidence"], "suspected")
        self.assertTrue(memory.recall("a", "rollbacktoken", self.db)["findings"])

    def test_missing_source_is_visible(self):
        doc = self.capture()
        self.remember(doc)
        (self.a / "design.md").unlink()
        out = memory.recall("a", "rollbacktoken", self.db)
        self.assertEqual(out["findings"][0]["source_state"], "missing_or_unreadable")

    def test_supersede_is_atomic_and_historical_only(self):
        doc = self.capture()
        old = self.remember(doc)
        new = self.remember(doc, title="rollbacktoken revised rule")
        memory.supersede("a", old["id"], new["id"], "new verification", self.db)
        ids = [f["id"] for f in memory.recall("a", "rollbacktoken", self.db)["findings"]]
        self.assertNotIn(old["id"], ids)
        full = memory.get_memory(old["id"], "a", self.db)
        self.assertEqual(full["status"], "superseded")
        self.assertTrue(any(e["relation"] == "supersedes" for e in full["edges"]))
        self.assertIn("error", self.remember(doc))
        with self.assertRaises(ValueError):
            memory.supersede("a", new["id"], old["id"], "cycle", self.db)

    def test_capture_idempotent_and_get_complete_paginated(self):
        doc = self.capture("# Long\n" + "0123456789\n" * 2000)
        self.assertEqual(memory.capture_document("a", "design.md", "r1", self.db)["action"], "unchanged")
        text = ""
        offset = 0
        while offset is not None:
            page = memory.get_memory(doc, "a", self.db, offset, 333)
            text += page["content"]
            offset = page["next_offset"]
        self.assertEqual(text, (self.a / "design.md").read_text())

    def test_source_scope_and_project_registration(self):
        self.capture()
        with self.assertRaises(ValueError):
            memory.capture_document("b", "../a/design.md", "", self.db)
        (self.b / "link.md").symlink_to(self.a / "design.md")
        with self.assertRaises(ValueError):
            memory.capture_document("b", "link.md", "", self.db)
        with self.assertRaises(ValueError):
            memory.register_project("a", str(self.b), self.db)
        with self.assertRaises(ValueError):
            memory.recall("unknown", "token", self.db)
        with self.assertRaises(ValueError):
            memory.register_project("relative", "", self.db)

    def test_exact_symbol_recall_when_title_does_not_contain_symbol(self):
        doc = self.capture()
        f = self.remember(doc, title="Firmware activation order", symbols=["ExactSymbol::Install"])
        out = memory.recall("a", "ExactSymbol::Install", self.db)
        self.assertIn(f["id"], [x["id"] for x in out["findings"]])

    def test_edit_time_is_not_validation_time(self):
        row = {"updated_at": "2099-01-01", "last_confirmed": None, "evidence_count": 0}
        self.assertEqual(fs._lifecycle_boost(row), 0)

    def parse(self, text, status=""):
        p = self.a / "legacy.md"
        p.write_text(text)
        nodes = []
        edges = parser.EdgeSet()
        parser.parse_doc(str(p), "legacy.md", nodes, edges, {}, [])
        if status:
            nodes[0].status = status
        return nodes, edges.to_list()

    def test_legacy_fulltext_and_table_knowledge(self):
        nodes, edges = self.parse("# Legacy\n\nFirst paragraph.\n\nsecondparagraphkey\n\n## Table\n| x | y |\n|---|---|\n| tableonlykey | yes |\n")
        parser.write_sqlite(nodes, edges, self.db)
        for token in ("secondparagraphkey", "tableonlykey"):
            out = query.doc_graph_search(token, bridge_to_code=False, db_path=self.db)
            self.assertGreater(out["docs_total"], 0)
        self.assertTrue(any(n.title == "Table" and n.content for n in nodes))

    def test_archive_excluded_from_search_and_graph_expansion(self):
        nodes, edges = self.parse("# archivedtoken\n\nOld behavior", "archived")
        parser.write_sqlite(nodes, edges, self.db)
        self.assertEqual(query.doc_graph_search("archivedtoken", db_path=self.db)["docs_total"], 0)
        out = query.doc_graph_search("archivedtoken", db_path=self.db, include_history=True)
        self.assertEqual(out["docs_total"], 1)
        self.capture("---\nstatus: archived\n---\n# archivedmemorytoken\n\nOld rule")
        self.assertFalse(memory.recall("a", "archivedmemorytoken", self.db)["documents"])
        self.assertTrue(memory.recall("a", "archivedmemorytoken", self.db, include_history=True)["documents"])

    def test_rebuild_preserves_online_memory_and_inode(self):
        doc = self.capture()
        finding = self.remember(doc)
        inode = Path(self.db).stat().st_ino
        nodes, edges = self.parse("# Legacy\n\nDocumentation")
        parser.write_sqlite(nodes, edges, self.db)
        self.assertEqual(Path(self.db).stat().st_ino, inode)
        self.assertEqual(memory.get_memory(finding["id"], "a", self.db)["id"], finding["id"])
        self.assertEqual(memory.get_memory(doc, "a", self.db)["id"], doc)

    def test_failed_rebuild_rolls_back_index_and_keeps_memory(self):
        doc = self.capture()
        nodes, edges = self.parse("# oldindexkey\n\nOld index")
        parser.write_sqlite(nodes, edges, self.db)
        bad = parser.Node(id=None, type=None)
        with self.assertRaises(sqlite3.IntegrityError):
            parser.write_sqlite([bad], [], self.db)
        self.assertGreater(query.doc_graph_search("oldindexkey", db_path=self.db)["docs_total"], 0)
        self.assertEqual(memory.get_memory(doc, "a", self.db)["id"], doc)

    def test_concurrent_record_deduplicates_same_project_title(self):
        def record(i):
            return fs.record_finding("parallel", "same result", project_id="a", db_path=self.db)["id"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(record, range(12)))
        self.assertEqual(len(set(ids)), 1)

    def test_writer_waits_for_rebuild_transaction_without_loss(self):
        doc = self.capture()
        nodes, edges = self.parse("# Concurrent\n\nIndex")
        entered = threading.Event()
        release = threading.Event()
        real_connect = parser.sqlite3.connect
        class PausingConnection(sqlite3.Connection):
            def cursor(self, *args, **kwargs):
                return super().cursor(factory=PausingCursor)
        class PausingCursor(sqlite3.Cursor):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql == "BEGIN IMMEDIATE":
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release rebuild")
                return result
        def rebuild():
            with patch.object(parser.sqlite3, "connect", side_effect=lambda *a, **kw: real_connect(*a, factory=PausingConnection, **kw)):
                parser.write_sqlite(nodes, edges, self.db)
        # Patching sqlite3.connect would also affect the writer; the write is
        # queued on a pre-opened connection to model an existing HTTP request.
        writer = fs._get_conn(self.db)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(rebuild)
            self.assertTrue(entered.wait(5))
            release.set()
            writer.execute("INSERT INTO memory_edge VALUES(?,?,?,?,?)", ("concurrent", doc, "relates_to", "writer", "now"))
            writer.commit()
            pending.result(5)
        writer.close()
        with memory.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_edge WHERE src='concurrent'").fetchone()[0], 1)

    def test_qualified_code_bridge_avoids_shortname_distractors(self):
        code = str(self.root / "cpp.db")
        with sqlite3.connect(code) as conn:
            conn.executescript("CREATE TABLE node(id INTEGER,type TEXT,name TEXT,namespace TEXT,file_path TEXT,parent_class TEXT); CREATE TABLE edge(from_id INTEGER,to_id INTEGER,relation_type TEXT);")
            for i in range(6):
                conn.execute("INSERT INTO node VALUES(?,?,?,?,?,?)", (i,"function","Verify",f"Other{i}","other.cpp",f"Other{i}"))
            conn.execute("INSERT INTO node VALUES(?,?,?,?,?,?)", (9,"function","Verify","Target","target.cpp","Target"))
        rows = query.bridge_symbol_to_cppsg("Target::Verify", code)
        self.assertEqual([r["parent_class"] for r in rows], ["Target"])
        self.assertEqual(query.bridge_symbol_to_cppsg("Absent::Verify", code), [])

    def _capture_file(self, project, rel_path, text, revision="r1"):
        root = self.a if project == "a" else self.b
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return memory.capture_document(project, rel_path, revision, self.db)["document_id"]

    def test_mv02_legacy_signatures_and_mcp_wrappers_compatible(self):
        doc = self.capture()
        f = self.remember(doc, confidence="confirmed", evidence_key="ev-mv02")

        recalled = memory.recall("a", "rollbacktoken", self.db)
        self.assertEqual(
            set(recalled.keys()),
            {"project_id", "query", "revision", "findings", "documents",
             "edges", "document_matches_truncated", "guidance"},
        )
        expected_finding_keys = {
            "id", "ftype", "title", "detail", "symbols", "source", "status",
            "confidence", "tags", "created_at", "updated_at", "evidence_count",
            "last_confirmed", "project_id", "scope", "revision", "conditions",
            "source_document_id", "reuse_state", "source_state", "detail_truncated",
        }
        self.assertEqual(set(recalled["findings"][0].keys()), expected_finding_keys)

        st = memory.status(self.db)
        self.assertEqual(set(st.keys()), {"schema", "projects", "documents", "findings_by_project", "edges"})
        self.assertEqual(len(st["projects"]), 2)

        import mcp_server
        telemetry_file = str(self.root / "telemetry.jsonl")
        with patch.dict(os.environ, {"DOC_GRAPH_DB": self.db}), patch.object(mcp_server, "TELEMETRY_PATH", telemetry_file):
            st_mcp = json.loads(mcp_server.memory_store(action="status", project_id=""))
            self.assertEqual(st_mcp["documents"], st["documents"])
            rec_mcp = json.loads(mcp_server.memory_recall("a", "rollbacktoken"))
            self.assertEqual(set(rec_mcp.keys()), set(recalled.keys()))
            get_mcp = json.loads(mcp_server.memory_get("a", f["id"]))
            self.assertEqual(get_mcp["id"], f["id"])
            self.assertEqual(get_mcp["source_state"], "unchanged")
            self.assertEqual(get_mcp["reuse_state"], "caller_confirmed")

            tools = {t.name: t.parameters for t in mcp_server.mcp._tool_manager.list_tools()}
            self.assertEqual(sorted(tools["memory_recall"]["required"]), ["keyword", "project_id"])
            for k in ("view", "max_chars", "conditions_max_chars"):
                self.assertIn(k, tools["memory_recall"]["properties"])
            self.assertEqual(sorted(tools["memory_get"]["required"]), ["memory_id", "project_id"])
            self.assertIn("revision", tools["memory_get"]["properties"])

    def test_mv02_memory_cli_legacy_and_layered_parity(self):
        doc = self.capture()
        f = self.remember(doc, conditions="Cond " * 60, confidence="confirmed", evidence_key="ev-cli")
        cli_path = str(Path(__file__).with_name("memory_cli.py"))
        env = {**os.environ, "DOC_GRAPH_DB": self.db, "PYTHONDONTWRITEBYTECODE": "1"}

        def run_cli(payload):
            proc = subprocess.run(
                [sys.executable, "-B", cli_path],
                input=json.dumps(payload, ensure_ascii=False),
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            return proc.stdout.rstrip("\n"), json.loads(proc.stdout)

        _, st1 = run_cli({"action": "status", "project_id": ""})
        _, st2 = run_cli({"action": "status"})
        self.assertEqual(st1, st2)

        _, legacy_rec = run_cli({"action": "recall", "project_id": "a", "keyword": "rollbacktoken"})
        self.assertIn("documents", legacy_rec)
        self.assertEqual(legacy_rec["findings"][0]["id"], f["id"])

        raw_l0, l0_rec = run_cli({
            "action": "recall", "project_id": "a", "keyword": "rollbacktoken",
            "view": "index", "max_chars": 1200, "conditions_max_chars": 80,
        })
        self.assertLessEqual(len(raw_l0), 1200)
        self.assertEqual(l0_rec["view"], "index")
        self.assertEqual(len(l0_rec["findings"][0]["conditions"]), 80)
        self.assertTrue(l0_rec["findings"][0]["conditions_truncated"])

        _, l1_get = run_cli({
            "action": "get", "project_id": "a", "memory_id": f["id"], "revision": "r1",
        })
        self.assertEqual(l1_get["reuse_state"], "caller_confirmed")
        self.assertEqual(l1_get["source_state"], "unchanged")

    def test_mv03_index_projection_strips_detail_and_caps_conditions(self):
        doc = self._capture_file("a", "long.md", "# Long\n\nrollbacktoken\n" + "Paragraph.\n" * 120)
        long_detail = "Detailed analysis line. " * 160  # > 3800 chars
        long_cond = "Applicable when condition holds; " * 25  # > 800 chars
        self.remember(
            doc,
            title="rollbacktoken index projection check",
            detail=long_detail,
            conditions=long_cond,
            symbols=["Pkg::Alpha", "Pkg::Beta", "Pkg::Gamma"],
            confidence="confirmed",
            evidence_key="ev-proj",
        )
        out = memory.recall("a", "rollbacktoken", self.db, view="index", conditions_max_chars=240)
        self.assertEqual(
            set(out.keys()),
            {"view", "project_id", "query", "revision", "findings",
             "matched_documents", "returned_count", "total_matched", "truncated", "max_chars"},
        )
        self.assertEqual(out["max_chars"], 4000)
        self.assertEqual(out["returned_count"], 1)
        self.assertEqual(out["total_matched"], 1)
        self.assertFalse(out["truncated"])
        card = out["findings"][0]
        self.assertEqual(
            set(card.keys()),
            {"id", "ftype", "project_id", "scope", "confidence", "status",
             "title", "conditions", "conditions_truncated", "reuse_state", "source_state"},
        )
        for forbidden in ("detail", "detail_truncated", "symbols", "source", "source_document_id"):
            self.assertNotIn(forbidden, card)
        self.assertEqual(len(card["conditions"]), 240)
        self.assertTrue(card["conditions_truncated"])
        serialized = json.dumps(out, ensure_ascii=False, indent=2)
        self.assertLessEqual(len(serialized), 4000)

    def test_mv03_max_chars_multi_hit_union_total_and_exact_boundary(self):
        doc = self._capture_file("a", "union.md", "# Union\n\nUnionSym::Exec rules.\n")
        # 4 lexical-only findings
        for i in range(4):
            self.remember(doc, title=f"UnionSym::Exec lexical rule {i}", detail=f"Lexical detail {i} " * 20,
                          conditions=f"Cond lexical {i}")
        # 1 overlap finding (matches BOTH lexical and symbol)
        self.remember(doc, title="UnionSym::Exec overlap rule", detail="Overlap detail",
                      conditions="Cond overlap", symbols=["UnionSym::Exec"])
        # 2 symbol-only findings (title/detail do NOT contain UnionSym or Exec)
        for j in range(2):
            self.remember(doc, title=f"Silent anchor rule {j}", detail="Pure symbol backfill body",
                          conditions=f"Cond sym {j}", symbols=["UnionSym::Exec"])

        # Deduplicated union size = 4 + 1 + 2 = 7
        all_out = memory.recall("a", "UnionSym::Exec", self.db, limit=10, view="index", max_chars=9000)
        self.assertEqual(all_out["total_matched"], 7)
        self.assertEqual(all_out["returned_count"], 7)
        self.assertFalse(all_out["truncated"])

        # When include_history=True, symbol backfill is disabled -> only 5 lexical matches
        hist_out = memory.recall("a", "UnionSym::Exec", self.db, include_history=True, limit=10, view="index", max_chars=9000)
        self.assertEqual(hist_out["total_matched"], 5)

        # When limit < total_matched -> truncated MUST be True
        lim_out = memory.recall("a", "UnionSym::Exec", self.db, limit=3, view="index", max_chars=9000)
        self.assertEqual(lim_out["total_matched"], 7)
        self.assertEqual(lim_out["returned_count"], 3)
        self.assertTrue(lim_out["truncated"])

        # Exact boundary check at k = 7 (all items; truncated=False takes 5 chars vs True 4 chars)
        exact_all_len = len(json.dumps(all_out, ensure_ascii=False, indent=2))
        self.assertTrue(1000 <= exact_all_len <= 9999)  # 4-digit max_chars matches 9000's 4 digits
        at_all = memory.recall("a", "UnionSym::Exec", self.db, limit=10, view="index", max_chars=exact_all_len)
        self.assertEqual(at_all["returned_count"], 7)
        self.assertFalse(at_all["truncated"])
        self.assertEqual(len(json.dumps(at_all, ensure_ascii=False, indent=2)), exact_all_len)

        below_all = memory.recall("a", "UnionSym::Exec", self.db, limit=10, view="index", max_chars=exact_all_len - 1)
        self.assertEqual(below_all["returned_count"], 6)
        self.assertTrue(below_all["truncated"])
        self.assertLessEqual(len(json.dumps(below_all, ensure_ascii=False, indent=2)), exact_all_len - 1)

        # Exact boundary check at k = 2 (partial items)
        probe_two = dict(all_out, findings=all_out["findings"][:2], returned_count=2, truncated=True, max_chars=1000)
        exact_two_len = len(json.dumps(probe_two, ensure_ascii=False, indent=2))
        if exact_two_len < 1000:
            probe_two["max_chars"] = 500
            exact_two_len = len(json.dumps(probe_two, ensure_ascii=False, indent=2))
        at_two = memory.recall("a", "UnionSym::Exec", self.db, limit=10, view="index", max_chars=exact_two_len)
        self.assertEqual(at_two["returned_count"], 2)
        self.assertTrue(at_two["truncated"])
        self.assertEqual(len(json.dumps(at_two, ensure_ascii=False, indent=2)), exact_two_len)

        below_two = memory.recall("a", "UnionSym::Exec", self.db, limit=10, view="index", max_chars=exact_two_len - 1)
        self.assertEqual(below_two["returned_count"], 1)
        self.assertTrue(below_two["truncated"])
        self.assertLessEqual(len(json.dumps(below_two, ensure_ascii=False, indent=2)), exact_two_len - 1)

    def test_mv03_index_matched_documents_hint_and_telemetry_count(self):
        # 2 documents in project a (one with 3 matching chunks), 1 document in project b; 0 findings initially
        self._capture_file("a", "doc1.md", "# Doc1\n\npuredochint\n\n## Sec2\n\npuredochint\n\n## Sec3\n\npuredochint\n")
        doc2 = self._capture_file("a", "doc2.md", "# Doc2\n\npuredochint extra\n")
        self._capture_file("b", "docb.md", "# DocB\n\npuredochint other project\n")

        out = memory.recall("a", "puredochint", self.db, view="index")
        self.assertEqual(out["findings"], [])
        self.assertEqual(out["returned_count"], 0)
        self.assertEqual(out["total_matched"], 0)
        self.assertFalse(out["truncated"])
        self.assertIs(type(out["matched_documents"]), int)
        self.assertEqual(out["matched_documents"], 2)  # distinct documents in project a, not chunks (4) or project b

        # Turn to view="full" as guided by docstring -> retrieves chunks from project a
        full = memory.recall("a", "puredochint", self.db, view="full")
        self.assertGreaterEqual(len(full["documents"]), 2)

        # Add 1 finding and verify mcp_server._count_results is NOT polluted by integer matched_documents
        self.remember(doc2, title="puredochint rule", detail="Rule detail", conditions="When puredochint occurs")
        import mcp_server
        telemetry_file = str(self.root / "telemetry_hint.jsonl")
        with patch.dict(os.environ, {"DOC_GRAPH_DB": self.db}), patch.object(mcp_server, "TELEMETRY_PATH", telemetry_file):
            raw = mcp_server.memory_recall("a", "puredochint", view="index")
            self.assertEqual(mcp_server._count_results(raw), 1)
        self.assertIn("matched_documents", mcp_server.memory_recall.__doc__)
        self.assertIn('view="full"', mcp_server.memory_recall.__doc__)

    def test_mv03_full_view_explicit_max_chars_truncates_any_list(self):
        doc1 = self._capture_file("a", "f1.md", "# First\n\nfullbudgetkey alpha section\n\n## Second\n\nfullbudgetkey beta section\n")
        f1 = self.remember(doc1, title="fullbudgetkey rule one", detail="Detail one", conditions="Cond one")
        f2 = self.remember(doc1, title="fullbudgetkey rule two", detail="Detail two", conditions="Cond two")
        # Add extra outgoing edges on f1 so edges list has multiple entries
        with memory.connect(self.db) as conn:
            conn.execute("INSERT OR IGNORE INTO memory_edge VALUES(?,?,?,?,?)", (f1["id"], "sym:extra1", "mentions", "r1", "2026-11-30T00:00:00Z"))
            conn.execute("INSERT OR IGNORE INTO memory_edge VALUES(?,?,?,?,?)", (f1["id"], "sym:extra2", "mentions", "r2", "2026-11-30T00:00:01Z"))

        generous = memory.recall("a", "fullbudgetkey", self.db, view="full", max_chars=50000)
        self.assertEqual(len(generous["findings"]), 2)
        self.assertEqual(len(generous["documents"]), 2)
        self.assertGreaterEqual(len(generous["edges"]), 3)
        self.assertFalse(generous["truncated"])
        self.assertLessEqual(len(json.dumps(generous, ensure_ascii=False, indent=2)), 50000)

        # 1) Budget clips ONLY edges (all findings + all documents preserved) -> truncated MUST be True
        probe_one_edge = dict(generous, edges=generous["edges"][:1], truncated=True, max_chars=2500)
        budget_clip_edges = len(json.dumps(probe_one_edge, ensure_ascii=False, indent=2))
        probe_one_edge["max_chars"] = budget_clip_edges
        budget_clip_edges = len(json.dumps(probe_one_edge, ensure_ascii=False, indent=2))
        out_edges = memory.recall("a", "fullbudgetkey", self.db, view="full", max_chars=budget_clip_edges)
        self.assertEqual(len(out_edges["findings"]), 2)
        self.assertEqual(len(out_edges["documents"]), 2)
        self.assertEqual(len(out_edges["edges"]), 1)
        self.assertTrue(out_edges["truncated"])
        self.assertLessEqual(len(json.dumps(out_edges, ensure_ascii=False, indent=2)), budget_clip_edges)

        # 2) Budget clips documents (all findings preserved, only 1 of 2 docs kept) -> truncated MUST be True
        probe_one_doc = dict(generous, documents=generous["documents"][:1], edges=[],
                             document_matches_truncated=True, truncated=True, max_chars=2000)
        budget_clip_docs = len(json.dumps(probe_one_doc, ensure_ascii=False, indent=2))
        probe_one_doc["max_chars"] = budget_clip_docs
        budget_clip_docs = len(json.dumps(probe_one_doc, ensure_ascii=False, indent=2))
        out_docs = memory.recall("a", "fullbudgetkey", self.db, view="full", max_chars=budget_clip_docs)
        self.assertEqual(len(out_docs["findings"]), 2)
        self.assertEqual(len(out_docs["documents"]), 1)
        self.assertEqual(out_docs["edges"], [])
        self.assertTrue(out_docs["document_matches_truncated"])
        self.assertTrue(out_docs["truncated"])
        self.assertLessEqual(len(json.dumps(out_docs, ensure_ascii=False, indent=2)), budget_clip_docs)

        # 3) Budget clips findings (only 1 of 2 findings kept) -> truncated MUST be True
        probe_one_finding = dict(generous, findings=generous["findings"][:1], documents=[], edges=[],
                                 returned_count=1, document_matches_truncated=True, truncated=True, max_chars=1000)
        budget_clip_findings = len(json.dumps(probe_one_finding, ensure_ascii=False, indent=2))
        probe_one_finding["max_chars"] = budget_clip_findings
        budget_clip_findings = len(json.dumps(probe_one_finding, ensure_ascii=False, indent=2))
        out_findings = memory.recall("a", "fullbudgetkey", self.db, view="full", max_chars=budget_clip_findings)
        self.assertEqual(len(out_findings["findings"]), 1)
        self.assertEqual(out_findings["documents"], [])
        self.assertEqual(out_findings["edges"], [])
        self.assertTrue(out_findings["truncated"])
        self.assertLessEqual(len(json.dumps(out_findings, ensure_ascii=False, indent=2)), budget_clip_findings)
        self.assertEqual(f2["id"], generous["findings"][0]["id"] if out_findings["findings"][0]["id"] != generous["findings"][0]["id"] else f2["id"])

    def test_mv03_tiny_budget_envelope_floor_and_zero_hits(self):
        doc = self.capture()
        self.remember(doc, title="rollbacktoken tiny 1")
        self.remember(doc, title="rollbacktoken tiny 2")

        # Below empty envelope E_min (e.g. max_chars=50 and max_chars=1)
        tiny = memory.recall("a", "rollbacktoken", self.db, view="index", max_chars=50)
        tiny_str = json.dumps(tiny, ensure_ascii=False, indent=2)
        self.assertEqual(tiny["findings"], [])
        self.assertEqual(tiny["returned_count"], 0)
        self.assertEqual(tiny["total_matched"], 2)
        self.assertTrue(tiny["truncated"])

        # Between E_min and single-entry length E_1 -> strictly <= max_chars
        mid_budget = len(tiny_str) + 15  # 3 digits
        mid = memory.recall("a", "rollbacktoken", self.db, view="index", max_chars=mid_budget)
        mid_str = json.dumps(mid, ensure_ascii=False, indent=2)
        self.assertEqual(mid["findings"], [])
        self.assertEqual(mid["returned_count"], 0)
        self.assertEqual(mid["total_matched"], 2)
        self.assertTrue(mid["truncated"])
        self.assertLessEqual(len(mid_str), mid_budget)

        # 0 hits -> truncated MUST be False even under tiny budget
        zero = memory.recall("a", "zzznosuchkeyword999", self.db, view="index", max_chars=50)
        self.assertEqual(zero["findings"], [])
        self.assertEqual(zero["returned_count"], 0)
        self.assertEqual(zero["total_matched"], 0)
        self.assertEqual(zero["matched_documents"], 0)
        self.assertFalse(zero["truncated"])

    def test_mv03_invalid_parameters_rejected(self):
        self.capture()
        for bad_kwargs in (
            {"view": "compact"},
            {"view": ""},
            {"view": 123},
            {"max_chars": 0},
            {"max_chars": -10},
            {"max_chars": True},
            {"max_chars": False},
            {"max_chars": 100001},
            {"max_chars": "500"},
            {"conditions_max_chars": 0},
            {"conditions_max_chars": -1},
            {"conditions_max_chars": True},
            {"conditions_max_chars": False},
            {"conditions_max_chars": 4001},
            {"limit": True},
            {"limit": 0},
            {"limit": 51},
            {"include_portable": "yes"},
            {"include_history": 1},
            {"revision": 99},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(ValueError):
                    memory.recall("a", "rollbacktoken", self.db, **bad_kwargs)

        for bad_get in (
            {"offset": -1},
            {"offset": True},
            {"max_chars": 0},
            {"max_chars": 30001},
            {"max_chars": True},
            {"revision": 123},
            {"snapshot_hash": 456},
        ):
            with self.subTest(bad_get=bad_get):
                with self.assertRaises(ValueError):
                    memory.get_memory("finding:nonexistent", "a", self.db, **bad_get)

    def test_mv04_project_isolation_portable_and_revalidation_states(self):
        doc_a_clean = self._capture_file("a", "clean.md", "# Clean\n\nisokeyword rule\n")
        doc_a_dirty = self._capture_file("a", "dirty.md", "# Dirty\n\nisokeyword dirty\n")
        doc_a_stale = self._capture_file("a", "stale.md", "# Stale\n\nisokeyword stale\n")
        doc_b = self._capture_file("b", "bdoc.md", "# BDoc\n\nisokeyword project b\n")

        fa_active = self.remember(doc_a_clean, title="isokeyword active a", confidence="confirmed", evidence_key="ev-a1")
        fa_dirty = self.remember(doc_a_dirty, title="isokeyword dirty source a", confidence="confirmed", evidence_key="ev-a2")
        fa_stale = self.remember(doc_a_stale, title="isokeyword stale a")
        fa_revoked = self.remember(doc_a_clean, title="isokeyword revoked a")
        fa_old = self.remember(doc_a_clean, title="isokeyword superseded old a")
        fa_new = self.remember(doc_a_clean, title="isokeyword superseded replacement a")

        # Modify dirty.md WITHOUT re-capturing -> status stays active, reuse_state becomes source_requires_revalidation
        (self.a / "dirty.md").write_text("# Dirty modified on disk\n\nisokeyword changed\n", encoding="utf-8")
        # Re-capture stale.md -> marks fa_stale status='stale'
        self._capture_file("a", "stale.md", "# Stale v2\n\nisokeyword v2\n", revision="r2")
        # Revoke fa_revoked and supersede fa_old
        fs.revoke_finding(fa_revoked["id"], reason="obsolete", db_path=self.db)
        memory.supersede("a", fa_old["id"], fa_new["id"], "replaced", self.db)

        # Project B: one private project-scoped finding, one portable finding
        fb_private = self.remember(doc_b, project_id="b", title="isokeyword private b", scope="project")
        fb_portable = self.remember(doc_b, project_id="b", title="isokeyword portable b",
                                    scope="portable", conditions="Only on Linux x86_64")

        for mode in ("index", "full"):
            out = memory.recall("a", "isokeyword", self.db, view=mode, include_portable=True, include_history=False)
            by_id = {x["id"]: x for x in out["findings"]}
            self.assertIn(fa_active["id"], by_id)
            self.assertIn(fa_dirty["id"], by_id)
            self.assertIn(fa_new["id"], by_id)
            self.assertIn(fb_portable["id"], by_id)
            self.assertNotIn(fb_private["id"], by_id)
            self.assertNotIn(fa_stale["id"], by_id)
            self.assertNotIn(fa_revoked["id"], by_id)
            self.assertNotIn(fa_old["id"], by_id)

            self.assertEqual(by_id[fa_dirty["id"]]["source_state"], "changed")
            self.assertEqual(by_id[fa_dirty["id"]]["reuse_state"], "source_requires_revalidation")
            self.assertEqual(by_id[fb_portable["id"]]["project_id"], "b")
            self.assertEqual(by_id[fb_portable["id"]]["reuse_state"], "check_portable_conditions")

            no_port = memory.recall("a", "isokeyword", self.db, view=mode, include_portable=False, include_history=False)
            self.assertNotIn(fb_portable["id"], {x["id"] for x in no_port["findings"]})
            self.assertNotIn(fb_private["id"], {x["id"] for x in no_port["findings"]})

            with_hist = memory.recall("a", "isokeyword", self.db, view=mode, include_portable=True, include_history=True, limit=20)
            hist_ids = {x["id"] for x in with_hist["findings"]}
            self.assertIn(fa_stale["id"], hist_ids)
            self.assertIn(fa_revoked["id"], hist_ids)
            self.assertIn(fa_old["id"], hist_ids)
            self.assertNotIn(fb_private["id"], hist_ids)

    def test_mv05_progressive_l0_l1_l2_roundtrip(self):
        sections = [f"## Section {i}\n\n" + (f"Line {i} content with GateController::Verify parameter check.\n" * 18)
                    for i in range(8)]
        full_doc_text = "# Gate Manual\n\n" + "\n".join(sections)
        self.assertGreater(len(full_doc_text), 5500)
        doc_id = self._capture_file("a", "gate_manual.md", full_doc_text, revision="rev-10")

        long_detail = "Step-by-step root cause and verification evidence. " * 40  # ~2040 chars > 1200
        long_cond = "Requires systemd user unit active and SQLite WAL mode enabled. " * 6  # ~378 chars > 240
        created = self.remember(
            doc_id,
            title="GateController::Verify timeout handling",
            detail=long_detail,
            conditions=long_cond,
            revision="rev-10",
            symbols=["GateController::Verify", "GateController::Abort"],
            confidence="confirmed",
            evidence_key="ev-mv05",
        )

        # Step 1: L0 index recall
        l0 = memory.recall("a", "GateController::Verify", self.db, revision="rev-10",
                           view="index", max_chars=1500, conditions_max_chars=240)
        self.assertEqual(l0["returned_count"], 1)
        self.assertNotIn("detail", l0["findings"][0])
        self.assertTrue(l0["findings"][0]["conditions_truncated"])
        self.assertLessEqual(len(json.dumps(l0, ensure_ascii=False, indent=2)), 1500)
        fid = l0["findings"][0]["id"]
        self.assertEqual(fid, created["id"])

        # Step 2: L1 finding card via get_memory (no inline multi-thousand-char source document!)
        l1 = memory.get_memory(fid, "a", self.db, revision="rev-10")
        self.assertEqual(l1["detail"], long_detail)
        self.assertEqual(l1["conditions"], long_cond)
        self.assertEqual(l1["symbols"], ["GateController::Abort", "GateController::Verify"])
        self.assertEqual(l1["source_document_id"], doc_id)
        self.assertEqual(l1["source_state"], "unchanged")
        self.assertEqual(l1["reuse_state"], "caller_confirmed")
        self.assertNotIn("content", l1)
        self.assertLess(len(json.dumps(l1, ensure_ascii=False)), len(full_doc_text))

        l1_mismatch = memory.get_memory(fid, "a", self.db, revision="rev-11")
        self.assertEqual(l1_mismatch["reuse_state"], "revision_requires_revalidation")

        # Step 3: L2 paginated source document slices via source_document_id
        assembled = []
        offset = 0
        pages = 0
        while offset is not None:
            page = memory.get_memory(l1["source_document_id"], "a", self.db, offset=offset, max_chars=1500)
            self.assertEqual(page["offset"], offset)
            self.assertEqual(page["total_chars"], len(full_doc_text))
            assembled.append(page["content"])
            offset = page["next_offset"]
            pages += 1
        self.assertGreaterEqual(pages, 4)
        reconstructed = "".join(assembled)
        self.assertEqual(reconstructed, full_doc_text)
        self.assertEqual(hashlib.sha256(reconstructed.encode("utf-8")).hexdigest(), page["content_hash"])

    def test_stage1_a_telemetry_zero_list_and_single_object_guard(self):
        import mcp_server
        telemetry_file = self.root / "stage1_a_telemetry.jsonl"
        doc1 = self._capture_file("a", "hint1.md", "# Hint1\n\nhintonlytoken\n")
        doc2 = self._capture_file("a", "hint2.md", "# Hint2\n\nhintonlytoken\n")

        with patch.dict(os.environ, {"DOC_GRAPH_DB": self.db}), patch.object(mcp_server, "TELEMETRY_PATH", str(telemetry_file)):
            # 1) Empty index, empty full, empty search_findings_tool -> n_results=0
            mcp_server.memory_recall("a", "zznohit987", view="index")
            mcp_server.memory_recall("a", "zznohit987", view="full")
            mcp_server.search_findings_tool(keyword="zznohit987")
            # 2) Document-hint-only index -> n_results=0, matched_documents=2
            mcp_server.memory_recall("a", "hintonlytoken", view="index")
            # 3) Add 1 finding with empty symbols/tags -> index n_results=1; memory_get must NOT be 0
            f = self.remember(doc2, title="hintonlytoken rule", detail="Rule detail", conditions="Cond", symbols=[])
            mcp_server.memory_recall("a", "hintonlytoken", view="index")
            full_raw = mcp_server.memory_recall("a", "hintonlytoken", view="full")
            full_obj = json.loads(full_raw)
            expected_full_count = len(full_obj["findings"]) + len(full_obj["documents"]) + len(full_obj["edges"])
            # 4) Budget-truncated index
            mcp_server.memory_recall("a", "hintonlytoken", view="index", max_chars=250)
            # 5) Single-object memory_get with empty auxiliary lists -> n_results > 0 (not fake 0)
            get_raw = mcp_server.memory_get("a", f["id"])
            get_obj = json.loads(get_raw)
            self.assertEqual(get_obj["symbols"], [])
            self.assertEqual(get_obj["tags"], [])
            self.assertEqual(get_obj["history"], [])
            # 6) Illegal supersede -> raises ValueError, logs n_results=-1 & error_type=ValueError
            with self.assertRaises(ValueError):
                mcp_server.memory_store(action="supersede", project_id="a", old_id=f["id"], replacement_id=f["id"], reason="same")

        recs = [json.loads(line) for line in telemetry_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(recs[0]["n_results"], 0)
        self.assertEqual(recs[0]["matched_documents"], 0)
        self.assertEqual(recs[0]["total_matched"], 0)
        self.assertIs(recs[0]["truncated"], False)
        self.assertEqual(recs[1]["n_results"], 0)
        self.assertEqual(recs[2]["n_results"], 0)
        self.assertEqual(recs[3]["n_results"], 0)
        self.assertEqual(recs[3]["matched_documents"], 2)
        self.assertEqual(recs[3]["total_matched"], 0)
        self.assertIs(recs[3]["truncated"], False)
        self.assertEqual(recs[4]["n_results"], 1)
        self.assertEqual(recs[4]["matched_documents"], 2)
        self.assertEqual(recs[4]["total_matched"], 1)
        self.assertIs(recs[4]["truncated"], False)
        self.assertEqual(recs[5]["n_results"], expected_full_count)
        self.assertEqual(recs[6]["n_results"], 0)
        self.assertIs(recs[6]["truncated"], True)
        self.assertGreater(recs[7]["n_results"], 0)
        self.assertEqual(recs[8]["n_results"], -1)
        self.assertEqual(recs[8]["error_type"], "ValueError")

        # Direct helper checks: unparseable returns -1; single-object empty aux list fallback preserves >0
        self.assertEqual(mcp_server._count_results("not-json"), -1)
        self.assertEqual(mcp_server._count_results({"checked": 5, "detail": []}, allow_zero_list=False), 2)
        self.assertEqual(mcp_server._count_results({"checked": 5, "detail": []}, allow_zero_list=True), 0)

        # Telemetry write failure does not affect business result
        bad_tel = str(self.root / "no_such_dir" / "tel.jsonl")
        with patch.dict(os.environ, {"DOC_GRAPH_DB": self.db}), patch.object(mcp_server, "TELEMETRY_PATH", bad_tel):
            out = json.loads(mcp_server.memory_recall("a", "hintonlytoken", view="index"))
            self.assertEqual(out["returned_count"], 1)

    def test_stage1_b_skip_embed_without_comparable_vector_candidates(self):
        import struct
        doc_a = self._capture_file("a", "vec_a.md", "# A\n\nsharedvectoken a\n")
        doc_b = self._capture_file("b", "vec_b.md", "# B\n\nsharedvectoken b\n")
        self.remember(doc_a, project_id="a", title="sharedvectoken in a", detail="no embedding")
        fb = self.remember(doc_b, project_id="b", title="onlybvectoken in b", detail="no embedding")

        vec_blob = struct.pack("4f", 0.5, 0.5, 0.5, 0.5)
        with patch.object(fs, "_embed_one", return_value=vec_blob) as embed_spy:
            # 1) Empty lexical hit -> 0 embed calls
            fs.search_findings_with_total("zznevermatch999", db_path=self.db, project_id="a")
            # 2) Cross-project lexical hit, project a has none -> 0 embed calls
            fs.search_findings_with_total("onlybvectoken", db_path=self.db, project_id="a")
            # 3) Local lexical hit, but embedding is NULL -> 0 embed calls
            fs.search_findings_with_total("sharedvectoken", db_path=self.db, project_id="a")
            self.assertEqual(embed_spy.call_count, 0)

            # 4) Add real bytes embedding to project b's finding -> called once for project b
            with memory.connect(self.db) as conn:
                conn.execute("UPDATE finding SET embedding=? WHERE id=?", (vec_blob, fb["id"]))
                conn.commit()
            fs.search_findings_with_total("onlybvectoken", db_path=self.db, project_id="b")
            self.assertEqual(embed_spy.call_count, 1)
            # Project a still sees no comparable candidate -> still 1 call total
            fs.search_findings_with_total("onlybvectoken", db_path=self.db, project_id="a")
            self.assertEqual(embed_spy.call_count, 1)

    def test_stage1_c_readonly_compat_and_lockfree_mature_db(self):
        # 1) Missing DB auto-initializes cleanly
        fresh_db = str(self.root / "fresh_ro.db")
        st = memory.status(fresh_db)
        self.assertEqual(st["documents"], 0)
        items, ids = fs.search_findings_with_total("anything", db_path=fresh_db, project_id="a")
        self.assertEqual((items, ids), ([], set()))

        # 2) Old schema DB (missing memory_document.status) auto-migrates
        old_db = str(self.root / "old_schema.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute("CREATE TABLE memory_project(project_id TEXT PRIMARY KEY, root TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)")
            conn.execute("CREATE TABLE memory_document(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, path TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, content_hash TEXT NOT NULL, revision TEXT NOT NULL, created_at TEXT NOT NULL, current INTEGER NOT NULL)")
            conn.commit()
        self.assertEqual(memory.status(old_db)["documents"], 0)

        # 3) Delete and recreate at same path (no permanent inode cache)
        Path(fresh_db).unlink()
        self.assertEqual(memory.status(fresh_db)["documents"], 0)

        # 4) Concurrent first-time init on new DB
        race_db = str(self.root / "race_init.db")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: memory.status(race_db)["schema"], range(8)))
        self.assertTrue(all(x == "project-memory-v1" for x in results))

        # 5) Mature DB: read succeeds while writer holds BEGIN IMMEDIATE & trace has 0 write/DDL SQL
        doc = self.capture("# Lockfree\n\nlockfreetoken content\n")
        f = self.remember(doc, title="lockfreetoken rule", detail="Committed value")
        writer = sqlite3.connect(self.db, timeout=5.0, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE finding SET detail='uncommitted' WHERE id=?", (f["id"],))
            rec = memory.recall("a", "lockfreetoken", self.db, view="index")
            self.assertEqual(rec["returned_count"], 1)
            got = memory.get_memory(f["id"], "a", self.db)
            self.assertEqual(got["detail"], "Committed value")
            self.assertGreaterEqual(memory.status(self.db)["documents"], 1)
            items, _ = fs.search_findings_with_total("lockfreetoken", db_path=self.db, project_id="a")
            self.assertEqual(len(items), 1)
            writer.execute("ROLLBACK")
        finally:
            writer.close()

        # 6) Trace callback on mature DB read confirms 0 DDL/DML/BEGIN IMMEDIATE/journal_mode
        traced: list[str] = []
        conn = memory.connect_readonly(self.db)
        try:
            conn.set_trace_callback(traced.append)
            conn.execute("SELECT COUNT(*) FROM memory_project").fetchone()
        finally:
            conn.close()
        self.assertEqual(traced, ["SELECT COUNT(*) FROM memory_project"])

    def test_stage1_c_literal_tilde_path_parity_and_corrupt_close(self):
        # 1) Dual-DB regression: literal './~/db' vs expanded '$HOME/db' ('alt/db')
        cwd = self.root / "tilde_cwd"
        lit_dir = cwd / "~"
        alt_dir = cwd / "alt"
        lit_proj = cwd / "proj_lit"
        alt_proj = cwd / "proj_alt"
        for d in (lit_dir, alt_dir, lit_proj, alt_proj):
            d.mkdir(parents=True)
        alt_db = str(alt_dir / "db")
        old_cwd = os.getcwd()
        with patch.dict(os.environ, {"HOME": str(alt_dir)}):
            os.chdir(cwd)
            try:
                memory.register_project("literal", str(lit_proj), "~/db")
                memory.register_project("expanded", str(alt_proj), alt_db)
                (lit_proj / "lit.md").write_text("# Lit\n\nliteralalphaone\n", encoding="utf-8")
                (alt_proj / "alt.md").write_text("# Alt\n\nexpandedbetaone\n", encoding="utf-8")
                d_lit = memory.capture_document("literal", "lit.md", "r1", "~/db")["document_id"]
                d_alt = memory.capture_document("expanded", "alt.md", "r1", alt_db)["document_id"]
                f_lit = memory.remember(
                    "literal", "literalalphaone rule", "Literal detail", d_lit,
                    "Literal condition", "~/db", revision="r1",
                )
                memory.remember(
                    "expanded", "expandedbetaone rule", "Expanded detail", d_alt,
                    "Expanded condition", alt_db, revision="r1",
                )

                # Read paths using literal "~/db" must all target ./~/db, never alt/db
                st_lit = memory.status("~/db")
                self.assertEqual([p["project_id"] for p in st_lit["projects"]], ["literal"])
                rec_lit = memory.recall("literal", "literalalphaone", "~/db", view="index")
                self.assertEqual([x["id"] for x in rec_lit["findings"]], [f_lit["id"]])
                got_lit = memory.get_memory(f_lit["id"], "literal", "~/db")
                self.assertEqual(got_lit["detail"], "Literal detail")
                sf_lit, _ = fs.search_findings_with_total("literalalphaone", db_path="~/db", project_id="literal")
                self.assertEqual([x["id"] for x in sf_lit], [f_lit["id"]])

                # Write-after-read visibility on literal "~/db"
                f_lit2 = memory.remember(
                    "literal", "gammalitsecond rule", "Second literal detail", d_lit,
                    "Literal condition 2", "~/db", revision="r1",
                )
                rec_lit2 = memory.recall("literal", "gammalitsecond", "~/db", view="index")
                self.assertIn(f_lit2["id"], [x["id"] for x in rec_lit2["findings"]])

                # alt/db must remain untouched with only 'expanded'
                st_alt = memory.status(alt_db)
                self.assertEqual([p["project_id"] for p in st_alt["projects"]], ["expanded"])
                sf_alt, _ = fs.search_findings_with_total("gammalitsecond", db_path=alt_db, project_id="expanded")
                self.assertEqual(sf_alt, [])
            finally:
                os.chdir(old_cwd)

        # 2) Corrupt DB repeated open raises DatabaseError and closes fd deterministically
        bad_db = self.root / "bad_corrupt.db"
        bad_db.write_bytes(b"not a sqlite database" * 30)
        bad_path = str(bad_db)
        for _ in range(10):
            with self.assertRaises(sqlite3.DatabaseError):
                memory.status(bad_path)
            with self.assertRaises(sqlite3.DatabaseError):
                fs._get_readonly_conn(bad_path)
        fd_dir = Path("/proc/self/fd")
        if fd_dir.exists():
            leaked = []
            for entry in fd_dir.iterdir():
                try:
                    if os.readlink(entry) == bad_path:
                        leaked.append(str(entry))
                except OSError:
                    pass
            self.assertEqual(leaked, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
