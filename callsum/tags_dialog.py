"""Окно «Теги»: названия и цвета, добавление и удаление."""

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton,
    QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from . import tags, theme
from .widgets import icon_button, set_icon


class _Row(QWidget):
    """Строка тега: цвет, название, сколько созвонов и удаление."""

    def __init__(self, tag: tags.Tag, note: str, on_remove):
        super().__init__()
        self.tag_id = tag.id
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.swatch = QToolButton()
        self.swatch.setIconSize(QSize(22, 22))
        self.swatch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.swatch.setToolTip("Цвет тега")
        self.swatch.setAccessibleName("Цвет тега")
        self.swatch.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self)
        for key, label in tags.COLORS:
            self.menu.addAction(theme.icon("swatch", theme.C[key], 20), label, lambda k=key: self.set_color(k))
        self.menu.addSeparator()
        self.menu.addAction("Другой цвет…", self._pick)
        self.swatch.setMenu(self.menu)
        lay.addWidget(self.swatch)
        self.name = QLineEdit(tag.name)
        self.name.setPlaceholderText("Название, например «Проект Альфа»")
        self.name.setMaxLength(40)
        lay.addWidget(self.name, 1)
        count = QLabel(note)
        count.setObjectName("Faint")
        count.setMinimumWidth(84)
        lay.addWidget(count)
        lay.addWidget(icon_button("trash", "Удалить тег", lambda: on_remove(self)))
        self.set_color(tag.color)

    def set_color(self, color: str):
        self.color = color
        self.swatch.setIcon(theme.icon("swatch", theme.tag_color(color)))

    def _pick(self):
        color = QColorDialog.getColor(QColor(theme.C.get(self.color, self.color)), self, "Цвет тега")
        if color.isValid():
            self.set_color(color.name())

    def tag(self) -> tags.Tag:
        return tags.Tag(self.tag_id, " ".join(self.name.text().split()), self.color)


class TagsDialog(QDialog):
    """notes — подписи к тегам («3 созвона»); add_new — сразу открыть строку для нового тега."""

    def __init__(self, parent, library: list[tags.Tag], notes: dict[str, str], add_new: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Теги")
        self.setMinimumWidth(500)
        self.resize(520, 420)
        self._known = {t.id for t in library}
        self.rows: list[_Row] = []
        v = QVBoxLayout(self)
        v.setContentsMargins(22, 20, 22, 16)
        v.setSpacing(12)
        title = QLabel("Теги созвонов")
        title.setObjectName("H2")
        v.addWidget(title)

        scroll = QScrollArea()
        scroll.setObjectName("Plain")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        box = QWidget()
        self._list = QVBoxLayout(box)
        self._list.setContentsMargins(0, 0, 6, 0)
        self._list.setSpacing(8)
        self._list.addStretch()
        scroll.setWidget(box)
        self._scroll = scroll
        v.addWidget(scroll, 1)

        add = QPushButton("Добавить тег")
        add.setCursor(Qt.CursorShape.PointingHandCursor)
        add.setAutoDefault(False)
        set_icon(add, "plus")
        add.clicked.connect(lambda: self.add_row())
        v.addWidget(add, 0, Qt.AlignmentFlag.AlignLeft)
        self.hint = QLabel("Нажмите на кружок, чтобы сменить цвет. Удалённый тег снимется со всех созвонов, "
                           "сами созвоны останутся.")
        self.hint.setObjectName("Hint")
        self.hint.setWordWrap(True)
        v.addWidget(self.hint)

        buttons = QDialogButtonBox()
        save = buttons.addButton("Сохранить", QDialogButtonBox.ButtonRole.AcceptRole)
        save.setObjectName("Primary")
        save.setDefault(True)
        buttons.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)

        for t in library:
            self._add(t, notes.get(t.id, ""))
        if add_new:
            self.add_row()

    def _add(self, tag: tags.Tag, note: str = "") -> _Row:
        row = _Row(tag, note, self._remove)
        self.rows.append(row)
        self._list.insertWidget(self._list.count() - 1, row)
        return row

    def add_row(self):
        row = self._add(tags.Tag(tags.new_id(), "", tags.next_color([r.tag() for r in self.rows])))
        row.name.setFocus()
        # прокручиваем, когда новая строка уже встанет на место
        QTimer.singleShot(0, self, lambda: self._scroll.verticalScrollBar().setValue(
            self._scroll.verticalScrollBar().maximum()))

    def _remove(self, row: _Row):
        self.rows.remove(row)
        row.hide()
        row.deleteLater()

    def accept(self):
        seen = set()
        for row in self.rows:
            tag = row.tag()
            if not tag.name and tag.id not in self._known:
                continue  # строку добавили, но не заполнили
            problem = "" if tag.name else "Впишите название тега или удалите его."
            if tag.name.casefold() in seen:
                problem = f"Тег «{tag.name}» уже есть — назовите этот иначе."
            if problem:
                self.hint.setText(problem)
                row.name.setFocus()
                row.name.selectAll()
                return
            seen.add(tag.name.casefold())
        super().accept()

    def result_tags(self) -> list[tags.Tag]:
        return [t for t in (row.tag() for row in self.rows) if t.name]

    def created(self) -> list[str]:
        """Идентификаторы тегов, которых раньше не было."""
        return [t.id for t in self.result_tags() if t.id not in self._known]
