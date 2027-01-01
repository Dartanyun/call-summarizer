"""Языковая модель для саммари, вопросов по созвонам и итогов недели.

Claude API (облако Anthropic), другие облачные сервисы (cloud.py) или локальная модель через
Ollama — тогда текст созвона не покидает компьютер. Остальной код работает с ними одинаково.
"""

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from . import cloud, config, osdeps

BACKENDS = [
    ("claude", "Claude API (облако Anthropic)"),
    *((p, cloud.PROVIDERS[p].title) for p in cloud.LLM_PROVIDERS),
    ("ollama", "Локальная модель (Ollama) — текст не уходит в интернет"),
]
OLLAMA_URL = "http://localhost:11434"

# если модель Claude откажется отвечать по соображениям безопасности,
# API сам повторит запрос на подходящей запасной модели (у Haiku запасной нет)
def _fallback(model: str) -> dict:
    if "haiku" in model:
        return {}
    return {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}


class LLMError(RuntimeError):
    pass


@dataclass
class Block:
    """Часть сообщения. cache — длинный общий кусок (транскрипт): Claude кэширует его между запросами."""
    text: str
    cache: bool = False


Message = dict  # {"role": "user" | "assistant", "content": str | list[Block]}


def backend(cfg: dict) -> str:
    name = cfg.get("llm_backend") or "claude"
    return name if name in dict(BACKENDS) else "claude"


def ready(cfg: dict) -> bool:
    """Можно ли сейчас делать саммари: есть ключ и выбрана модель."""
    name = backend(cfg)
    if name == "ollama":
        return bool(cfg.get("ollama_model"))
    if name in cloud.PROVIDERS:
        return not cloud.missing(cfg, name)
    return bool(config.api_key(cfg))


def not_ready_text(cfg: dict) -> str:
    """Чего не хватает — со строчной буквы, для середины фразы («Чтобы …, добавьте …»)."""
    name = backend(cfg)
    if name == "ollama":
        return "выберите локальную модель Ollama в настройках"
    if name in cloud.PROVIDERS:
        return f"укажите {cloud.missing(cfg, name) or 'модель'} для «{cloud.PROVIDERS[name].name}» в настройках"
    return "добавьте API-ключ Anthropic"


def who(cfg: dict) -> str:
    """Кто пишет текст — для подписей «… пишет саммари»."""
    name = backend(cfg)
    if name in cloud.PROVIDERS:
        return "Модель" if name == cloud.CUSTOM else cloud.PROVIDERS[name].name
    return "Локальная модель" if name == "ollama" else "Claude"


def model_label(cfg: dict) -> str:
    if backend(cfg) == "ollama":
        return f"Ollama · {cfg.get('ollama_model', '')}"
    if (name := backend(cfg)) in cloud.PROVIDERS:
        model = cloud.model(cfg, name).rpartition("/")[2] if name == cloud.YANDEX else cloud.model(cfg, name)
        return f"{cloud.PROVIDERS[name].name} · {model}"
    label = dict(config.CLAUDE_MODELS).get(cfg["claude_model"], cfg["claude_model"])
    return label.split(" — ")[0]


# ---------------- общий вход ----------------

def complete_json(cfg: dict, system: str, blocks: list[Block], schema: dict, max_tokens: int = 16000,
                  cancelled: Callable[[], bool] = lambda: False, effort: str | None = None) -> dict | None:
    """Ответ строго по JSON-схеме. None — модель отказалась или ответ не разобрался."""
    if backend(cfg) == "ollama":
        text = _ollama_chat(cfg, system, [{"role": "user", "content": blocks}], schema=schema, cancelled=cancelled)
    elif backend(cfg) in cloud.PROVIDERS:
        text = _cloud_json(cfg, system, blocks, schema, cancelled)
    else:
        text = _claude_json(cfg, system, blocks, schema, max_tokens, cancelled=cancelled, effort=effort)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def stream(cfg: dict, system: str, messages: list[Message], on_text: Callable[[str], None],
           cancelled: Callable[[], bool] = lambda: False, max_tokens: int = 64000) -> tuple[str, bool]:
    """Пишет ответ по кусочкам (on_text) и возвращает (весь текст, обрезан ли по длине)."""
    if backend(cfg) == "ollama":
        parts: list[str] = []

        def collect(chunk: str):
            parts.append(chunk)
            on_text(chunk)

        _ollama_chat(cfg, system, messages, on_text=collect, cancelled=cancelled)
        return "".join(parts).strip(), False
    if backend(cfg) in cloud.PROVIDERS:
        return _cloud_stream(cfg, system, messages, on_text, cancelled)
    return _claude_stream(cfg, system, messages, on_text, cancelled, max_tokens)


# ---------------- Claude ----------------

def _claude_client(cfg: dict):
    import anthropic

    key = config.api_key(cfg)
    if not key:
        raise LLMError("Не задан API-ключ Anthropic. Укажите его в «Настройках» "
                       "(получить ключ: console.anthropic.com → API Keys).")
    return anthropic.Anthropic(api_key=key)


@contextmanager
def _claude_errors(model: str) -> Iterator[None]:
    import anthropic

    try:
        yield
    except anthropic.AuthenticationError as e:
        raise LLMError("API-ключ не подошёл. Проверьте его в «Настройках».") from e
    except anthropic.PermissionDeniedError as e:
        raise LLMError(f"Нет доступа к модели {model}: {e.message}") from e
    except anthropic.NotFoundError as e:
        raise LLMError(f"Модель {model} не найдена: {e.message}") from e
    except anthropic.RateLimitError as e:
        raise LLMError("Превышен лимит запросов к API. Попробуйте через минуту.") from e
    except anthropic.BadRequestError as e:
        raise LLMError(f"API отклонил запрос: {e.message}") from e
    except anthropic.APIStatusError as e:
        raise LLMError(f"Ошибка API ({e.status_code}): {e.message}") from e
    except anthropic.APIConnectionError as e:
        # APITimeoutError — тоже APIConnectionError
        how = (f"Проверьте прокси в «Настройках» → «Общие» → «Сеть» (сейчас {osdeps.proxy_label(proxy)})." if (proxy := config.load().get("proxy"))
               else "Проверьте интернет. Если Claude API недоступен из вашей сети, укажите прокси "
                    "в «Настройках» → «Общие» → «Сеть».")
        raise LLMError(f"Нет соединения с API Anthropic. {how}") from e


def _claude_content(content) -> list[dict] | str:
    if isinstance(content, str):
        return content
    out = []
    for b in content:
        part = {"type": "text", "text": b.text}
        if b.cache:
            part["cache_control"] = {"type": "ephemeral"}
        out.append(part)
    return out


def _claude_json(cfg: dict, system: str, blocks: list[Block], schema: dict, max_tokens: int,
                 cancelled: Callable[[], bool] = lambda: False, effort: str | None = None) -> str | None:
    if cancelled():
        raise LLMError("Отменено.")
    client = _claude_client(cfg)
    model = cfg["claude_model"]
    with _claude_errors(model):
        with client.beta.messages.stream(
            model=model,
            max_tokens=max_tokens,
            **_fallback(model),
            thinking={"type": "adaptive"},
            output_config={"effort": effort or cfg["effort"], "format": {"type": "json_schema", "schema": schema}},
            system=system,
            messages=[{"role": "user", "content": _claude_content(blocks)}],
        ) as s:
            for _event in s:
                if cancelled():
                    s.close()
                    raise LLMError("Отменено.")
            response = s.get_final_message()
    if response.stop_reason in ("refusal", "max_tokens", "schema_enforcement_failed"):
        return None
    return next((b.text for b in response.content if b.type == "text"), None)


def _claude_stream(cfg: dict, system: str, messages: list[Message], on_text, cancelled, max_tokens: int):
    if cancelled():
        raise LLMError("Отменено.")
    client = _claude_client(cfg)
    model = cfg["claude_model"]
    parts: list[str] = []
    with _claude_errors(model):
        with client.beta.messages.stream(
            model=model,
            max_tokens=max_tokens,
            **_fallback(model),
            thinking={"type": "adaptive"},
            output_config={"effort": cfg["effort"]},
            system=system,
            messages=[{"role": m["role"], "content": _claude_content(m["content"])} for m in messages],
        ) as s:
            # Идём по всем событиям потока (включая thinking_delta), а не только text_stream,
            # чтобы отмена срабатывала сразу, пока модель ещё «думает».
            for event in s:
                if cancelled():
                    s.close()
                    raise LLMError("Отменено.")
                if event.type == "content_block_delta" and event.delta.type == "text_delta":
                    text = event.delta.text
                    parts.append(text)
                    on_text(text)
            final = s.get_final_message()
    if final.stop_reason == "refusal":
        raise LLMError("Модель отказалась обрабатывать этот текст.")
    return "".join(parts).strip(), final.stop_reason == "max_tokens"


# ---------------- другие облачные сервисы ----------------

def _cloud_chat(cfg: dict, system: str, messages: list[Message]) -> list[dict]:
    return [{"role": "system", "content": system}] + [
        {"role": m["role"], "content": _flatten(m["content"])} for m in messages]


def _cloud_stream(cfg: dict, system: str, messages: list[Message], on_text, cancelled) -> tuple[str, bool]:
    name = backend(cfg)
    if what := cloud.missing(cfg, name):
        raise LLMError(f"{cloud.PROVIDERS[name].name}: укажите {what} в «Настройках» → «Саммари».")
    parts: list[str] = []
    think = cloud.ThinkFilter()
    reason = ""

    def put(text: str):
        if text:
            parts.append(text)
            on_text(text)

    try:
        for text, stop in cloud.chat(cfg, name, _cloud_chat(cfg, system, messages), cancelled):
            put(think.feed(text))
            reason = stop or reason
    except cloud.CloudError as e:
        raise LLMError(str(e)) from e
    put(think.flush())
    result = "".join(parts).strip()
    if reason == "content_filter":
        raise LLMError("Модель отказалась обрабатывать этот текст.")
    if not result:
        raise LLMError(f"{cloud.PROVIDERS[name].name}: модель вернула пустой ответ. Попробуйте другую модель.")
    return result, reason == "length"


def _cloud_json(cfg: dict, system: str, blocks: list[Block], schema: dict, cancelled) -> str | None:
    """Ответ по схеме. Строгую схему умеют не все модели — тогда просим просто JSON, а потом и без этого."""
    name = backend(cfg)
    if what := cloud.missing(cfg, name):
        raise LLMError(f"{cloud.PROVIDERS[name].name}: укажите {what} в «Настройках» → «Саммари».")
    ask = Block("Ответь только объектом JSON, без пояснений, строго по этой JSON-схеме:\n"
                + json.dumps(schema, ensure_ascii=False))
    chat = _cloud_chat(cfg, system, [{"role": "user", "content": [*blocks, ask]}])
    formats = [
        {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}},
        {"type": "json_object"},
        None,
    ]
    for fmt in formats:
        try:
            pieces = list(cloud.chat(cfg, name, chat, cancelled, response_format=fmt))
            break
        except cloud.CloudError as e:
            if e.status not in (400, 422) or fmt is None:
                raise LLMError(str(e)) from e
    if pieces and pieces[-1][1] in ("length", "content_filter"):
        return None
    text = "".join(p[0] for p in pieces).rpartition("</think>")[2]
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if 0 <= start < end else None


# ---------------- Ollama ----------------

def ollama_url(cfg: dict) -> str:
    return (cfg.get("ollama_url") or OLLAMA_URL).rstrip("/")


def ollama_models(cfg: dict) -> list[str]:
    """Модели, уже скачанные в Ollama (для списка в настройках)."""
    try:
        with urllib.request.urlopen(f"{ollama_url(cfg)}/api/tags", timeout=3) as r:
            data = json.load(r)
    except (OSError, ValueError):
        return []
    return sorted(m.get("name", "") for m in data.get("models", []) if m.get("name"))


def _flatten(content) -> str:
    return content if isinstance(content, str) else "\n\n".join(b.text for b in content)


def _ollama_chat(cfg: dict, system: str, messages: list[Message], schema: dict | None = None,
                 on_text: Callable[[str], None] | None = None,
                 cancelled: Callable[[], bool] = lambda: False) -> str:
    if cancelled():
        raise LLMError("Отменено.")
    model = cfg.get("ollama_model") or ""
    if not model:
        raise LLMError("Не выбрана локальная модель. Укажите её в «Настройках» → «Саммари».")
    chat = [{"role": "system", "content": system}] + [
        {"role": m["role"], "content": _flatten(m["content"])} for m in messages]
    chars = sum(len(m["content"]) for m in chat)
    # По умолчанию Ollama помнит всего несколько тысяч токенов и молча отрезает начало
    # транскрипта — задаём окно по длине текста (≈3 символа на токен) с запасом на ответ.
    num_ctx = min(131072, max(8192, (chars // 3 + 6000 + 4095) // 4096 * 4096))
    body = {"model": model, "messages": chat, "stream": True,
            "options": {"num_ctx": num_ctx, "temperature": 0.3}}
    if schema is not None:
        body["format"] = schema
    req = urllib.request.Request(f"{ollama_url(cfg)}/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        parts: list[str] = []
        with urllib.request.urlopen(req, timeout=600) as r:
            for line in r:
                if cancelled():
                    raise LLMError("Отменено.")
                if not line.strip():
                    continue
                part = json.loads(line)
                if part.get("error"):
                    raise LLMError(f"Ollama: {part['error']}")
                chunk = part.get("message", {}).get("content", "")
                if chunk:
                    if on_text is not None:
                        on_text(chunk)
                    else:
                        parts.append(chunk)
                if part.get("done"):
                    break
            return "" if on_text is not None else "".join(parts)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read() or b"{}").get("error", "")
        except ValueError:
            pass
        if e.code == 404:
            raise LLMError(f"В Ollama нет модели «{model}». Скачайте её: ollama pull {model}") from e
        raise LLMError(f"Ollama ответил ошибкой {e.code}: {detail or e.reason}") from e
    except urllib.error.URLError as e:
        raise LLMError(f"Не удалось подключиться к Ollama ({ollama_url(cfg)}). "
                       "Запущен ли он? Установка: ollama.com/download") from e
    except (OSError, ValueError) as e:  # оборвалось соединение, истекло время, мусор в ответе
        raise LLMError(f"Ollama не ответил: {e}") from e
