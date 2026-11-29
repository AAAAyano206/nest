"""文件内容检索：FTS5 + 哈希向量 + 字段过滤。

文本文件入库时同时建两套索引：FTS5 词项索引与 256 维哈希向量。
默认混合排序（0.6 词法 + 0.4 语义），也可以用 `mode=fts|vector` 只看一边。
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from array import array

TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".rst", ".org", ".csv", ".log", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".bash", ".zsh",
    ".c", ".h", ".cc", ".cpp", ".go", ".rs", ".java", ".kt", ".swift", ".sql", ".html",
    ".css", ".xml", ".tex", ".rb", ".php", ".lua", ".pl", ".vue", ".svelte",
}
MAX_TEXT = 2 * 1024 * 1024
SNIPPET_WIDTH = 90
DIM = 256
MIN_COS = 0.05
LEX_WEIGHT = 0.6
VEC_WEIGHT = 0.4
CANDIDATES = 50

_ASCII_WORD = re.compile(r"[a-z0-9_][a-z0-9_.+-]*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
FILTER_KEYS = ("path", "ext", "since")


def _backfill(conn: sqlite3.Connection, limit: int = 500) -> int:
    """给还没有向量的老文档补算向量。"""

    rows = conn.execute(
        "SELECT d.user_id AS user_id, d.path AS path, d.body AS body FROM documents d "
        "LEFT JOIN doc_vectors v ON v.user_id = d.user_id AND v.path = d.path "
        "WHERE v.path IS NULL LIMIT ?",
        (limit,),
    ).fetchall()
    for row in rows:
        conn.execute(
            "INSERT INTO doc_vectors (user_id, path, dim, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, path) DO UPDATE SET dim = excluded.dim, data = excluded.data",
            (row["user_id"], row["path"], DIM, pack(embed(row["body"]))),
        )
    return len(rows)


def ensure(conn: sqlite3.Connection) -> str:
    """建好表，返回 'fts' 或 'like'。"""

    conn.execute(
        "CREATE TABLE IF NOT EXISTS documents ("
        " user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
        " path TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', body TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, PRIMARY KEY(user_id, path))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS doc_vectors ("
        " user_id INTEGER NOT NULL, path TEXT NOT NULL, dim INTEGER NOT NULL,"
        " data BLOB NOT NULL, PRIMARY KEY(user_id, path))"
    )
    row = conn.execute("SELECT value FROM meta WHERE key = 'search_mode'").fetchone()
    if row:
        with conn:
            _backfill(conn)
        return row["value"]
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts "
            "USING fts5(terms, user_id UNINDEXED, path UNINDEXED)"
        )
        mode = "fts"
    except sqlite3.OperationalError:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS doc_terms ("
            " user_id INTEGER NOT NULL, path TEXT NOT NULL, terms TEXT NOT NULL,"
            " PRIMARY KEY(user_id, path))"
        )
        mode = "like"
    with conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('search_mode', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (mode,),
        )
        _backfill(conn)
    return mode


def looks_text(data: bytes, path: str = "") -> bool:
    if len(data) > MAX_TEXT:
        return False
    if b"\x00" in data[:4096]:
        return False
    suffix = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path else ""
    if suffix and suffix in TEXT_EXTS:
        return True
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def terms(text: str) -> list:
    lowered = text.lower()
    found = [word for word in _ASCII_WORD.findall(lowered) if len(word) > 1]
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            found.append(run)
        for index in range(len(run) - 1):
            found.append(run[index:index + 2])
    seen, unique = set(), []
    for term in found:
        if term not in seen:
            seen.add(term)
            unique.append(term)
    return unique[:4000]


def _bucket(token: str) -> int:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") % DIM


def _sign(token: str) -> int:
    return 1 if hashlib.blake2b(token.encode("utf-8"), digest_size=1).digest()[0] & 1 else -1


def embed(text: str) -> list:
    """哈希词袋向量：每个 token 落进一个桶，带符号累加，再 L2 归一化。"""

    buckets = [0.0] * DIM
    counts = {}
    for token in terms(text):
        counts[token] = counts.get(token, 0) + 1
    for token, count in counts.items():
        index = _bucket(token)
        buckets[index] += _sign(token) * (1.0 + math.log(count))
    length = math.sqrt(sum(value * value for value in buckets)) or 1.0
    return [value / length for value in buckets]


def pack(vector: list) -> bytes:
    return array("f", vector).tobytes()


def unpack(blob: bytes) -> list:
    values = array("f")
    values.frombytes(blob)
    return list(values)


def cosine(left: list, right: list) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    return float(sum(a * b for a, b in zip(left, right)))


def parse_query(query: str):
    """把 `path:docs ext:md since:2026-11-01 关键词` 拆成 (词, 过滤条件)。"""

    filters = {"path": "", "ext": "", "since": ""}
    words = []
    for piece in (query or "").split():
        if ":" in piece:
            key, value = piece.split(":", 1)
            if key.lower() in FILTER_KEYS and value:
                filters[key.lower()] = value
                continue
        words.append(piece)
    return " ".join(words), filters


def _meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def index_file(conn: sqlite3.Connection, user_id: int, path: str, data: bytes) -> bool:
    """给一个文件建索引；不是文本就返回 False。"""

    if not looks_text(data, path):
        remove(conn, user_id, path)
        return False
    text = data.decode("utf-8", "ignore")
    mode = ensure(conn)
    term_list = terms(text)
    vector = embed(text)
    with conn:
        conn.execute(
            "INSERT INTO documents (user_id, path, title, body, updated_at) "
            "VALUES (?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(user_id, path) DO UPDATE SET body = excluded.body, "
            "updated_at = excluded.updated_at",
            (user_id, path, path, text),
        )
        conn.execute(
            "INSERT INTO doc_vectors (user_id, path, dim, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, path) DO UPDATE SET dim = excluded.dim, data = excluded.data",
            (user_id, path, DIM, pack(vector)),
        )
        if mode == "fts":
            conn.execute("DELETE FROM doc_fts WHERE user_id = ? AND path = ?", (user_id, path))
            conn.execute(
                "INSERT INTO doc_fts (terms, user_id, path) VALUES (?, ?, ?)",
                (" ".join(term_list), user_id, path),
            )
        else:
            conn.execute(
                "INSERT INTO doc_terms (user_id, path, terms) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, path) DO UPDATE SET terms = excluded.terms",
                (user_id, path, " ".join(term_list)),
            )
    return True


def remove(conn: sqlite3.Connection, user_id: int, path: str) -> None:
    mode = _meta(conn, "search_mode")
    with conn:
        conn.execute("DELETE FROM documents WHERE user_id = ? AND path = ?", (user_id, path))
        conn.execute("DELETE FROM doc_vectors WHERE user_id = ? AND path = ?", (user_id, path))
        if mode == "fts":
            conn.execute("DELETE FROM doc_fts WHERE user_id = ? AND path = ?", (user_id, path))
        elif mode == "like":
            conn.execute("DELETE FROM doc_terms WHERE user_id = ? AND path = ?", (user_id, path))


def _snippet(body: str, query: str) -> str:
    flat = " ".join(body.split())
    if not flat:
        return ""
    position = -1
    for candidate in (query.strip(), query.strip().lower()):
        position = flat.lower().find(candidate.lower()) if candidate else -1
        if position >= 0:
            break
    if position < 0:
        return flat[:SNIPPET_WIDTH] + ("…" if len(flat) > SNIPPET_WIDTH else "")
    start = max(0, position - SNIPPET_WIDTH // 2)
    end = min(len(flat), position + SNIPPET_WIDTH)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return prefix + flat[start:end] + suffix


def _filter_clause(filters: dict, table: str = "documents"):
    clauses, params = [], []
    if filters.get("path"):
        clauses.append(table + ".path LIKE ?")
        params.append(filters["path"].rstrip("/") + "%")
    if filters.get("ext"):
        clauses.append(table + ".path LIKE ?")
        params.append("%." + filters["ext"].lstrip("."))
    if filters.get("since"):
        clauses.append(table + ".updated_at >= ?")
        params.append(filters["since"])
    return clauses, params


def _in_clause(ids):
    ids = [int(item) for item in ids]
    return "user_id IN (%s)" % ",".join("?" for _ in ids), ids


def _lexical(conn, ids, term_list, limit):
    mode = ensure(conn)
    clause, params = _in_clause(ids)
    if not term_list:
        return []
    if mode == "fts":
        expression = " OR ".join('"%s"' % term.replace('"', "") for term in term_list[:40])
        try:
            rows = conn.execute(
                "SELECT doc_fts.path AS path, bm25(doc_fts) AS score "
                "FROM doc_fts WHERE doc_fts MATCH ? AND " + clause + " "
                "ORDER BY score LIMIT ?",
                [expression] + params + [limit],
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(row["path"], 1.0 / (1.0 + abs(float(row["score"] or 0)))) for row in rows]
    pattern = "%" + term_list[0] + "%"
    rows = conn.execute(
        "SELECT path, 0.0 AS score FROM doc_terms "
        "WHERE " + clause + " AND terms LIKE ? ORDER BY path LIMIT ?",
        params + [pattern, limit],
    ).fetchall()
    return [(row["path"], 0.5) for row in rows]


def _vector_scores(conn, ids, query, filters, limit):
    query_vector = embed(query)
    clauses, params = _filter_clause(filters, "d")
    scope, scope_params = _in_clause(ids)
    sql = "SELECT d.path AS path, v.data AS data FROM documents d JOIN doc_vectors v " \
          "ON v.user_id = d.user_id AND v.path = d.path WHERE d." + scope
    if clauses:
        sql += " AND " + " AND ".join(clauses)
    rows = conn.execute(sql, scope_params + params).fetchall()
    scored = []
    for row in rows:
        try:
            score = cosine(query_vector, unpack(row["data"]))
        except (ValueError, TypeError):
            continue
        if score >= MIN_COS:
            scored.append((row["path"], score))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:limit]


def search(
    conn: sqlite3.Connection,
    user_id: int,
    query: str,
    limit: int = 20,
    mode: str = "hybrid",
    path: str = "",
    ext: str = "",
    since: str = "",
    member_ids=None,
) -> list:
    query = (query or "").strip()
    if not query and not (path or ext or since):
        return []
    limit = max(1, min(100, int(limit)))
    text, filters = parse_query(query)
    filters["path"] = filters["path"] or path
    filters["ext"] = filters["ext"] or ext
    filters["since"] = filters["since"] or since
    ensure(conn)
    term_list = terms(text)
    ids = member_ids or [user_id]

    lexical = _lexical(conn, ids, term_list, CANDIDATES) if mode in ("hybrid", "fts") else []
    vectors = _vector_scores(conn, ids, text, filters, CANDIDATES) if mode in ("hybrid", "vector") else []

    if mode == "fts":
        ranked = [(path_, 0.6 * score) for path_, score in lexical]
    elif mode == "vector":
        ranked = [(path_, 0.6 * score) for path_, score in vectors]
    else:
        lex_rank = {path_: index for index, (path_, _score) in enumerate(lexical)}
        scores = {}
        for index, (path_, _score) in enumerate(lexical):
            scores[path_] = scores.get(path_, 0.0) + LEX_WEIGHT * (1.0 / (1.0 + index))
        for path_, score in vectors:
            scores[path_] = scores.get(path_, 0.0) + VEC_WEIGHT * score
        ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)

    if not filters["path"] and not filters["ext"] and not filters["since"]:
        pass
    else:
        clauses, params = _filter_clause(filters, "d")
        allowed = set()
        if clauses:
            scope, scope_params = _in_clause(ids)
            sql = "SELECT path FROM documents d WHERE d." + scope + " AND " + " AND ".join(clauses)
            allowed = {row["path"] for row in conn.execute(sql, scope_params + params).fetchall()}
            ranked = [(path_, score) for path_, score in ranked if path_ in allowed]

    results = []
    for path_, score in ranked[:limit]:
        scope, scope_params = _in_clause(ids)
        body_row = conn.execute(
            "SELECT body FROM documents WHERE " + scope + " AND path = ? ORDER BY updated_at DESC LIMIT 1",
            scope_params + [path_],
        ).fetchone()
        body = body_row["body"] if body_row else ""
        results.append(
            {
                "path": path_,
                "score": round(float(score), 4),
                "snippet": _snippet(body, text or query),
                "size": len(body),
            }
        )
    return results


def stats(conn: sqlite3.Connection, user_id: int) -> dict:
    mode = ensure(conn)
    documents = conn.execute(
        "SELECT COUNT(*) AS n FROM documents WHERE user_id = ?", (user_id,)
    ).fetchone()["n"]
    vectors = conn.execute(
        "SELECT COUNT(*) AS n FROM doc_vectors WHERE user_id = ?", (user_id,)
    ).fetchone()["n"]
    body_bytes = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(body)), 0) AS n FROM documents WHERE user_id = ?", (user_id,)
    ).fetchone()["n"]
    return {
        "documents": int(documents),
        "vectors": int(vectors),
        "bytes": int(body_bytes),
        "mode": mode,
        "dim": DIM,
    }
