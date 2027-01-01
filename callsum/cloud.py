"""Облачные сервисы, кроме Claude: адреса, ключи и запросы к их OpenAI-совместимым API.

Один и тот же ключ сервиса служит и для саммари, и для распознавания речи: ключи лежат в
настройке cloud_keys по имени сервиса, вводить их дважды не нужно.
"""

import json
import os
import queue
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass


class CloudError(RuntimeError):
    def __init__(self, text: str, status: int = 0):
        super().__init__(text)
        self.status = status


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    title: str            # строка в списке настроек
    url: str = ""         # основа адреса, к ней добавляется /chat/completions и /models
    env: str = ""         # переменная окружения с ключом, если в настройках его нет
    keys_page: str = ""
    key_hint: str = ""


CUSTOM = "custom"
YANDEX = "yandex"

_ALL = [
    Provider("openai", "OpenAI", "OpenAI (ChatGPT)", "https://api.openai.com/v1",
             "OPENAI_API_KEY", "https://platform.openai.com/api-keys", "sk-…"),
    Provider("gemini", "Gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
             "GEMINI_API_KEY", "https://aistudio.google.com/apikey", "ключ из Google AI Studio"),
    Provider("openrouter", "OpenRouter", "OpenRouter — сотни моделей по одному ключу", "https://openrouter.ai/api/v1",
             "OPENROUTER_API_KEY", "https://openrouter.ai/keys", "sk-or-…"),
    Provider("deepseek", "DeepSeek", "DeepSeek", "https://api.deepseek.com",
             "DEEPSEEK_API_KEY", "https://platform.deepseek.com/api_keys", "sk-…"),
    Provider("mistral", "Mistral", "Mistral", "https://api.mistral.ai/v1",
             "MISTRAL_API_KEY", "https://console.mistral.ai/api-keys", "ключ из консоли Mistral"),
    Provider("groq", "Groq", "Groq — открытые модели, очень быстро", "https://api.groq.com/openai/v1",
             "GROQ_API_KEY", "https://console.groq.com/keys", "gsk_…"),
    Provider(YANDEX, "Yandex Cloud", "Yandex Cloud (YandexGPT)", "https://ai.api.cloud.yandex.net/v1",
             "YANDEX_API_KEY", "https://aistudio.yandex.ru/", "API-ключ сервисного аккаунта"),
    Provider("deepgram", "Deepgram", "Deepgram", "https://api.deepgram.com/v1",
             "DEEPGRAM_API_KEY", "https://console.deepgram.com/", "ключ из консоли Deepgram"),
    Provider(CUSTOM, "Свой сервер", "Другой OpenAI-совместимый сервис", key_hint="если сервису нужен ключ"),
]
PROVIDERS = {p.id: p for p in _ALL}

# кто умеет писать саммари (Deepgram только распознаёт речь)
LLM_PROVIDERS = [p.id for p in _ALL if p.id != "deepgram"]

# этими моделями саммари не написать — в списке они только мешают
_NOT_CHAT = ("embed", "whisper", "transcribe", "tts", "image", "dall-e", "moderation", "realtime", "audio",
             "sora", "imagen", "veo", "voxtral", "ocr", "guard", "speech", "davinci", "babbage", "aqa", "lyria")


def key(cfg: dict, provider: str) -> str:
    saved = (cfg.get("cloud_keys") or {}).get(provider) or ""
    env = PROVIDERS[provider].env if provider in PROVIDERS else ""
    return saved.strip() or (os.environ.get(env, "").strip() if env else "")


def base_url(cfg: dict, provider: str) -> str:
    if provider != CUSTOM:
        return PROVIDERS[provider].url
    url = (cfg.get("llm_url") or "").strip().rstrip("/")
    return url.removesuffix("/chat/completions").rstrip("/")


def model(cfg: dict, provider: str) -> str:
    return ((cfg.get("cloud_models") or {}).get(provider) or "").strip()


def missing(cfg: dict, provider: str, need_model: bool = True) -> str:
    """Чего не хватает, чтобы сервис работал («API-ключ», «адрес API»…). Пусто — всё есть."""
    if not base_url(cfg, provider).startswith(("http://", "https://")):
        return "адрес API (целиком, с https://)"
    if provider != CUSTOM and not key(cfg, provider):
        return "API-ключ"
    if provider == YANDEX and not (cfg.get("yandex_folder") or "").strip():
        return "идентификатор каталога"
    if need_model and not model(cfg, provider):
        return "модель"
    return ""


def _headers(cfg: dict, provider: str) -> dict[str, str]:
    headers = {}
    if token := key(cfg, provider):
        headers["Authorization"] = f"{'Api-Key' if provider == YANDEX else 'Bearer'} {token}"
    if provider == YANDEX:
        headers["OpenAI-Project"] = (cfg.get("yandex_folder") or "").strip()
    return headers


def error_detail(body: str) -> str:
    """Текст ошибки из ответа: сервисы кладут его в разные поля."""
    try:
        data = json.loads(body)
    except ValueError:
        return " ".join(body.split())[:300]
    if isinstance(data, list):
        data = data[0] if data else {}
    if isinstance(data, dict):
        err = data.get("error") or data.get("message") or data.get("detail") or data.get("err_msg") or data
        if isinstance(err, dict):
            err = err.get("message") or err
        data = err
    return (data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))[:300]


def http_error(name: str, status: int, body: str) -> CloudError:
    detail = error_detail(body)
    if status == 401:
        text = f"{name}: API-ключ не подошёл. Проверьте его в «Настройках»."
    elif status == 402:
        text = f"{name}: на счёте не хватает денег. {detail}"
    elif status == 403:
        text = f"{name}: доступ запрещён (ключ без нужных прав или сервис недоступен в вашей стране). {detail}"
    elif status == 404:
        text = f"{name}: адрес или модель не найдены. {detail}"
    elif status == 413:
        text = f"{name}: запрос слишком большой для этой модели или тарифа. {detail}"
    elif status == 429:
        text = f"{name}: превышен лимит запросов или исчерпана квота. {detail}"
    else:
        text = f"{name}: ошибка {status}. {detail}"
    return CloudError(text.strip(), status)


def connection_error(name: str, e: Exception) -> CloudError:
    return CloudError(f"{name}: нет соединения ({e or type(e).__name__}). Проверьте интернет; если сервис недоступен "
                      "из вашей сети, укажите прокси в «Настройках» → «Общие» → «Сеть».")


def list_models(cfg: dict, provider: str) -> list[str]:
    """Модели, доступные по этому ключу."""
    import httpx2

    name = PROVIDERS[provider].name
    if what := missing(cfg, provider, need_model=False):
        raise CloudError(f"Укажите {what}.")
    try:
        with httpx2.Client(timeout=20) as client:
            r = client.get(f"{base_url(cfg, provider)}/models", headers=_headers(cfg, provider))
        if r.status_code >= 400:
            raise http_error(name, r.status_code, r.text)
        data = r.json()
    except (httpx2.HTTPError, httpx2.InvalidURL) as e:
        raise connection_error(name, e) from e
    except ValueError as e:
        raise CloudError(f"{name}: вместо списка моделей пришёл непонятный ответ. Проверьте адрес API.") from e
    items = data.get("data") if isinstance(data, dict) else data
    ids = {str(m.get("id") or "").removeprefix("models/") for m in items or [] if isinstance(m, dict)}
    return sorted((i for i in ids if i and not any(x in i.lower() for x in _NOT_CHAT)), key=str.lower)


def check(cfg: dict, provider: str) -> str:
    """Короткий настоящий запрос к выбранной модели."""
    if what := missing(cfg, provider):
        raise CloudError(f"Укажите {what}.")
    for _ in chat(cfg, provider, [{"role": "user", "content": "Ответь одним словом: работает"}], lambda: False):
        pass
    return f"Подключение работает ({model(cfg, provider)})."


_END = object()


def chat(cfg: dict, provider: str, messages: list[dict], cancelled: Callable[[], bool],
         response_format: dict | None = None) -> Iterator[tuple[str, str]]:
    """Запрос к модели. Выдаёт пары (кусок текста, причина остановки или "").

    Сеть читает отдельный поток: рассуждающие модели могут молчать минутами, а отмена должна
    срабатывать сразу.
    """
    out: queue.Queue = queue.Queue()
    stop = threading.Event()

    def work():
        try:
            for item in _chat(cfg, provider, messages, response_format, stop):
                out.put(item)
            out.put(_END)
        except Exception as e:  # noqa: BLE001 — ошибку поднимет тот, кто ждёт ответа
            out.put(e)

    threading.Thread(target=work, daemon=True, name="cloud-chat").start()
    try:
        while True:
            if cancelled():
                raise CloudError("Отменено.")
            try:
                item = out.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is _END:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        stop.set()


def _chat(cfg: dict, provider: str, messages: list[dict], response_format: dict | None,
          stop: threading.Event) -> Iterator[tuple[str, str]]:
    import httpx2

    name = PROVIDERS[provider].name
    # лимит длины и температуру не задаём: рассуждающие модели часть этих параметров отвергают
    body: dict = {"model": model(cfg, provider), "messages": messages}
    if response_format:
        body["response_format"] = response_format  # Groq не умеет отдавать такой ответ потоком
    else:
        body["stream"] = True
    url = f"{base_url(cfg, provider)}/chat/completions"
    finished = False
    try:
        with (httpx2.Client(timeout=httpx2.Timeout(600, connect=20)) as client,
              client.stream("POST", url, headers=_headers(cfg, provider), json=body) as r):
            if r.status_code >= 400:
                raise http_error(name, r.status_code, r.read().decode(errors="replace"))
            if "text/event-stream" not in r.headers.get("content-type", ""):
                yield _choice(name, json.loads(r.read()), "message")
                return
            for line in r.iter_lines():
                if stop.is_set():
                    return
                if not line.startswith("data:"):
                    continue  # пустые строки и «: OPENROUTER PROCESSING»
                data = line[5:].strip()
                if data == "[DONE]":
                    finished = True
                    break
                part = _choice(name, json.loads(data), "delta")
                finished = finished or bool(part[1])
                yield part
    except (httpx2.HTTPError, httpx2.InvalidURL) as e:
        raise connection_error(name, e) from e
    except ValueError as e:
        raise CloudError(f"{name}: непонятный ответ сервиса. Проверьте адрес API.") from e
    if not finished:
        raise CloudError(f"{name}: ответ оборвался. Попробуйте ещё раз.")


def _choice(name: str, data, field: str) -> tuple[str, str]:
    if not isinstance(data, dict):
        raise ValueError("not an object")
    if data.get("error"):
        raise CloudError(f"{name}: {error_detail(json.dumps(data))}")
    choices = data.get("choices") or []
    if not choices:
        if field == "message":
            raise ValueError("no choices")
        return "", ""  # служебный кусок со статистикой
    message = choices[0].get(field) or {}
    text = message.get("content") or ""
    if isinstance(text, list):  # рассуждающие модели Mistral: [{"type": "thinking"…}, {"type": "text"…}]
        text = "".join(str(p.get("text") or "") for p in text if isinstance(p, dict) and p.get("type") == "text")
    return text, choices[0].get("finish_reason") or ""


class ThinkFilter:
    """Убирает рассуждения <think>…</think>, которые некоторые открытые модели пишут перед ответом."""

    def __init__(self):
        self._head = ""
        self._done = False

    def feed(self, text: str) -> str:
        if self._done:
            return text
        self._head += text
        head = self._head.lstrip()
        if head.startswith("<think>"):
            _, closed, rest = head.partition("</think>")
            if not closed:
                return ""
            self._done = True
            return rest.lstrip()
        if "<think>".startswith(head):
            return ""  # пока непонятно — ждём продолжения
        self._done = True
        return self._head

    def flush(self) -> str:
        """Остаток, если ответ закончился раньше, чем стало понятно («<»)."""
        head = self._head.lstrip()
        return "" if self._done or head.startswith("<think>") else self._head
