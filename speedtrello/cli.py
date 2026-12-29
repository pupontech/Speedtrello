"""Command line interface for Speedtrello."""
from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path

from . import db, security, trello_api
from .text import (
    UNTRUSTED_BEGIN,
    UNTRUSTED_END,
    flatten_text,
    sanitize_untrusted_text,
)


def open_store():
    security.ensure_private_dir(security.data_dir())
    conn = db.connect(security.db_path())
    db.init_db(conn)
    security.restrict_file(security.db_path())
    return conn


def _clean_field(value) -> str:
    return flatten_text(value).replace("|", "/")


def _fmt_row(n: int, card: dict) -> str:
    board = _clean_field(card.get("board_name") or "") or "-"
    list_name = _clean_field(card.get("list_name") or "") or "-"
    due = (card.get("due") or "")[:10] or "-"
    labels = _clean_field(card.get("labels") or "") or "-"
    title = _clean_field(card.get("name") or "")
    return f"{n}|{board}/{list_name}|{due}|{labels}|{title}"


def _emit_rows(conn, cards, preview=None) -> int:
    db.save_row_index([card["id"] for card in cards])
    if not cards:
        print("No matching cards.")
        return 0
    for n, card in enumerate(cards, 1):
        print(_fmt_row(n, card))
        if preview is not None:
            desc = card.get("desc") or ""
            if desc.strip():
                text = flatten_text(desc, max(0, int(preview)))
                if text:
                    print("    " + text)
    return 0


def parse_row_spec(spec) -> list[int]:
    if spec is None:
        raise ValueError("no rows specified")
    numbers = []
    for piece in str(spec).replace(" ", ",").split(","):
        piece = piece.strip()
        if not piece:
            continue
        if "-" in piece:
            start, _sep, end = piece.partition("-")
            if not start.isdigit() or not end.isdigit():
                raise ValueError(f"invalid row range: {piece}")
            first, last = int(start), int(end)
            if first < 1 or last < first:
                raise ValueError(f"invalid row range: {piece}")
            if last - first > 10000:
                raise ValueError(f"row range too large: {piece}")
            numbers.extend(range(first, last + 1))
        else:
            if not piece.isdigit() or int(piece) < 1:
                raise ValueError(f"invalid row number: {piece}")
            numbers.append(int(piece))
    if not numbers:
        raise ValueError("no rows specified")
    return numbers


def _print_card(card: dict, position: int, total: int, args) -> None:
    frame = not args.no_frame
    print(f"=== {position}/{total} ===")
    if frame:
        print(UNTRUSTED_BEGIN)
    title = _clean_field(card.get("name") or "")
    print(f"Title: {title}")
    board = _clean_field(card.get("board_name") or "") or "-"
    list_name = _clean_field(card.get("list_name") or "") or "-"
    print(f"Board/List: {board} / {list_name}")
    url = sanitize_untrusted_text(card.get("short_url") or "")
    print(f"URL: {_clean_field(url) or '(none)'}")
    due = card.get("due")
    if due:
        state = "complete" if card.get("due_complete") else "incomplete"
        print(f"Due: {due[:10]} ({state})")
    else:
        print("Due: none")
    members = _clean_field(card.get("members") or "")
    print(f"Members: {members or '(none)'}")
    labels = _clean_field(card.get("labels") or "")
    print(f"Labels: {labels or '(none)'}")
    print("Checklist:")
    checklist_lines = [line for line in (card.get("checklists_text") or "").splitlines() if line.strip()]
    if checklist_lines:
        for line in checklist_lines:
            print("  " + sanitize_untrusted_text(line))
    else:
        print("  (none)")
    print("Description:")
    desc_raw = sanitize_untrusted_text(card.get("desc") or "")
    if args.desc_chars is not None and args.desc_chars >= 0 and len(desc_raw) > args.desc_chars:
        desc = desc_raw[: args.desc_chars].rstrip() + "\n[... truncated ...]"
    else:
        desc = desc_raw
    if desc.strip():
        print("  " + desc.replace("\n", "\n  "))
    else:
        print("  (none)")
    print("Comments:")
    comments = [line for line in (card.get("comments_text") or "").splitlines() if line.strip()]
    if args.max_comments is not None and args.max_comments >= 0:
        comments = comments[: args.max_comments]
    if comments:
        for line in comments:
            print("  " + sanitize_untrusted_text(line))
    else:
        print("  (none)")
    if frame:
        print(UNTRUSTED_END)


def cmd_auth(args) -> int:
    if args.clear:
        removed = security.clear_credentials()
        if removed:
            print("Stored credentials removed.")
        else:
            print("No stored credentials to remove.")
        return 0
    if args.check:
        try:
            key, token, source = security.resolve_credentials()
        except security.CredentialsError as exc:
            print(f"Credentials: not configured ({exc})")
            return 1
        print(f"Credentials: configured (source: {source})")
        try:
            boards = trello_api.list_boards(key, token)
        except trello_api.TrelloAPIError as exc:
            print(f"Trello API: error - {exc}")
            return 2
        print(f"Trello API: ok ({len(boards)} open boards visible)")
        return 0
    print("Create an API key and a token with scope=read at https://trello.com/app-key")
    api_key = input("Trello API key: ").strip()
    token = getpass.getpass("Trello token (scope=read): ").strip()
    if not api_key or not token:
        print("error: API key and token are required", file=sys.stderr)
        return 2
    try:
        path = security.save_credentials(api_key, token)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: could not save credentials: {exc}", file=sys.stderr)
        return 2
    if sys.platform == "win32":
        print(f"Saved credentials to {path} (Windows DPAPI, current user).")
    else:
        print(f"Saved credentials to {path} (file mode 0600).")
    return 0


def _resolve_board_targets(live_boards, specs, all_boards) -> list[dict]:
    targets = []
    seen = set()

    def add(board):
        if board["id"] not in seen:
            seen.add(board["id"])
            targets.append(board)

    if all_boards:
        for board in live_boards:
            add(board)
    for raw_spec in specs or []:
        spec = raw_spec.strip()
        if not spec:
            continue
        by_id = [board for board in live_boards if board.get("id") == spec]
        if by_id:
            add(by_id[0])
            continue
        exact = [board for board in live_boards if (board.get("name") or "").lower() == spec.lower()]
        if len(exact) == 1:
            add(exact[0])
            continue
        if len(exact) > 1:
            names = ", ".join(sorted(board.get("name") or board["id"] for board in exact))
            raise ValueError(f"board name '{spec}' matches multiple boards: {names}")
        partial = [board for board in live_boards if spec.lower() in (board.get("name") or "").lower()]
        if len(partial) == 1:
            add(partial[0])
            continue
        if len(partial) > 1:
            names = ", ".join(sorted(board.get("name") or board["id"] for board in partial))
            raise ValueError(f"board name '{spec}' matches multiple boards: {names}")
        if re.fullmatch(r"[0-9a-fA-F]{24}", spec):
            add({"id": spec, "name": "", "last_activity": None, "short_url": ""})
            continue
        available = ", ".join(sorted(board.get("name") or board["id"] for board in live_boards)) or "(none)"
        raise ValueError(f"board not found: {spec}. Available boards: {available}")
    return targets


def _delta_card_ids(actions):
    changed = set()
    deleted = set()
    for action in actions or []:
        if not isinstance(action, dict):
            continue
        data = action.get("data") or {}
        card = data.get("card") or {}
        card_id = card.get("id")
        if not card_id:
            continue
        if action.get("type") == "deleteCard":
            deleted.add(card_id)
        else:
            changed.add(card_id)
    return changed - deleted, deleted


def _sync_one(conn, key, token, target, args) -> dict:
    board_id = target["id"]
    board_name = target.get("name") or ""
    synced_at = db.utc_now()
    state = db.get_sync_state(conn, board_id)
    cached = db.get_board(conn, board_id)
    use_delta = (
        not args.full
        and not args.reconcile
        and state is not None
        and bool(state.get("last_synced"))
        and cached is not None
    )
    if use_delta:
        actions = trello_api.fetch_board_delta_actions(key, token, board_id, state["last_synced"])
        changed, deleted = _delta_card_ids(actions)
        name = board_name or (cached.get("name") or "")
        removed = 0
        updated = 0
        for card_id in sorted(deleted):
            if db.delete_card(conn, card_id):
                removed += 1
        for card_id in sorted(changed):
            try:
                card = trello_api.fetch_card(key, token, card_id, board_name=name)
            except trello_api.TrelloAPIError as exc:
                if exc.status == 404:
                    if db.delete_card(conn, card_id):
                        removed += 1
                    continue
                raise
            if card.get("closed") and not args.include_closed:
                if db.delete_card(conn, card_id):
                    removed += 1
            else:
                db.upsert_card(conn, card)
                updated += 1
        db.set_sync_state(conn, board_id, synced_at)
        return {"board_name": name or board_id, "mode": "delta", "cards": updated, "removed": removed}
    snapshot = trello_api.fetch_board_snapshot(
        key, token, board_id, include_closed=args.include_closed
    )
    db.apply_snapshot(conn, snapshot)
    keep_ids = {card["id"] for card in snapshot.get("cards") or []}
    removed = db.reconcile_board_cards(conn, board_id, keep_ids) if args.reconcile else 0
    db.set_sync_state(conn, board_id, synced_at)
    return {
        "board_name": (snapshot.get("board") or {}).get("name") or board_name or board_id,
        "mode": "full",
        "cards": len(snapshot.get("cards") or []),
        "removed": removed,
    }


def cmd_sync(args) -> int:
    if not args.boards and not args.all_boards:
        print("error: specify --board NAME or --all-boards", file=sys.stderr)
        return 2
    try:
        key, token, _source = security.resolve_credentials()
    except security.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        live = trello_api.list_boards(key, token)
        targets = _resolve_board_targets(live, args.boards, args.all_boards)
    except (trello_api.TrelloAPIError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    conn = open_store()
    failed = 0
    try:
        for target in targets:
            try:
                result = _sync_one(conn, key, token, target, args)
            except trello_api.TrelloAPIError as exc:
                failed += 1
                label = target.get("name") or target["id"]
                print(f"error: board {label}: {exc}", file=sys.stderr)
                continue
            if not args.quiet:
                extra = f", {result['removed']} removed" if result.get("removed") else ""
                print(f"{result['board_name']}: {result['mode']} sync, {result['cards']} cards{extra}")
    finally:
        conn.close()
    return 2 if failed else 0


def cmd_boards(args) -> int:
    if args.live:
        try:
            key, token, _source = security.resolve_credentials()
            boards = trello_api.list_boards(key, token)
        except (security.CredentialsError, trello_api.TrelloAPIError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not boards:
            print("No open boards on the account.")
            return 0
        for board in sorted(boards, key=lambda item: (item.get("name") or "").lower()):
            name = _clean_field(board.get("name") or "")
            print(f"{name} | {board['id']} | {board.get('last_activity') or '-'}")
        return 0
    conn = open_store()
    try:
        rows = db.get_boards(conn)
    finally:
        conn.close()
    if not rows:
        print("No cached boards. Run 'speedtrello sync --board NAME' or 'speedtrello sync --all-boards'.")
        return 0
    for row in rows:
        name = _clean_field(row.get("name") or "")
        last_activity = row.get("last_activity") or "-"
        print(f"{name} | {row['id']} | {row.get('card_count') or 0} open | {last_activity}")
    return 0


def cmd_list(args) -> int:
    conn = open_store()
    try:
        try:
            cards = db.list_cards(
                conn,
                board=args.board,
                list_name=args.list_name,
                label=args.label,
                member=args.member,
                include_closed=args.closed,
                match=args.match,
                skip=args.skip,
                limit=args.max,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return _emit_rows(conn, cards, args.preview)
    finally:
        conn.close()


def cmd_search(args) -> int:
    conn = open_store()
    try:
        try:
            cards = db.search_cards_fts(
                conn,
                args.query,
                board=args.board,
                list_name=args.list_name,
                label=args.label,
                member=args.member,
                mode=args.mode,
                sort=args.sort,
                limit=args.max,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return _emit_rows(conn, cards, args.preview)
    finally:
        conn.close()


def cmd_due(args) -> int:
    conn = open_store()
    try:
        cards = db.list_due_cards(
            conn,
            days=args.days,
            board=args.board,
            member=args.member,
            limit=args.max,
        )
        return _emit_rows(conn, cards)
    finally:
        conn.close()


def cmd_stale(args) -> int:
    conn = open_store()
    try:
        cards = db.list_stale_cards(
            conn,
            days=args.days,
            board=args.board,
            list_name=args.list_name,
            limit=args.max,
        )
        return _emit_rows(conn, cards)
    finally:
        conn.close()


def cmd_open(args) -> int:
    try:
        row_numbers = parse_row_spec(args.rows)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    index = db.load_row_index()
    if not index:
        print("error: no saved row index; run list, search, due, or stale first", file=sys.stderr)
        return 1
    conn = open_store()
    try:
        opened = 0
        missing = 0
        total = len(row_numbers)
        for position, number in enumerate(row_numbers, 1):
            if number < 1 or number > len(index):
                print(
                    f"error: row {number} is out of range (1-{len(index)})",
                    file=sys.stderr,
                )
                missing += 1
                continue
            card = db.get_card(conn, index[number - 1])
            if card is None:
                print(
                    f"error: row {number} points to a card that is no longer cached",
                    file=sys.stderr,
                )
                missing += 1
                continue
            _print_card(card, position, total, args)
            opened += 1
        if opened == 0:
            return 1
        return 2 if missing else 0
    finally:
        conn.close()


def _fmt_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def cmd_status(args) -> int:
    home = security.data_dir()
    db_file = security.db_path()
    conn = open_store()
    try:
        info = db.counts(conn)
        states = db.get_sync_states(conn)
    finally:
        conn.close()
    size = db_file.stat().st_size if db_file.exists() else 0
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_file) + suffix)
        if sidecar.exists():
            size += sidecar.stat().st_size
    print(f"Data dir: {home}")
    print(f"Database: {db_file} ({_fmt_size(size)})")
    print(f"Boards: {info['boards']}")
    print(f"Lists: {info['lists']}")
    print(f"Cards: {info['cards']} (open {info['open_cards']}, closed {info['closed_cards']})")
    print(f"Credentials: {security.credential_source()}")
    print(f"Row index: {len(db.load_row_index())} rows")
    if states:
        print("Sync state:")
        for state in states:
            name = _clean_field(state.get("board_name") or state["board_id"])
            print(f"  {name}: last_synced={state.get('last_synced') or '-'}")
    else:
        print("Sync state: none")
    return 0


def cmd_purge(args) -> int:
    conn = open_store()
    try:
        before = db.clear_all(conn, vacuum=args.vacuum)
    finally:
        conn.close()
    print(
        f"Purged {before['cards']} cards, {before['lists']} lists, "
        f"{before['boards']} boards, {before['sync_states']} sync states."
    )
    if args.vacuum:
        print("Vacuumed database.")
    return 0


def cmd_install_sync(args) -> int:
    try:
        task_run = security.install_sync_task(interval_minutes=args.interval)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Installed scheduled task {security.SYNC_TASK_NAME} (every {args.interval} minutes).")
    print(f"Task command: {task_run}")
    return 0


def cmd_uninstall_sync(args) -> int:
    try:
        removed = security.uninstall_sync_task()
    except (RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if removed:
        print(f"Removed scheduled task {security.SYNC_TASK_NAME}.")
    else:
        print(f"Scheduled task {security.SYNC_TASK_NAME} was not installed.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speedtrello",
        description="Read-only Trello board cache and offline search CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("auth", help="Save, check, or clear Trello credentials")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Check stored or environment credentials")
    group.add_argument("--clear", action="store_true", help="Remove stored credentials")
    p.set_defaults(func=cmd_auth)

    p = sub.add_parser("sync", help="Sync boards from Trello into the local cache")
    p.add_argument("--board", dest="boards", action="append", metavar="NAME", help="Board name or id (repeatable)")
    p.add_argument("--all-boards", action="store_true", help="Sync every open board")
    p.add_argument("--full", action="store_true", help="Fetch a full snapshot instead of delta actions")
    p.add_argument("--reconcile", action="store_true", help="Prune cached cards missing from the snapshot")
    p.add_argument("--include-closed", action="store_true", help="Include archived cards")
    p.add_argument("--quiet", action="store_true", help="Suppress progress output")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("boards", help="List cached boards, or live boards with --live")
    p.add_argument("--live", action="store_true", help="Query the Trello API instead of the cache")
    p.set_defaults(func=cmd_boards)

    p = sub.add_parser("list", help="List cached cards")
    p.add_argument("--board", help="Board id or name fragment")
    p.add_argument("--list", dest="list_name", help="List id or name fragment")
    p.add_argument("--label", help="Label name fragment")
    p.add_argument("--member", help="Member username fragment")
    p.add_argument("--match", help="Regex that the title or description must match")
    p.add_argument("--skip", help="Regex that excludes matching cards")
    p.add_argument("--preview", nargs="?", const=160, type=int, default=None, metavar="CHARS", help="Show a flattened description preview")
    p.add_argument("--max", type=int, default=50, help="Maximum rows (0 = no limit)")
    p.add_argument("--closed", action="store_true", help="Include archived cards")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("search", help="Full-text search cached cards")
    p.add_argument("query")
    p.add_argument("--board", help="Board id or name fragment")
    p.add_argument("--list", dest="list_name", help="List id or name fragment")
    p.add_argument("--label", help="Label name fragment")
    p.add_argument("--member", help="Member username fragment")
    p.add_argument("--mode", choices=["all", "any", "phrase", "fts"], default="all")
    p.add_argument("--sort", choices=["time", "rank"], default="rank")
    p.add_argument("--preview", nargs="?", const=160, type=int, default=None, metavar="CHARS")
    p.add_argument("--max", type=int, default=30, help="Maximum rows (0 = no limit)")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("due", help="List incomplete cards due soon or overdue")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--board", help="Board id or name fragment")
    p.add_argument("--member", help="Member username fragment")
    p.add_argument("--max", type=int, default=50)
    p.set_defaults(func=cmd_due)

    p = sub.add_parser("stale", help="List open cards without recent activity")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--board", help="Board id or name fragment")
    p.add_argument("--list", dest="list_name", help="List id or name fragment")
    p.add_argument("--max", type=int, default=50)
    p.set_defaults(func=cmd_stale)

    p = sub.add_parser("open", help="Show full details for rows from the last listing")
    p.add_argument("rows", help="Row numbers, e.g. 1, 3, or 2-5")
    p.add_argument("--desc-chars", type=int, default=2000)
    p.add_argument("--max-comments", type=int, default=10)
    p.add_argument("--no-frame", action="store_true")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("status", help="Show cache and credential status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("purge", help="Delete all cached data")
    p.add_argument("--vacuum", action="store_true", help="Run VACUUM after deleting rows")
    p.set_defaults(func=cmd_purge)

    p = sub.add_parser("install-sync", help="Install the hidden Windows scheduled sync task")
    p.add_argument("--interval", type=int, default=30, help="Minutes between syncs")
    p.set_defaults(func=cmd_install_sync)

    p = sub.add_parser("uninstall-sync", help="Remove the Windows scheduled sync task")
    p.set_defaults(func=cmd_uninstall_sync)
    return parser


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
