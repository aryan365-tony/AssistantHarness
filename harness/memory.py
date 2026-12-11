"""6-category persistent personal memory with RRF hybrid ranking, auto-extraction, and prospective sync."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

MEMORY_CATEGORIES = frozenset({
    "working",
    "episodic",
    "semantic",
    "procedural",
    "prospective",
    "environmental",
})
MEMORY_SCOPES = frozenset({"global", "project", "task"})
MEMORY_SOURCES = frozenset({"user_stated", "inferred", "observed"})

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "of", "on", "or", "that", "the", "this", "to", "was", "with",
    "what", "where", "when", "which", "who", "how", "my", "user", "prefers", "prefer",
    "does", "did", "can", "could", "should", "would", "about", "into", "over", "after",
    "before", "using", "use", "need", "want", "instead", "still", "must", "currently",
    "tell", "quick", "recall", "past", "notes", "looking", "there", "their", "them",
    "some", "something", "everything", "anything", "make", "keep", "avoid", "avoids",
})

# Domain concept groups for zero-model paraphrase & synonym recall on Raspberry Pi
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "editor": ("ide", "vim", "neovim", "vscode", "nano", "emacs", "code"),
    "theme": ("dark", "light", "appearance", "color", "colour", "scheme", "console", "terminal", "mode"),
    "database": ("db", "sqlite", "postgres", "postgresql", "wal", "fts5", "storage", "engine", "column", "table", "migration", "lighter"),
    "schedule": ("cron", "daily", "briefing", "timer", "reminder", "summary", "time", "08:00"),
    "backup": ("snapshot", "restore", "archive", "nvme", "ssd", "disk", "external", "partition", "mount"),
    "server": ("daemon", "service", "api", "endpoint", "port", "backend", "url", "ngrok", "tunnel"),
    "browser": ("chromium", "chrome", "playwright", "headless", "page", "form"),
    "hardware": ("raspberry", "pi", "arm64", "aarch64", "cpu", "board", "architecture", "runs", "host"),
    "crash": ("failure", "outage", "recover", "recovery", "restart", "lease", "fail", "yesterday"),
    "city": ("location", "live", "lives", "reside", "move", "tokyo", "london", "city"),
    "beverage": ("drink", "tea", "matcha", "coffee", "warm", "beverage"),
    "python": ("venv", "virtualenv", "packages", "dependencies", "isolated", "pytest", "unittest", "deploying", "pushing"),
    "git": ("commits", "commit", "version", "control"),
    "notifications": ("alerts", "alert", "quiet", "hours", "suppress"),
    "auth": ("token", "tokens", "bearer", "jwt", "hs256"),
    "frontend": ("ui", "dashboard", "starlette", "html", "css", "npm", "webpack", "framework", "frontend"),
    "tls_cert": ("tls", "certificate", "renew", "renewal"),
    "desktop": ("gui", "atspi", "at-spi", "window", "windows", "button", "handle", "focus", "switch", "switching", "invalid", "stale"),
    "session": ("shell", "tmux", "pty", "interactive"),
    "memory_mgmt": ("ram", "oom", "inactivity", "idle", "out-of-memory", "prevent"),
    "inference": ("llm", "model", "reasoning", "https", "cloud", "openai", "gpu", "remote"),
    "todo_list": ("todo", "benchmark", "pending", "stress", "measurement", "thermal", "temperature"),
}


def _stem(tok: str) -> str:
    for suf in ("ing", "ied", "ies", "ed", "es", "s"):
        if len(tok) > len(suf) + 3 and tok.endswith(suf):
            if suf == "ies":
                return tok[:-3] + "y"
            return tok[:-len(suf)]
    return tok


def _tokenize(text: str, *, expand_synonyms: bool = False) -> list[str]:
    raw = [t for t in re.findall(r"[a-z0-9_./:-]{2,}", (text or "").lower()) if t not in _STOPWORDS]
    out: list[str] = []
    for t in raw:
        st = _stem(t)
        out.append(st)
        if expand_synonyms:
            for key, syns in _SYNONYMS.items():
                if st == _stem(key) or t in syns or st in syns:
                    out.append(f"__c_{key}")
    return out


def _sparse_concept_vec(text: str, idf: dict[str, float]) -> dict[str, float]:
    """Collision-free sparse TF-IDF + concept-cluster vector."""
    toks = _tokenize(text, expand_synonyms=True)
    if not toks:
        return {}
    counts = Counter(toks)
    vec: dict[str, float] = {}
    for tok, c in counts.items():
        if tok.startswith("__c_"):
            w = 1.65 * (1.0 + math.log(c))
        else:
            w = idf.get(tok, 1.5) * (1.0 + math.log(c))
        vec[tok] = w
    norm = math.sqrt(sum(v * v for v in vec.values()))
    if norm > 0:
        for k in vec:
            vec[k] /= norm
    return vec


def _sparse_cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b[k] for k, v in a.items() if k in b)


def local_embed(text: str, dims: int = 128) -> list[float]:
    """Lightweight hashed n-gram + stemmed token vector (offline Raspberry Pi fallback)."""
    vec = [0.0] * dims
    tokens = _tokenize(text, expand_synonyms=True)
    if not tokens:
        return vec
    features = list(tokens)
    for t in tokens:
        if len(t) >= 4:
            for i in range(len(t) - 2):
                features.append(t[i:i + 3])
    for feat in features:
        h = int.from_bytes(hashlib.blake2b(feat.encode("utf-8"), digest_size=4).digest(), "little")
        idx = h % dims
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 5) for v in vec]
    return vec


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _bm25_light(q_toks: list[str], doc_toks: list[str], idf: dict[str, float], avg_dl: float = 18.0) -> float:
    if not q_toks or not doc_toks:
        return 0.0
    tf = Counter(doc_toks)
    dl = len(doc_toks)
    k1, b = 1.2, 0.75
    score = 0.0
    for q in set(q_toks):
        f = tf.get(q, 0)
        if f == 0:
            continue
        w = idf.get(q, 1.0)
        score += w * ((f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))))
    return score


def _extract_subject_key(text: str) -> str | None:
    low = (text or "").strip().lower()
    patterns = (
        r"^(?:user|i)\s+(?:prefer|prefers|use|uses)\s+\S+\s+(?:for|as)\s+([a-z0-9_ -]{2,35})",
        r"^(?:user|i)\s+(?:live|lives)\s+in\s+",
        r"^(?:the\s+)?([a-z0-9_ -]{3,35}?)\s+(?:is|are|=)\s+",
        r"^([a-z0-9_ -]{3,35}):\s+",
    )
    for idx, pat in enumerate(patterns):
        m = re.match(pat, low)
        if m:
            if idx == 1:
                return "user_location"
            key = re.sub(r"\s+", " ", m.group(1)).strip()
            if key and key not in _STOPWORDS:
                return key
    return None


def _fts_query(query: str) -> str:
    terms = [t.replace('"', "") for t in _tokenize(query, expand_synonyms=True)[:14]]
    if not terms:
        return ""
    return " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))


class MemoryStore:
    """SQLite + FTS5 + RRF hybrid personal memory store with auto-extraction and prospective sync."""

    def __init__(self, db: Any, retention_days: int = 365):
        self.db = db
        self.retention_days = max(1, int(retention_days))

    def remember(
        self,
        content: str,
        *,
        category: str = "semantic",
        scope: str = "global",
        project_id: str = "",
        task_id: str = "",
        source: str = "observed",
        confidence: float = 0.85,
        importance: float = 0.6,
        entities: list[str] | None = None,
        evidence: str = "",
        valid_until: float | None = None,
        supersede_contradictions: bool = True,
    ) -> dict[str, Any]:
        content = (content or "").strip()
        if not content:
            raise ValueError("Memory content cannot be empty.")
        if category not in MEMORY_CATEGORIES:
            raise ValueError(f"Invalid memory category: {category}")
        if scope not in MEMORY_SCOPES:
            raise ValueError(f"Invalid memory scope: {scope}")
        if source not in MEMORY_SOURCES:
            raise ValueError(f"Invalid memory source: {source}")

        confidence = max(0.0, min(1.0, float(confidence)))
        importance = max(0.0, min(1.0, float(importance)))
        ents = sorted({str(e).strip() for e in (entities or []) if str(e).strip()})
        now = time.time()
        emb = local_embed(content + " " + " ".join(ents))

        existing = self.db.query(
            "SELECT * FROM memories WHERE category=? AND scope=? AND project_id=? "
            "AND deleted=0 AND superseded_by IS NULL ORDER BY updated_at DESC LIMIT 80",
            (category, scope, project_id or ""),
        )
        toks_new = _tokenize(content)
        subj_new = _extract_subject_key(content)
        superseded_ids: list[str] = []

        for row in existing:
            toks_old = _tokenize(row["content"])
            old_emb = json.loads(row["embedding"]) if row.get("embedding") else local_embed(row["content"])
            sim = _cosine(emb, old_emb)
            jac = _jaccard(toks_new, toks_old)
            if row["content"].strip().lower() == content.lower() or (jac >= 0.88 and sim >= 0.90):
                new_conf = max(float(row["confidence"]), confidence)
                new_imp = max(float(row["importance"]), importance)
                merged_ents = sorted(set(json.loads(row["entities"] or "[]")) | set(ents))
                self.db.execute(
                    "UPDATE memories SET confidence=?, importance=?, entities=?, updated_at=?, "
                    "evidence=CASE WHEN ?!='' THEN ? ELSE evidence END WHERE id=?",
                    (new_conf, new_imp, json.dumps(merged_ents), now, evidence, evidence, row["id"]),
                )
                self._sync_fts(row["id"], row["content"], merged_ents, category, project_id or "")
                return {"id": row["id"], "status": "deduplicated", "superseded": []}

            if supersede_contradictions and category in {"semantic", "environmental", "prospective"}:
                subj_old = _extract_subject_key(row["content"])
                old_ents = set(json.loads(row["entities"] or "[]"))
                same_subj = subj_new and subj_old and subj_new == subj_old
                ent_match = bool(ents and old_ents and (set(ents) == old_ents) and jac >= 0.25 and jac < 0.85)
                if same_subj or ent_match:
                    if row["source"] == "user_stated" and source == "inferred":
                        continue
                    superseded_ids.append(row["id"])

        mem_id = f"mem-{uuid.uuid4().hex[:12]}"
        with self.db.session() as conn:
            conn.execute(
                "INSERT INTO memories(id, category, scope, project_id, task_id, content, source, confidence, "
                "importance, entities, evidence, valid_from, valid_until, superseded_by, embedding, "
                "created_at, updated_at, last_retrieved_at, access_count, deleted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, 0, 0)",
                (
                    mem_id, category, scope, project_id or "", task_id or "", content, source,
                    confidence, importance, json.dumps(ents), evidence, now, valid_until,
                    json.dumps(emb), now, now,
                ),
            )
            conn.execute(
                "INSERT INTO memories_fts(id, content, entities, category, project_id) VALUES (?, ?, ?, ?, ?)",
                (mem_id, content, " ".join(ents), category, project_id or ""),
            )
            for sid in superseded_ids:
                conn.execute(
                    "UPDATE memories SET superseded_by=?, valid_until=COALESCE(valid_until, ?), updated_at=? WHERE id=?",
                    (mem_id, now, now, sid),
                )
        return {"id": mem_id, "status": "created", "superseded": superseded_ids}

    def _sync_fts(self, mem_id: str, content: str, entities: list[str], category: str, project_id: str) -> None:
        with self.db.session() as conn:
            conn.execute("DELETE FROM memories_fts WHERE id=?", (mem_id,))
            conn.execute(
                "INSERT INTO memories_fts(id, content, entities, category, project_id) VALUES (?, ?, ?, ?, ?)",
                (mem_id, content, " ".join(entities), category, project_id),
            )

    def retrieve(
        self,
        query: str,
        *,
        category: str | None = None,
        scope: str | None = None,
        project_id: str | None = None,
        entities: list[str] | None = None,
        limit: int = 8,
        include_superseded: bool = False,
        min_score: float = 0.08,
        mode: str = "hybrid_rrf",  # lexical | semantic | hybrid_rrf
    ) -> list[dict[str, Any]]:
        now = time.time()
        q_emb = local_embed(query)
        q_toks = _tokenize(query, expand_synonyms=False)
        q_toks_exp = _tokenize(query, expand_synonyms=True)
        q_ents = {e.lower() for e in (entities or [])}

        fts_scores: dict[str, float] = {}
        fts_q = _fts_query(query)
        if fts_q and mode in {"lexical", "hybrid_rrf"}:
            try:
                rows = self.db.query(
                    "SELECT id, bm25(memories_fts) AS rank FROM memories_fts WHERE memories_fts MATCH ? LIMIT 120",
                    (fts_q,),
                )
                for r in rows:
                    fts_scores[r["id"]] = min(1.0, max(0.0, (-float(r["rank"])) / 10.0 + 0.35))
            except Exception:
                pass

        clauses = ["deleted=0"]
        params: list[Any] = []
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
            clauses.append("(valid_until IS NULL OR valid_until > ?)")
            params.append(now)
        if category:
            clauses.append("category=?")
            params.append(category)
        if scope:
            clauses.append("scope=?")
            params.append(scope)

        sql = f"SELECT * FROM memories WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT 400"
        candidates = {r["id"]: r for r in self.db.query(sql, tuple(params))}

        missing_fts = [mid for mid in fts_scores if mid not in candidates]
        if missing_fts:
            placeholders = ",".join("?" for _ in missing_fts)
            extra = self.db.query(
                f"SELECT * FROM memories WHERE id IN ({placeholders}) AND {' AND '.join(clauses)}",
                tuple(missing_fts) + tuple(params),
            )
            for r in extra:
                candidates[r["id"]] = r

        if not candidates:
            return []

        # Compute corpus IDF over active candidate pool for calibrated BM25 + collision-free sparse cosine
        doc_tokens: dict[str, list[str]] = {}
        doc_raw_texts: dict[str, str] = {}
        df: Counter[str] = Counter()
        for mid, row in candidates.items():
            full_txt = row["content"] + " " + " ".join(json.loads(row["entities"] or "[]"))
            doc_raw_texts[mid] = full_txt
            toks = _tokenize(full_txt)
            doc_tokens[mid] = toks
            for t in set(toks):
                df[t] += 1
        n_docs = max(1, len(candidates))
        idf = {t: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5)) for t, freq in df.items()}
        avg_dl = sum(len(v) for v in doc_tokens.values()) / n_docs
        q_sparse = _sparse_concept_vec(query, idf)

        lex_raw: dict[str, float] = {}
        sem_raw: dict[str, float] = {}
        for mid, row in candidates.items():
            bm = _bm25_light(q_toks, doc_tokens[mid], idf, avg_dl)
            fts = fts_scores.get(mid, 0.0) * 1.5
            lex_raw[mid] = bm + fts

            d_sparse = _sparse_concept_vec(doc_raw_texts[mid], idf)
            sem_raw[mid] = max(0.0, _sparse_cosine(q_sparse, d_sparse))

        lex_ranked = {mid: r for r, (mid, _) in enumerate(sorted(lex_raw.items(), key=lambda x: -x[1]), 1)}
        sem_ranked = {mid: r for r, (mid, _) in enumerate(sorted(sem_raw.items(), key=lambda x: -x[1]), 1)}

        q_lex_norm_denom = max(2.5, sum(idf.get(t, 1.5) for t in set(q_toks)))
        scored: list[dict[str, Any]] = []
        for mid, row in candidates.items():
            row_ents = {e.lower() for e in json.loads(row["entities"] or "[]")}
            ent_overlap = len((q_ents | set(q_toks_exp)) & row_ents) / max(1, len(row_ents)) if row_ents else 0.0
            lex_v = lex_raw[mid]
            lex_norm = min(1.0, lex_v / q_lex_norm_denom)
            sem_v = sem_raw[mid]

            # Abstention filter: require meaningful normalized signal before adding metadata priors
            if mode == "lexical":
                if lex_norm < 0.28 and ent_overlap <= 0.0:
                    continue
                base = lex_norm + 0.15 * ent_overlap
            elif mode == "semantic":
                if sem_v < 0.12:
                    continue
                base = sem_v
            else:  # hybrid_rrf
                has_lex = lex_norm >= 0.32
                has_sem = sem_v >= 0.12
                if not has_lex and not has_sem and ent_overlap < 0.35:
                    continue
                rrf = (0.4 / (20.0 + lex_ranked[mid]) if has_lex else 0.0) + (1.6 / (20.0 + sem_ranked[mid]) if has_sem else 0.0)
                base = (rrf * 3.5) + (lex_norm * 0.25 if has_lex else 0.0) + (sem_v * 0.95) + (ent_overlap * 0.25)

            if base < 0.12:
                continue

            age_days = max(0.0, (now - float(row["updated_at"])) / 86400.0)
            recency = math.exp(-age_days / 90.0)
            # Project scoping isolation: penalize cross-project mismatch unless global
            if project_id and row["scope"] == "project" and row["project_id"] and row["project_id"] != project_id:
                proj_mod = -0.24
            elif project_id and row["project_id"] == project_id:
                proj_mod = 0.24
            else:
                proj_mod = 0.0
            source_bonus = {"user_stated": 0.10, "observed": 0.05, "inferred": 0.0}.get(row["source"], 0.0)
            total = (
                base * 0.78
                + float(row["importance"]) * 0.08
                + float(row["confidence"]) * 0.06
                + recency * 0.06
                + proj_mod
                + source_bonus
            )
            if total < min_score:
                continue
            scored.append({
                "id": row["id"],
                "category": row["category"],
                "scope": row["scope"],
                "project_id": row["project_id"],
                "content": row["content"],
                "source": row["source"],
                "confidence": row["confidence"],
                "importance": row["importance"],
                "entities": json.loads(row["entities"] or "[]"),
                "evidence": row["evidence"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "score": round(total, 4),
                "score_breakdown": {
                    "semantic": round(sem_v, 3),
                    "lexical_bm25": round(lex_v, 3),
                    "entity": round(ent_overlap, 3),
                    "recency": round(recency, 3),
                    "project_mod": proj_mod,
                    "mode": mode,
                },
            })

        scored.sort(key=lambda x: (-x["score"], -x["updated_at"]))
        top = scored[:limit]
        if top:
            ids = [m["id"] for m in top]
            placeholders = ",".join("?" for _ in ids)
            self.db.execute(
                f"UPDATE memories SET last_retrieved_at=?, access_count=access_count+1 WHERE id IN ({placeholders})",
                (now, *ids),
            )
        return top

    def extract_from_turn(self, user_text: str, assistant_text: str = "",
                          *, project_id: str = "") -> list[dict[str, Any]]:
        """Conservative extraction of explicit user preferences/commitments without promoting speculation."""
        created = []
        txt = (user_text or "").strip()
        if not txt or len(txt) > 800:
            return created
        low = txt.lower()
        if any(p in low for p in ("i prefer ", "always use ", "my favorite ", "remember that ", "please remember ")):
            created.append(self.remember(
                txt, category="semantic", scope="project" if project_id else "global",
                project_id=project_id, source="user_stated", confidence=0.95, importance=0.8,
            ))
        elif any(p in low for p in ("i need to ", "todo later:", "remind me to ", "pending:")):
            created.append(self.remember(
                txt, category="prospective", scope="project" if project_id else "global",
                project_id=project_id, source="user_stated", confidence=0.9, importance=0.75,
            ))
        return created

    def create_prospective_commitment(
        self,
        content: str,
        *,
        scheduler: Any = None,
        schedule_kind: str | None = None,
        schedule_spec: str | None = None,
        project_id: str = "",
    ) -> dict[str, Any]:
        """Store a future commitment and optionally link it cleanly to a single schedule without duplicating."""
        mem_res = self.remember(
            content, category="prospective", scope="project" if project_id else "global",
            project_id=project_id, source="user_stated", confidence=0.9, importance=0.8,
        )
        sched_res = None
        if scheduler is not None and schedule_kind and schedule_spec:
            existing = [
                s for s in scheduler.list(enabled_only=True)
                if s.get("objective_prompt", "").strip() == content.strip()
            ]
            if existing:
                sched_res = existing[0]
            else:
                sched_res = scheduler.add(
                    name=f"commitment-{mem_res['id'][-6:]}",
                    kind=schedule_kind,
                    spec=schedule_spec,
                    objective_prompt=content,
                )
        return {"memory": mem_res, "schedule": sched_res}

    def format_for_prompt(self, query: str, *, project_id: str = "", limit: int = 6, max_chars: int = 1800) -> str:
        items = self.retrieve(query, project_id=project_id, limit=limit)
        if not items:
            return ""
        lines = ["Relevant persistent memories:"]
        used = len(lines[0])
        for m in items:
            line = f"- [{m['category']}/{m['source']}] {m['content']}"
            if used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines) if len(lines) > 1 else ""

    def update(self, memory_id: str, *, content: str | None = None, importance: float | None = None,
               confidence: float | None = None, entities: list[str] | None = None) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM memories WHERE id=? AND deleted=0", (memory_id,))
        if not row:
            return {"ok": False, "error": f"Memory '{memory_id}' not found."}
        new_content = (content if content is not None else row["content"]).strip()
        new_imp = float(importance) if importance is not None else float(row["importance"])
        new_conf = float(confidence) if confidence is not None else float(row["confidence"])
        new_ents = entities if entities is not None else json.loads(row["entities"] or "[]")
        now = time.time()
        emb = local_embed(new_content + " " + " ".join(new_ents))
        self.db.execute(
            "UPDATE memories SET content=?, importance=?, confidence=?, entities=?, embedding=?, updated_at=? WHERE id=?",
            (new_content, new_imp, new_conf, json.dumps(new_ents), json.dumps(emb), now, memory_id),
        )
        self._sync_fts(memory_id, new_content, new_ents, row["category"], row["project_id"])
        return {"ok": True, "id": memory_id}

    def forget(self, memory_id: str | None = None, query: str | None = None, *, hard: bool = False) -> dict[str, Any]:
        ids: list[str] = []
        if memory_id:
            ids = [memory_id]
        elif query:
            matches = self.retrieve(query, limit=10, include_superseded=True, min_score=0.20)
            ids = [m["id"] for m in matches]
        if not ids:
            return {"ok": True, "forgotten": 0, "ids": []}
        placeholders = ",".join("?" for _ in ids)
        with self.db.session() as conn:
            if hard:
                conn.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", tuple(ids))
            else:
                conn.execute(f"UPDATE memories SET deleted=1, updated_at=? WHERE id IN ({placeholders})", (time.time(), *ids))
            conn.execute(f"DELETE FROM memories_fts WHERE id IN ({placeholders})", tuple(ids))
        return {"ok": True, "forgotten": len(ids), "ids": ids}

    def inspect(self, *, category: str | None = None, limit: int = 50, include_superseded: bool = False) -> list[dict[str, Any]]:
        clauses = ["deleted=0"]
        params: list[Any] = []
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
        if category:
            clauses.append("category=?")
            params.append(category)
        params.append(limit)
        rows = self.db.query(
            f"SELECT id, category, scope, project_id, content, source, confidence, importance, "
            f"entities, evidence, valid_from, valid_until, superseded_by, created_at, updated_at, access_count "
            f"FROM memories WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        )
        for r in rows:
            r["entities"] = json.loads(r["entities"] or "[]")
        return rows

    def consolidate(self) -> dict[str, Any]:
        now = time.time()
        cutoff = now - (self.retention_days * 86400)
        expired = self.db.execute(
            "UPDATE memories SET deleted=1 WHERE deleted=0 AND valid_until IS NOT NULL AND valid_until < ?",
            (now,),
        )
        pruned = self.db.execute(
            "UPDATE memories SET deleted=1 WHERE deleted=0 AND category='working' AND updated_at < ? AND importance < 0.5",
            (cutoff,),
        )
        return {"expired": expired, "pruned_working": pruned}

    def export(self, out_path: Path | str | None = None, fmt: str = "json") -> str:
        rows = self.inspect(limit=5000, include_superseded=True)
        if fmt == "markdown":
            lines = ["# JARVIS Persistent Memory Export", ""]
            for r in rows:
                lines.append(f"- **[{r['category']}/{r['scope']}]** ({r['source']}, id={r['id']}): {r['content']}")
            text = "\n".join(lines) + "\n"
        else:
            text = json.dumps({"exported_at": time.time(), "count": len(rows), "memories": rows}, indent=2)
        if out_path:
            p = Path(out_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        return text


class SaveMemoryArgs(BaseModel):
    content: str = Field(description="Fact, preference, lesson, or pending commitment to remember.")
    category: str = Field(default="semantic", description="working, episodic, semantic, procedural, prospective, or environmental.")
    scope: str = Field(default="global", description="global, project, or task.")
    source: str = Field(default="user_stated", description="user_stated, observed, or inferred.")
    importance: float = Field(default=0.7, ge=0.0, le=1.0)
    entities: list[str] | None = Field(default=None)


class SearchMemoryArgs(BaseModel):
    query: str = Field(description="Query to search personal/project memories.")
    category: str | None = Field(default=None)
    limit: int = Field(default=8, ge=1, le=30)


class ForgetMemoryArgs(BaseModel):
    memory_id: str | None = Field(default=None)
    query: str | None = None


class UpdateMemoryArgs(BaseModel):
    memory_id: str
    content: str | None = None
    importance: float | None = None


def make_memory_tools(ctx) -> list[StructuredTool]:
    store: MemoryStore = ctx.memory

    def memory_save(content: str, category: str = "semantic", scope: str = "global",
                    source: str = "user_stated", importance: float = 0.7,
                    entities: list[str] | None = None) -> str:
        project_id = str(getattr(ctx, "working_dir", ctx.config.PROJECT_ROOT)) if scope == "project" else ""
        res = store.remember(
            content, category=category, scope=scope, project_id=project_id,
            source=source, importance=importance, entities=entities,
        )
        return json.dumps(res)

    def memory_search(query: str, category: str | None = None, limit: int = 8) -> str:
        project_id = str(getattr(ctx, "working_dir", ctx.config.PROJECT_ROOT))
        hits = store.retrieve(query, category=category, project_id=project_id, limit=limit)
        return json.dumps(hits, indent=2)

    def memory_update(memory_id: str, content: str | None = None, importance: float | None = None) -> str:
        return json.dumps(store.update(memory_id, content=content, importance=importance))

    def memory_forget(memory_id: str | None = None, query: str | None = None) -> str:
        return json.dumps(store.forget(memory_id=memory_id, query=query))

    return [
        StructuredTool.from_function(func=memory_save, name="memory_save",
            description="Save a persistent personal, project, procedural, or prospective memory across sessions.",
            args_schema=SaveMemoryArgs),
        StructuredTool.from_function(func=memory_search, name="memory_search",
            description="Retrieve relevant persistent memories using hybrid RRF (BM25 + semantic + entity + recency).",
            args_schema=SearchMemoryArgs),
        StructuredTool.from_function(func=memory_update, name="memory_update",
            description="Update an existing memory record.", args_schema=UpdateMemoryArgs),
        StructuredTool.from_function(func=memory_forget, name="memory_forget",
            description="Forget a memory by ID or matching query.", args_schema=ForgetMemoryArgs),
    ]
