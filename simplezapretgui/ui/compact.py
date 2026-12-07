"""Главное окно — маленькое и простое, как у VPN-клиента.

Только самое нужное: кнопка включения (или «Скачать», если zapret ещё нет), выбор стратегии,
очистка кэша Discord, неброская строка доступности и внизу — версии zapret и SimpleZapretGUI
со значками загрузки, если вышли обновления. Всё остальное — в окне настроек (шестерёнка вверху).

Окно же отвечает за трей и выход из программы: оно есть всегда, окно настроек создаётся по требованию.
"""
from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QMainWindow, QMenu,
                               QMessageBox, QProgressBar, QSystemTrayIcon, QToolButton, QVBoxLayout, QWidget)

from ..core.paths import APP_NAME, APP_VERSION
from . import icons, theme
from .controller import Controller
from .session import is_session_ending
from .taskbar import TaskbarProgress
from .switch import PowerButton
from .widgets import Dot, StrategyCombo, button, flow, hbox, label, set_enabled, vbox

WIDTH = 380
HEALTH = [("Discord", "Discord", "Открывается ли discord.com"),
          ("YouTube", "YouTube", "Загружается ли страница YouTube целиком (провайдеры часто обрывают её после 16 КБ)")]
HEALTH_TEXT = {"OK": "доступен", "CUT": "обрыв после 16 КБ", "TIMEOUT": "нет ответа", "RESET": "сброс",
               "SSL": "ошибка TLS", "DNS": "нет DNS", "ERROR": "ошибка", "UNSUP": "н/д"}


def fmt_uptime(sec: float) -> str:
    sec = int(max(0, sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def icon_label(name: str, color: str, size: int = 16) -> QLabel:
    l = QLabel()
    l.setPixmap(icons.pixmap(name, color, size))
    l.setFixedWidth(size + 4)
    l.setAlignment(Qt.AlignCenter)
    return l


def tool(name: str, tip: str, color: str = theme.MUTED, size: int = 16, box: int = 28) -> QToolButton:
    b = QToolButton()
    b.setObjectName("nav")
    b.setIcon(icons.icon(name, color, theme.ACCENT, size))
    b.setIconSize(QSize(size, size))
    b.setFixedSize(box, box)
    b.setStyleSheet("QToolButton#nav { padding: 2px; }")     # у маленьких кнопок отступ съедает значок
    b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    return b


class Notice(QFrame):
    """Предупреждение или ошибка: значок, текст и кнопки действий."""

    def __init__(self, kind: str, text: str, actions: list):
        super().__init__()
        self.setObjectName("errorCard" if kind == "error" else "warnCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 8, 8)
        lay.setSpacing(6)
        t = label(text, wrap=True)
        t.setTextInteractionFlags(Qt.TextSelectableByMouse)
        t.setStyleSheet("font-size:12px;")
        lay.addLayout(hbox(icon_label("alert", theme.ERR if kind == "error" else theme.WARN), t, spacing=6))
        btns = []
        for text_, obj, fn in actions:
            b = button(text_, obj)
            b.clicked.connect(lambda _=False, f=fn, bb=b: self._run(f, bb))
            btns.append(b)
        if btns:
            lay.addWidget(flow(*btns, align_right=True, spacing=6))

    @staticmethod
    def _run(fn, b):
        def done():
            try:
                b.set_loading(False)
            except RuntimeError:
                pass          # карточка уже пересоздана
        b.set_loading(True)
        fn(done)


class Pill(QFrame):
    """Маленькая плашка «Новая версия … — Скачать»."""

    def __init__(self, on_click):
        super().__init__()
        self.setObjectName("pill")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 4, 4, 4)
        lay.setSpacing(8)
        self.text = label("")
        self.text.setStyleSheet("font-size:12px;")
        self.btn = button("Скачать", "primary")
        self.btn.setObjectName("pillBtn")
        self.btn.clicked.connect(on_click)
        lay.addWidget(icon_label("download", theme.ACCENT, 14))
        lay.addWidget(self.text, 1)
        lay.addWidget(self.btn)
        self.hide()


class CompactWindow(QMainWindow):
    def __init__(self, ctl: Controller):
        super().__init__()
        self.ctl = ctl
        self.full = None                      # окно настроек — создаётся при первом открытии
        self._quitting = False
        self._best_seen = None
        self._notice_sig = None
        self._zap_remote = ""
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(icons.app_icon(icons.LOGO_OFF))
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, False)
        self.setFixedWidth(WIDTH)
        self.setMinimumHeight(540)
        self.resize(WIDTH, 560)

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        body = QVBoxLayout()
        body.setContentsMargins(18, 10, 12, 10)
        body.setSpacing(8)
        v.addLayout(body, 1)

        # --- шапка: только настройки (название и так в заголовке окна)
        gear = tool("cog", "Настройки и все инструменты", size=18, box=32)
        gear.clicked.connect(lambda: self.open_full())
        self.gear = gear
        body.addLayout(hbox(None, gear, spacing=8))

        # --- уведомления (плашки обновлений и предупреждения) — поверх пустого места между шапкой
        # и свичом, вне раскладки: появляясь, они не сдвигают кнопку и всё, что под ней
        self.top_area = QWidget(root)
        ta = QVBoxLayout(self.top_area)
        ta.setContentsMargins(0, 0, 0, 0)
        ta.setSpacing(6)
        self.zap_pill = Pill(self._update_zapret)
        self.app_pill = Pill(self._update_app)
        ta.addWidget(self.zap_pill)
        ta.addWidget(self.app_pill)
        self.notices = QVBoxLayout()
        self.notices.setSpacing(6)
        ta.addLayout(self.notices)
        self.top_area.installEventFilter(self)
        body.addStretch(1)

        # --- центр
        self.top_title = label("zapret не установлен", "h2")
        self.top_title.setAlignment(Qt.AlignCenter)
        self.power = PowerButton(128)
        self.power.clicked.connect(self._toggle)
        self.state_title = label("Отключено", "h2")
        self.state_title.setAlignment(Qt.AlignCenter)
        self.state_title.setWordWrap(True)
        self.state_title.setMinimumHeight(self.state_title.sizeHint().height())   # пустой — место остаётся
        # пояснение под заголовком — только для редких состояний (служба остановлена и т. п.)
        self.state_sub = label("", "muted", wrap=True)
        self.state_sub.setAlignment(Qt.AlignCenter)
        self.combo = StrategyCombo()
        self.combo.setFixedWidth(280)
        self.combo.currentIndexChanged.connect(self._strategy_changed)
        self.q_discord = button("Очистить кэш Discord", "link", icons.icon("broom", theme.ACCENT, size=14),
                                "Закрыть Discord и удалить его кэш — помогает, если после включения обхода "
                                "Discord не грузится")
        self.q_discord.clicked.connect(self._discord)
        self.autotest = button("Автотест", "link", icons.icon("gauge", theme.ACCENT, size=14),
                               tip="Не знаете, какую стратегию выбрать? Автотест проверит все и подставит лучшую")
        self.autotest.clicked.connect(lambda: self.run_test(None))
        self.alt_install = button("Из архива или папки…", "link",
                                  tip="Если не скачивается: укажите скачанный zip или распакованную папку zapret")
        self.alt_install.clicked.connect(self._alt_menu)
        for w in (self.q_discord, self.autotest, self.alt_install):
            w.setStyleSheet("font-size:14px;")
        body.addWidget(self.top_title)
        body.addLayout(hbox(None, self.power, None))
        body.addWidget(self.state_title)
        body.addWidget(self.state_sub)
        body.addSpacing(4)
        body.addLayout(hbox(None, self.combo, None))
        body.addLayout(hbox(None, self.q_discord, self.autotest, None, spacing=10))
        body.addLayout(hbox(None, self.alt_install, None))
        body.addStretch(1)

        # --- доступность: на заднем плане
        self.health = {}
        cells = []
        for key, short, tip in HEALTH:
            d = Dot(size=7)
            t = QLabel(short)
            t.setStyleSheet(f"color:{theme.FAINT}; font-size:13px;")
            w = QWidget()
            # точка — по середине строчных букв, а не по геометрическому центру строки (там она выше текста)
            w.setLayout(hbox(vbox(d, margins=(0, 2, 0, 0)), t, spacing=4))
            w.setToolTip(tip)
            self.health[key] = (d, w, tip)
            cells.append(w)
        self.health_btn = tool("refresh", "Проверить доступность", theme.FAINT, size=12, box=20)
        self.health_btn.clicked.connect(self.ctl.check_health)
        self.health_row = QWidget()
        self.health_row.setLayout(hbox(None, *cells, self.health_btn, None, spacing=10))
        body.addWidget(self.health_row)

        # --- прогресс загрузки
        self.bar = QProgressBar()
        self.bar.setFixedHeight(3)
        self.bar.hide()
        v.addWidget(self.bar)

        # --- нижняя полоса: версии и значки обновления
        foot = QWidget()
        foot.setObjectName("statusbar")
        foot.setAttribute(Qt.WA_StyledBackground, True)
        foot.setFixedHeight(30)
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(14, 0, 8, 0)
        fl.setSpacing(4)
        self.zap_ver = QLabel("zapret —")
        self.app_ver = QLabel(f"GUI {APP_VERSION}")
        self.app_ver.setToolTip(APP_NAME)
        for l in (self.zap_ver, self.app_ver):
            l.setStyleSheet(f"color:{theme.FAINT}; font-size:12px;")
        self.zap_dl = tool("download", "", theme.ACCENT, size=15, box=22)
        self.zap_dl.clicked.connect(self._update_zapret)
        self.app_dl = tool("download", "", theme.ACCENT, size=15, box=22)
        self.app_dl.clicked.connect(self._update_app)
        self.zap_dl.hide()
        self.app_dl.hide()
        fl.addWidget(self.zap_ver)
        fl.addWidget(self.zap_dl)
        fl.addStretch(1)
        fl.addWidget(self.app_ver)
        fl.addWidget(self.app_dl)
        v.addWidget(foot)

        self.tick = QTimer(self)
        self.tick.timeout.connect(self._render)
        self.tick.start(1000)

        ctl.status_changed.connect(lambda _: self._render())
        ctl.busy_changed.connect(lambda *_: self._render())
        ctl.strategies_changed.connect(self.reload)
        ctl.installed_changed.connect(lambda _: self.reload())
        ctl.health_changed.connect(self._render_health)
        ctl.health_checking.connect(self._health_checking)
        ctl.error_raised.connect(lambda _: self._render_notices(self.ctl.status, force=True))
        ctl.update_available.connect(self._on_update)
        ctl.app_update_available.connect(self._on_app_update)
        ctl.update_progress.connect(self._progress)
        self._setup_tray()
        self.reload()

    # ------------------------------------------------------------ окно настроек
    def open_full(self, key: str = ""):
        if self.full is None:
            from .mainwindow import SettingsWindow
            self.full = SettingsWindow(self.ctl, self)
        if key:
            self.full.go_to(key)
        self.full.show_normal()
        return self.full

    def run_test(self, names):
        f = self.open_full("strategies")
        f.pages["strategies"].run(names)

    def run_diag(self):
        f = self.open_full("settings")
        f.pages["settings"].run_diagnostics()

    # ------------------------------------------------------------ данные
    def reload(self):
        items = self.ctl.sorted_strategies()
        st = self.ctl.status
        cur = self.combo.current_name() or self.ctl.settings.get("last_strategy") or "general"
        best = self.ctl.best_strategy()
        if best and best != self._best_seen and not st.running:
            cur = best                                   # лучшая по тесту — сразу в селект
            self.ctl.settings.set("last_strategy", best)
        self._best_seen = best
        if st.running and st.strategy:
            cur = st.strategy
        self.combo.fill(items, cur)
        self._tested = any(i["score"] is not None for i in items)
        self._render()

    def _render(self):
        st = self.ctl.status
        busy = self.ctl.busy
        installed = st.installed or self.ctl.zap.installed()
        self.top_title.setVisible(not installed and not busy)
        for w in (self.combo, self.q_discord):
            w.setVisible(installed)
        self.autotest.setVisible(installed and not getattr(self, "_tested", True) and not self.ctl.testing)
        self.alt_install.setVisible(not installed and not busy)
        self.health_row.setVisible(installed)
        set_enabled(self.power, not busy, f"подождите: {busy}")
        self.state_title.setStyleSheet("")
        if busy:
            # пока zapret не установлен, занятость — это его загрузка и установка
            self.power.set_state("busy" if installed else "installing")
            self.state_title.setText(busy.replace("...", "…"))
            self.state_sub.setText("")
        elif not installed:
            self.power.set_state("download")
            self.state_title.setText("Скачать")
            self.state_title.setStyleSheet(f"color:{theme.ACCENT};")
            self.state_sub.setText("")
        elif st.running:
            ext = st.source == "external"
            self.power.set_state("external" if ext else "on")
            title = "Работает вне приложения" if ext else "Обход работает"
            if st.started_at:
                title += f" — {fmt_uptime(time.time() - st.started_at)}"
            self.state_title.setText(title)
            self.state_sub.setText("")
        elif st.service_exists and st.service_state not in ("RUNNING", ""):
            self.power.set_state("error" if st.service_state == "STOP_PENDING" else "off")
            self.state_title.setText("Отключено")
            self.state_sub.setText(f"служба zapret {st.service_state.lower()}")
        else:
            self.power.set_state("error" if self.ctl.errors() else "off")
            self.state_title.setText("Отключено")
            self.state_sub.setText("")
        self.state_sub.setVisible(bool(self.state_sub.text()))
        if st.running and st.strategy and not busy and self.combo.current_name() != st.strategy:
            i = self.combo.findText(st.strategy)
            if i >= 0:
                self.combo.blockSignals(True)          # только отображение, без перезапуска
                self.combo.setCurrentIndex(i)
                self.combo.blockSignals(False)
        set_enabled(self.combo, installed and not busy,
                    f"подождите: {busy}" if busy else "zapret не установлен")
        ver = st.version or (self.ctl.zap.version() if installed else "")
        self.zap_ver.setText(f"zapret {ver}" if ver else "zapret не установлен")
        self._render_notices(st)

    # ------------------------------------------------------------ предупреждения
    def _actions_for(self, code: str) -> list:
        c = self.ctl
        off = ("Выключить", "danger", c.shutdown_everything)
        diag = ("Диагностика", "", lambda f: (f(), self.run_diag()))
        return {
            "external": [off],
            "foreign": [("Перенести", "", c.migrate_foreign_service), off],
            "stop_pending": [off, diag],
            "windivert": [("Выгрузить драйвер", "", c.unload_driver), diag],
            "conflicts": [off, ("Удалить эти службы", "", c.remove_conflicts)],
            "no_sys": [("Переустановить zapret", "",
                        lambda f: c.install_update(c.zap.version() or "", finished=f)), diag],
        }.get(code, [diag])

    def _render_notices(self, st, force: bool = False):
        errs = self.ctl.errors()[-2:]
        sig = (tuple(st.issues), tuple(errs))
        if sig == self._notice_sig and not force:
            return
        self._notice_sig = sig
        while self.notices.count():
            w = self.notices.takeAt(0).widget()
            if w:
                w.deleteLater()
        for code, text in st.issues[:2]:
            self.notices.addWidget(Notice("warn", text, self._actions_for(code)))
        if errs:
            acts = [("Скрыть", "link", lambda f: (f(), self.ctl.clear_errors()))]
            if self.ctl.zap.installed():
                acts.insert(0, ("Диагностика", "", lambda f: (f(), self.run_diag())))
            self.notices.addWidget(Notice("error", "\n".join(e[:300] for e in errs), acts))
        QTimer.singleShot(0, self._fit_height)

    def _fit_height(self):
        """Ставит уведомления под шапку. Если они не помещаются над свичом — окно растёт вниз
        (центр окна при этом сдвигается на половину прироста, поэтому прирост вдвое больше нахлёста)."""
        root = self.centralWidget()
        root.layout().activate()                 # геометрия после последнего resize, иначе окно «растёт» дважды
        area = self.top_area
        left, right = 18, 12
        top = self.gear.mapTo(root, self.gear.rect().bottomLeft()).y() + 8
        w = root.width() - left - right
        h = area.layout().totalHeightForWidth(w) if area.layout().hasHeightForWidth() else area.sizeHint().height()
        visible = (not self.zap_pill.isHidden() or not self.app_pill.isHidden()
                   or self.notices.count() > 0)
        area.setVisible(visible)
        area.setGeometry(left, top, w, h)
        area.raise_()
        if self.height() != getattr(self, "_want_h", self.height()):
            return                                   # ждём прошлый resize
        anchor = self.top_title if self.top_title.isVisible() else self.power
        anchor_y = anchor.mapTo(root, anchor.rect().topLeft()).y()
        overlap = (top + h + 12 - anchor_y) if visible else -10_000
        base = getattr(self, "_base_h", None)
        if overlap > 0:
            if base is None:
                self._base_h = self.height()         # к этой высоте вернёмся, когда уведомления закроют
            self._want_h = self.height() + 2 * overlap
            self.resize(WIDTH, self._want_h)
        elif base is not None and self.height() > base:
            self._want_h = max(base, self.height() - 2 * (-overlap))
            if self._want_h == base:
                self._base_h = None
            self.resize(WIDTH, self._want_h)

    def eventFilter(self, obj, ev):
        if obj is getattr(self, "top_area", None) and ev.type() == QEvent.LayoutRequest:
            QTimer.singleShot(0, self._fit_height)
        return super().eventFilter(obj, ev)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "top_area"):
            QTimer.singleShot(0, self._fit_height)

    # ------------------------------------------------------------ доступность
    def _health_checking(self, on: bool):
        for d, _w, _t in self.health.values():
            d.set_busy(on)

    def _render_health(self, h: dict):
        for key, (d, w, tip) in self.health.items():
            r = h.get(key)
            if r is None:
                d.set_color(theme.FAINT)
                w.setToolTip(tip)
            else:
                d.set_color(theme.OK if r == "OK" else theme.ERR)
                w.setToolTip(f"{tip}\nСейчас: {HEALTH_TEXT.get(r, r)}")

    # ------------------------------------------------------------ обновления
    def _on_update(self, remote: str, local: str):
        self._zap_remote = remote
        has = bool(remote and local and self.ctl.zap.installed())
        self.zap_pill.text.setText(f"Новая версия zapret {remote}")
        self.zap_pill.btn.setText("Обновить")
        self.zap_pill.setVisible(has)
        self.zap_dl.setVisible(has)
        self.zap_dl.setToolTip(f"Обновить zapret до {remote}" if has else "")
        QTimer.singleShot(0, self._fit_height)

    def _on_app_update(self, rel):
        self.app_pill.text.setText(f"Новая версия интерфейса {rel.version}")
        self.app_pill.btn.setText("Скачать")
        self.app_pill.show()
        self.app_dl.show()
        self.app_dl.setToolTip(f"Скачать SimpleZapretGUI {rel.version}")
        QTimer.singleShot(0, self._fit_height)

    def _update_zapret(self):
        if self.ctl.busy:
            log_busy = self.ctl.busy
            QMessageBox.information(self, APP_NAME, f"Подождите: {log_busy}")
            return
        self.zap_pill.btn.set_loading(True, "Загрузка…")
        self.ctl.install_update(self._zap_remote, finished=lambda: self.zap_pill.btn.set_loading(False))

    def _update_app(self):
        rel = self.ctl.latest_app
        if not rel:
            return
        self.app_pill.btn.set_loading(True, "Загрузка…")
        self.ctl.install_app_update(rel, lambda: self.app_pill.btn.set_loading(False))

    def _progress(self, done: int, total: int):
        self.power.set_progress(done / total if total > 0 else None)
        if total <= 0 and done <= 0:
            self.bar.hide()
            return
        self.bar.show()
        if total > 0:
            self.bar.setRange(0, total)
            self.bar.setValue(done)
        else:
            self.bar.setRange(0, 0)

    def _alt_menu(self):
        m = QMenu(self)
        m.addAction("Скачанный архив zapret (.zip)…", self._pick_zip)
        m.addAction("Распакованная папка zapret…", self._pick_folder)
        m.exec(self.alt_install.mapToGlobal(self.alt_install.rect().bottomLeft()))

    def _pick_zip(self):
        p, _ = QFileDialog.getOpenFileName(self, "Архив zapret-discord-youtube", "", "ZIP (*.zip)")
        if p:
            self.ctl.install_from_zip(p)

    def _pick_folder(self):
        p = QFileDialog.getExistingDirectory(self, "Папка с zapret-discord-youtube")
        if p:
            self.ctl.install_from_folder(p)

    # ------------------------------------------------------------ действия
    def _toggle(self):
        st = self.ctl.status
        if self.ctl.busy:
            return
        if not (st.installed or self.ctl.zap.installed()):
            self.ctl.install_update(self.ctl.latest_version)
            return
        if st.running:
            if st.source == "external":
                if QMessageBox.question(self, APP_NAME, "Обход запущен не из приложения (вручную батником). "
                                                        "Выключить его?") != QMessageBox.Yes:
                    return
                self.ctl.shutdown_everything()
                return
            self.ctl.disconnect()
        else:
            name = self.combo.current_name()
            if name:
                self.ctl.connect(name)      # режим (сеанс/служба) — из настроек

    def _strategy_changed(self, _i):
        name = self.combo.current_name()
        if not name:
            return
        self.ctl.settings.set("last_strategy", name)
        st = self.ctl.status
        if st.running and st.source in ("app", "service") and name != st.strategy:
            self.ctl.connect(name, "service" if st.source == "service" else "session")

    def _discord(self):
        if QMessageBox.question(self, "Discord", "Закрыть Discord и очистить его кэш?") != QMessageBox.Yes:
            return
        self.q_discord.set_loading(True, "Очистка…")
        self.ctl.clear_discord(lambda: self.q_discord.set_loading(False))

    # ------------------------------------------------------------ трей
    def _setup_tray(self):
        ctl = self.ctl
        self.taskbar = TaskbarProgress()
        self._arrow = icons.LOGO_OFF
        self._test_frac = None
        self.tray = QSystemTrayIcon(icons.app_icon(icons.LOGO_OFF), self)
        self.tray.setToolTip(APP_NAME)
        m = QMenu()
        self.act_show = QAction("Открыть", self, triggered=self.show_normal)
        self.act_toggle = QAction("Подключить", self, triggered=self._tray_toggle)
        self.act_full = QAction("Настройки", self, triggered=lambda: self.open_full())
        self.act_quit = QAction("Выход", self, triggered=self.quit)
        for a in (self.act_show, self.act_toggle, self.act_full):
            m.addAction(a)
        m.addSeparator()
        m.addAction(self.act_quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(lambda r: self.show_normal() if r in (
            QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)
        self.tray.show()
        ctl.status_changed.connect(self._tray_status)
        ctl.error_raised.connect(self._tray_error)
        ctl.update_available.connect(self._tray_update)
        ctl.test_progress.connect(self._test_progress)
        ctl.test_finished.connect(self._test_finished)
        ctl.builder_finished.connect(lambda: self._test_finished("Подбор стратегии завершён"))
        ctl.app_update_available.connect(self._tray_app_update)
        ctl.quit_for_update.connect(lambda: self.quit(force=True))

    def _visible(self) -> bool:
        return self.isVisible() or bool(self.full and self.full.isVisible())

    def _tray_status(self, st):
        if st.running:
            color = icons.LOGO_ON if st.source != "external" else theme.WARN
            tip = f"{APP_NAME}: обход включён — {st.strategy or 'стратегия?'}"
        else:
            color, tip = icons.LOGO_OFF, f"{APP_NAME}: обход выключен"
        if self._test_frac is not None:
            tip = f"{APP_NAME}: автотест — {round(self._test_frac * 100)}%"
        if color != self._arrow or self._test_frac is not None:
            self._arrow = color
            self._apply_icons()
        self.tray.setToolTip(tip)
        self.act_toggle.setText("Отключить" if st.running else "Подключить")

    def _apply_icons(self):
        """Цвет стрелки логотипа = состояние обхода; во время автотеста — полоска прогресса."""
        ic = icons.app_icon(self._arrow, self._test_frac)
        self.tray.setIcon(ic)
        self.setWindowIcon(icons.app_icon(self._arrow))
        if self.full:
            self.full.setWindowIcon(icons.app_icon(self._arrow))

    def _test_progress(self, done: int, total: int, name: str):
        self._test_frac = done / total if total else 0.0
        self._apply_icons()
        self.tray.setToolTip(f"{APP_NAME}: автотест {done} из {total}" + (f" — {name}" if name else ""))
        if self.full and self.full.isVisible():
            self.taskbar.set_progress(int(self.full.winId()), done, total)

    def _test_finished(self, message: str = "Автотест стратегий завершён"):
        self._test_frac = None
        self._apply_icons()
        if self.full:
            self.taskbar.clear(int(self.full.winId()))
        self.tray.showMessage(APP_NAME, message, icons.app_icon(self._arrow), 5000)

    def _tray_error(self, msg: str):
        if msg and not self._visible():
            self.tray.showMessage(APP_NAME, msg[:200], QSystemTrayIcon.Warning, 5000)

    def _tray_update(self, remote: str, local: str):
        if remote and local and not self._visible():
            self.tray.showMessage(APP_NAME, f"Доступна новая версия zapret {remote}",
                                  QSystemTrayIcon.Information, 5000)

    def _tray_app_update(self, rel):
        if not self._visible():
            self.tray.showMessage(APP_NAME, f"Доступна новая версия SimpleZapretGUI {rel.version}",
                                  icons.app_icon(self._arrow), 5000)

    def _tray_toggle(self):
        if self.ctl.status.running:
            self.ctl.disconnect()
        else:
            name = self.ctl.settings.get("last_strategy") or self.ctl.best_strategy() or "general"
            self.ctl.connect(name)

    def show_normal(self):
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------ выход
    def closeEvent(self, e):
        if self._quitting or is_session_ending():
            e.accept()                   # Windows завершает работу: отказываться нельзя
            return
        if self.ctl.settings.get("close_to_tray") and QSystemTrayIcon.isSystemTrayAvailable():
            e.ignore()
            self.hide()
            if self.full:
                self.full.hide()
            if not self.ctl.settings.get("_tray_hint_shown"):
                self.tray.showMessage(APP_NAME, "Приложение продолжает работать в трее.",
                                      icons.app_icon(self._arrow), 3000)
                self.ctl.settings.set("_tray_hint_shown", True)
            return
        e.ignore()
        self.quit()

    def quit(self, force: bool = False):
        st = self.ctl.status
        if not force and self.ctl.busy.startswith("Тест"):
            if QMessageBox.question(self, APP_NAME, "Идёт автотест. Прервать и выйти?") != QMessageBox.Yes:
                return
        if st.source == "app" and self.ctl.settings.get("stop_on_exit"):
            try:
                self.ctl.zap.stop_process(unload_driver=True)
            except Exception:
                pass
        self._quitting = True
        self.tray.hide()
        QApplication.quit()
