"""Окно настроек: разделы слева, их содержимое справа."""

import sys
import threading

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox,
    QCompleter, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

from . import __version__, audio, callwatch, cloud, config, llm, osdeps, templates, theme, voices
from .widgets import fix_row_heights


def _combo(items: list[tuple[str, str]], current: str) -> QComboBox:
    box = QComboBox()
    for value, label in items:
        box.addItem(label, value)
    idx = box.findData(current)
    if idx < 0 and current:
        box.addItem(current, current)  # устройство сейчас не подключено — не теряем выбор
        idx = box.count() - 1
    box.setCurrentIndex(max(0, idx))
    return box


def _hint(text: str, links: bool = False) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setObjectName("Hint")
    if links:
        label.setOpenExternalLinks(True)
    return label


def _secret(value: str, placeholder: str) -> QLineEdit:
    edit = QLineEdit(value)
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    edit.setPlaceholderText(placeholder)
    return edit


class _Background(QObject):
    """Проверка подключения в фоне: окно настроек не замирает, пока ждём сеть."""
    done = Signal(object, str, object)

    def run(self, label: QLabel, work, busy: str = "Проверяю…", button: QPushButton | None = None):
        label.setText(busy)
        if button:
            button.setEnabled(False)  # одна проверка за раз

        def target():
            try:
                text = work()
            except Exception as e:  # noqa: BLE001 — показываем любую ошибку подключения
                text = f"Не получилось: {e}"
            self.done.emit(label, text, button)
        threading.Thread(target=target, daemon=True).start()

    @staticmethod
    def show(label: QLabel, text: str, button: QPushButton | None):
        label.setText(text)
        if button:
            button.setEnabled(True)


PAGES = [("settings", "Общие"), ("sparkles", "Саммари"), ("text", "Распознавание"), ("mic", "Запись"),
         ("clock", "Тихий режим"), ("calendar", "Интеграции"), ("folder", "Хранение")]


class SettingsDialog(QDialog):
    models_ready = Signal(str, list)

    def __init__(self, cfg: dict, parent=None, page: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Настройки")
        self.setMinimumWidth(780)
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(860, min(720, int(avail.height() * 0.86)))
        self.cfg = dict(cfg)
        self._parent = parent
        self.bg = _Background(self)
        self.bg.done.connect(_Background.show)
        # ключи и модели облачных сервисов: поля показывают только выбранный сервис, остальные помним здесь
        self._cloud_keys = dict(cfg.get("cloud_keys") or {})
        self._cloud_models = dict(cfg.get("cloud_models") or {})
        self._stt_models = dict(cfg.get("stt_models") or {})
        self._cloud_lists: dict[str, list[str]] = {}
        self.models_ready.connect(self._show_cloud_models)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 14)
        body = QHBoxLayout()
        body.setSpacing(0)
        self.nav = QListWidget()
        self.nav.setObjectName("SideNav")
        self.nav.setFixedWidth(200)
        self.stack = QStackedWidget()
        for icon_name, title in PAGES:
            item = QListWidgetItem(theme.icon(icon_name, theme.C["muted"]), title)
            self.nav.addItem(item)
        self.nav.setSpacing(1)
        self.nav.setIconSize(QSize(18, 18))
        fix_row_heights(self.nav, 36)
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        side = QVBoxLayout()
        side.setContentsMargins(12, 14, 6, 0)
        side.addWidget(self.nav)
        body.addLayout(side)
        body.addWidget(self.stack, 1)
        outer.addLayout(body, 1)

        for build in (self._page_general, self._page_summary, self._page_recognition, self._page_record,
                      self._page_silent, self._page_integrations, self._page_storage):
            self._add_page(build)
        names = [t for _i, t in PAGES]
        self.nav.setCurrentRow(names.index(page) if page in names else 0)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("Сохранить")
        save.setObjectName("Primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(18, 0, 18, 0)
        from . import installs

        version = QLabel(f"Версия {__version__} · {installs.KIND_LABELS[installs.current_kind()]}")
        version.setObjectName("Faint")
        version.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bottom.addWidget(version)
        bottom.addStretch()
        bottom.addWidget(buttons)
        outer.addLayout(bottom)
        self._on_backend()
        self._on_stt_backend()
        self._on_template()

    def _add_page(self, build):
        scroll = QScrollArea()
        scroll.setObjectName("Plain")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 8, 18, 8)
        layout.setSpacing(4)
        build(layout)
        layout.addStretch()
        scroll.setWidget(content)
        self.stack.addWidget(scroll)

    # ---------------- разделы ----------------

    def _page_general(self, layout: QVBoxLayout):
        cfg = self.cfg
        g = QGroupBox("Оформление")
        f = QFormLayout(g)
        self.theme = _combo(config.THEMES, cfg.get("theme", "system"))
        f.addRow("Тема:", self.theme)
        layout.addWidget(g)

        from . import installs
        from .update_view import Checker

        g = QGroupBox("Обновления")
        f = QFormLayout(g)
        f.addRow("Установлена:", QLabel(f"версия {__version__} · {installs.KIND_LABELS[installs.current_kind()]}"))
        self.update_check = QCheckBox("Проверять раз в день, нет ли новой версии")
        self.update_check.setChecked(cfg.get("update_check", True))
        f.addRow(self.update_check)
        self.github_token = _secret(cfg.get("github_token", ""), "не нужен, пока репозиторий открыт")
        f.addRow("Токен GitHub:", self.github_token)
        f.addRow(_hint("Новые версии берутся со страницы релизов на GitHub. Токен понадобится, только если "
                       'репозиторий закроют: <a href="https://github.com/settings/personal-access-tokens/new">токен '
                       "с ограниченным доступом</a> к репозиторию call-summarizer, право Contents — Read-only.",
                       links=True))
        row = QHBoxLayout()
        self.update_status = _hint("")
        row.addWidget(self.update_status, 1)
        self.btn_update_now = QPushButton("Обновить…")
        self.btn_update_now.setObjectName("Primary")
        self.btn_update_now.hide()
        self.btn_update_now.clicked.connect(self.accept)
        row.addWidget(self.btn_update_now, 0, Qt.AlignmentFlag.AlignTop)
        check = QPushButton("Проверить сейчас")
        check.clicked.connect(self._check_updates)
        row.addWidget(check, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        self.update_release = None
        self.checker = Checker(self)
        self.checker.found.connect(self._update_found)
        self.checker.none.connect(lambda: self.update_status.setText("Установлена последняя версия."))
        self.checker.failed.connect(self.update_status.setText)
        layout.addWidget(g)

        g = QGroupBox("Сеть")
        f = QFormLayout(g)
        self.proxy = QLineEdit(cfg.get("proxy", ""))
        self.proxy.setPlaceholderText("напрямую — например, http://127.0.0.1:10809 или socks5://127.0.0.1:10808")
        f.addRow("Прокси:", self.proxy)
        row = QHBoxLayout()
        self.proxy_status = _hint("")
        row.addWidget(self.proxy_status, 1)
        check = QPushButton("Проверить")
        check.clicked.connect(self._check_proxy)
        row.addWidget(check, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        f.addRow(_hint("Нужен, если Claude API недоступен из вашей сети. Через прокси идут все запросы программы "
                       "в интернет: саммари, загрузка моделей, обновления, календари. Логин и пароль можно "
                       "указать в адресе: http://логин:пароль@адрес:порт. SOCKS-прокси работает только для "
                       "Claude и загрузки моделей Whisper — для остального укажите HTTP-прокси."))
        layout.addWidget(g)

    def _check_proxy(self):
        try:
            text = osdeps.normalize_proxy(self.proxy.text())
        except ValueError as e:
            self.proxy_status.setText(str(e))
            return
        self.bg.run(self.proxy_status, lambda: osdeps.check_proxy(text))

    def accept(self):
        try:
            osdeps.normalize_proxy(self.proxy.text())
        except ValueError as e:
            self.nav.setCurrentRow(0)  # «Общие»
            self.proxy_status.setText(str(e))
            self.proxy.setFocus()
            return
        super().accept()

    def _page_summary(self, layout: QVBoxLayout):
        cfg = self.cfg
        g = QGroupBox("Кто пишет саммари")
        f = QFormLayout(g)
        self.backend = _combo(llm.BACKENDS, llm.backend(cfg))
        self.backend.currentIndexChanged.connect(self._on_backend)
        f.addRow("Модель:", self.backend)
        f.addRow(_hint("Эта же модель отвечает на вопросы по созвонам и собирает итоги недели. "
                       "Облачному сервису уходит только текст транскрипта, без звука; с локальной моделью — ничего."))
        layout.addWidget(g)

        self.claude_box = g = QGroupBox("Claude API")
        f = QFormLayout(g)
        self.api_key = _secret(cfg["api_key"], "sk-ant-… (или переменная окружения ANTHROPIC_API_KEY)")
        f.addRow("API-ключ:", self.api_key)
        f.addRow("", _hint('Ключ можно получить на <a href="https://console.anthropic.com/settings/keys">'
                           "console.anthropic.com</a>.", links=True))
        self.claude_model = _combo(config.CLAUDE_MODELS, cfg["claude_model"])
        f.addRow("Модель Claude:", self.claude_model)
        self.effort = _combo(config.EFFORTS, cfg["effort"])
        f.addRow("Глубина анализа:", self.effort)
        layout.addWidget(g)

        self.cloud_box = g = QGroupBox("Облачный сервис")
        self.cloud_form = f = QFormLayout(g)
        self.cloud_url = QLineEdit(cfg.get("llm_url", ""))
        self.cloud_url.setPlaceholderText("https://…/v1 или http://localhost:1234/v1")
        f.addRow("Адрес API:", self.cloud_url)
        self.cloud_key = _secret("", "")
        self.cloud_key.textEdited.connect(lambda text: self._set_cloud_key(self.backend.currentData(), text))
        f.addRow("API-ключ:", self.cloud_key)
        self.yandex_folder = QLineEdit(cfg.get("yandex_folder", ""))
        self.yandex_folder.setPlaceholderText("b1g…")
        f.addRow("Идентификатор каталога:", self.yandex_folder)
        row = QHBoxLayout()
        self.cloud_model = QComboBox()
        self.cloud_model.setEditable(True)
        self.cloud_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.cloud_model.setMinimumWidth(260)
        self.cloud_model.lineEdit().setPlaceholderText("выберите из списка или впишите")
        self.cloud_model.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.cloud_model.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.cloud_model.currentTextChanged.connect(self._cloud_model_changed)
        row.addWidget(self.cloud_model, 1)
        self.cloud_load = QPushButton("Загрузить список")
        self.cloud_load.clicked.connect(self._load_cloud_models)
        row.addWidget(self.cloud_load)
        f.addRow("Модель:", row)
        row = QHBoxLayout()
        self.cloud_status = _hint("", links=True)
        row.addWidget(self.cloud_status, 1)
        self.cloud_check = QPushButton("Проверить")
        self.cloud_check.clicked.connect(self._check_cloud)
        row.addWidget(self.cloud_check, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        layout.addWidget(g)

        self.ollama_box = g = QGroupBox("Локальная модель (Ollama)")
        f = QFormLayout(g)
        self.ollama_url = QLineEdit(cfg.get("ollama_url", ""))
        self.ollama_url.setPlaceholderText(llm.OLLAMA_URL)
        f.addRow("Адрес Ollama:", self.ollama_url)
        row = QHBoxLayout()
        self.ollama_model = QComboBox()
        self.ollama_model.setEditable(True)
        self.ollama_model.setMinimumWidth(260)
        if cfg.get("ollama_model"):
            self.ollama_model.addItem(cfg["ollama_model"])
        self.ollama_model.setCurrentText(cfg.get("ollama_model", ""))
        row.addWidget(self.ollama_model, 1)
        refresh = QPushButton("Обновить список")
        refresh.clicked.connect(self._refresh_ollama)
        row.addWidget(refresh)
        f.addRow("Модель:", row)
        self.ollama_status = _hint("")
        f.addRow("", self.ollama_status)
        f.addRow(_hint('Установите <a href="https://ollama.com/download">Ollama</a> и скачайте модель, например '
                       "<code>ollama pull qwen2.5:14b</code> (нужно ~16 ГБ памяти) или <code>qwen2.5:7b</code> для "
                       "слабых компьютеров. Текст созвонов не покидает компьютер.", links=True))
        layout.addWidget(g)

        g = QGroupBox("Шаблон саммари")
        v = QVBoxLayout(g)
        f = QFormLayout()
        self.template = _combo(templates.CHOICES, cfg.get("summary_template", templates.AUTO))
        self.template.currentIndexChanged.connect(self._on_template)
        f.addRow("По умолчанию:", self.template)
        v.addLayout(f)
        v.addWidget(_hint("«Определять автоматически» — модель сама поймёт, планёрка это, собеседование или звонок "
                          "с клиентом. У отдельного созвона шаблон меняется в меню «⋯» → «Сделать саммари заново»."))
        self.prompt_box = QWidget()
        pv = QVBoxLayout(self.prompt_box)
        pv.setContentsMargins(0, 6, 0, 0)
        pv.addWidget(_hint("Свой шаблон: что должно быть в саммари. Задачи, хронология и таймкоды добавятся сами."))
        self.prompt = QPlainTextEdit(cfg["summary_prompt"])
        self.prompt.setMinimumHeight(180)
        pv.addWidget(self.prompt)
        row = QHBoxLayout()
        row.addStretch()
        reset = QPushButton("Вернуть стандартный")
        reset.clicked.connect(lambda: self.prompt.setPlainText(config.DEFAULT_PROMPT))
        row.addWidget(reset)
        pv.addLayout(row)
        v.addWidget(self.prompt_box)
        self.summary_context_prev = QCheckBox("Учитывать открытые задачи и вопросы с прошлого похожего созвона")
        self.summary_context_prev.setChecked(cfg.get("summary_context_prev", True))
        self.summary_context_prev.setToolTip("Помогает отслеживать на регулярных встречах, какие задачи закрыли, а какие перенеслись.")
        v.addWidget(self.summary_context_prev)
        layout.addWidget(g)

        g = QGroupBox("Итоги недели")
        f = QFormLayout(g)
        self.digest = _combo(config.DIGEST_SCHEDULES, cfg.get("digest_schedule", "fri17"))
        f.addRow("Собирать сами:", self.digest)
        f.addRow(_hint("Главное, решения, задачи по людям и что зависло — по саммари всех созвонов недели. "
                       "Собираются, пока программа запущена (можно в трее); вручную — кнопка «Итоги недели»."))
        layout.addWidget(g)

    def _page_recognition(self, layout: QVBoxLayout):
        cfg = self.cfg
        g = QGroupBox("Распознавание речи")
        f = QFormLayout(g)
        self.stt_backend = _combo(config.STT_BACKENDS, cfg.get("stt_backend", "local"))
        self.stt_backend.currentIndexChanged.connect(self._on_stt_backend)
        f.addRow("Движок:", self.stt_backend)
        self.language = _combo(config.LANGUAGES, cfg["language"])
        f.addRow("Язык созвонов:", self.language)
        layout.addWidget(g)

        self.stt_local_box = g = QGroupBox("Локальное распознавание (звук не покидает компьютер)")
        f = QFormLayout(g)
        self.whisper_model = _combo(config.WHISPER_MODELS, cfg["whisper_model"])
        f.addRow("Модель:", self.whisper_model)
        self.device = _combo(config.WHISPER_DEVICES, cfg.get("whisper_device", "auto"))
        f.addRow("Устройство:", self.device)
        from . import transcribe

        self._device_hint = (
            "Видеокарта NVIDIA найдена — Whisper будет работать в разы быстрее." if transcribe.cuda_available()
            else "Видеокарта NVIDIA не найдена — распознавание идёт на процессоре. "
                 "Для быстрой работы на процессоре рекомендуем large-v3-turbo.")
        self.model_hint = _hint("")
        f.addRow("", self.model_hint)
        self.whisper_model.currentIndexChanged.connect(self._on_model)
        self._on_model()
        layout.addWidget(g)

        self.stt_cloud_box = g = QGroupBox("Облачное распознавание (звук отправляется сервису)")
        self.stt_form = f = QFormLayout(g)
        self.stt_url = QLineEdit(cfg.get("stt_url", ""))
        self.stt_url.setPlaceholderText("https://…/v1")
        f.addRow("Адрес API:", self.stt_url)
        self.stt_api_key = _secret("", "")
        self.stt_api_key.textEdited.connect(lambda text: self._set_cloud_key(self._stt_key_name(), text))
        f.addRow("API-ключ:", self.stt_api_key)
        self.stt_model = QLineEdit()
        self.stt_model.textEdited.connect(
            lambda text: self._stt_models.__setitem__(self.stt_backend.currentData(), text.strip()))
        f.addRow("Модель:", self.stt_model)
        row = QHBoxLayout()
        self.stt_status = _hint("", links=True)
        row.addWidget(self.stt_status, 1)
        self.stt_check = QPushButton("Проверить")
        self.stt_check.clicked.connect(self._check_cloud_stt)
        row.addWidget(self.stt_check, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        layout.addWidget(g)

        g = QGroupBox("Параметры обработки")
        f = QFormLayout(g)
        self.denoise = QCheckBox("Шумоподавление перед распознаванием")
        self.denoise.setChecked(bool(cfg.get("denoise")))
        self.denoise.setToolTip("Убирает гул и постоянный шум (вентилятор, улица). Запись при этом не меняется.")
        f.addRow(self.denoise)
        self.diarize = QCheckBox("Определять говорящих по голосу")
        self.diarize.setChecked(cfg.get("diarize", True))
        self.diarize.setToolTip("Ваши реплики определяются по микрофону, собеседники различаются по голосу.\n"
                                "Число участников можно уточнить у конкретного созвона в меню «⋯».")
        f.addRow(self.diarize)
        self.live_transcribe = QCheckBox("Распознавать в фоне прямо во время записи")
        self.live_transcribe.setChecked(bool(cfg.get("live_transcribe")))
        self.live_transcribe.setToolTip("Созвон распознаётся кусками по ходу разговора — после остановки записи "
                                        "саммари будет готово почти сразу, а кнопка «Что я пропустил?» сработает быстрее.")
        f.addRow(self.live_transcribe)
        self.auto = QCheckBox("Сразу распознавать и делать саммари после остановки записи")
        self.auto.setChecked(cfg["auto_process"])
        f.addRow(self.auto)
        layout.addWidget(g)

        g = QGroupBox("Словарь")
        v = QVBoxLayout(g)
        v.addWidget(_hint("Названия проектов и сервисов, термины, имена коллег — по одному на строку. "
                          "Whisper будет узнавать их точнее, а модель — исправлять похожие ошибки. "
                          "Слова сюда добавляются и из транскрипта: выделите ошибку → правая кнопка → «Исправить»."))
        self.vocabulary = QPlainTextEdit(cfg.get("vocabulary", ""))
        self.vocabulary.setPlaceholderText("API\nKubernetes\nPostgreSQL\nИра Смирнова\nпроект «Звезда»")
        self.vocabulary.setMinimumHeight(110)
        v.addWidget(self.vocabulary)
        layout.addWidget(g)

        g = QGroupBox("Запомненные голоса")
        v = QVBoxLayout(g)
        self.remember = QCheckBox("Запоминать голоса участников и узнавать их в следующих созвонах")
        self.remember.setChecked(cfg.get("remember_voices", True))
        v.addWidget(self.remember)
        v.addWidget(_hint("Голос запоминается, когда вы называете участника по имени. «Отпечатки» голосов "
                          "хранятся только на этом компьютере."))
        self.voices_list = QListWidget()
        self.voices_list.setMaximumHeight(130)
        v.addWidget(self.voices_list)
        row = QHBoxLayout()
        row.addStretch()
        self.btn_forget = QPushButton("Забыть выбранный")
        self.btn_forget.clicked.connect(self._forget_selected)
        self.btn_forget_all = QPushButton("Забыть все")
        self.btn_forget_all.clicked.connect(self._forget_all)
        row.addWidget(self.btn_forget)
        row.addWidget(self.btn_forget_all)
        v.addLayout(row)
        self._fill_voices()
        layout.addWidget(g)

    def _page_record(self, layout: QVBoxLayout):
        cfg = self.cfg
        g = QGroupBox("Запись звука")
        f = QFormLayout(g)
        try:
            mics, monitors = audio.list_sources()
        except (audio.AudioError, ValueError):
            mics, monitors = [], []
        self.record_mic = QCheckBox("Записывать микрофон")
        self.record_mic.setChecked(cfg["record_mic"])
        f.addRow(self.record_mic)
        self.mic = _combo([("", "По умолчанию в системе")] + mics, cfg["mic_source"])
        f.addRow("Микрофон:", self.mic)
        self.record_system = QCheckBox("Записывать звук собеседников (то, что слышно в колонках/наушниках)")
        self.record_system.setChecked(cfg["record_system"])
        f.addRow(self.record_system)
        self.system = _combo([("", "Устройство вывода по умолчанию")] + monitors, cfg["system_source"])
        f.addRow("Откуда:", self.system)
        f.addRow(_hint("«По умолчанию» — запись сама переключается туда, где сейчас звучит звонок "
                       "(например, на подключённую гарнитуру)."))
        row = QHBoxLayout()
        self.rec_status = _hint(f"Запишет {audio.CHECK_SECONDS} секунды с выбранных устройств и ничего не сохранит: "
                                "скажите что-нибудь и включите звук, чтобы проверить обе дорожки. Лучше сделать "
                                "это до созвона — если запись блокирует антивирус, здесь будет видно, что делать.")
        self.rec_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)  # путь в антивирусе
        row.addWidget(self.rec_status, 1)
        self.rec_check = QPushButton("Проверить запись")
        self.rec_check.clicked.connect(self._check_recording)
        row.addWidget(self.rec_check, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        layout.addWidget(g)

    def _check_recording(self):
        mic = self.mic.currentData() if self.record_mic.isChecked() else None
        system = self.system.currentData() if self.record_system.isChecked() else None
        self.bg.run(self.rec_status, lambda: audio.check_recording(mic, system),
                    busy=f"Записываю {audio.CHECK_SECONDS} секунды — скажите что-нибудь…", button=self.rec_check)

    def _page_silent(self, layout: QVBoxLayout):
        cfg, parent = self.cfg, self._parent
        g = QGroupBox("Тихий режим")
        f = QFormLayout(g)
        self.tray_on_close = QCheckBox("Сворачивать в трей при закрытии окна")
        self.tray_on_close.setChecked(cfg.get("tray_on_close", True))
        f.addRow(self.tray_on_close)
        self.autostart = QCheckBox("Запускать вместе с системой (сразу в трей)")
        self.autostart.setChecked(cfg.get("autostart", False))
        f.addRow(self.autostart)
        self.auto_record = _combo(config.AUTO_RECORD, cfg.get("auto_record", "off"))
        self.auto_record.setToolTip("Звонок замечается, когда одно из приложений ниже начинает брать звук с микрофона.\n"
                                    "Запись, начатая автоматически, сама остановится, когда звонок закончится.")
        f.addRow("Автозапись звонков:", self.auto_record)
        self.auto_record_min = _combo([(str(s), label) for s, label in config.AUTO_RECORD_MIN],
                                      str(cfg.get("auto_record_min_seconds", 15)))
        self.auto_record_min.setToolTip("Случайные короткие включения микрофона в Discord/Telegram не будут засорять список.")
        f.addRow("Пропускать автозаписи:", self.auto_record_min)
        self.call_apps = QLineEdit(cfg.get("call_apps") or callwatch.DEFAULT_APPS)
        self.call_apps.setToolTip("Части названий приложений через запятую.")
        self.call_apps.setCursorPosition(0)  # длинный список — показываем его начало, а не конец
        f.addRow("Приложения для звонков:", self.call_apps)
        self.notifications = _combo(config.NOTIFICATIONS, cfg.get("notifications", "all"))
        f.addRow("Уведомления:", self.notifications)
        hotkey = getattr(parent, "hotkey_label", None)
        mark = getattr(parent, "bookmark_hotkey_label", None)
        if sys.platform == "win32":
            err = getattr(getattr(parent, "hotkey", None), "error", 0)
            how = (f"Начать или остановить запись из любого окна — <b>{hotkey}</b>"
                   + (f", отметить важный момент — <b>{mark}</b>." if mark else ".") if hotkey
                   else "Общесистемная горячая клавиша недоступна: Win+Shift+Z и Ctrl+Alt+Z заняты другими программами."
                   if err in (0, 1409) else f"Общесистемную горячую клавишу не удалось включить (ошибка Windows {err}).")
        else:
            how = ("Из любого окна: начать или остановить запись — <b>Meta+Shift+Z</b>, отметить важный момент — "
                   "<b>Meta+Shift+B</b> (сменить: Параметры системы → Комбинации клавиш → «Саммари созвонов»).")
        f.addRow(_hint("Значок в трее всегда показывает состояние: ожидание, запись, пауза, расшифровка. " + how))
        layout.addWidget(g)

    def _page_integrations(self, layout: QVBoxLayout):
        cfg = self.cfg
        g = QGroupBox("Календари")
        v = QVBoxLayout(g)
        v.addWidget(_hint("Ссылки на календари в формате iCal (.ics), по одной на строку. По ним программа узнаёт "
                          "название встречи и участников. В Google Календаре: настройки календаря → «Интеграция "
                          "календаря» → «Секретный адрес в формате iCal». Календарь только читается."))
        self.calendars = QPlainTextEdit(cfg.get("calendar_urls", ""))
        self.calendars.setPlaceholderText("https://calendar.google.com/calendar/ical/…/basic.ics")
        self.calendars.setMaximumHeight(80)
        v.addWidget(self.calendars)
        row = QHBoxLayout()
        self.cal_status = _hint("")
        row.addWidget(self.cal_status, 1)
        b = QPushButton("Проверить")
        b.clicked.connect(self._check_calendar)
        row.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        v.addLayout(row)
        layout.addWidget(g)

        g = QGroupBox("YouTrack")
        f = QFormLayout(g)
        self.yt_url = QLineEdit(cfg.get("youtrack_url", ""))
        self.yt_url.setPlaceholderText("https://company.youtrack.cloud")
        f.addRow("Адрес:", self.yt_url)
        self.yt_token = _secret(cfg.get("youtrack_token", ""), "perm:…")
        f.addRow("Постоянный токен:", self.yt_token)
        self.yt_project = QLineEdit(cfg.get("youtrack_project", ""))
        self.yt_project.setPlaceholderText("Короткое имя проекта, например APP")
        f.addRow("Проект:", self.yt_project)
        row = QHBoxLayout()
        self.yt_status = _hint("Токен: профиль → «Безопасность аккаунта» → «Новый токен».")
        row.addWidget(self.yt_status, 1)
        b = QPushButton("Проверить")
        b.clicked.connect(self._check_youtrack)
        row.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        layout.addWidget(g)

        g = QGroupBox("Todoist")
        f = QFormLayout(g)
        self.todoist = _secret(cfg.get("todoist_token", ""), "Токен API")
        f.addRow("Токен:", self.todoist)
        row = QHBoxLayout()
        self.td_status = _hint("Настройки Todoist → «Интеграции» → «Разработчик» → «Токен API».")
        row.addWidget(self.td_status, 1)
        b = QPushButton("Проверить")
        b.clicked.connect(self._check_todoist)
        row.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        layout.addWidget(g)

        g = QGroupBox("Obsidian")
        f = QFormLayout(g)
        row = QHBoxLayout()
        self.obsidian = QLineEdit(cfg.get("obsidian_dir", ""))
        self.obsidian.setPlaceholderText("Папка внутри хранилища, например …/Хранилище/Созвоны")
        row.addWidget(self.obsidian, 1)
        b = QPushButton("Выбрать…")
        b.clicked.connect(self._pick_obsidian)
        row.addWidget(b)
        f.addRow("Папка заметок:", row)
        self.obsidian_auto = QCheckBox("Сохранять туда каждое готовое саммари")
        self.obsidian_auto.setChecked(bool(cfg.get("obsidian_auto")))
        f.addRow(self.obsidian_auto)
        f.addRow(_hint("Заметка получает дату, участников ссылками [[Имя]], встречу из календаря и тег «созвон»; "
                       "транскрипт — в свёрнутом блоке. Вручную — кнопка экспорта над саммари."))
        layout.addWidget(g)

        g = QGroupBox("MCP-сервер для ИИ-агентов (Claude Code, Codex, Antigravity, Cursor)")
        f = QFormLayout(g)
        cmd = [*osdeps.app_command(), "--mcp"]
        cmd_label = QLineEdit(" ".join(cmd))
        cmd_label.setReadOnly(True)
        row = QHBoxLayout()
        row.addWidget(cmd_label, 1)
        b = QPushButton("Скопировать JSON")
        b.clicked.connect(lambda: self._copy_mcp_config(cmd))
        row.addWidget(b)
        f.addRow("Команда:", row)
        self.mcp_status = _hint("Даёт локальному ИИ-агенту инструменты list_calls, search_calls, get_call_summary, "
                                "get_call_transcript и list_open_tasks поверх ваших созвонов на этом компьютере.")
        f.addRow(self.mcp_status)
        layout.addWidget(g)

        layout.addWidget(_hint("Токены хранятся в файле настроек на этом компьютере. Задачи отправляются, "
                               "только когда вы нажимаете кнопку в окне «Задачи»."))

    def _page_storage(self, layout: QVBoxLayout):
        cfg = self.cfg
        g = QGroupBox("Хранение")
        f = QFormLayout(g)
        self.retention = _combo([(str(d), label) for d, label in config.RETENTION],
                                str(cfg.get("audio_retention_days", 0)))
        f.addRow("Удалять аудио старше:", self.retention)
        f.addRow(_hint("Удаляется только звук: транскрипты, саммари и запомненные голоса остаются. "
                       "Чтобы сохранить запись конкретного созвона, отметьте в его меню «⋯» "
                       "пункт «Не удалять аудио при автоочистке»."))
        f.addRow("Записи:", _hint(str(config.CALLS_DIR)))
        layout.addWidget(g)

        g = QGroupBox("Оперативная память")
        f = QFormLayout(g)
        row = QHBoxLayout()
        self.ram_status = _hint("Модель распознавания автоматически выгружается из памяти через минуту простоя после обработки.")
        row.addWidget(self.ram_status, 1)
        b = QPushButton("Освободить сейчас")
        b.clicked.connect(self._free_memory)
        row.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        f.addRow(row)
        layout.addWidget(g)

    # ---------------- поведение ----------------

    def _on_backend(self):
        name = self.backend.currentData()
        ollama = name == "ollama"
        self.claude_box.setVisible(name == "claude")
        self.ollama_box.setVisible(ollama)
        self.cloud_box.setVisible(name in cloud.PROVIDERS)
        if name in cloud.PROVIDERS:
            self._show_cloud_provider(cloud.PROVIDERS[name])
        if ollama and self.ollama_model.count() <= 1:
            self._refresh_ollama()

    def _on_stt_backend(self):
        name = self.stt_backend.currentData()
        local = name not in cloud.PROVIDERS
        self.stt_local_box.setVisible(local)
        self.stt_cloud_box.setVisible(not local)
        if local:
            return
        from . import transcribe

        provider = cloud.PROVIDERS[name]
        self.stt_form.setRowVisible(self.stt_url, name == cloud.CUSTOM)
        self.stt_api_key.setText(self._cloud_keys.get(self._stt_key_name(), ""))
        self.stt_api_key.setPlaceholderText(self._key_hint(provider))
        self.stt_model.setText(self._stt_models.get(name, ""))
        self.stt_model.setPlaceholderText(f"по умолчанию: {transcribe.CLOUD_STT[name][1]}")
        about = {
            "groq": "Whisper, час созвона — за считаные секунды.",
            "openai": "Запись отправляется по фразам: время слов внутри фразы приблизительное.",
            "deepgram": "Учитывает словарь и возвращает точное время каждого слова.",
            "mistral": "Определяет язык сам; словарь при распознавании не учитывает.",
            cloud.CUSTOM: "Подойдёт любой сервер с запросом /audio/transcriptions, как у OpenAI.",
        }[name]
        self.stt_status.setText(" ".join(filter(None, [about, self._key_link(provider)])))

    # ---------------- облачные сервисы ----------------

    def _stt_key_name(self) -> str:
        name = self.stt_backend.currentData()
        return "stt_custom" if name == cloud.CUSTOM else name

    def _set_cloud_key(self, name: str, text: str):
        """Ключ сервиса общий для саммари и распознавания — держим оба поля одинаковыми."""
        self._cloud_keys[name] = text.strip()
        for field, shown in ((self.cloud_key, self.backend.currentData()), (self.stt_api_key, self._stt_key_name())):
            if shown == name and field.text() != text:
                field.setText(text)

    @staticmethod
    def _key_hint(provider: cloud.Provider) -> str:
        return provider.key_hint + (f" (или переменная окружения {provider.env})" if provider.env else "")

    @staticmethod
    def _key_link(provider: cloud.Provider) -> str:
        if not provider.keys_page:
            return ""
        page = provider.keys_page
        return f'Ключ можно получить на <a href="{page}">{page.removeprefix("https://").rstrip("/")}</a>.'

    def _show_cloud_provider(self, provider: cloud.Provider):
        self.cloud_box.setTitle(provider.title)
        self.cloud_form.setRowVisible(self.cloud_url, provider.id == cloud.CUSTOM)
        self.cloud_form.setRowVisible(self.yandex_folder, provider.id == cloud.YANDEX)
        self.cloud_key.setText(self._cloud_keys.get(provider.id, ""))
        self.cloud_key.setPlaceholderText(self._key_hint(provider))
        self._fill_cloud_models(provider.id)
        if provider.id == cloud.CUSTOM:
            self.cloud_status.setText("Подойдёт любой сервер с OpenAI-совместимым API: облачный шлюз, "
                                      "LM Studio, vLLM, llama.cpp.")
        else:
            self.cloud_status.setText(self._key_link(provider) + " Вставьте ключ и нажмите «Загрузить список».")

    def _fill_cloud_models(self, name: str):
        current = self._cloud_models.get(name, "")
        self.cloud_model.blockSignals(True)
        self.cloud_model.clear()
        self.cloud_model.addItems(self._cloud_lists.get(name, []))
        self.cloud_model.setCurrentIndex(self.cloud_model.findText(current) if current else -1)
        self.cloud_model.setEditText(current)
        self.cloud_model.blockSignals(False)

    def _cloud_model_changed(self, text: str):
        if (name := self.backend.currentData()) in cloud.PROVIDERS:
            self._cloud_models[name] = text.strip()

    def _cloud_config(self) -> dict:
        return {
            "cloud_keys": dict(self._cloud_keys),
            "cloud_models": dict(self._cloud_models),
            "llm_url": self.cloud_url.text().strip(),
            "yandex_folder": self.yandex_folder.text().strip(),
        }

    def _load_cloud_models(self):
        name, cfg = self.backend.currentData(), self._cloud_config()

        def work() -> str:
            models = cloud.list_models(cfg, name)
            if not models:
                return "Сервис не вернул ни одной модели — впишите название сами."
            self.models_ready.emit(name, models)
            return f"Найдено моделей: {len(models)}. Выберите в списке или начните вводить название."

        self.bg.run(self.cloud_status, work, "Загружаю список…", self.cloud_load)

    def _show_cloud_models(self, name: str, models: list):
        self._cloud_lists[name] = models
        if self.backend.currentData() == name:
            self._fill_cloud_models(name)

    def _check_cloud(self):
        name, cfg = self.backend.currentData(), self._cloud_config()
        self.bg.run(self.cloud_status, lambda: cloud.check(cfg, name), button=self.cloud_check)

    def _on_model(self):
        from . import gigaam

        is_gigaam = self.whisper_model.currentData() == gigaam.MODEL_NAME
        self.device.setEnabled(not is_gigaam)
        self.model_hint.setText(
            "GigaAM-v4 распознаёт только русский и английский и всегда работает на процессоре. "
            "Словарь при распознавании не учитывает — он поможет только при составлении саммари."
            if is_gigaam else self._device_hint)

    def _check_cloud_stt(self):
        from . import transcribe

        cfg = {
            "stt_backend": self.stt_backend.currentData(),
            "cloud_keys": dict(self._cloud_keys),
            "stt_models": dict(self._stt_models),
            "stt_url": self.stt_url.text().strip(),
        }
        self.bg.run(self.stt_status, lambda: transcribe.check_cloud_stt(cfg), button=self.stt_check)

    def _copy_mcp_config(self, cmd: list[str]):
        import json

        snippet = json.dumps({"mcpServers": {"call-summarizer": {"command": cmd[0], "args": cmd[1:]}}},
                             ensure_ascii=False, indent=2)
        QApplication.clipboard().setText(snippet)
        self.mcp_status.setText("JSON-конфиг скопирован в буфер обмена.")

    def _free_memory(self):
        from . import transcribe

        transcribe.unload_model()
        self.ram_status.setText("Модель выгружена, неиспользуемая память возвращена системе.")

    def _on_template(self):
        self.prompt_box.setVisible(self.template.currentData() == templates.CUSTOM)

    def _refresh_ollama(self):
        cfg = {"ollama_url": self.ollama_url.text().strip()}
        current = self.ollama_model.currentText()
        models = llm.ollama_models(cfg)
        self.ollama_model.clear()
        self.ollama_model.addItems(models)
        if current:
            if current not in models:
                self.ollama_model.insertItem(0, current)
            self.ollama_model.setCurrentText(current)
        self.ollama_status.setText(f"Найдено моделей: {len(models)}." if models else
                                   f"Ollama не отвечает по адресу {llm.ollama_url(cfg)} или моделей пока нет.")

    def _check_updates(self):
        self.update_status.setText("Проверяю…")
        self.btn_update_now.hide()
        self.update_release = None
        self.checker.run({"github_token": self.github_token.text().strip()})

    def _update_found(self, release):
        self.update_status.setText(f"Доступна версия {release.version}.")
        self.btn_update_now.show()
        self.btn_update_now.clicked.disconnect()
        self.btn_update_now.clicked.connect(lambda: (setattr(self, "update_release", release), self.accept()))

    def _check_calendar(self):
        from . import calendar_ics

        cfg = {"calendar_urls": self.calendars.toPlainText()}
        self.bg.run(self.cal_status, lambda: calendar_ics.check(cfg))

    def _check_youtrack(self):
        from . import trackers

        cfg = {"youtrack_url": self.yt_url.text(), "youtrack_token": self.yt_token.text(),
               "youtrack_project": self.yt_project.text()}
        if not trackers.youtrack_ready(cfg):
            self.yt_status.setText("Заполните адрес, токен и проект.")
            return
        self.bg.run(self.yt_status, lambda: (trackers.youtrack_project_id(cfg), "Подключение работает, проект найден.")[1])

    def _check_todoist(self):
        from . import trackers

        token = self.todoist.text().strip()
        if not token:
            self.td_status.setText("Вставьте токен.")
            return
        self.bg.run(self.td_status, lambda: (trackers._request("GET", f"{trackers.TODOIST_API}/projects", token),
                                             "Токен подходит.")[1])

    def _pick_obsidian(self):
        folder = QFileDialog.getExistingDirectory(self, "Папка для заметок Obsidian", self.obsidian.text())
        if folder:
            self.obsidian.setText(folder)

    def _fill_voices(self):
        self.voices_list.clear()
        profiles = voices.load()
        for name in sorted(profiles, key=lambda n: (n != voices.OWN_VOICE, n.lower())):
            calls = int(profiles[name].get("calls", 1))
            label = "Я (ваш голос)" if name == voices.OWN_VOICE else name
            n = len(voices.variants(profiles[name]))
            extra = f"  ·  {n} варианта голоса" if 2 <= n <= 4 else ""
            item = QListWidgetItem(f"{label}  ·  {calls} созв.{extra}")
            if n > 1:
                item.setToolTip("Голос звучал по-разному (другой микрофон, гарнитура, комната) — "
                                "программа помнит все варианты и узнаёт по любому.")
            item.setData(Qt.ItemDataRole.UserRole, name)
            self.voices_list.addItem(item)
        if not profiles:
            item = QListWidgetItem("Пока никого — назовите участника в любом созвоне")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.voices_list.addItem(item)
        self.btn_forget.setEnabled(bool(profiles))
        self.btn_forget_all.setEnabled(bool(profiles))

    def _forget_selected(self):
        item = self.voices_list.currentItem()
        name = item.data(Qt.ItemDataRole.UserRole) if item else None
        if name:
            voices.forget(name)
            self._fill_voices()

    def _forget_all(self):
        if QMessageBox.question(self, "Голоса", "Забыть все запомненные голоса?") == QMessageBox.StandardButton.Yes:
            voices.forget_all()
            self._fill_voices()

    def result_config(self) -> dict:
        cfg = dict(self.cfg)
        cfg.update(
            theme=self.theme.currentData(),
            vocabulary=self.vocabulary.toPlainText().strip(),
            tray_on_close=self.tray_on_close.isChecked(),
            autostart=self.autostart.isChecked(),
            auto_record=self.auto_record.currentData(),
            auto_record_min_seconds=int(self.auto_record_min.currentData()),
            call_apps="" if self.call_apps.text().strip() == callwatch.DEFAULT_APPS else self.call_apps.text().strip(),
            notifications=self.notifications.currentData(),
            audio_retention_days=int(self.retention.currentData()),
            remember_voices=self.remember.isChecked(),
            llm_backend=self.backend.currentData(),
            api_key=self.api_key.text().strip(),
            claude_model=self.claude_model.currentData(),
            effort=self.effort.currentData(),
            cloud_keys={k: v for k, v in self._cloud_keys.items() if v},
            cloud_models={k: v for k, v in self._cloud_models.items() if v},
            llm_url=self.cloud_url.text().strip(),
            yandex_folder=self.yandex_folder.text().strip(),
            ollama_url=self.ollama_url.text().strip(),
            ollama_model=self.ollama_model.currentText().strip(),
            summary_template=self.template.currentData(),
            summary_prompt=self.prompt.toPlainText().strip() or config.DEFAULT_PROMPT,
            summary_context_prev=self.summary_context_prev.isChecked(),
            digest_schedule=self.digest.currentData(),
            stt_backend=self.stt_backend.currentData(),
            stt_models={k: v for k, v in self._stt_models.items() if v},
            stt_url=self.stt_url.text().strip(),
            live_transcribe=self.live_transcribe.isChecked(),
            whisper_model=self.whisper_model.currentData(),
            language=self.language.currentData(),
            whisper_device=self.device.currentData(),
            denoise=self.denoise.isChecked(),
            diarize=self.diarize.isChecked(),
            auto_process=self.auto.isChecked(),
            record_mic=self.record_mic.isChecked(),
            mic_source=self.mic.currentData(),
            record_system=self.record_system.isChecked(),
            system_source=self.system.currentData(),
            calendar_urls=self.calendars.toPlainText().strip(),
            youtrack_url=self.yt_url.text().strip(),
            youtrack_token=self.yt_token.text().strip(),
            youtrack_project=self.yt_project.text().strip(),
            todoist_token=self.todoist.text().strip(),
            obsidian_dir=self.obsidian.text().strip(),
            obsidian_auto=self.obsidian_auto.isChecked(),
            update_check=self.update_check.isChecked(),
            github_token=self.github_token.text().strip(),
            proxy=osdeps.normalize_proxy(self.proxy.text()),
        )
        return cfg
