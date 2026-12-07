"""«Стратегии»: список всех стратегий с оценкой автотеста, автотест, конструктор и подбор — в одном разделе.

Слева — все стратегии с галочками (что тестировать) и «батарейкой» оценки. Сверху — тест всех или
отмеченных, выбор целей и кнопка подбора. Справа у открытой стратегии две вкладки: «Конструктор»
(редактор параметров winws) и «Результат автотеста» (как прошла каждая цель).
"""
from __future__ import annotations

import time

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QHeaderView, QLineEdit, QMenu,
                               QMessageBox, QProgressBar, QSpinBox, QSplitter, QStackedWidget, QToolButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QWidgetAction)

from ...core import log
from ...core.tester import TARGET_INFO, TestRunner, ensure_targets_file, resource_targets
from .. import icons, theme
from ..widgets import (FullTabs, button, hbox, icon_button, label, run_bg, search_field, set_enabled, setup_rows,
                       vbox)
from .builder import BuilderPage
from .strategies import GUIDE_2, GUIDES, StrategiesPage
from .tests import (COL_TIP, PING_HELP, RES_COLOR, RES_TEXT, RES_TIP, StrategyRows, TargetPicker,
                    edit_targets_dialog, ping_quality)

TARGET_MODES = [("standard", "Стандартные цели"), ("all", "Все ресурсы из списков"), ("selected", "Выбранные сайты")]


class _Bridge(QObject):
    progress = Signal(int, int, str)
    result = Signal(object)


class StrategiesHub(QWidget):
    def __init__(self, ctl, go_to):
        super().__init__()
        self.setObjectName("page")
        self.ctl = ctl
        self.go_to = go_to
        self.runner: TestRunner | None = None
        self.testing_name = ""
        self._baseline_result = None

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(12)
        self.running_name = ""
        guide = QToolButton()
        guide.setObjectName("linkBtn")
        guide.setText("Справка")
        guide.setIcon(icons.icon("book", theme.MUTED, size=16))
        guide.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        guide.setPopupMode(QToolButton.InstantPopup)
        guide.setCursor(Qt.PointingHandCursor)
        gm = QMenu(guide)
        for text, url, _tip in GUIDES + [GUIDE_2]:
            gm.addAction(text, lambda u=url: QDesktopServices.openUrl(QUrl(u)))
        guide.setMenu(gm)
        self.zver = label("", "faint")
        root.addLayout(hbox(label("Стратегии", "h1"), self.zver, None, guide, spacing=12))

        # --- панель: тест, цели, подбор
        self.run_all = button("Тест всех", "primary", icons.icon("play", "#06111D"))
        self.run_all.clicked.connect(lambda: self.run(None))
        self.run_sel = button("Тест отмеченных")
        self.run_sel.clicked.connect(self._run_checked)
        self.stop_b = button("Остановить", "danger", icons.icon("stop", theme.ERR))
        self.stop_b.clicked.connect(self._stop)
        self.stop_b.hide()
        self.targets = QComboBox()
        for key, text in TARGET_MODES:
            self.targets.addItem(text, key)
        self.targets.setToolTip("Что проверять у каждой стратегии:\nстандартные цели — Discord, YouTube, Google, "
                                "Cloudflare;\nвсе ресурсы — все сайты из списков обхода;\nвыбранные — сайты, "
                                "которые вы отметите сами")
        i = self.targets.findData(ctl.settings.get("test_targets_mode") or "standard")
        self.targets.setCurrentIndex(max(0, i))
        self.targets.currentIndexChanged.connect(lambda _: self._tmode_changed(self.targets.currentData()))
        self.targets_edit = icon_button("sliders", "Изменить цели")
        self.targets_edit.clicked.connect(self._edit_targets)
        self.builder_b = button("Подбор стратегии", icon=icons.icon("wand"))
        self.builder_b.setToolTip("Собрать стратегию под вашего провайдера из проверенных автотестом")
        self.builder_b.clicked.connect(self.show_builder)

        # параметры автотеста — в меню значка справа от «Подбора»
        self.baseline = QCheckBox("Сначала без обхода")
        self.baseline.setToolTip("Перед стратегиями проверить, что открывается и без zapret")
        self.timeout = QSpinBox()
        self.timeout.setRange(2, 20)
        self.timeout.setSuffix(" с")
        self.timeout.setValue(int(ctl.settings.get("test_timeout")))
        self.timeout.valueChanged.connect(lambda v: ctl.settings.set("test_timeout", v))
        self.timeout.setToolTip("Сколько ждать ответа от каждой цели")
        opts = QWidget()
        opts.setObjectName("popup")
        ol = vbox(margins=(12, 10, 12, 10), spacing=10)
        opts.setLayout(ol)
        ol.addWidget(label("Параметры автотеста", "muted"))
        ol.addWidget(self.baseline)
        ol.addLayout(hbox(label("Ожидание ответа"), None, self.timeout, spacing=12))
        om = QMenu(self)
        wa = QWidgetAction(om)
        wa.setDefaultWidget(opts)
        om.addAction(wa)
        self.opts_b = icon_button("cog", "Параметры автотеста", om)
        bar = hbox(self.run_all, self.run_sel, self.stop_b, 16, self.targets,
                   self.targets_edit, None, self.builder_b, self.opts_b, spacing=8)
        root.addLayout(bar)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(4)
        self.progress.hide()
        self.progress_text = label("", "muted")
        self.progress_text.hide()
        root.addWidget(self.progress)
        root.addWidget(self.progress_text)

        # --- основная часть: список и вкладки / подбор
        self.views = QStackedWidget()
        root.addWidget(self.views, 1)

        self.split = QSplitter(Qt.Horizontal)
        self.split.setChildrenCollapsible(False)
        left = QWidget()
        ll = vbox(margins=(0, 0, 12, 0), spacing=8)
        left.setLayout(ll)
        self.search = QLineEdit()
        search_field(self.search)
        self.search.textChanged.connect(self._filter)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Стратегия", "Оценка", "Прошло"])
        self.tree.headerItem().setToolTip(1, "Доля пройденных проверок в последнем автотесте")
        self.tree.headerItem().setToolTip(2, "Сколько проверок прошло из всех")
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(0)
        self.rows = StrategyRows(self.tree, self)
        self.tree.setItemDelegate(self.rows)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setStretchLastSection(False)
        self.tree.setColumnWidth(1, 88)
        self.tree.setColumnWidth(2, 88)
        self.tree.currentItemChanged.connect(self._current_changed)
        self.tree.itemChanged.connect(lambda *_: self._update_actions())
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        new_b = button("Новая", icon=icons.icon("plus"))
        dup_b = button("Копия", icon=icons.icon("copy"))
        self.del_b = icon_button("trash", "Удалить свою стратегию")
        ll.addWidget(self.search)
        ll.addWidget(self.tree, 1)
        ll.addLayout(hbox(new_b, dup_b, None, self.del_b, spacing=8))
        left.setMinimumWidth(360)

        # конструктор — тот же редактор, что был на странице «Стратегии»
        self.editor_page = StrategiesPage(ctl, go_to, lambda names: self.run(names))
        self.editor_page.setParent(self)
        self.editor_page.hide()
        editor = self.editor_page.split.widget(1)
        editor.layout().setContentsMargins(0, 12, 0, 0)
        new_b.clicked.connect(self.editor_page._new)
        dup_b.clicked.connect(self.editor_page._duplicate)
        self.del_b.clicked.connect(self.editor_page._delete)
        self.editor_page.opened.connect(self._opened)

        results = QWidget()
        rl = vbox(margins=(0, 12, 0, 0), spacing=8)
        results.setLayout(rl)
        self.result_info = label("", "faint")
        self.detail = QTreeWidget()
        self.detail.setHeaderLabels(["Цель", "HTTP", "TLS 1.2", "TLS 1.3"])
        for c, tip in COL_TIP.items():
            self.detail.headerItem().setToolTip(c, tip)
        self.detail.setRootIsDecorated(False)
        self.detail.setIndentation(0)
        self.detail.setSelectionMode(QAbstractItemView.NoSelection)
        setup_rows(self.detail, hover=False, select=False, row_height=32)
        self.detail.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.detail.header().setStretchLastSection(False)
        for c in (1, 2, 3):
            self.detail.header().setSectionResizeMode(c, QHeaderView.ResizeToContents)
        rl.addWidget(self.result_info)
        rl.addWidget(self.detail, 1)

        self.tabs = FullTabs()
        self.tabs.addTab(editor, "Конструктор")
        self.tabs.addTab(results, "Результат автотеста")

        right = QWidget()
        rlay = vbox(margins=(12, 0, 0, 0), spacing=0)
        right.setLayout(rlay)
        rlay.addWidget(self.tabs)
        self.split.addWidget(left)
        self.split.addWidget(right)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([420, 620])
        self.views.addWidget(self.split)

        # подбор — на месте списка, с возвратом
        bw = QWidget()
        bl = vbox(spacing=8)
        bw.setLayout(bl)
        back = button("Все стратегии", "link", icons.icon("chevron_left", theme.ACCENT, size=14))
        back.clicked.connect(self.show_list)
        self.builder = BuilderPage(ctl, self.open_strategy, lambda names: (self.show_list(), self.run(names)))
        self.builder.layout().setContentsMargins(0, 0, 0, 0)
        bl.addLayout(hbox(back, None))
        from ..widgets import ScrollPage
        bl.addWidget(ScrollPage(self.builder), 1)
        self.views.addWidget(bw)

        self.bridge = _Bridge()
        self.bridge.progress.connect(self._on_progress)
        self.bridge.result.connect(self._on_result)
        self.anim = QTimer(self)
        self.anim.setInterval(110)
        self.anim.timeout.connect(self.tree.viewport().update)
        ctl.strategies_changed.connect(self.reload)
        ctl.installed_changed.connect(lambda _: (self.reload(), self._tmode_changed(self.targets.currentData(), False)))
        ctl.status_changed.connect(self._status)
        ctl.busy_changed.connect(lambda *_: self._update_actions())
        self.reload()
        self._tmode_changed(self.targets.currentData(), False)
        self._status(ctl.status)
        if self.tree.topLevelItemCount() and not self.tree.currentItem():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    # ------------------------------------------------------------ виды
    def show_builder(self):
        self.views.setCurrentIndex(1)
        self._update_actions()

    def show_list(self):
        self.views.setCurrentIndex(0)
        self._update_actions()

    def _status(self, st):
        """Какая стратегия работает и какая версия zapret стоит — от этого зависят список и кнопки."""
        name = st.strategy if st.running else ""
        if name != self.running_name:
            self.running_name = name
            self.tree.viewport().update()
        z = self.ctl.zap
        if z.installed():
            core = "ядро zapret2" if z.engine == 2 else "ядро winws"
            self.zver.setText(f"zapret {z.version()} · {core}")
            self.zver.setToolTip("Стратегии и подбор работают с установленной версией. Сменить версию — "
                                 "в «Настройках»")
        else:
            self.zver.setText("zapret не установлен")
        self._update_actions()

    def _update_actions(self):
        """Доступность кнопок с объяснением, почему недоступна."""
        installed = self.ctl.zap.installed()
        testing = self.runner is not None
        busy = self.ctl.busy if not testing else ""
        why = ("zapret не установлен — установите его в «Настройках»" if not installed
               else "идёт автотест" if testing else f"подождите: {busy}" if busy else "")
        if not testing:
            set_enabled(self.run_all, not why, why)
            set_enabled(self.run_sel, not why and bool(self._checked_names()),
                        why or "отметьте галочками стратегии для теста")
        else:
            set_enabled(self.run_sel, False, why)
        in_builder = self.views.currentIndex() == 1
        set_enabled(self.builder_b, not why and not in_builder, why or "подбор уже открыт")
        set_enabled(self.opts_b, not testing, "идёт автотест")
        set_enabled(self.targets, not testing, "идёт автотест")
        set_enabled(self.targets_edit, not testing, "идёт автотест")

    def open_strategy(self, name: str):
        self.show_list()
        self.reload()
        self._select(name)
        self.tabs.setCurrentIndex(0)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        o = Qt.Vertical if self.width() < 820 else Qt.Horizontal
        if self.split.orientation() != o:
            self.split.setOrientation(o)

    # ------------------------------------------------------------ цели
    def _tmode_changed(self, mode: str, save: bool = True):
        if save:
            self.ctl.settings.set("test_targets_mode", mode)
        self.targets_edit.setVisible(mode in ("standard", "selected"))
        self.targets_edit.setToolTip("Изменить стандартные цели" if mode == "standard" else "Выбрать сайты")
        self.targets_edit.setIcon(icons.icon("sliders" if mode == "standard" else "list", theme.MUTED, theme.TEXT, 16))

    def _targets(self):
        mode = self.targets.currentData()
        if mode == "standard":
            if not self.ctl.zap.installed():
                return []
            ensure_targets_file(self.ctl.zap.utils_dir)
            from ...core.tester import load_targets
            return load_targets()
        if not self.ctl.zap.lists_dir.exists():
            return []
        if mode == "all":
            return resource_targets(self.ctl.list_manager().domains_for_test())
        return resource_targets(self.ctl.settings.get("test_targets_selected") or [])

    def _edit_targets(self):
        if self.targets.currentData() == "selected":
            domains = self.ctl.list_manager().domains_for_test()
            d = TargetPicker(self, [x.lstrip("^") for x in domains],
                             self.ctl.settings.get("test_targets_selected") or [])
            if d.exec():
                self.ctl.settings.set("test_targets_selected", d.selected())
        else:
            edit_targets_dialog(self, self.ctl)
        self._tmode_changed(self.targets.currentData(), False)

    # ------------------------------------------------------------ список
    def reload(self):
        checked = self._checked_names()
        cur = self.tree.currentItem().text(0) if self.tree.currentItem() else self.editor_page.current
        self.tree.blockSignals(True)
        self.tree.clear()
        ver = self.ctl.zap.version()
        for it in self.ctl.sorted_strategies():
            r = self.ctl.results.get(it["name"])
            row = QTreeWidgetItem([it["name"] + ("  ⚠" if it["error"] else ""), "",
                                   f"{r['ok']} / {r['total']}" if r and r.get("total") else "—"])
            row.setData(0, Qt.UserRole, it["name"])
            row.setFlags(row.flags() | Qt.ItemIsUserCheckable)
            row.setCheckState(0, Qt.Checked if it["name"] in checked else Qt.Unchecked)
            row.setData(1, Qt.UserRole, it["score"])
            stale = bool(r and r.get("zapret_version") != ver)
            row.setData(1, Qt.UserRole + 1, stale)
            if r:
                tip = (f"Прошло {r['ok']} проверок из {r['total']} · тест "
                       f"{time.strftime('%d.%m %H:%M', time.localtime(r['time']))}")
                if stale:
                    tip += f" на прошлой версии zapret ({r.get('zapret_version')}) — стоит перепроверить"
            else:
                tip = "Ещё не проверялась"
            if it["error"]:
                row.setToolTip(0, it["error"])
                row.setForeground(0, QColor(theme.MUTED))
            row.setToolTip(1, tip)
            row.setToolTip(2, tip)
            row.setForeground(2, QColor(theme.MUTED))
            row.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
            self.tree.addTopLevelItem(row)
            if it["name"] == cur:
                self.tree.setCurrentItem(row)
        self.tree.blockSignals(False)
        self._filter(self.search.text())
        self._details()
        if hasattr(self, "opts_b"):
            self._update_actions()

    def _name(self, item) -> str:
        return item.data(0, Qt.UserRole) if item is not None else ""

    def _checked_names(self) -> set:
        return {self._name(self.tree.topLevelItem(i)) for i in range(self.tree.topLevelItemCount())
                if self.tree.topLevelItem(i).checkState(0) == Qt.Checked}

    def _filter(self, text: str):
        t = text.lower().strip()
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            it.setHidden(bool(t) and t not in self._name(it).lower())

    def _select(self, name: str):
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if self._name(it) == name:
                self.tree.setCurrentItem(it)
                break
        else:
            self.tree.setCurrentItem(None)
        self.tree.blockSignals(False)
        self._details()

    def _current_changed(self, cur, _prev):
        name = self._name(cur)
        if not name:
            return
        if name != self.editor_page.current:
            self.editor_page._select_name(name)
            if self.editor_page.current != name:        # несохранённые изменения — пользователь отказался
                self._select(self.editor_page.current or "")
                return
        self._details()

    def _opened(self, name: str, user: bool):
        set_enabled(self.del_b, user and bool(name),
                    "стратегия ещё не сохранена" if not name else
                    "встроенную стратегию удалить нельзя — она приходит с zapret")
        if name:
            self._select(name)
        else:
            self._select("")
            self.tabs.setCurrentIndex(0)

    def _menu(self, pos):
        it = self.tree.itemAt(pos)
        if not it:
            return
        name = self._name(it)
        m = QMenu(self)
        if name == self.running_name:
            m.addAction("Остановить", self.ctl.disconnect)
        else:
            m.addAction("Запустить", lambda: self.ctl.connect(name))
        m.addAction("Протестировать", lambda: self.run([name]))
        m.addAction("Сделать копию", self.editor_page._duplicate)
        if self.editor_page.current_user and self.editor_page.current == name:
            m.addAction("Удалить", self.editor_page._delete)
        m.exec(self.tree.mapToGlobal(pos))

    # ------------------------------------------------------------ результат автотеста
    def _details(self):
        self.detail.clear()
        name = self._name(self.tree.currentItem())
        r = self.ctl.results.get(name) if name and name != TestRunner.BASELINE else (
            self._baseline_result if name == TestRunner.BASELINE else None)
        if not r or not r.get("details"):
            self.result_info.setText("Эта стратегия ещё не проверялась. Отметьте её и нажмите «Тест отмеченных»."
                                     if name else "")
            return
        self.result_info.setText(f"{r['ok']} из {r['total']} проверок · "
                                 f"{time.strftime('%d.%m %H:%M', time.localtime(r['time']))}"
                                 + (f" · zapret {r.get('zapret_version')}" if r.get("zapret_version") else ""))
        for d in r.get("details", []):
            info = TARGET_INFO.get(d["name"], "")
            name_tip = (info + "\n" if info else "") + d.get("url", "").replace("PING:", "ping ")
            if "ping" in d:
                col, q = ping_quality(d["ping"])
                row = QTreeWidgetItem([d["name"], f"пинг {d['ping']}", "", ""])
                row.setForeground(1, QColor(col))
                row.setToolTip(1, f"{q}\n\n{PING_HELP}")
            else:
                t = d.get("tests", {})
                vals = [t.get("HTTP", ""), t.get("TLS1.2", ""), t.get("TLS1.3", "")]
                row = QTreeWidgetItem([d["name"]] + [RES_TEXT.get(v, v) for v in vals])
                for c, v in enumerate(vals, 1):
                    row.setForeground(c, QColor(RES_COLOR.get(v, theme.ERR)))
                    row.setToolTip(c, f"{COL_TIP[c].split(' — ')[0]}: {RES_TIP.get(v, v)}")
            row.setToolTip(0, name_tip)
            self.detail.addTopLevelItem(row)

    # ------------------------------------------------------------ запуск
    def _run_checked(self):
        names = sorted(self._checked_names())
        if not names:
            QMessageBox.information(self, "Автотест", "Отметьте галочками стратегии для теста.")
            return
        self.run(names)

    def run(self, names):
        if self.runner:
            return
        if not self.ctl.zap.installed():
            self.ctl.push_error("zapret не установлен")
            return
        if self.ctl.busy:
            log.warn(f"Подождите: {self.ctl.busy}")
            return
        targets = self._targets()
        if not targets:
            QMessageBox.information(self, "Автотест", "Не выбрано ни одной цели для проверки.")
            return
        if names is None:
            names = [s.name for s in self.ctl.zap.strategies() if not s.error]
        self.show_list()
        self.runner = TestRunner(self.ctl.zap, names, timeout=self.timeout.value(),
                                 parallel=max(16, int(self.ctl.settings.get("test_parallel"))),
                                 baseline=self.baseline.isChecked(), targets=targets,
                                 on_progress=lambda i, n, s: self.bridge.progress.emit(i, n, s),
                                 on_result=lambda r: self.bridge.result.emit(r))
        self.ctl.testing = True
        self.ctl.set_busy_external(f"Тест стратегий (0/{len(names)})")
        self.run_all.set_loading(True, "Идёт тест…")
        self._update_actions()
        self.stop_b.show()
        total = len(names) + (1 if self.baseline.isChecked() else 0)
        self.progress.setRange(0, total)
        self.progress.setValue(0)
        self.progress.show()
        self.progress_text.show()
        self.anim.start()
        self.ctl.test_progress.emit(0, total, "")
        started = time.time()
        runner = self.runner

        def done(results):
            self._finish()
            if runner.dns_borrowed:
                log.warn("Ваш DNS не отдаёт адрес " + ", ".join(runner.dns_borrowed) + " — проверено через адрес "
                         "серверов Google. Браузер может не открывать эти сайты независимо от стратегии; помогает "
                         "DNS-over-HTTPS (Параметры Windows → Сеть и Интернет → DNS-сервер → 1.1.1.1 с шифрованием)")
            ok = [r for r in results if r.name != TestRunner.BASELINE and not r.error]
            if ok:
                best = max(ok, key=lambda r: r.score)
                log.ok(f"Тест завершён за {int(time.time() - started)} с. Лучшая: {best.name} "
                       f"({round(best.score * 100)}%)")
            else:
                log.warn("Тест завершён без результатов")

        def fail(msg):
            self._finish()
            self.ctl.push_error(f"Ошибка автотеста: {msg}")

        run_bg(self.runner.run, done, fail)

    def _finish(self):
        self.runner = None
        self.testing_name = ""
        self.ctl.testing = False
        self.anim.stop()
        self.ctl.set_busy_external("")
        self.run_all.set_loading(False)
        self._update_actions()
        self.stop_b.set_loading(False)
        self.stop_b.hide()
        self.progress.hide()
        self.progress_text.hide()
        self.progress_text.setText("")
        self.ctl.refresh_status()
        self.reload()
        self.ctl.test_finished.emit()
        self.ctl.strategies_changed.emit()

    def _stop(self):
        if self.runner:
            self.runner.cancel.set()
            self.stop_b.set_loading(True, "Останавливаю…")
            self.progress_text.setText("Останавливаю после текущей стратегии…")

    def _on_progress(self, i: int, n: int, name: str):
        self.progress.setValue(i)
        self.testing_name = name
        self.tree.viewport().update()
        if name:
            self.progress_text.setText(f"Проверяется «{name}» — {i + 1} из {n}")
            self.ctl.set_busy_external(f"Тест стратегий ({i + 1}/{n})")
        self.ctl.test_progress.emit(i, n, name)
        for k in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(k)
            if self._name(it) == name:
                self.tree.scrollToItem(it)
                break

    def _on_result(self, r):
        if r.error:
            log.warn(f"{r.name}: {r.error}")
        if r.name == TestRunner.BASELINE:
            self._baseline_result = {"details": r.details, "ok": r.ok, "total": r.total, "time": time.time()}
            log.info(f"Без обхода доступно {r.ok} из {r.total} проверок")
            return
        if not r.error:
            self.ctl.save_result(r)
            log.info(f"{r.name}: {round(r.score * 100)}% ({r.ok}/{r.total})")
        else:
            self.ctl.results.put(r.name, 0, 0, 0, self.ctl.zap.version(), [])
            self.ctl.strategies_changed.emit()
