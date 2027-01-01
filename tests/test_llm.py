"""Запросы к моделям: Claude, облачные сервисы и Ollama. Клиенты настоящие, вместо облака — сервер из conftest."""

import json

import pytest

from callsum import cloud, config, llm, summarize

MESSAGES = [{"role": "user", "content": [llm.Block("Транскрипт", cache=True), llm.Block("Задание")]}]
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}}


def ask(cfg, **kw):
    """Ответ целиком и куски, которые увидело бы окно."""
    shown = []
    return llm.stream(cfg, "Система", MESSAGES, shown.append, **kw), shown


# ---------------- Claude ----------------

@pytest.fixture
def claude(server, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
    return {**config.load(), "api_key": "key"}


def claude_events(*texts, stop="end_turn") -> bytes:
    message = {"id": "m", "type": "message", "role": "assistant", "model": "claude", "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
    events = [{"type": "message_start", "message": message},
              {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
              *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t}} for t in texts),
              {"type": "content_block_stop", "index": 0},
              {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
               "usage": {"output_tokens": 2}},
              {"type": "message_stop"}]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def test_claude_streams_and_caches_transcript(claude, server):
    server.reply(claude_events("# Вст", "реча"), content_type="text/event-stream")
    assert ask(claude) == (("# Встреча", False), ["# Вст", "реча"])
    body = server.sent()
    assert (body["model"], body["output_config"]) == (claude["claude_model"], {"effort": "medium"})
    transcript, task = body["messages"][0]["content"]
    assert transcript["cache_control"] == {"type": "ephemeral"} and "cache_control" not in task


@pytest.mark.parametrize("stop, expected", [("max_tokens", True), ("end_turn", False)])
def test_claude_reports_truncation(claude, server, stop, expected):
    server.reply(claude_events("Текст", stop=stop), content_type="text/event-stream")
    assert ask(claude)[0] == ("Текст", expected)


def test_claude_refusal(claude, server):
    server.reply(claude_events("", stop="refusal"), content_type="text/event-stream")
    with pytest.raises(llm.LLMError, match="отказалась"):
        ask(claude)
    assert llm.complete_json(claude, "Система", [llm.Block("?")], SCHEMA) is None


@pytest.mark.parametrize("status, text", [
    (400, "отклонил запрос: .*плохо"), (401, "ключ не подошёл"), (403, "Нет доступа к модели"), (404, "не найдена"),
    (429, "Превышен лимит"), (500, r"Ошибка API \(500\)"),
])
def test_claude_errors_are_explained(claude, server, status, text):
    server.reply({"type": "error", "error": {"type": "x", "message": "плохо"}}, status, x_should_retry="false")
    with pytest.raises(llm.LLMError, match=text):
        ask(claude)


def test_claude_without_connection_suggests_proxy(claude, monkeypatch):
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda api_key, real=anthropic.Anthropic: real(
        api_key=api_key, base_url="http://127.0.0.1:1", max_retries=0))
    with pytest.raises(llm.LLMError, match="укажите прокси"):
        ask(claude)
    config.save({**config.load(), "proxy": "http://me:secret@127.0.0.1:9"})
    with pytest.raises(llm.LLMError, match=r"me:\*\*\*@127"):
        ask(claude)


def test_claude_json(claude, server):
    server.reply(claude_events('{"ok": true}'), content_type="text/event-stream")
    assert llm.complete_json(claude, "Система", [llm.Block("?")], SCHEMA, effort="low") == {"ok": True}
    assert server.sent()["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}


def test_cancel_before_and_during_answer(claude, server):
    server.reply(claude_events("Текст"), content_type="text/event-stream")
    with pytest.raises(llm.LLMError, match="Отменено"):
        ask(claude, cancelled=lambda: True)
    assert server.requests == []
    with pytest.raises(llm.LLMError, match="Отменено"):
        ask(claude, cancelled=lambda: bool(server.requests))
    with pytest.raises(llm.LLMError, match="Отменено"):
        llm.complete_json(claude, "", [llm.Block("?")], SCHEMA, cancelled=lambda: len(server.requests) > 1)


def test_claude_needs_key():
    with pytest.raises(llm.LLMError, match="Не задан API-ключ"):
        ask(config.load())
    assert llm._fallback("claude-haiku-5-5") == {}


# ---------------- OpenAI-совместимые сервисы ----------------

@pytest.fixture
def custom(server):
    return {**config.load(), "llm_backend": "custom", "llm_url": f"{server.url}/v1", "cloud_keys": {"custom": "k"},
            "cloud_models": {"custom": "model"}}


def delta(text="", stop=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": stop}]}


def test_cloud_stream_hides_thinking(custom, server):
    server.reply([delta("<think>хм"), delta("</think>\n"), delta("От"), {"choices": []}, delta("вет", "length"), "[DONE]"])
    assert ask(custom) == (("Ответ", True), ["От", "вет"])
    path, headers, _ = server.requests[0]
    assert path == "/v1/chat/completions" and headers["Authorization"] == "Bearer k"
    assert server.sent()["messages"] == [{"role": "system", "content": "Система"},
                                         {"role": "user", "content": "Транскрипт\n\nЗадание"}]


def test_cloud_answer_without_stream_and_with_content_parts(custom, server):
    parts = [{"type": "thinking", "text": "хм"}, {"type": "text", "text": "Ответ"}]
    server.reply({"choices": [{"message": {"content": parts}, "finish_reason": "stop"}]})
    assert ask(custom)[0] == ("Ответ", False)


@pytest.mark.parametrize("reply, text", [
    ([delta("Нача")], "ответ оборвался"),
    (["не json"], "непонятный ответ"),
    ([{"error": {"message": "перегрузка"}}], "перегрузка"),
    ([delta("", "stop"), "[DONE]"], "пустой ответ"),
    ([delta("х", "content_filter"), "[DONE]"], "отказалась"),
    ({"choices": []}, "непонятный ответ"),
    ([1], "непонятный ответ"),
])
def test_cloud_bad_answers(custom, server, reply, text):
    server.reply(reply)
    with pytest.raises(llm.LLMError, match=text):
        ask(custom)


@pytest.mark.parametrize("status, text", [
    (401, "не подошёл"), (402, "не хватает денег"), (403, "доступ запрещён"), (404, "не найдены"),
    (413, "слишком большой"), (429, "превышен лимит"), (500, "ошибка 500"),
])
def test_cloud_http_errors(custom, server, status, text):
    server.reply({"error": "детали"}, status)
    with pytest.raises(llm.LLMError, match=text):
        ask(custom)


def test_cloud_cancel_and_no_connection(custom):
    with pytest.raises(llm.LLMError, match="Отменено"):
        ask(custom, cancelled=lambda: True)
    with pytest.raises(llm.LLMError, match="нет соединения"):
        ask({**custom, "llm_url": "http://127.0.0.1:1/v1"})
    with pytest.raises(llm.LLMError, match="укажите модель"):
        ask({**custom, "cloud_models": {}})


def test_cloud_json_falls_back_to_simpler_formats(custom, server):
    server.reply({"error": "no schema"}, 400)
    server.reply({"error": "no json"}, 422)
    server.reply([delta('<think>{}</think>Вот: {"ok": true}.', "stop"), "[DONE]"])
    assert llm.complete_json(custom, "", [llm.Block("?")], SCHEMA) == {"ok": True}
    formats = [server.sent(i).get("response_format", {}).get("type") for i in range(3)]
    assert formats == ["json_schema", "json_object", None]


@pytest.mark.parametrize("text, stop", [('{"ok"', "length"), ("нет ответа", "stop"), ("{плохо}", "stop")])
def test_cloud_json_unusable_answer(custom, server, text, stop):
    server.reply([delta(text, stop), "[DONE]"])
    assert llm.complete_json(custom, "", [llm.Block("?")], SCHEMA) is None


def test_cloud_json_errors(custom, server):
    server.reply({"error": "x"}, 401)
    with pytest.raises(llm.LLMError, match="не подошёл"):
        llm.complete_json(custom, "", [llm.Block("?")], SCHEMA)
    with pytest.raises(llm.LLMError, match="адрес API"):
        llm.complete_json({**custom, "llm_url": ""}, "", [llm.Block("?")], SCHEMA)


def test_model_list_has_only_chat_models(custom, server):
    server.reply({"data": [{"id": "models/b"}, {"id": "A"}, {"id": "whisper-1"}, {"id": "text-embedding"}, {}]})
    assert cloud.list_models(custom, "custom") == ["A", "b"]
    server.replies.clear()
    server.reply(b"<html>")
    with pytest.raises(cloud.CloudError, match="непонятный ответ"):
        cloud.list_models(custom, "custom")
    server.replies.clear()
    server.reply({}, 401)
    with pytest.raises(cloud.CloudError, match="не подошёл"):
        cloud.list_models(custom, "custom")
    with pytest.raises(cloud.CloudError, match="нет соединения"):
        cloud.list_models({"llm_url": "http://127.0.0.1:1"}, "custom")
    with pytest.raises(cloud.CloudError, match="Укажите адрес"):
        cloud.list_models({}, "custom")


def test_cloud_check(custom, server):
    server.reply([delta("работает", "stop"), "[DONE]"])
    assert cloud.check(custom, "custom") == "Подключение работает (model)."
    with pytest.raises(cloud.CloudError, match="Укажите модель"):
        cloud.check({**custom, "cloud_models": {}}, "custom")


def test_yandex_headers():
    cfg = {"cloud_keys": {"yandex": "k"}, "yandex_folder": " b1 "}
    assert cloud._headers(cfg, "yandex") == {"Authorization": "Api-Key k", "OpenAI-Project": "b1"}


# ---------------- Ollama ----------------

@pytest.fixture
def ollama(server):
    return {**config.load(), "llm_backend": "ollama", "ollama_url": f"{server.url}/", "ollama_model": "qwen"}


def lines(*items) -> bytes:
    return b"\n".join(json.dumps(x).encode() for x in items) + b"\n\n"


def test_ollama_stream_and_json(ollama, server):
    server.reply(lines({"message": {"content": "От"}}, {"message": {"content": "вет"}}, {"done": True}))
    assert ask(ollama) == (("Ответ", False), ["От", "вет"])
    assert server.sent()["options"]["num_ctx"] == 8192
    server.replies.clear()
    server.reply(lines({"message": {"content": '{"ok": true}'}, "done": True}))
    assert llm.complete_json(ollama, "", [llm.Block("я" * 60000)], SCHEMA) == {"ok": True}
    assert server.sent()["format"] == SCHEMA and server.sent()["options"]["num_ctx"] > 24000


def test_ollama_errors(ollama, server):
    for data, status, text in ((lines({"error": "мало памяти"}), 200, "мало памяти"), ({}, 404, "ollama pull qwen"),
                               ({"error": "сбой"}, 500, "ошибкой 500: сбой"), (b"<html>", 502, "ошибкой 502"),
                               (b"garbage", 200, "не ответил")):
        server.replies.clear()
        server.reply(data, status)
        with pytest.raises(llm.LLMError, match=text):
            ask(ollama)
    with pytest.raises(llm.LLMError, match="Не удалось подключиться"):
        ask({**ollama, "ollama_url": "http://127.0.0.1:1"})
    with pytest.raises(llm.LLMError, match="Не выбрана"):
        ask({**ollama, "ollama_model": ""})
    with pytest.raises(llm.LLMError, match="Отменено"):
        ask(ollama, cancelled=lambda: True)


def test_ollama_models(ollama, server):
    server.reply({"models": [{"name": "qwen"}, {"name": "gemma"}, {}]})
    assert llm.ollama_models(ollama) == ["gemma", "qwen"]
    assert llm.ollama_models({"ollama_url": "http://127.0.0.1:1"}) == []


# ---------------- подписи и саммари ----------------

def test_readiness_and_labels():
    cfg = config.load()
    assert (llm.ready(cfg), llm.who(cfg), llm.model_label(cfg)) == (False, "Claude", "Claude Opus 5.6")
    assert "ключ Anthropic" in llm.not_ready_text(cfg) and llm.ready({**cfg, "api_key": "k"})
    ollama = {"llm_backend": "ollama"}
    assert not llm.ready(ollama) and "Ollama" in llm.not_ready_text(ollama) and llm.who(ollama) == "Локальная модель"
    assert llm.model_label({**ollama, "ollama_model": "qwen"}) == "Ollama · qwen"
    yandex = {"llm_backend": "yandex", "cloud_models": {"yandex": "gpt://b1/yandexgpt"}}
    assert llm.model_label(yandex) == "Yandex Cloud · yandexgpt"
    assert "API-ключ для «Yandex Cloud»" in llm.not_ready_text(yandex) and llm.who(yandex) == "Yandex Cloud"
    assert llm.who({"llm_backend": "custom"}) == "Модель" and llm.backend({"llm_backend": "нет такого"}) == "claude"


def test_speaker_names_from_model_are_checked(monkeypatch):
    found = {"speakers": [{"label": "«Спикер 1»", "name": " Ира ", "confident": True},
                          {"label": "Спикер 2", "name": "", "confident": False},
                          {"label": "Спикер 9", "name": "Кто-то", "confident": True}, "мусор"]}
    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: found)
    assert summarize.identify_speakers({}, "…", ["Спикер 1", "Спикер 2"]) == {"Спикер 1": ("Ира", True)}


def test_truncated_summary_says_so(monkeypatch):
    asked = []
    monkeypatch.setattr(llm, "stream", lambda cfg, system, messages, *a: (asked.append(messages), ("# Итог", True))[1])
    text = summarize.summarize({}, "речь", "Инструкции", print, notes=["Заметка", ""], vocabulary=["API"])
    assert text.startswith("# Итог") and "обрезано" in text
    task = asked[0][0]["content"][1].text
    assert task.index("API") < task.index("Заметка") < task.index("Инструкции")
