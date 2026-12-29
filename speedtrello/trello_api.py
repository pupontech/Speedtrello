"""Read-only Trello REST client.

Every request in this module is an HTTP GET against https://api.trello.com/1.
The client has no write path. Error messages never include the API key, token,
or request URL, because the query string carries credentials.
"""
from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import db
from .text import flatten_text

API_BASE = "https://api.trello.com/1"
DEFAULT_TIMEOUT = 20
BOARD_FIELDS = "id,name,dateLastActivity,shortUrl"
CARD_FIELDS = (
    "id,name,desc,idList,idLabels,idMembers,due,dueComplete,closed,"
    "dateLastActivity,shortUrl"
)


class TrelloAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _redact(message: str, key: str, token: str) -> str:
    for secret in (key, token):
        if secret:
            message = message.replace(secret, "[redacted]")
            encoded = urllib.parse.quote(secret, safe="")
            if encoded != secret:
                message = message.replace(encoded, "[redacted]")
    return message


def _get_json(path: str, key: str, token: str, params=None, timeout=DEFAULT_TIMEOUT):
    if not path.startswith("/"):
        path = "/" + path
    if re.search(r"[\x00-\x20\x7f]", path):
        raise TrelloAPIError("invalid Trello API path")
    query = {"key": key, "token": token}
    if params:
        for name, value in params.items():
            if value is not None:
                query[name] = str(value)
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "Speedtrello/0.1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw = exc.read(400)
            detail = _redact(raw.decode("utf-8", "replace"), key, token)
            detail = " ".join(detail.split())[:200]
        except Exception:
            detail = ""
        message = f"Trello API returned HTTP {exc.code} for GET {path}"
        if detail:
            message += f": {detail}"
        raise TrelloAPIError(_redact(message, key, token), status=exc.code) from None
    except urllib.error.URLError as exc:
        reason = _redact(str(exc.reason), key, token)
        raise TrelloAPIError(f"could not reach Trello API for GET {path}: {reason}") from None
    except TimeoutError:
        raise TrelloAPIError(f"Trello API request timed out for GET {path}") from None
    except (http.client.HTTPException, ValueError, OSError) as exc:
        message = _redact(f"network error for GET {path}: {exc}", key, token)
        raise TrelloAPIError(message) from None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TrelloAPIError(f"Trello API returned invalid JSON for GET {path}") from None


def normalize_board(raw) -> dict:
    return {
        "id": raw.get("id") or "",
        "name": raw.get("name") or "",
        "last_activity": db.normalize_timestamp(raw.get("dateLastActivity")),
        "short_url": raw.get("shortUrl") or "",
    }


def list_boards(key: str, token: str, timeout=DEFAULT_TIMEOUT):
    data = _get_json(
        "/members/me/boards",
        key,
        token,
        {"filter": "open", "fields": BOARD_FIELDS},
        timeout,
    )
    if not isinstance(data, list):
        raise TrelloAPIError("unexpected response from GET /members/me/boards")
    return [normalize_board(item) for item in data if isinstance(item, dict)]


def _pos(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _label_name(label) -> str:
    name = flatten_text(label.get("name") or "", 80)
    if name:
        return name
    color = flatten_text(label.get("color") or "", 40)
    if color:
        return color
    return str(label.get("id") or "label")


def _member_name(member) -> str:
    name = flatten_text(member.get("username") or "", 80)
    if name:
        return name
    name = flatten_text(member.get("fullName") or "", 80)
    if name:
        return name
    return str(member.get("id") or "")


def _unique_join(values) -> str:
    seen = set()
    out = []
    for value in values:
        value = (value or "").strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return ", ".join(out)


def _labels_for(raw_card, label_map=None) -> str:
    labels = raw_card.get("labels")
    if isinstance(labels, list):
        names = [_label_name(label) for label in labels if isinstance(label, dict)]
        return _unique_join(names)
    ids = raw_card.get("idLabels") or []
    if label_map:
        return _unique_join([label_map.get(label_id, label_id) for label_id in ids])
    return _unique_join(ids)


def _members_for(raw_card, member_map) -> str:
    members = raw_card.get("members")
    if isinstance(members, list) and members:
        names = [_member_name(member) for member in members if isinstance(member, dict)]
        return _unique_join(names)
    ids = raw_card.get("idMembers") or []
    return _unique_join([member_map.get(member_id, member_id) for member_id in ids])


def _collect_member_map(raw_cards) -> dict:
    out = {}
    for raw in raw_cards or []:
        for member in raw.get("members") or []:
            if isinstance(member, dict) and member.get("id"):
                out[member["id"]] = _member_name(member)
    return out


def _checklists_text(raw_card) -> str:
    checklists = [item for item in (raw_card.get("checklists") or []) if isinstance(item, dict)]
    checklists.sort(key=lambda item: _pos(item.get("pos")))
    lines = []
    for checklist in checklists:
        items = [item for item in (checklist.get("checkItems") or []) if isinstance(item, dict)]
        items.sort(key=lambda item: _pos(item.get("pos")))
        for item in items:
            mark = "x" if item.get("state") == "complete" else " "
            name = flatten_text(item.get("name") or "", 1000)
            lines.append(f"[{mark}] {name}")
    return "\n".join(lines)


def _comments_by_card(actions, default_card_id=None) -> dict:
    grouped = {}
    for action in actions or []:
        if not isinstance(action, dict):
            continue
        if action.get("type") != "commentCard":
            continue
        data = action.get("data") or {}
        card = data.get("card") or {}
        card_id = card.get("id") or default_card_id
        if not card_id:
            continue
        date = db.normalize_timestamp(action.get("date")) or ""
        creator = action.get("memberCreator") or {}
        who = flatten_text(creator.get("username") or creator.get("fullName") or "unknown", 80)
        body = flatten_text(data.get("text") or "", 2000)
        line = f"{date} {who}: {body}".strip()
        grouped.setdefault(card_id, []).append((str(action.get("date") or ""), line))
    out = {}
    for card_id, entries in grouped.items():
        entries.sort(key=lambda item: item[0], reverse=True)
        out[card_id] = "\n".join(line for _, line in entries)
    return out


def _normalize_card(
    raw,
    *,
    board_id,
    board_name,
    list_names,
    comments_map,
    member_map=None,
    label_map=None,
) -> dict:
    card_id = raw.get("id") or ""
    list_id = raw.get("idList") or ""
    list_name = list_names.get(list_id, "")
    if not list_name:
        list_obj = raw.get("list")
        if isinstance(list_obj, dict):
            list_name = list_obj.get("name") or ""
    return {
        "id": card_id,
        "board_id": board_id,
        "board_name": board_name or "",
        "list_id": list_id,
        "list_name": list_name or "",
        "name": raw.get("name") or "",
        "desc": raw.get("desc") or "",
        "labels": _labels_for(raw, label_map),
        "members": _members_for(raw, member_map or {}),
        "checklists_text": _checklists_text(raw),
        "comments_text": comments_map.get(card_id, ""),
        "due": db.normalize_timestamp(raw.get("due")),
        "due_complete": 1 if raw.get("dueComplete") else 0,
        "closed": 1 if raw.get("closed") else 0,
        "last_activity": db.normalize_timestamp(raw.get("dateLastActivity")),
        "short_url": raw.get("shortUrl") or "",
    }


def fetch_board_snapshot(
    key: str,
    token: str,
    board_id: str,
    include_closed: bool = False,
    comment_limit: int = 200,
    timeout=DEFAULT_TIMEOUT,
) -> dict:
    board_raw = _get_json(f"/boards/{board_id}", key, token, {"fields": BOARD_FIELDS}, timeout)
    lists_raw = _get_json(
        f"/boards/{board_id}/lists",
        key,
        token,
        {"filter": "all", "fields": "id,name,closed,pos"},
        timeout,
    )
    cards_raw = _get_json(
        f"/boards/{board_id}/cards",
        key,
        token,
        {
            "filter": "all" if include_closed else "open",
            "fields": CARD_FIELDS,
            "labels": "true",
            "members": "true",
            "checklists": "all",
        },
        timeout,
    )
    actions_raw = _get_json(
        f"/boards/{board_id}/actions",
        key,
        token,
        {"filter": "commentCard", "limit": str(int(comment_limit))},
        timeout,
    )
    if not isinstance(board_raw, dict):
        raise TrelloAPIError(f"unexpected response from GET /boards/{board_id}")
    if not isinstance(lists_raw, list):
        raise TrelloAPIError(f"unexpected response from GET /boards/{board_id}/lists")
    if not isinstance(cards_raw, list):
        raise TrelloAPIError(f"unexpected response from GET /boards/{board_id}/cards")
    if not isinstance(actions_raw, list):
        actions_raw = []

    board = normalize_board(board_raw)
    board["id"] = board["id"] or board_id
    lists = []
    for item in lists_raw:
        if not isinstance(item, dict):
            continue
        lists.append(
            {
                "id": item.get("id") or "",
                "board_id": board["id"],
                "name": item.get("name") or "",
                "pos": _pos(item.get("pos")),
            }
        )
    list_names = {item["id"]: item["name"] for item in lists}
    raw_cards = [item for item in cards_raw if isinstance(item, dict)]
    member_map = _collect_member_map(raw_cards)
    comments_map = _comments_by_card(actions_raw)
    cards = [
        _normalize_card(
            raw,
            board_id=board["id"],
            board_name=board["name"],
            list_names=list_names,
            comments_map=comments_map,
            member_map=member_map,
        )
        for raw in raw_cards
    ]
    return {"board": board, "lists": lists, "cards": cards}


def fetch_board_delta_actions(
    key: str,
    token: str,
    board_id: str,
    since_iso,
    limit: int = 1000,
    timeout=DEFAULT_TIMEOUT,
):
    params = {"limit": str(int(limit))}
    if since_iso:
        params["since"] = since_iso
    data = _get_json(f"/boards/{board_id}/actions", key, token, params, timeout)
    if not isinstance(data, list):
        raise TrelloAPIError(f"unexpected response from GET /boards/{board_id}/actions")
    return data


def fetch_card(
    key: str,
    token: str,
    card_id: str,
    board_name: str = "",
    include_comments: bool = True,
    comment_limit: int = 50,
    timeout=DEFAULT_TIMEOUT,
) -> dict:
    raw = _get_json(
        f"/cards/{card_id}",
        key,
        token,
        {
            "fields": CARD_FIELDS + ",idBoard",
            "labels": "true",
            "members": "true",
            "checklists": "all",
            "list": "true",
        },
        timeout,
    )
    if not isinstance(raw, dict):
        raise TrelloAPIError(f"unexpected response from GET /cards/{card_id}")
    actions_raw = []
    if include_comments:
        actions = _get_json(
            f"/cards/{card_id}/actions",
            key,
            token,
            {"filter": "commentCard", "limit": str(int(comment_limit))},
            timeout,
        )
        if isinstance(actions, list):
            actions_raw = actions
    comments_map = _comments_by_card(actions_raw, default_card_id=card_id)
    member_map = _collect_member_map([raw])
    list_obj = raw.get("list") if isinstance(raw.get("list"), dict) else {}
    list_names = {(raw.get("idList") or ""): (list_obj.get("name") or "")}
    return _normalize_card(
        raw,
        board_id=raw.get("idBoard") or "",
        board_name=board_name,
        list_names=list_names,
        comments_map=comments_map,
        member_map=member_map,
    )
