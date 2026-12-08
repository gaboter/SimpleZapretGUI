"""Настройки приложения, управление копией zapret и журнал."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (QComboBox, QFileDialog, QLabel, QMenu, QMessageBox, QPlainTextEdit, QScrollArea,
                               QVBoxLayout, QWidget)

from ...core import log, system, updater, winutil
from ...core.zapret import version_tuple
from ...core.paths import APP_REPO_URL, APP_VERSION, DATA_ROOT, LOG_DIR, RELEASES_PAGE, ZAPRET_DIR
from .. import icons, theme
from ..widgets import Dot, Switch, button, card, hbox, icon_button, label, set_enabled, vbox

LEVEL_COLOR = {"info": theme.MUTED, "ok": theme.OK, "warn": theme.WARN, "error": theme.ERR,
               "busy": theme.ACCENT}


def _vkey(v: str) -> tuple:
    try:
        return tuple(version_tuple(v))
    except Exception:  # noqa: BLE001
        return (0,)


def set_enabled_action(a, on: bool, reason: str = "") -> None:
    a.setEnabled(on)
    a.setToolTip("" if on else f"Недоступно: {reason}")


class SettingsPage(QWidget):
    def __init__(self, ctl, embedded: bool = False):
        """embedded — часть общей страницы «Настройки»: без своей прокрутки и заголовка."""
        super().__init__()
        self.setObjectName("page")
        self.ctl = ctl
        if embedded:
            root = QVBoxLayout(self)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(12)
        else:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            inner = QWidget()
            inner.setObjectName("page")
            scroll.setWidget(inner)
            outer.addWidget(scroll)
            self.search_root, self.search_scroll = inner, scroll      # для поиска (Ctrl+F)
            root = QVBoxLayout(inner)
            root.setContentsMargins(24, 20, 24, 20)
            root.setSpacing(12)
            root.addWidget(label("Настройки", "h1"))

        self._versions: list[str] = []
        self._saved: dict = {}
        self._found = ""
        root.addWidget(self._zapret_card())
        root.addWidget(self._app_card())

        c = card()
        l = vbox(margins=(16, 12, 16, 12), spacing=12)
        c.setLayout(l)
        s = ctl.settings

        def row(title: str, hint: str, key: str | None, on_change=None, value=None):
            sw = Switch(bool(s.get(key)) if key else bool(value))

            def changed(v):
                if key:
                    s.set(key, v)
                if on_change:
                    on_change(v)

            sw.toggled.connect(changed)
            row_l = hbox(spacing=16)
            row_l.addLayout(vbox(label(title), label(hint, "faint", wrap=True), spacing=2), 1)
            row_l.addWidget(sw, 0, Qt.AlignVCenter)
            l.addLayout(row_l)
            return sw

        self.autostart = row("Запускать вместе с Windows", "Приложение стартует свёрнутым в трей "
                             "(через Планировщик заданий, без запроса UAC).", "start_with_windows",
                             self._autostart)
        self.svc_mode = row("Запускать обход как службу Windows",
                            "Обход включается вместе с Windows и работает, даже если приложение закрыто. "
                            "Выключено — обход работает, пока открыто приложение.", None,
                            lambda v: ctl.set_mode("service" if v else "session"),
                            s.get("mode") == "service")
        row("Подключаться при запуске", "Сразу включать последнюю выбранную стратегию.",
            "auto_connect_on_start")
        row("Проверять обновления при запуске", "И SimpleZapretGUI, и zapret — в фоне, без браузера. "
            "Новая версия появится в главном окне.", "check_updates_on_start")
        row("Закрывать в трей", "Крестик сворачивает окно в область уведомлений.", "close_to_tray")
        row("Останавливать обход при выходе", "Если обход запущен не как служба Windows. Служба работает всегда.",
            "stop_on_exit")
        row("Перезапускать обход после изменений", "При правке списков, Game Filter, IPSet и фейков.",
            "auto_restart_on_change")
        root.addWidget(c)

        # --- сеть: TCP timestamps
        cn = card()
        ln = vbox(margins=(16, 12, 16, 12), spacing=12)
        cn.setLayout(ln)
        ln.addWidget(label("Сеть", "h2"))
        self.ts_dot = Dot()
        self.ts_state = label("Определяю состояние…", "faint", wrap=True)
        self.ts_switch = Switch(False)
        set_enabled(self.ts_switch, False, "определяю текущее состояние")
        self.ts_switch.toggled.connect(self._ts_toggled)
        ts_row = hbox(spacing=16)
        ts_row.addLayout(vbox(label("TCP timestamps (RFC 1323)"),
                              label("Метки времени в TCP-пакетах. Нужны части стратегий zapret "
                                    "(с параметром --dpi-desync-fooling=ts).", "faint", wrap=True),
                              self._ts_status_row(), spacing=2), 1)
        ts_row.addWidget(self.ts_switch, 0, Qt.AlignVCenter)
        ln.addLayout(ts_row)
        self.ts_auto = Switch(bool(s.get("tcp_ts_auto")))
        self.ts_auto.toggled.connect(ctl.set_tcp_ts_auto)
        auto_row = hbox(spacing=16)
        auto_row.addLayout(vbox(label("Включать TCP timestamps при запуске обхода"),
                                label("Как это делает service.bat. Выключите, если хотите сами управлять "
                                      "timestamps переключателем выше.", "faint", wrap=True), spacing=2), 1)
        auto_row.addWidget(self.ts_auto, 0, Qt.AlignVCenter)
        ln.addLayout(auto_row)
        root.addWidget(cn)

        if not embedded:
            root.addStretch(1)

        ctl.status_changed.connect(self._render)
        self.autostart.blockSignals(True)
        self.autostart.setChecked(system.autostart_enabled() or bool(s.get("start_with_windows")))
        self.autostart.blockSignals(False)

    # ------------------------------------------------------------ версии
    def _zapret_card(self) -> QWidget:
        c = card()
        l = vbox(margins=(16, 12, 16, 12), spacing=10)
        c.setLayout(l)
        l.addWidget(label("Версия zapret", "h2"))
        self.zinfo = label("", "muted", wrap=True)
        l.addWidget(self.zinfo)
        self.ver_combo = QComboBox()
        self.ver_combo.setMinimumWidth(240)
        self.ver_combo.setToolTip("1.x — ядро winws, 2.x — ядро zapret2 (winws2 и Lua). Стратегии у них разные")
        self.ver_combo.currentIndexChanged.connect(self._ver_changed)
        self.ver_btn = button("Проверить обновления", icon=icons.icon("refresh"))
        self.ver_btn.clicked.connect(self._ver_action)
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        self.act_reinst = menu.addAction("Переустановить эту версию", self._reinstall)
        menu.addAction("Установить из архива…", self._zip)
        menu.addAction("Импорт папки…", self._folder)
        menu.addSeparator()
        menu.addAction("Открыть папку zapret", lambda: winutil.open_path(str(ZAPRET_DIR)))
        self.more_b = icon_button("more", "Другие действия", menu)
        l.addLayout(hbox(self.ver_combo, self.ver_btn, self.more_b, None, spacing=8))
        l.addWidget(label("Ваши списки, стратегии, Game Filter, IPSet, фейки и режим работы переносятся "
                          "в любую версию", "faint", wrap=True))
        self.ctl.update_available.connect(self._update_found)
        self.ctl.installed_changed.connect(lambda _on: self._load_versions())
        self._fill_versions()
        self._load_versions()
        self._render()
        return c

    def _app_card(self) -> QWidget:
        c = card()
        l = vbox(margins=(16, 12, 16, 12), spacing=10)
        c.setLayout(l)
        mark = QLabel()
        mark.setPixmap(icons.logo_pixmap(40))
        mark.setFixedSize(40, 40)
        head = vbox(label("Версия SimpleZapretGUI", "h2"),
                    label(f"Установлена {APP_VERSION} · данные в {DATA_ROOT}", "muted", wrap=True), spacing=2)
        l.addLayout(hbox(mark, head, spacing=12))
        self.app_upd = button("Проверить обновления", icon=icons.icon("refresh"))
        self.app_upd.clicked.connect(self._check_app_update)
        app_gh = button("SimpleZapretGUI на GitHub", "link", icons.icon("external", theme.ACCENT, size=14),
                        APP_REPO_URL)
        app_gh.clicked.connect(lambda: winutil.open_path(APP_REPO_URL))
        gh = button("Релизы zapret", "link", icons.icon("external", theme.ACCENT, size=14))
        gh.clicked.connect(lambda: winutil.open_path(RELEASES_PAGE))
        logs = button("Папка журналов", "link", icons.icon("folder", theme.ACCENT, size=14))
        logs.clicked.connect(lambda: winutil.open_path(str(LOG_DIR)))
        l.addLayout(hbox(self.app_upd, None, app_gh, gh, logs, spacing=4))
        return c

    def _load_versions(self):
        def done(offered, saved):
            self._versions, self._saved = list(offered), dict(saved)
            self._fill_versions()
        self.ctl.zapret_versions(done)

    def _fill_versions(self, select: str = ""):
        """Список версий: предлагаемые (последняя 2.x и 1.x), сохранённые копии и установленная."""
        cur = self.ctl.zap.version() if self.ctl.zap.installed() else ""
        keep = select or (self.ver_combo.currentData() if self.ver_combo.count() else "") or cur
        names = list(dict.fromkeys([*(self._versions or updater.KNOWN_VERSIONS), *self._saved,
                                    *([cur] if cur else []), *([select] if select else [])]))
        names.sort(key=_vkey, reverse=True)
        self.ver_combo.blockSignals(True)
        self.ver_combo.clear()
        for v in names:
            note = ("установлена" if v == cur else "новая" if v == self._found
                    else "сохранена, без загрузки" if v in self._saved else "")
            self.ver_combo.addItem(f"{v}  ·  {note}" if note else v, v)
        i = self.ver_combo.findData(keep)
        if i < 0:
            i = self.ver_combo.findData(cur)
        self.ver_combo.setCurrentIndex(max(i, 0))
        self.ver_combo.blockSignals(False)
        self._ver_changed()

    def _ver_changed(self, *_):
        installed = self.ctl.zap.installed()
        set_enabled_action(self.act_reinst, installed, "zapret ещё не установлен")
        if self.ver_btn.loading():
            return
        v = self.ver_combo.currentData() or ""
        cur = self.ctl.zap.version() if installed else ""
        if v and v != cur:
            self.ver_btn.setText("Установить")
            self.ver_btn.setObjectName("primary")
            self.ver_btn.set_base_icon(icons.icon("download", "#06111D"))
        else:
            self.ver_btn.setText("Проверить обновления")
            self.ver_btn.setObjectName("")
            self.ver_btn.set_base_icon(icons.icon("refresh"))
        self.ver_btn.style().unpolish(self.ver_btn)
        self.ver_btn.style().polish(self.ver_btn)

    def _update_found(self, remote: str, local: str):
        if remote:
            self._found = remote
            self._fill_versions(select=remote)

    def _ver_action(self):
        v = self.ver_combo.currentData() or ""
        cur = self.ctl.zap.version() if self.ctl.zap.installed() else ""
        if not v or v == cur:
            self._check_updates()
            return
        keep = True
        if cur:
            box = QMessageBox(self)
            box.setWindowTitle(f"Установка zapret {v}")
            text = f"Сейчас установлена версия {cur}. Что с ней сделать?"
            if _vkey(v)[:1] != _vkey(cur)[:1]:
                text += ("\n\nУ 1.x и 2.x разные стратегии: встроенные заменятся стратегиями новой версии, "
                         "свои стратегии от другой версии останутся, но будут помечены как несовместимые.")
            box.setText(text)
            box.setInformativeText("Оставленную версию можно вернуть из этого списка без загрузки.")
            keep_b = box.addButton("Оставить", QMessageBox.AcceptRole)
            del_b = box.addButton("Удалить", QMessageBox.DestructiveRole)
            box.addButton("Отмена", QMessageBox.RejectRole)
            box.setDefaultButton(keep_b)
            box.exec()
            if box.clickedButton() not in (keep_b, del_b):
                return
            keep = box.clickedButton() is keep_b
        self.ctl.install_update(v, finished=self._busy("Установка…"), keep_old=keep)

    # ------------------------------------------------------------ TCP timestamps
    def _ts_status_row(self):
        row = hbox(self.ts_dot, self.ts_state, spacing=6)
        row.setStretch(1, 1)
        return row

    def showEvent(self, e):
        super().showEvent(e)
        self.svc_mode.blockSignals(True)            # режим мог смениться на вкладке «Сервис»
        self.svc_mode.setChecked(self.ctl.settings.get("mode") == "service")
        self.svc_mode.blockSignals(False)
        self._ts_refresh()

    def _ts_refresh(self):
        if getattr(self, "_ts_busy", False):
            return
        self._ts_busy = True
        set_enabled(self.ts_switch, False, "определяю текущее состояние")
        self.ts_dot.set_busy(True)
        self.ts_state.setText("Определяю состояние…")
        self.ctl.tcp_ts_state(self._ts_show)

    def _ts_show(self, state):
        self._ts_busy = False
        self.ts_switch.blockSignals(True)
        self.ts_switch.setChecked(bool(state))
        self.ts_switch.blockSignals(False)
        set_enabled(self.ts_switch, True)
        if state is True:
            self.ts_dot.set_color(theme.OK)
            self.ts_state.setText("Сейчас: включены")
        elif state is False:
            self.ts_dot.set_color(theme.FAINT)
            self.ts_state.setText("Сейчас: выключены")
        else:
            self.ts_dot.set_color(theme.WARN)
            self.ts_state.setText("Не удалось определить состояние — подробности в журнале")

    def _ts_toggled(self, on: bool):
        self._ts_busy = True
        set_enabled(self.ts_switch, False, "применяю изменение")
        self.ts_dot.set_busy(True)
        self.ts_state.setText("Включаю…" if on else "Выключаю…")
        self.ctl.set_tcp_ts(on, self._ts_show)

    def _render(self, st=None):
        z = self.ctl.zap
        ver = z.version() if z.installed() else ""
        if ver:
            line = "ядро zapret2" if z.engine == 2 else "ядро winws"
            self.zinfo.setText(f"Установлена {ver} ({line}) · {ZAPRET_DIR}")
        else:
            self.zinfo.setText("zapret не установлен — выберите версию и нажмите «Установить»")
        if ver and self.ver_combo.findData(ver) < 0:
            self._fill_versions()

    def _autostart(self, on: bool):
        ok = system.set_autostart(on)
        if on and not ok:
            self.ctl.push_error("Не удалось создать задачу автозапуска")
        else:
            log.ok("Автозапуск " + ("включён" if on else "выключен"))

    def _check_app_update(self):
        self.app_upd.set_loading(True, "Проверка…")
        self.ctl.check_app_update(silent=False, finished=lambda: self.app_upd.set_loading(False))

    def _check_updates(self):
        self.ver_btn.set_loading(True, "Проверка…")

        def finished():
            self.ver_btn.set_loading(False)
            self._ver_changed()
        self.ctl.check_updates(silent=False, finished=finished)

    def _busy(self, text: str):
        """Заблокировать выбор версии на время установки; возвращает функцию «готово»."""
        self.ver_btn.set_loading(True, text)
        set_enabled(self.ver_combo, False, "идёт установка")
        set_enabled(self.more_b, False, "идёт установка")

        def finished():
            self.ver_btn.set_loading(False)
            set_enabled(self.ver_combo, True)
            set_enabled(self.more_b, True)
            self._load_versions()
        return finished

    def _reinstall(self):
        cur = self.ctl.zap.version() or ""
        if QMessageBox.question(self, "Переустановка", f"Скачать и переустановить zapret {cur}? "
                                "Настройки будут сохранены.") == QMessageBox.Yes:
            self.ctl.install_update(cur, finished=self._busy("Установка…"))

    def _zip(self):
        p, _ = QFileDialog.getOpenFileName(self, "Архив zapret-discord-youtube", "", "ZIP (*.zip)")
        if p:
            self.ctl.install_from_zip(p, self._busy("Установка…"))

    def _folder(self):
        p = QFileDialog.getExistingDirectory(self, "Папка с zapret-discord-youtube")
        if p:
            self.ctl.install_from_folder(p, self._busy("Импорт…"))


class LogPage(QWidget):
    def __init__(self, ctl):
        super().__init__()
        self.setObjectName("page")
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(10)
        clear = button("Очистить", "link")
        root.addLayout(hbox(label("Журнал", "h1"), None, clear))
        self.view = QPlainTextEdit()
        self.view.setObjectName("code")
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(3000)
        root.addWidget(self.view, 1)
        clear.clicked.connect(self.view.clear)
        for e in log.history():
            self.add(e)
        ctl.log_entry.connect(self.add)

    def add(self, e):
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(LEVEL_COLOR.get(e.level, theme.MUTED)))
        cur = self.view.textCursor()
        cur.movePosition(QTextCursor.End)
        cur.insertText(f"{time.strftime('%H:%M:%S', time.localtime(e.ts))}  {e.text}\n", fmt)
        self.view.setTextCursor(cur)
        self.view.ensureCursorVisible()
