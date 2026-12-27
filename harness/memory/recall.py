"""Scope-first hybrid ranking for the first memory snapshot of a run."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
import logging
import math
import os
import sqlite3

import httpx

from harness.memory.history import _matches, _safe_history, _terms
from harness.memory.store import MemoryStore, _contains_credential


logger = logging.getLogger(__name__)
# A small prior favors durable information over individual task traces.
_IMPORTANCE = {"preference": 0.12, "project": 0.10, "fact": 0.08, "short_term": 0.04, "episode": 0.0}
_STOP_WORDS = set("am an and are as at be by can do for from how in is it me my of on or please the to was "
                  "we what when where which who with you your 帮我 请你 我们 之前 上次 的是".split())


def _candidates(store, session_id, query, include_global, excluded):
    # All candidate selection goes through MemoryStore's visibility checks, including
    # the recent pool that can match a paraphrase with no shared keywords.
    recent = store.search(session_id, limit=100, include_global=include_global)
    lexical = store.search(session_id, query, limit=100, include_global=include_global) if query else []
    rows = {m["id"]: m for m in [*recent, *lexical] if m["id"] not in excluded}
    usage = Counter()
    with store.runs.connect() as db:
        snapshots = db.execute("""SELECT data FROM events WHERE type='memory_snapshot' AND run_id IN (
            SELECT id FROM runs WHERE session_id=? ORDER BY created_at DESC LIMIT 100
        )""", (session_id,))
        for snapshot in snapshots:
            usage.update(json.loads(snapshot["data"])["ids"])
    return rows, usage


def _load_cache(store, rows, fingerprint):
    with store.runs.connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS memory_embeddings (
            memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
            version INTEGER NOT NULL, fingerprint TEXT NOT NULL, vector TEXT NOT NULL
        )""")
        placeholders = ",".join("?" for _ in rows)
        cached = db.execute(f"""SELECT * FROM memory_embeddings
            WHERE fingerprint=? AND memory_id IN ({placeholders})""", (fingerprint, *rows))
        return {r["memory_id"]: json.loads(r["vector"]) for r in cached
                if r["version"] == rows[r["memory_id"]]["version"]}


def _save_cache(store, rows, fingerprint, vectors):
    # A forget or edit can race the network request. Never write stale vectors back.
    with store.runs.connect() as db:
        db.executemany("""INSERT OR REPLACE INTO memory_embeddings(memory_id, version, fingerprint, vector)
            SELECT id, version, ?, ? FROM memories WHERE id=? AND version=?""",
                       ((fingerprint, json.dumps(vector), identifier, rows[identifier]["version"])
                        for identifier, vector in vectors.items()))


def _normalized_vectors(data, count):
    vectors = {}
    dimension = None
    for item in data:
        index, values = item["index"], item["embedding"]
        if (type(index) is not int or index in vectors or not 0 <= index < count
                or not isinstance(values, list) or not 1 <= len(values) <= 8192
                or any(type(value) not in (float, int) for value in values)):
            raise ValueError("Invalid embedding response")
        dimension = dimension or len(values)
        norm = math.hypot(*values)
        if len(values) != dimension or not math.isfinite(norm) or not norm:
            raise ValueError("Invalid embedding vector")
        vectors[index] = [v / norm for v in values]
    return [vectors[i] for i in range(count)]


async def _similarities(store, query, rows):
    base = os.environ.get("HARNESS_MEMORY_EMBEDDING_BASE_URL", "").strip().rstrip("/")
    model = os.environ.get("HARNESS_MEMORY_EMBEDDING_MODEL", "").strip()
    if (not base or not model or not query or len(query) > 2000
            or _contains_credential("", query) or query != _safe_history(query)):
        return {}
    # Never fall back to a chat provider or its key. Embedding is independently opt-in.
    key = os.environ.get("HARNESS_MEMORY_EMBEDDING_API_KEY", "")
    fingerprint = sha256(f"{base}\n{model}".encode()).hexdigest()
    eligible = {r["id"]: r for r in list(rows.values())[:100]
                if not _contains_credential(r["memory_key"], r["content"])}
    if not eligible:
        return {}
    try:
        cached = await asyncio.to_thread(_load_cache, store, eligible, fingerprint)
        missing = [i for i in eligible if i not in cached]
        texts = [query] + [_safe_history(eligible[i]["memory_key"] + "\n" + eligible[i]["content"])[:512]
                           for i in missing]
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        async with asyncio.timeout(5), httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
            response = await client.post(base + "/embeddings", headers=headers,
                                         json={"model": model, "input": texts})
            response.raise_for_status()
            query_vector, *new = _normalized_vectors(response.json()["data"], len(texts))
        if new:
            additions = dict(zip(missing, new, strict=True))
            await asyncio.to_thread(_save_cache, store, eligible, fingerprint, additions)
            cached.update(additions)
        return {i: sum(a * b for a, b in zip(query_vector, v, strict=True)) for i, v in cached.items()}
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, KeyError,
            OverflowError, sqlite3.Error) as error:
        logger.warning("Memory embeddings unavailable, using text search (%s)", type(error).__name__)
        return {}


async def recall(store: MemoryStore, session_id: str, query: str, *, include_global: bool = False,
                 limit: int = 8, exclude_ids: set[str] | None = None) -> list[dict]:
    """Rank visible memories, backfilling only with up to three profile preferences."""
    if limit <= 0:
        return []
    query = query.strip()
    keywords = query if len(query) <= 500 else query[:249] + " " + query[-250:]
    rows, usage = await asyncio.to_thread(_candidates, store, session_id, keywords,
                                         include_global, exclude_ids or set())
    similarities = await _similarities(store, query, rows)
    terms = _terms(keywords) if keywords else {}
    terms = {t: weight for t, weight in terms.items() if t not in _STOP_WORDS}
    if len(keywords) == 1 and keywords.isalnum():
        terms[keywords.casefold()] = 1
    total_weight = max(1, sum(terms.values()))
    now = datetime.now(UTC)
    scores, profile = {}, []
    for identifier, row in rows.items():
        text = row["memory_key"] + " " + row["content"]
        matches = _matches(text, terms)
        overlap = sum(terms[t] for t in matches) / total_weight
        # Reject weak cosine matches so recency alone cannot pull in unrelated episodes.
        semantic = max(0.0, (similarities.get(identifier, 0) - 0.55) / 0.45)
        days = max(0, (now - datetime.fromisoformat(row["updated_at"])).days)
        prior = _IMPORTANCE[row["kind"]] + 0.10 * 0.5 ** (days / 30) + 0.02 * min(5, usage[identifier])
        if overlap or semantic:
            scores[identifier] = max(overlap, semantic) + 0.25 * min(overlap, semantic) + prior
        elif row["kind"] == "preference":
            profile.append((prior, row["updated_at"], identifier))

    selected, counts = [], Counter()
    while scores and len(selected) < limit:
        # Diminishing returns within each category, without a hard per-kind cap.
        best = max(scores, key=lambda i: (scores[i] - 0.16 * counts[rows[i]["kind"]], rows[i]["updated_at"]))
        selected.append(rows[best])
        counts[rows[best]["kind"]] += 1
        del scores[best]
    selected.extend(rows[i] for _, _, i in sorted(profile, reverse=True)[:max(0, 3 - counts["preference"])])
    return selected[:limit]
