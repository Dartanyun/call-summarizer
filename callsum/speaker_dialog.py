"""Диалог «Кто это?» — переименование участника созвона."""

import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout,
)

from . import theme
from .player import PlayerBar, _fmt
from .widgets import icon_button


class SpeakerDialog(QDialog):
    RESET = 2  # код возврата «вернуть стандартное имя»

    def __init__(self, parent, label: str, current: str, color: str, share: float,
                 fragments: list[dict], suggestion: str = "", others: list[str] = (),
                 player: PlayerBar | None = None):
        """fragments — реплики [{"start", "end", "text"}]; player — чем их слушать (None — записи нет)."""
        super().__init__(parent)
        self.setWindowTitle("Кто это?")
        self.setMinimumWidth(500)
        v = QVBoxLayout(self)
        v.setContentsMargins(22, 20, 22, 16)
        v.setSpacing(12)

        head = QHBoxLayout()
        dot = QLabel()
        dot.setPixmap(theme.pixmap("dot", color, 18))
        head.addWidget(dot)
        title = QLabel(html.escape(label))
        title.setObjectName("H2")
        head.addWidget(title)
        head.addStretch()
        share_l = QLabel(f"говорит {round(share * 100)}% времени")
        share_l.setProperty("muted", True)
        head.addWidget(share_l)
        v.addLayout(head)

        self.player = player
        self.active = -1  # какая реплика звучит
        self.play_buttons = []
        self.play_status = QLabel()
        self.play_status.setObjectName("Hint")
        self.play_status.setWordWrap(True)
        self.play_status.hide()
        if fragments:
            card = QFrame()
            card.setObjectName("Card")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 10, 14, 10)
            cl.setSpacing(6)
            for i, f in enumerate(fragments):
                row = QHBoxLayout()
                row.setSpacing(8)
                if player is not None:
                    b = icon_button("play", "", lambda _=False, i=i, f=f: self._toggle(i, f))
                    self.play_buttons.append(b)
                    row.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
                col = QVBoxLayout()
                col.setSpacing(1)
                when = QLabel(_fmt(int(f["start"] * 1000)))
                when.setObjectName("Faint")
                col.addWidget(when)
                ql = QLabel(f"«{f['text']}»")
                ql.setTextFormat(Qt.TextFormat.PlainText)
                ql.setWordWrap(True)
                ql.setProperty("muted", True)
                col.addWidget(ql)
                row.addLayout(col, 1)
                cl.addLayout(row)
            cl.addWidget(self.play_status)
            v.addWidget(card)
        if player is not None:
            player.halted.connect(self._on_halted)
            player.message.connect(self._on_message)
            self._update_buttons()

        self.edit = QLineEdit(current)
        self.edit.setPlaceholderText("Имя, например «Ира» или «Денис Петрович»")
        self.edit.selectAll()
        v.addWidget(self.edit)

        if suggestion and suggestion != current:
            row = QHBoxLayout()
            hint = QLabel("Судя по разговору:")
            hint.setProperty("muted", True)
            row.addWidget(hint)
            sug = QPushButton(suggestion)
            sug.setObjectName("Chip")
            sug.setCursor(Qt.CursorShape.PointingHandCursor)
            sug.clicked.connect(lambda: self.edit.setText(suggestion))
            row.addWidget(sug)
            row.addStretch()
            v.addLayout(row)

        if others:
            # один человек нередко распадается на нескольких спикеров — объединить в один клик
            row = QHBoxLayout()
            row.setSpacing(6)
            same = QLabel("Это тот же человек, что и:")
            same.setProperty("muted", True)
            row.addWidget(same)
            for name in others[:6]:
                b = QPushButton(name)
                b.setObjectName("Chip")
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setToolTip(f"Объединить со спикером «{name}»: все реплики окажутся под одним именем")
                b.clicked.connect(lambda _=False, n=name: (self.edit.setText(n), self.accept()))
                row.addWidget(b)
            row.addStretch()
            v.addLayout(row)
        tip_l = QLabel("Один человек разбит на нескольких спикеров? Дайте им одно имя — они объединятся.")
        tip_l.setObjectName("Hint")
        tip_l.setWordWrap(True)
        v.addWidget(tip_l)

        buttons = QDialogButtonBox()
        save = buttons.addButton("Сохранить", QDialogButtonBox.ButtonRole.AcceptRole)
        save.setObjectName("Primary")
        save.setDefault(True)
        buttons.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        reset = buttons.addButton("Сбросить имя", QDialogButtonBox.ButtonRole.ResetRole)
        reset.clicked.connect(lambda: self.done(self.RESET))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)
        self.edit.setFocus()

    # ---------- прослушивание реплик ----------

    def _toggle(self, i: int, fragment: dict):
        if self.active == i:
            self.active = -1
            self.player.stop_fragment()
        else:
            self.active = i
            self.play_status.hide()
            self.player.play_fragment(fragment["start"], fragment["end"] + 0.3)
        self._update_buttons()

    def _on_halted(self):
        self.active = -1
        self._update_buttons()

    def _on_message(self, text: str):
        self.play_status.setText(text)
        self.play_status.setVisible(bool(text))

    def _update_buttons(self):
        for i, b in enumerate(self.play_buttons):
            on = i == self.active
            b.setIcon(theme.icon("pause" if on else "play", theme.C["accent"]))
            b.setToolTip("Остановить" if on else "Послушать эту реплику")
            b.setAccessibleName(b.toolTip())

    def name(self) -> str:
        return self.edit.text().strip()
