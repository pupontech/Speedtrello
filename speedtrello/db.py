"""SQLite cache with an FTS5 index for Trello boards, lists, and cards."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import security

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    last_activity TEXT,
    short_url TEXT,
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS lists (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    pos REAL
);
CREATE INDEX IF NOT EXISTS idx_lists_board ON lists(board_id);

CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL,
    board_name TEXT NOT NULL DEFAULT '',
    list_id TEXT,
    list_name TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    "desc" TEXT NOT NULL DEFAULT '',
    labels TEXT NOT NULL DEFAULT '',
    members TEXT NOT NULL DEFAULT '',
    checklists_text TEXT NOT NULL DEFAULT '',
    comments_text TEXT NOT NULL DEFAULT '',
    due TEXT,
    due_complete INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0,
    last_activity TEXT,
    short_url TEXT
);
CREATE INDEX IF NOT EXISTS idx_cards_board ON cards(board_id);
CREATE INDEX IF NOT EXISTS idx_cards_list ON cards(list_id);
CREATE INDEX IF NOT EXISTS idx_cards_due ON cards(due);
CREATE INDEX IF NOT EXISTS idx_cards_closed ON cards(closed);

CREATE TABLE IF NOT EXISTS sync_state (
    board_id TEXT PRIMARY KEY,
    last_synced TEXT,
    last_action_date TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(
    card_id UNINDEXED,
    name,
    "desc",
    board_name,
    list_name,
    labels,
    members,
    checklists_text,
    comments_text,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS cards_ai AFTER INSERT ON cards BEGIN
    INSERT INTO cards_fts(card_id, name, "desc", board_name, list_name, labels, members, checklists_text, comments_text)
    VALUES (new.id, new.name, new."desc", new.board_name, new.list_name, new.labels, new.members, new.checklists_text, new.comments_text);
END;

CREATE TRIGGER IF NOT EXISTS cards_ad AFTER DELETE ON cards BEGIN
    DELETE FROM cards_fts WHERE card_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS cards_au AFTER UPDATE ON cards BEGIN
    DELETE FROM cards_fts WHERE card_id = old.id;
    INSERT INTO cards_fts(card_id, name, "desc", board_name, list_name, labels, members, checklists_text, comments_text)
    VALUES (new.id, new.name, new."desc", new.board_name, new.list_name, new.labels, new.members, new.checklists_text, new.comments_text);
END;
"""

UPDATE_SQL = """
INSERT INTO cards (
    id, board_id, board_name, list_id, list_name, name, "desc", labels, members,
    checklists_text, comments_text, due, due_complete, closed, last_activity, short_url
) VALUES (
    :id, :board_id, :board_name, :list_id, :list_name, :name, :desc, :labels, :members,
    :checklists_text, :comments_text, :due, :due_complete, :closed, :last_activity, :short_url
)
ON CONFLICT(id) DO UPDATE SET
    board_id = excluded.board_id,
    board_name = excluded.board_name,
    list_id = excluded.list_id,
    list_name = excluded.list_name,
    name = excluded.name,
    "desc" = excluded."desc",
    labels = excluded.labels,
    members = excluded.members,
    checklists_text = excluded.checklists_text,
    comments_text = excluded.comments_text,
    due = excluded.due,
    due_complete = excluded.due_complete,
    closed = excluded.closed,
    last_activity = excluded.last_activity,
    short_url = excluded.short_url
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime(ISO_FORMAT)


def _parse_iso(value):
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_timestamp(value):
    parsed = _parse_iso(value)
    if parsed is None:
        return None
    return parsed.strftime(ISO_FORMAT)


def _now_dt(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    parsed = _parse_iso(now)
    if parsed is None:
        raise ValueError(f"invalid timestamp: {now}")
    return parsed


def connect(db_path=None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else security.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn) -> None:
    conn.executescript(SCHEMA)


def _board_row(board):
    return {
        "id": board.get("id") or "",
        "name": board.get("name") or "",
        "last_activity": normalize_timestamp(board.get("last_activity")),
        "short_url": board.get("short_url") or "",
        "synced_at": board.get("synced_at") or utc_now(),
    }


def _upsert_board(conn, board) -> None:
    row = _board_row(board)
    conn.execute(
        """INSERT INTO boards(id, name, last_activity, short_url, synced_at)
           VALUES(:id, :name, :last_activity, :short_url, :synced_at)
           ON CONFLICT(id) DO UPDATE SET
             name = excluded.name,
             last_activity = excluded.last_activity,
             short_url = excluded.short_url,
             synced_at = excluded.synced_at""",
        row,
    )
    if row["name"]:
        conn.execute(
            "UPDATE cards SET board_name = ? WHERE board_id = ? AND board_name != ?",
            (row["name"], row["id"], row["name"]),
        )


def upsert_board(conn, board) -> None:
    with conn:
        _upsert_board(conn, board)


def get_board(conn, board_id):
    row = conn.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone()
    return dict(row) if row else None


def get_boards(conn):
    rows = conn.execute(
        """SELECT b.id, b.name, b.last_activity, b.short_url, b.synced_at,
                  COUNT(c.id) AS card_count
           FROM boards b
           LEFT JOIN cards c ON c.board_id = b.id AND c.closed = 0
           GROUP BY b.id
           ORDER BY b.name COLLATE NOCASE, b.id"""
    ).fetchall()
    return [dict(row) for row in rows]


def _card_row(card):
    return {
        "id": card.get("id") or "",
        "board_id": card.get("board_id") or "",
        "board_name": card.get("board_name") or "",
        "list_id": card.get("list_id") or "",
        "list_name": card.get("list_name") or "",
        "name": card.get("name") or "",
        "desc": card.get("desc") or "",
        "labels": card.get("labels") or "",
        "members": card.get("members") or "",
        "checklists_text": card.get("checklists_text") or "",
        "comments_text": card.get("comments_text") or "",
        "due": normalize_timestamp(card.get("due")),
        "due_complete": 1 if card.get("due_complete") else 0,
        "closed": 1 if card.get("closed") else 0,
        "last_activity": normalize_timestamp(card.get("last_activity")),
        "short_url": card.get("short_url") or "",
    }


def _upsert_card(conn, card) -> None:
    conn.execute(UPDATE_SQL, _card_row(card))


def upsert_card(conn, card) -> None:
    with conn:
        _upsert_card(conn, card)


def get_card(conn, card_id):
    row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    return dict(row) if row else None


def delete_card(conn, card_id) -> bool:
    with conn:
        cursor = conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))
    return cursor.rowcount > 0


def apply_snapshot(conn, snapshot) -> dict:
    board = snapshot.get("board") or {}
    board_id = board.get("id") or ""
    lists = snapshot.get("lists") or []
    cards = snapshot.get("cards") or []
    with conn:
        _upsert_board(conn, board)
        conn.execute("DELETE FROM lists WHERE board_id = ?", (board_id,))
        for item in lists:
            conn.execute(
                """INSERT INTO lists(id, board_id, name, pos)
                   VALUES(?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     board_id = excluded.board_id,
                     name = excluded.name,
                     pos = excluded.pos""",
                (item.get("id") or "", board_id, item.get("name") or "", item.get("pos")),
            )
        for card in cards:
            _upsert_card(conn, card)
    return {"cards": len(cards), "lists": len(lists)}


def reconcile_board_cards(conn, board_id: str, keep_ids) -> int:
    keep = {str(card_id) for card_id in keep_ids}
    with conn:
        rows = conn.execute("SELECT id FROM cards WHERE board_id = ?", (board_id,)).fetchall()
        to_delete = sorted(row["id"] for row in rows if row["id"] not in keep)
        for card_id in to_delete:
            conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))
    return len(to_delete)


def get_sync_state(conn, board_id: str):
    row = conn.execute("SELECT * FROM sync_state WHERE board_id = ?", (board_id,)).fetchone()
    return dict(row) if row else None


def set_sync_state(conn, board_id: str, last_synced: str, last_action_date=None) -> None:
    with conn:
        conn.execute(
            """INSERT INTO sync_state(board_id, last_synced, last_action_date)
               VALUES(?, ?, ?)
               ON CONFLICT(board_id) DO UPDATE SET
                 last_synced = excluded.last_synced,
                 last_action_date = COALESCE(excluded.last_action_date, sync_state.last_action_date)""",
            (board_id, last_synced, normalize_timestamp(last_action_date)),
        )


def get_sync_states(conn):
    rows = conn.execute(
        """SELECT s.board_id, s.last_synced, s.last_action_date, b.name AS board_name
           FROM sync_state s
           LEFT JOIN boards b ON b.id = s.board_id
           ORDER BY s.board_id"""
    ).fetchall()
    return [dict(row) for row in rows]


def _filter_clauses(board=None, list_name=None, label=None, member=None, prefix=""):
    clauses = []
    p = prefix
    if board:
        clauses.append(
            (
                f"({p}board_id = ? OR lower({p}board_name) = lower(?) "
                f"OR lower({p}board_name) LIKE '%' || lower(?) || '%')",
                [board, board, board],
            )
        )
    if list_name:
        clauses.append(
            (
                f"({p}list_id = ? OR lower({p}list_name) LIKE '%' || lower(?) || '%')",
                [list_name, list_name],
            )
        )
    if label:
        clauses.append((f"lower({p}labels) LIKE '%' || lower(?) || '%'", [label]))
    if member:
        clauses.append((f"lower({p}members) LIKE '%' || lower(?) || '%'", [member]))
    return clauses


def _compile_regex(pattern, flag_name):
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid regex for {flag_name}: {exc}") from None


def list_cards(
    conn,
    board=None,
    list_name=None,
    label=None,
    member=None,
    include_closed: bool = False,
    match=None,
    skip=None,
    limit=None,
):
    match_rx = _compile_regex(match, "--match")
    skip_rx = _compile_regex(skip, "--skip")
    where = []
    params = []
    if not include_closed:
        where.append("closed = 0")
    for clause, values in _filter_clauses(board=board, list_name=list_name, label=label, member=member):
        where.append(clause)
        params.extend(values)
    sql = "SELECT * FROM cards"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY board_name COLLATE NOCASE, list_name COLLATE NOCASE, name COLLATE NOCASE, id"
    rows = conn.execute(sql, params).fetchall()
    result = []
    for row in rows:
        card = dict(row)
        if match_rx or skip_rx:
            haystack = (card.get("name") or "") + "\n" + (card.get("desc") or "")
            if match_rx and not match_rx.search(haystack):
                continue
            if skip_rx and skip_rx.search(haystack):
                continue
        result.append(card)
        if limit and limit > 0 and len(result) >= limit:
            break
    return result


def build_fts_query(query, mode="all") -> str:
    if query is None:
        raise ValueError("search query is empty")
    raw = str(query).strip()
    if not raw:
        raise ValueError("search query is empty")
    if mode == "fts":
        return raw
    tokens = [token for token in raw.split() if any(ch.isalnum() for ch in token)]
    if not tokens:
        raise ValueError("search query has no searchable terms")
    quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
    if mode == "phrase":
        return '"' + " ".join(tokens).replace('"', '""') + '"'
    if mode == "any":
        return " OR ".join(quoted)
    if mode == "all":
        return " AND ".join(quoted)
    raise ValueError(f"unknown search mode: {mode}")


def search_cards_fts(
    conn,
    query,
    board=None,
    list_name=None,
    label=None,
    member=None,
    mode="all",
    sort="rank",
    limit=None,
):
    match_expr = build_fts_query(query, mode)
    where = ["cards_fts MATCH ?", "c.closed = 0"]
    params = [match_expr]
    for clause, values in _filter_clauses(
        board=board, list_name=list_name, label=label, member=member, prefix="c."
    ):
        where.append(clause)
        params.extend(values)
    if sort == "time":
        order = "COALESCE(c.last_activity, '') DESC, bm25(cards_fts) ASC"
    elif sort == "rank":
        order = "bm25(cards_fts) ASC, COALESCE(c.last_activity, '') DESC"
    else:
        raise ValueError(f"unknown sort mode: {sort}")
    sql = (
        "SELECT c.*, bm25(cards_fts) AS rank "
        "FROM cards_fts JOIN cards c ON c.id = cards_fts.card_id "
        "WHERE " + " AND ".join(where) + " ORDER BY " + order
    )
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        raise ValueError(f"invalid FTS query: {exc}") from None
    return [dict(row) for row in rows]


def list_due_cards(conn, days=7, board=None, member=None, now=None, limit=None):
    cutoff = (_now_dt(now) + timedelta(days=days)).strftime(ISO_FORMAT)
    where = ["closed = 0", "due_complete = 0", "due IS NOT NULL", "due != ''", "due <= ?"]
    params = [cutoff]
    for clause, values in _filter_clauses(board=board, member=member):
        where.append(clause)
        params.extend(values)
    sql = (
        "SELECT * FROM cards WHERE "
        + " AND ".join(where)
        + " ORDER BY due ASC, name COLLATE NOCASE, id"
    )
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def list_stale_cards(conn, days=14, board=None, list_name=None, now=None, limit=None):
    cutoff = (_now_dt(now) - timedelta(days=days)).strftime(ISO_FORMAT)
    where = ["closed = 0", "last_activity IS NOT NULL", "last_activity != ''", "last_activity <= ?"]
    params = [cutoff]
    for clause, values in _filter_clauses(board=board, list_name=list_name):
        where.append(clause)
        params.extend(values)
    sql = (
        "SELECT * FROM cards WHERE "
        + " AND ".join(where)
        + " ORDER BY last_activity ASC, name COLLATE NOCASE, id"
    )
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def counts(conn):
    def count(sql):
        return conn.execute(sql).fetchone()[0]

    return {
        "boards": count("SELECT COUNT(*) FROM boards"),
        "lists": count("SELECT COUNT(*) FROM lists"),
        "cards": count("SELECT COUNT(*) FROM cards"),
        "open_cards": count("SELECT COUNT(*) FROM cards WHERE closed = 0"),
        "closed_cards": count("SELECT COUNT(*) FROM cards WHERE closed != 0"),
        "sync_states": count("SELECT COUNT(*) FROM sync_state"),
    }


def row_index_path() -> Path:
    return security.data_dir() / security.ROW_INDEX_FILE


def save_row_index(card_ids) -> Path:
    payload = {"saved_at": utc_now(), "cards": [str(card_id) for card_id in card_ids]}
    data = json.dumps(payload).encode("utf-8")
    return security.write_private_file(row_index_path(), data)


def load_row_index():
    path = row_index_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    cards = data.get("cards")
    if not isinstance(cards, list):
        return []
    return [str(card_id) for card_id in cards]


def clear_row_index() -> bool:
    path = row_index_path()
    removed = False
    for candidate in (path, path.with_name(path.name + ".tmp")):
        try:
            candidate.unlink()
            if candidate == path:
                removed = True
        except FileNotFoundError:
            pass
    return removed


def clear_all(conn, vacuum: bool = False) -> dict:
    with conn:
        before = counts(conn)
        conn.execute("DELETE FROM cards")
        conn.execute("DELETE FROM cards_fts")
        conn.execute("DELETE FROM lists")
        conn.execute("DELETE FROM boards")
        conn.execute("DELETE FROM sync_state")
    try:
        clear_row_index()
    except OSError:
        pass
    if vacuum:
        conn.execute("VACUUM")
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
    return before
