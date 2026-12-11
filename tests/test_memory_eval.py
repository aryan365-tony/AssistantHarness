"""100+ case persistent personal memory evaluation + contradiction, forgetting, and 10k latency benchmark."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from harness.db import RuntimeDB
from harness.memory import MemoryStore


def build_labeled_dataset() -> list[dict]:
    """Generate 105 labeled personal, project, procedural, prospective, environmental, and distractor cases."""
    cases = []
    domains = [
        ("semantic", "global", "User prefers Neovim for Python editing", ["neovim", "editor"], "Which code editor does the user prefer?"),
        ("semantic", "global", "User prefers dark mode across desktop terminals", ["dark mode", "terminal"], "What terminal theme does the user like?"),
        ("semantic", "global", "Morning daily briefing should run at 08:00 Asia/Tokyo", ["briefing", "schedule"], "When should the morning briefing run?"),
        ("semantic", "project", "Backend database uses SQLite WAL mode with FTS5", ["sqlite", "wal", "fts5"], "What database mode does the backend use?"),
        ("semantic", "project", "API server binds to 127.0.0.1 port 8765 by default", ["api", "port", "8765"], "Which port does the local API server use?"),
        ("procedural", "project", "To fix flaky AT-SPI tree timeouts increase timeout to 1500ms", ["at-spi", "timeout"], "How do we resolve AT-SPI timeout errors?"),
        ("procedural", "project", "Always run pytest tests after editing harness/graph.py", ["pytest", "graph.py"], "What verification step is needed after editing graph.py?"),
        ("procedural", "global", "Use asyncio.create_subprocess_shell with start_new_session for process tree cleanup", ["asyncio", "subprocess"], "How should subprocess trees be cleaned up on Linux?"),
        ("prospective", "global", "Pending commitment: verify Raspberry Pi 4 thermal throttling under load", ["raspberry pi", "thermal"], "What pending Raspberry Pi commitment exists?"),
        ("prospective", "project", "Follow up on Chromium ARM64 headless profile cleanup", ["chromium", "arm64"], "What Chromium ARM64 follow-up is pending?"),
        ("environmental", "global", "Primary deployment target is Ubuntu 24.04 ARM64 on Raspberry Pi 4", ["ubuntu", "arm64", "raspberry pi"], "What OS and hardware does JARVIS deploy on?"),
        ("environmental", "global", "Cloud LLM endpoint is OpenAI-compatible over HTTPS", ["openai", "endpoint"], "What LLM API protocol does the cloud endpoint use?"),
        ("episodic", "project", "Yesterday refactored MemoryStore to add BM25 and vector hybrid scoring", ["memorystore", "bm25"], "What refactoring happened in MemoryStore yesterday?"),
        ("episodic", "global", "Previously resolved ngrok 404 by checking endpoint health before retrying", ["ngrok", "health"], "How was the ngrok 404 error previously handled?"),
        ("working", "task", "Current focus: migrating scheduler cron parser to ZoneInfo", ["scheduler", "cron", "zoneinfo"], "What timezone library is the scheduler migrating to?"),
    ]
    # Expand across 7 topic variations = 105 labeled retrieval cases
    for i in range(7):
        for idx, (cat, scope, content, ents, query) in enumerate(domains):
            tag = f"v{i}_{idx}"
            cases.append({
                "tag": tag,
                "category": cat,
                "scope": scope,
                "project_id": "/repo/jarvis" if scope == "project" else "",
                "content": f"[{tag}] {content} (ref_{tag})",
                "entities": ents + [tag],
                "query": f"{query} {tag}",
            })
    return cases


class MemoryEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "memory_eval.sqlite"
        self.db = RuntimeDB(self.db_path)
        self.addCleanup(self.db.close)
        self.mem = MemoryStore(self.db)

    def test_105_case_retrieval_precision_and_recall(self):
        dataset = build_labeled_dataset()
        self.assertGreaterEqual(len(dataset), 100)

        # Insert 105 target memories + 50 distractors
        id_by_tag = {}
        for item in dataset:
            res = self.mem.remember(
                item["content"],
                category=item["category"],
                scope=item["scope"],
                project_id=item["project_id"],
                source="user_stated" if item["category"] == "semantic" else "observed",
                entities=item["entities"],
            )
            id_by_tag[item["tag"]] = res["id"]

        for d in range(50):
            self.mem.remember(
                f"Distractor weather log entry #{d}: cloudy skies in random city {d}",
                category="episodic",
                scope="global",
                source="observed",
                importance=0.2,
            )

        hits_at_1 = 0
        hits_at_5 = 0
        latencies_ms = []
        for item in dataset:
            t0 = time.perf_counter()
            res = self.mem.retrieve(item["query"], project_id=item["project_id"], limit=5)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            target_id = id_by_tag[item["tag"]]
            if res and res[0]["id"] == target_id:
                hits_at_1 += 1
            if any(r["id"] == target_id for r in res):
                hits_at_5 += 1

        p_at_1 = hits_at_1 / len(dataset)
        r_at_5 = hits_at_5 / len(dataset)
        avg_ms = sum(latencies_ms) / len(latencies_ms)
        self.assertGreaterEqual(p_at_1, 0.90, f"Precision@1 too low: {p_at_1:.3f}")
        self.assertGreaterEqual(r_at_5, 0.98, f"Recall@5 too low: {r_at_5:.3f}")
        self.assertLess(avg_ms, 100.0)

    def test_contradiction_supersession_persistence_and_forgetting(self):
        r1 = self.mem.remember("User prefers vim for editing", category="semantic", source="user_stated", entities=["editor"])
        r2 = self.mem.remember("User prefers vscode for editing", category="semantic", source="user_stated", entities=["editor"])
        self.assertIn(r1["id"], r2["superseded"])

        # Speculative inference must NOT override user_stated fact
        r3 = self.mem.remember("User prefers nano for editing", category="semantic", source="inferred", entities=["editor"])
        self.assertEqual(r3["superseded"], [])

        hits = self.mem.retrieve("Which editor does user prefer?")
        self.assertEqual(hits[0]["id"], r2["id"])

        # Cross-restart persistence check
        self.db.close()
        db2 = RuntimeDB(self.db_path)
        self.addCleanup(db2.close)
        mem2 = MemoryStore(db2)
        hits_after_restart = mem2.retrieve("editor prefer vscode")
        self.assertTrue(any(h["id"] == r2["id"] for h in hits_after_restart))

        # Export & Forget
        exported = json.loads(mem2.export(fmt="json"))
        self.assertGreaterEqual(exported["count"], 2)
        fgt = mem2.forget(memory_id=r2["id"])
        self.assertEqual(fgt["forgotten"], 1)
        self.assertFalse(any(h["id"] == r2["id"] for h in mem2.retrieve("editor prefer vscode")))

    def test_10000_memory_retrieval_latency_target(self):
        # Bulk insert 10,000 representative memories directly in one transaction, then warm query
        with self.db.session() as conn:
            now = time.time()
            for i in range(10000):
                mid = f"bulk-{i}"
                content = f"Bulk memory record {i}: service alpha_{i % 200} port {8000 + (i % 50)}"
                if i == 7777:
                    content = "Target Raspberry Pi NVMe backup mount point is /mnt/jarvis_backup"
                conn.execute(
                    "INSERT INTO memories(id, category, scope, project_id, task_id, content, source, confidence, "
                    "importance, entities, evidence, valid_from, valid_until, superseded_by, embedding, "
                    "created_at, updated_at, last_retrieved_at, access_count, deleted) "
                    "VALUES (?, 'semantic', 'global', '', '', ?, 'observed', 0.8, 0.5, '[]', '', ?, NULL, NULL, NULL, ?, ?, NULL, 0, 0)",
                    (mid, content, now - (i % 100), now, now - (i % 100)),
                )
                conn.execute(
                    "INSERT INTO memories_fts(id, content, entities, category, project_id) VALUES (?, ?, '', 'semantic', '')",
                    (mid, content),
                )

        # Warm query
        t0 = time.perf_counter()
        hits = self.mem.retrieve("Raspberry Pi NVMe backup mount point", limit=5)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(any("mnt/jarvis_backup" in h["content"] for h in hits))
        self.assertLess(elapsed_ms, 300.0, f"10k retrieval took {elapsed_ms:.1f}ms (>300ms target)")


if __name__ == "__main__":
    unittest.main()
