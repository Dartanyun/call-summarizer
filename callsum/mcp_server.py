"""Локальный MCP-сервер поверх библиотеки созвонов (`call-summarizer --mcp`).

Говорит по JSON-RPC 2.0 через stdio (без сторонних зависимостей и без запуска Qt),
чтобы Claude Code, Codex, Antigravity, Cursor и другие ИИ-агенты могли искать
по созвонам, читать саммари, транскрипты и открытые задачи.
"""

import json
import sys
from datetime import datetime, timedelta
from typing import Any

from . import __version__, sections, storage, tags

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "list_calls",
        "description": "Список записанных созвонов (новые сначала). Можно фильтровать по тексту, участнику, тегу или числу дней.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поиск по названию, саммари или участникам"},
                "participant": {"type": "string", "description": "Имя участника (подстрока без учёта регистра)"},
                "tag": {"type": "string", "description": "Название тега, например «Работа» (без учёта регистра)"},
                "days": {"type": "integer", "description": "Только созвоны за последние N дней"},
                "limit": {"type": "integer", "description": "Максимум результатов (по умолчанию 20, макс. 100)"},
            },
        },
    },
    {
        "name": "search_calls",
        "description": "Полнотекстовый поиск по саммари и транскриптам созвонов. Возвращает совпадения с таймкодами.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Что искать (фраза или ключевые слова)"},
                "days": {"type": "integer", "description": "Ограничить последними N днями"},
                "limit": {"type": "integer", "description": "Максимум созвонов в ответе (по умолчанию 10)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_call_summary",
        "description": "Полное саммари, список участников, задачи и метаданные конкретного созвона.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string", "description": "ID созвона (из list_calls или search_calls)"},
            },
            "required": ["call_id"],
        },
    },
    {
        "name": "get_call_transcript",
        "description": "Транскрипт созвона (целиком или по диапазону таймкодов в секундах).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string", "description": "ID созвона"},
                "start_sec": {"type": "number", "description": "Начало диапазона, секунды (необязательно)"},
                "end_sec": {"type": "number", "description": "Конец диапазона, секунды (необязательно)"},
            },
            "required": ["call_id"],
        },
    },
    {
        "name": "list_open_tasks",
        "description": "Открытые (невыполненные) задачи из саммари созвонов за последние N дней.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "За сколько последних дней искать (по умолчанию 14)"},
                "assignee": {"type": "string", "description": "Фильтр по исполнителю (подстрока без учёта регистра)"},
            },
        },
    },
]


def _ts(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _find_call(call_id: str) -> storage.Call | None:
    for call in storage.list_calls():
        if call.id == call_id:
            return call
    return None


def _call_brief(call: storage.Call) -> dict[str, Any]:
    return {
        "id": call.id,
        "title": call.title,
        "created": call.created.isoformat(timespec="seconds"),
        "duration_sec": round(call.duration, 1),
        "status": call.status,
        "app": call.meta.get("app") or "",
        "participants": call.participants(),
        "tags": [t.name for t in tags.of(call, tags.load())],
        "has_summary": bool(call.summary()),
        "has_transcript": call.has_transcript(),
    }


def _tool_list_calls(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip().lower()
    participant = str(args.get("participant") or "").strip().lower()
    tag = str(args.get("tag") or "").strip().casefold()
    library = tags.load()
    days = args.get("days")
    limit = max(1, min(100, int(args.get("limit") or 20)))
    since = datetime.now() - timedelta(days=int(days)) if days else None

    out = []
    for call in storage.list_calls():
        if since and call.created < since:
            continue
        people = call.participants()
        if participant and not any(participant in p.lower() for p in people):
            continue
        if tag and tag not in (t.name.casefold() for t in tags.of(call, library)):
            continue
        if query:
            hay = " ".join([call.title, *people, call.summary()]).lower()
            if query not in hay:
                continue
        out.append(_call_brief(call))
        if len(out) >= limit:
            break
    return {"calls": out, "count": len(out)}


def _tool_search_calls(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"matches": [], "count": 0}
    q_low = query.lower()
    tokens = [t for t in q_low.split() if len(t) >= 2] or [q_low]
    days = args.get("days")
    limit = max(1, min(50, int(args.get("limit") or 10)))
    since = datetime.now() - timedelta(days=int(days)) if days else None

    scored: list[tuple[int, dict[str, Any]]] = []
    for call in storage.list_calls():
        if since and call.created < since:
            continue
        snippets: list[dict[str, Any]] = []
        score = 0
        if q_low in call.title.lower():
            score += 5
        summary = call.summary()
        if summary:
            for line in summary.splitlines():
                low = line.lower()
                if q_low in low or (len(tokens) > 1 and all(t in low for t in tokens)):
                    score += 3
                    if len(snippets) < 4:
                        snippets.append({"where": "summary", "text": line.strip()[:240]})
        names = call.speaker_names()
        for p in call.paragraphs():
            text = p.get("text") or ""
            low = text.lower()
            if q_low in low or (len(tokens) > 1 and all(t in low for t in tokens)):
                score += 2 if q_low in low else 1
                if len(snippets) < 6:
                    idx = low.find(q_low) if q_low in low else low.find(tokens[0])
                    start = max(0, idx - 60)
                    frag = ("…" if start else "") + text[start:idx + 180].strip() + ("…" if idx + 180 < len(text) else "")
                    sid = p.get("speaker")
                    snippets.append({
                        "where": "transcript",
                        "time": _ts(p.get("start", 0)),
                        "start_sec": p.get("start", 0),
                        "speaker": names.get(sid, sid) if sid else "",
                        "text": frag,
                    })
        if score > 0:
            scored.append((score, {**_call_brief(call), "snippets": snippets}))
    scored.sort(key=lambda item: (-item[0], item[1]["created"]))
    matches = [item[1] for item in scored[:limit]]
    return {"query": query, "matches": matches, "count": len(matches)}


def _tool_get_call_summary(args: dict[str, Any]) -> dict[str, Any]:
    call_id = str(args.get("call_id") or "").strip()
    call = _find_call(call_id)
    if call is None:
        raise ValueError(f"Созвон '{call_id}' не найден.")
    tasks = [
        {"who": t.assignee or "не указан", "what": t.what, "due": t.deadline or "не указан",
         "done": t.done, "time": _ts(t.at) if t.at is not None else ""}
        for t in call.tasks()
    ]
    return {
        **_call_brief(call),
        "summary": call.summary(),
        "tasks": tasks,
        "open_questions": sections.section(call.summary(), ("открытые вопросы", "open questions", "вопросы")),
    }


def _tool_get_call_transcript(args: dict[str, Any]) -> dict[str, Any]:
    call_id = str(args.get("call_id") or "").strip()
    call = _find_call(call_id)
    if call is None:
        raise ValueError(f"Созвон '{call_id}' не найден.")
    start_sec = args.get("start_sec")
    end_sec = args.get("end_sec")
    paras = call.paragraphs()
    if start_sec is not None:
        paras = [p for p in paras if float(p.get("end", 0)) >= float(start_sec)]
    if end_sec is not None:
        paras = [p for p in paras if float(p.get("start", 0)) <= float(end_sec)]
    names = call.speaker_names()
    lines = []
    for p in paras:
        sid = p.get("speaker")
        who = f"{names.get(sid, sid)}: " if sid else ""
        lines.append(f"[{_ts(p.get('start', 0))}] {who}{p.get('text', '')}")
    return {
        "id": call.id,
        "title": call.title,
        "created": call.created.isoformat(timespec="seconds"),
        "segments": len(lines),
        "transcript": "\n\n".join(lines),
    }


def _tool_list_open_tasks(args: dict[str, Any]) -> dict[str, Any]:
    days = max(1, min(365, int(args.get("days") or 14)))
    assignee = str(args.get("assignee") or "").strip().lower()
    since = datetime.now() - timedelta(days=days)
    items = []
    for call in storage.list_calls():
        if call.created < since or not call.summary():
            continue
        for t in call.tasks():
            if t.done:
                continue
            if assignee and assignee not in (t.who or "").lower():
                continue
            items.append({
                "call_id": call.id,
                "call_title": call.title,
                "date": call.created.date().isoformat(),
                "who": t.assignee or "не указан",
                "what": t.what,
                "due": t.deadline or "не указан",
                "time": _ts(t.at) if t.at is not None else "",
            })
    return {"tasks": items, "count": len(items)}


_HANDLERS = {
    "list_calls": _tool_list_calls,
    "search_calls": _tool_search_calls,
    "get_call_summary": _tool_get_call_summary,
    "get_call_transcript": _tool_get_call_transcript,
    "list_open_tasks": _tool_list_open_tasks,
}


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Обрабатывает одно JSON-RPC 2.0 сообщение. Для уведомлений (без id) возвращает None."""
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None
    if method == "initialize":
        client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "call-summarizer", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        handler = _HANDLERS.get(name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }
        try:
            payload = handler(args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as e:  # noqa: BLE001 — возвращаем ошибку агенту, а не роняем сервер
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {e}"}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve() -> int:
    """Запускает MCP-сервер на stdin/stdout (newline-delimited JSON)."""
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as e:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}}
        else:
            resp = handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
