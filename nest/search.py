"""文件内容检索。

文本文件入库时顺手建索引：英文按词、中文按字 + 相邻二字组（这样两字词也搜得到）。
优先用 SQLite 的 FTS5；有些构建没带 FTS5，就退化成 LIKE。
"""

from __future__ import annotations

import re
import sqlite3

TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".rst", ".org", ".csv", ".log", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".bash", ".zsh",
    ".c", ".h", ".cc", ".cpp", ".go", ".rs", ".java", ".kt", ".swift", ".sql", ".html",
    ".css", ".xml", ".tex", ".rb", ".php", ".lua", ".pl", ".vue", ".svelte",
}
MAX_TEXT = 2 * 1024 * 1024
SNIPPET_WIDTH = 90

_ASCII_WORD = re.compile(r"[a-z0-9_][a-z0-9_.+-]*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def ensure(conn: sqlite3.Connection) -> str:
    """建好表，返回 'fts' 或 'like'。"""

    conn.execute(
        "CREATE TABLE IF NOT EXISTS documents ("
        " user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
        " path TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', body TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, PRIMARY KEY(user_id, path))"
    )
    row = conn.execute("SELECT value FROM meta WHERE key = 'search_mode'").fetchone()
    if row:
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
    with conn:
        conn.execute(
            "INSERT INTO documents (user_id, path, title, body, updated_at) "
            "VALUES (?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(user_id, path) DO UPDATE SET body = excluded.body, "
            "updated_at = excluded.updated_at",
            (user_id, path, path, text),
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


def search(conn: sqlite3.Connection, user_id: int, query: str, limit: int = 20) -> list:
    query = (query or "").strip()
    if not query:
        return []
    limit = max(1, min(100, int(limit)))
    mode = ensure(conn)
    term_list = terms(query)
    if not term_list:
        return []

    rows = []
    if mode == "fts":
        expression = " OR ".join('"%s"' % term.replace('"', "") for term in term_list[:40])
        try:
            rows = conn.execute(
                "SELECT doc_fts.path AS path, bm25(doc_fts) AS score "
                "FROM doc_fts WHERE doc_fts MATCH ? AND user_id = ? "
                "ORDER BY score LIMIT ?",
                (expression, user_id, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    else:
        pattern = "%" + term_list[0] + "%"
        rows = conn.execute(
            "SELECT path, 0.0 AS score FROM doc_terms "
            "WHERE user_id = ? AND terms LIKE ? ORDER BY path LIMIT ?",
            (user_id, pattern, limit),
        ).fetchall()

    results = []
    for row in rows:
        body_row = conn.execute(
            "SELECT body FROM documents WHERE user_id = ? AND path = ?", (user_id, row["path"])
        ).fetchone()
        body = body_row["body"] if body_row else ""
        results.append(
            {
                "path": row["path"],
                "score": round(1.0 / (1.0 + abs(float(row["score"] or 0))), 4),
                "snippet": _snippet(body, query),
                "size": len(body),
            }
        )
    return results


def stats(conn: sqlite3.Connection, user_id: int) -> dict:
    mode = ensure(conn)
    documents = conn.execute(
        "SELECT COUNT(*) AS n FROM documents WHERE user_id = ?", (user_id,)
    ).fetchone()["n"]
    body_bytes = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(body)), 0) AS n FROM documents WHERE user_id = ?", (user_id,)
    ).fetchone()["n"]
    return {"documents": int(documents), "bytes": int(body_bytes), "mode": mode}
