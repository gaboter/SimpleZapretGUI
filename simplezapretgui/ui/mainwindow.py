"""Окно настроек: все инструменты с подписанной боковой навигацией и строкой состояния.

Открывается шестерёнкой из главного (компактного) окна. Трей и выход — у главного окна."""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (QButtonGroup, QHBoxLayout, QLabel, QMainWindow, QProgressBar, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from ..core.paths import APP_NAME, APP_VERSION
from . import icons, theme
from .controller import Controller
from .widgets import ScrollPage
from .pages.detector import DetectorPage
from .pages.lists import ListsPage
from .pages.settings import LogPage
from .pages.settings_hub import SettingsHub
from .pages.strategies_hub import StrategiesHub


LEVEL_COLOR = {"info": theme.MUTED, "ok": theme.OK, "warn": theme.WARN, "error": theme.ERR,
               "busy": theme.ACCENT}


class Spinner(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(14, 14)
        self._a = 0
        self._busy = False
        self._color = QColor(theme.FAINT)
        self._t = QTimer(self)
        self._t.setInterval(30)
        self._t.timeout.connect(self._tick)

    def _tick(self):
        self._a = (self._a + 12) % 360
        self.update()

    def set_state(self, busy: bool, color: str):
        self._busy = busy
        self._color = QColor(color)
        self._t.start() if busy else self._t.stop()
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        if self._busy:
            p.setPen(QPen(self._color, 2, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(r, -self._a * 16, 270 * 16)
        else:
            p.setPen(Qt.NoPen)
            p.setBrush(self._color)
            p.drawEllipse(r.adjusted(2, 2, -2, -2))


class StatusBar(QWidget):
    def __init__(self, ctl: Controller):
        super().__init__()
        self.setObjectName("statusbar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(32)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 0, 14, 0)
        lay.setSpacing(8)
        self.spin = Spinner()
        self.text = QLabel("Готово")
        self.text.setStyleSheet(f"color:{theme.MUTED}; font-size:12px;")
        self.bar = QProgressBar()
        self.bar.setFixedWidth(140)
        self.bar.setFixedHeight(6)
        self.bar.hide()
        self.ver = QLabel("")
        self.ver.setStyleSheet(f"color:{theme.FAINT}; font-size:12px;")
        lay.addWidget(self.spin)
        lay.addWidget(self.text, 1)
        lay.addWidget(self.bar)
        lay.addWidget(self.ver)
        self.ctl = ctl
        ctl.log_entry.connect(self._entry)
        ctl.busy_changed.connect(self._busy)
        ctl.update_progress.connect(self._progress)
        ctl.status_changed.connect(self._status)
        self._is_busy = False
        # через 5 с после последней записи журнала показываем, включён ли обход
        self.idle = QTimer(self)
        self.idle.setSingleShot(True)
        self.idle.setInterval(5000)
        self.idle.timeout.connect(self._show_state)
        self.idle.start()

    def _status(self, st):
        self.ver.setText(f"zapret {st.version or '—'}   ·   {APP_NAME} {APP_VERSION}")
        if not self.idle.isActive() and not self._is_busy:
            self._show_state()

    def _show_state(self):
        if self._is_busy:
            self.text.setText(self.ctl.busy)
            return
        st = self.ctl.status
        if not st.installed:
            txt, col = "zapret не установлен", theme.WARN
        elif st.running:
            src = {"app": "сеанс", "service": "служба", "external": "запущен вне приложения"}.get(st.source, "")
            txt = "Обход включён" + (f" · {st.strategy}" if st.strategy else "") + (f" · {src}" if src else "")
            col = theme.OK if st.source != "external" else theme.WARN
        else:
            txt, col = "Обход выключен", theme.WARN
        self.text.setText(txt)
        self.text.setStyleSheet(f"color:{col}; font-size:12px;")
        self.spin.set_state(False, col)

    def _entry(self, e):
        self.text.setText(e.text.splitlines()[0][:180])
        self.text.setStyleSheet(f"color:{LEVEL_COLOR.get(e.level, theme.MUTED)}; font-size:12px;")
        if not self._is_busy:
            self.spin.set_state(e.level == "busy", LEVEL_COLOR.get(e.level, theme.MUTED))
        self.idle.start()

    def _busy(self, b: bool, text: str):
        self._is_busy = b
        self.spin.set_state(b, theme.ACCENT if b else theme.FAINT)
        if not b:
            self.idle.start()

    def _progress(self, done: int, total: int):
        if total <= 0 and done <= 0:
            self.bar.hide()
            return
        self.bar.show()
        if total > 0:
            self.bar.setRange(0, total)
            self.bar.setValue(done)
        else:
            self.bar.setRange(0, 0)


class SettingsWindow(QMainWindow):
    # (ключ, значок, подпись); None — разделитель: ниже — журнал
    PAGES = [("settings", "cog", "Настройки"), ("strategies", "sliders", "Стратегии"),
             ("lists", "globe", "Списки ресурсов"), ("detector", "shield", "Детектор блокировок"),
             None, ("log", "log", "Журнал")]
    # старые адреса разделов — для совместимости вызовов
    ALIASES = {"service": "settings", "tests": "strategies", "builder": "strategies"}

    def __init__(self, ctl: Controller, main):
        super().__init__()
        self.ctl = ctl
        self.main = main
        self.setWindowTitle(f"{APP_NAME} — настройки")
        self.setWindowIcon(main.windowIcon())
        self.resize(1120, 740)
        self.setMinimumSize(760, 560)

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        v.addLayout(h, 1)

        # --- боковая панель: значок и подпись
        side = QWidget()
        side.setObjectName("sidebar")
        side.setAttribute(Qt.WA_StyledBackground, True)
        side.setFixedWidth(232)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(12, 16, 12, 16)
        sl.setSpacing(4)
        self.stack = QStackedWidget()
        self.nav = QButtonGroup(self)
        self.nav_buttons = {}
        self.pages = {}
        self.holders = {}

        pages = {
            "settings": SettingsHub(ctl, self.go_to),
            "strategies": StrategiesHub(ctl, self.go_to),
            "lists": ListsPage(ctl),
            "detector": DetectorPage(ctl),
            "log": LogPage(ctl),
        }

        def nav_button(ic: str, text: str) -> QPushButton:
            b = QPushButton(text)
            b.setObjectName("navItem")
            b.setCheckable(True)
            b.setIcon(icons.icon(ic, theme.MUTED, theme.TEXT, 18))
            b.setIconSize(QSize(18, 18))
            b.setCursor(Qt.PointingHandCursor)
            return b

        scrolled = ("lists", "detector")
        for item in self.PAGES:
            if item is None:
                sl.addStretch(1)
                continue
            key, ic, text = item
            b = nav_button(ic, text)
            b.clicked.connect(lambda _=False, k=key: self.go_to(k))
            self.nav.addButton(b)
            self.nav_buttons[key] = b
            sl.addWidget(b)
            self.pages[key] = pages[key]
            holder = ScrollPage(pages[key]) if key in scrolled else pages[key]
            self.holders[key] = holder
            self.stack.addWidget(holder)
        h.addWidget(side)
        h.addWidget(self.stack, 1)
        QShortcut(QKeySequence.Find, self, activated=self._find)
        self.status = StatusBar(ctl)
        v.addWidget(self.status)
        self.go_to("settings")

    def _find(self):
        self.go_to("settings")
        self.pages["settings"].focus_search()

    def current_key(self) -> str:
        w = self.stack.currentWidget()
        return next((k for k, h in self.holders.items() if h is w), "")

    def go_to(self, key: str):
        if key == "home":                     # «главная» — это компактное окно
            self.main.show_normal()
            return
        real = self.ALIASES.get(key, key)
        w = self.holders.get(real)
        if w:
            self.stack.setCurrentWidget(w)
            self.nav_buttons[real].setChecked(True)
            if key == "builder":
                self.pages["strategies"].show_builder()

    def show_normal(self):
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.raise_()
        self.activateWindow()
