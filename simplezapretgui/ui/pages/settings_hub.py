"""«Настройки»: настройки приложения и всё, что умеет service.bat, на одной странице.

Строка поиска всегда в шапке: ищет по подписям, переключателям и кнопкам и подсвечивает найденное.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QScrollArea, QVBoxLayout, QWidget

from ..search import FindBar
from ..widgets import hbox, label
from .service import ServicePage
from .settings import SettingsPage


class SettingsHub(QWidget):
    def __init__(self, ctl, go_to):
        super().__init__()
        self.setObjectName("page")
        self.ctl = ctl
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QWidget()
        head.setObjectName("page")
        hl = hbox(margins=(24, 20, 24, 12), spacing=16)
        head.setLayout(hl)
        title = label("Настройки", "h1")
        self.find = FindBar([("settings", self)], go_to, lambda: "settings", persistent=True)
        self.find.setFixedWidth(360)
        hl.addWidget(title)
        hl.addStretch(1)
        hl.addWidget(self.find, 0, Qt.AlignVCenter)
        outer.addWidget(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("page")
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        self.search_root, self.search_scroll = inner, scroll
        root = QVBoxLayout(inner)
        root.setContentsMargins(24, 4, 24, 24)
        root.setSpacing(32)
        self.settings = SettingsPage(ctl, embedded=True)
        self.service = ServicePage(ctl, embedded=True)
        root.addWidget(self.settings)
        root.addWidget(self.service)
        root.addStretch(1)

    def focus_search(self):
        self.find.edit.setFocus()
        self.find.edit.selectAll()

    def run_diagnostics(self):
        self.service.run_diagnostics()
