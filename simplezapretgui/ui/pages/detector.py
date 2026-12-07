"""Детектор блокировок: адреса → тип блокировки, есть ли сайт в списках, открывается ли он с обходом.

Три шага в одном месте:
  1. «Проверить» — как провайдер ограничивает каждый адрес (DNS, IP, SNI, обрыв, замедление);
     сразу видно, есть ли сайт в списках обхода (какой записью) или в исключениях;
  2. «Проверить с обходом» — для тех, что zapret в теории обходит: запускается выбранная стратегия
     и сайты проверяются уже через неё. Отсутствующие в списках домены на время проверки
     дописываются в пользовательский список и потом убираются;
  3. «Добавить в список» — то, что обходится, одной кнопкой попадает в «Сайты для обхода».
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHeaderView, QPlainTextEdit, QProgressBar,
                               QTableView, QVBoxLayout, QWidget)

from ...core import log
from ...core.detector import Detection, detect_many, parse_queries, verify_bypass
from .. import icons, theme
from ..widgets import button, hbox, label, run_bg, set_enabled, setup_rows
from .tests import RES_TEXT

# тип блокировки → (короткая подпись для таблицы, цвет)
KIND_LABEL = {
    "none":     ("Не заблокирован", theme.OK),
    "dns":      ("Подмена DNS", theme.WARN),
    "dns_fail": ("DNS не отвечает", theme.WARN),
    "ip":       ("Блокировка по IP", theme.ERR),
    "ip_ok":    ("IP доступен", theme.OK),
    "sni":      ("Блокировка по имени (SNI)", theme.ACCENT),
    "cut":      ("Обрыв загрузки (DPI)", theme.ACCENT),
    "throttle": ("Замедление (ТСПУ)", theme.ACCENT),
    "http":     ("Подмена HTTP", theme.ACCENT),
    "tls_err":  ("Ошибка TLS", theme.WARN),
    "unknown":  ("Не определено", theme.FAINT),
    "":         ("Проверяю…", theme.MUTED),
}
TEST_NAME = {"HTTP": "HTTP", "TLS1.2": "TLS 1.2", "TLS1.3": "TLS 1.3"}


def _tests_text(tests) -> str:
    if isinstance(tests, str):
        return tests
    return "\n".join(f"{TEST_NAME.get(k, k)}: {RES_TEXT.get(v, v)}" for k, v in tests.items())


class DetModel(QAbstractTableModel):
    HEAD = ["Адрес", "Блокировка", "В списках", "С обходом", "Пояснение"]
    HEAD_TIP = [None, "Как провайдер ограничивает адрес (без обхода)",
                "Есть ли сайт в списках обхода — и какой записью, или в исключениях",
                "Открывается ли сайт через стратегию zapret — после «Проверить с обходом»", None]

    def __init__(self):
        super().__init__()
        self.rows: list[Detection] = []

    def set_rows(self, rows: list[Detection]):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def refresh(self):
        if self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, 4))

    def update_one(self, d: Detection):
        for i, r in enumerate(self.rows):
            if r.query == d.query:
                d.listed, d.hits = r.listed, r.hits          # списки уже проверены при старте
                self.rows[i] = d
                self.dataChanged.emit(self.index(i, 0), self.index(i, 4))
                return

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 5

    def headerData(self, s, o, role=Qt.DisplayRole):
        if o == Qt.Horizontal and role == Qt.DisplayRole:
            return self.HEAD[s]
        if o == Qt.Horizontal and role == Qt.ToolTipRole:
            return self.HEAD_TIP[s]
        return None

    @staticmethod
    def pending(d: Detection) -> bool:
        return not d.detail and d.kind == "unknown"

    def _bypass_cell(self, d: Detection) -> tuple[str, str]:
        if d.verify == "busy":
            return "проверяю…", theme.ACCENT
        if d.verify == "ok":
            return "открывается", theme.OK
        if d.verify == "fail":
            return "не открывается", theme.ERR
        if d.verify == "skip":
            return "не применяется", theme.MUTED
        if self.pending(d):
            return "…", theme.MUTED
        if d.kind == "dns":
            return "нужен DoH, не zapret", theme.WARN
        if d.bypassable:
            return "можно проверить", theme.FAINT
        if d.kind == "ip":
            return "не поможет", theme.MUTED
        return "—", theme.FAINT

    def _lists_cell(self, d: Detection) -> tuple[str, str]:
        if d.is_ip:
            return "—", theme.FAINT
        incl = [v for _t, v, ex in d.hits if not ex]
        excl = [v for _t, v, ex in d.hits if ex]
        if excl:
            return f"исключение {excl[0]}", theme.WARN
        if incl:
            return incl[0], theme.OK
        return "нет", theme.MUTED

    def data(self, idx, role=Qt.DisplayRole):
        if not idx.isValid():
            return None
        d = self.rows[idx.row()]
        c = idx.column()
        pending = self.pending(d)
        label_txt, color = KIND_LABEL.get("" if pending else d.kind, KIND_LABEL["unknown"])
        if d.kind == "dns" and d.dns == "fail":
            label_txt = "DNS не отдаёт адрес"            # не «подмена»: адрес просто не приходит
        if role == Qt.DisplayRole:
            if c == 0:
                return d.host or d.query
            if c == 1:
                # проблема DNS идёт вторым слоем: «Замедление (ТСПУ) + DNS»
                return label_txt + (" + DNS" if d.dns != "ok" and d.kind not in ("dns", "dns_fail") else "")
            if c == 2:
                return self._lists_cell(d)[0]
            if c == 3:
                return self._bypass_cell(d)[0]
            if c == 4:
                return d.detail
        if role == Qt.ForegroundRole:
            if c == 1:
                return QColor(color)
            if c == 2:
                return QColor(self._lists_cell(d)[1])
            if c == 3:
                return QColor(self._bypass_cell(d)[1])
            if c == 4:
                return QColor(theme.MUTED)
        if role == Qt.ToolTipRole:
            if c == 2:
                if d.is_ip:
                    return "Списки доменов к IP-адресам не относятся. IP обходится через IPSet."
                if not d.hits:
                    return "Сайта нет в списках — стратегии его не трогают. Добавьте его в «Сайты для обхода»."
                lines = [f"{'Исключение' if ex else 'Обход'} · {t}: {v}" for t, v, ex in d.hits]
                if any(ex for _t, _v, ex in d.hits):
                    lines.append("\nИсключения сильнее списков обхода: сайт идёт напрямую.")
                return "\n".join(lines)
            if c == 3:
                if d.verify_note:
                    return d.verify_note
                if d.bypassable and not d.verify:
                    return "Нажмите «Проверить с обходом», чтобы проверить через выбранную стратегию"
                return None
            tip = list(d.extra)
            return "\n\n".join(tip) if tip else None
        return None


class _Bridge(QObject):
    one = Signal(object)
    done = Signal(object)
    verified = Signal(object)


class DetectorPage(QWidget):
    def __init__(self, ctl):
        super().__init__()
        self.setObjectName("page")
        self.ctl = ctl
        self.busy = False
        self.verifying = False
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(12)
        root.addWidget(label("Детектор блокировок", "h1"))
        root.addWidget(label(
            "Домены, IP или ссылки — по одному в строке. Детектор покажет, как провайдер ограничивает каждый адрес, "
            "есть ли он в списках обхода и открывается ли через стратегию zapret.", "muted", wrap=True))

        self.warn = label("Обход сейчас включён — сайты могут открываться благодаря ему, и блокировка не будет "
                          "видна. Для точной проверки выключите обход на главной.", wrap=True)
        self.warn.setStyleSheet(f"color:{theme.WARN};")
        root.addWidget(self.warn)

        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText("Например:\ndiscord.com\nrutracker.org\n2.2.2.2")
        self.edit.setMaximumHeight(96)
        root.addWidget(self.edit)

        self.check_b = button("Проверить", "primary", icons.icon("search", "#06111D"))
        self.check_b.clicked.connect(self.start)
        self.stop_b = button("Остановить", "danger", icons.icon("stop", theme.ERR))
        self.stop_b.clicked.connect(self._stop)
        self.stop_b.hide()
        self.strategy = QComboBox()
        self.strategy.setMinimumWidth(200)
        self.strategy.setToolTip("Через какую стратегию проверять сайты")
        self.verify_b = button("Проверить с обходом", icon=icons.icon("play", theme.OK))
        self.verify_b.setToolTip("Запустить стратегию и проверить сайты, которые zapret может обойти. "
                                 "Прежний обход потом вернётся сам")
        self.verify_b.clicked.connect(self._verify)
        self.add_b = button("Добавить в список", icon=icons.icon("plus", theme.OK))
        self.add_b.setToolTip("Добавить обходимые сайты в «Сайты для обхода»")
        self.add_b.clicked.connect(self._add_all)
        root.addLayout(hbox(self.check_b, self.stop_b, None, self.strategy, self.verify_b, self.add_b, spacing=8))

        self.progress = QProgressBar()
        self.progress.setFixedHeight(4)
        self.progress.hide()
        self.status = label("", "muted", wrap=True)
        root.addWidget(self.progress)
        root.addWidget(self.status)

        self.model = DetModel()
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(32)
        setup_rows(self.table, hover=True, select=True, row_height=32)
        self.table.horizontalHeader().setHighlightSections(False)
        self._size_columns()
        self.table.setMinimumHeight(240)
        root.addWidget(self.table, 1)

        self.bridge = _Bridge()
        self.bridge.one.connect(self._on_one)
        self.bridge.done.connect(self._on_done)
        self.bridge.verified.connect(self._on_verified)
        self._cancel = threading.Event()
        self._total = 0
        self._done = 0
        ctl.status_changed.connect(self._on_status)
        ctl.strategies_changed.connect(self._fill_strategies)
        ctl.installed_changed.connect(lambda _on: self._fill_strategies())
        ctl.busy_changed.connect(lambda *_: self._update_actions())
        self._fill_strategies()
        self._on_status(ctl.status)

    # ------------------------------------------------------------ состояние кнопок
    def _fill_strategies(self):
        keep = self.strategy.currentData() or ""
        st = self.ctl.status
        default = (st.strategy if st.running else "") or self.ctl.settings.get("last_strategy") or ""
        self.strategy.blockSignals(True)
        self.strategy.clear()
        for it in self.ctl.sorted_strategies() if self.ctl.zap.installed() else []:
            if it["error"]:
                continue
            score = f"  ·  {round(it['score'] * 100)}%" if it["score"] is not None else ""
            self.strategy.addItem(it["name"] + score, it["name"])
        i = self.strategy.findData(keep or default)
        self.strategy.setCurrentIndex(max(i, 0))
        self.strategy.blockSignals(False)
        self._update_actions()

    def _on_status(self, st):
        self.warn.setVisible(bool(st.running) and not self.verifying)
        self._update_actions()

    def _candidates(self) -> list[Detection]:
        """Что имеет смысл проверить с обходом: домен, который zapret в теории обходит, не в исключениях."""
        return [d for d in self.model.rows if d.bypassable and not d.is_ip and d.listed != "exclude"]

    def _update_actions(self):
        work = self.busy or self.verifying
        installed = self.ctl.zap.installed()
        set_enabled(self.check_b, not self.verifying, "идёт проверка с обходом")
        why = ("zapret не установлен" if not installed
               else "идёт проверка" if work
               else "идёт автотест" if self.ctl.testing
               else f"подождите: {self.ctl.busy}" if self.ctl.busy
               else "сначала проверьте сайты кнопкой «Проверить»" if not self.model.rows
               else "нет сайтов, которые zapret может обойти: они открываются, блокируются по IP или DNS"
               if not self._candidates()
               else "нет стратегий без ошибок" if self.strategy.count() == 0 else "")
        set_enabled(self.verify_b, not why, why)
        set_enabled(self.strategy, installed and not work and self.strategy.count() > 0,
                    "zapret не установлен" if not installed else "идёт проверка" if work else "нет стратегий")
        add = self._addable()
        set_enabled(self.add_b, bool(add) and not work,
                    "идёт проверка" if work else
                    "сначала проверьте сайты кнопкой «Проверить»" if not self.model.rows else
                    "добавлять нечего: обходимые сайты уже в списках, остальные zapret не обходит")

    def _addable(self) -> list[Detection]:
        return [d for d in self.model.rows if d.can_add and d.verify != "fail"]

    # ------------------------------------------------------------ детекция
    def start(self):
        if self.busy or self.verifying:
            return
        queries = parse_queries(self.edit.toPlainText())
        if not queries:
            self.status.setText("Впишите хотя бы один адрес")
            return
        seen, uniq = set(), []
        for q in queries:
            if q.lower() not in seen:
                seen.add(q.lower())
                uniq.append(q)
        rows = [Detection(query=q, host=q) for q in uniq]
        from ...core.detector import _clean_host
        for d in rows:
            d.host, d.is_ip = _clean_host(d.query)
        self._mark_listed(rows)                 # списки видны сразу, до сетевых проверок
        self.model.set_rows(rows)
        self.busy = True
        self._cancel.clear()
        self._total = len(uniq)
        self._done = 0
        self.check_b.set_loading(True, "Проверка…")
        self.stop_b.show()
        self.progress.setRange(0, self._total)
        self.progress.setValue(0)
        self.progress.show()
        self.status.setText(f"Проверяю адресов: {self._total}")
        self._update_actions()
        timeout = float(self.ctl.settings.get("test_timeout") or 5)
        cancel = self._cancel

        def work():
            return detect_many(uniq, timeout=timeout,
                               on_result=lambda d: (None if cancel.is_set() else self.bridge.one.emit(d)))

        run_bg(work, lambda res: self.bridge.done.emit(res), self._fail)

    def _stop(self):
        self._cancel.set()
        self.stop_b.set_loading(True, "Останавливаю…")

    def _fail(self, msg: str):
        self._finish()
        self.status.setText(f"Ошибка: {msg}")

    def _on_one(self, d: Detection):
        self.model.update_one(d)
        self._done += 1
        self.progress.setValue(self._done)
        self.status.setText(f"Проверено {self._done} из {self._total}")

    def _on_done(self, _results: list):
        self._finish()
        rows = self.model.rows
        self.model.refresh()
        block = [r for r in rows if r.kind not in ("none", "ip_ok", "")]
        cand = self._candidates()
        parts = [f"проверено {len(rows)}"]
        if block:
            parts.append(f"заблокировано {len(block)}")
        if cand:
            parts.append(f"zapret может обойти {len(cand)} — проверьте кнопкой «Проверить с обходом»")
        self.status.setText("Готово: " + ", ".join(parts))
        self._size_columns()

    def _mark_listed(self, rows):
        """Есть ли домен в списках обхода (какой записью) или в исключениях."""
        try:
            lm = self.ctl.list_manager()
            for d in rows:
                if d.is_ip or not d.host:
                    continue
                d.hits = lm.lookup_ex(d.host)
                if any(ex for _t, _v, ex in d.hits):
                    d.listed = "exclude"
                elif d.hits:
                    d.listed = "include"
        except Exception:  # noqa: BLE001
            pass                            # списки недоступны — просто не помечаем

    def _size_columns(self):
        hh = self.table.horizontalHeader()
        for c, mode in ((0, QHeaderView.Stretch), (1, QHeaderView.ResizeToContents),
                        (2, QHeaderView.ResizeToContents), (3, QHeaderView.ResizeToContents),
                        (4, QHeaderView.Stretch)):
            hh.setSectionResizeMode(c, mode)

    def _finish(self):
        self.busy = False
        self.check_b.set_loading(False)
        self.stop_b.set_loading(False)
        self.stop_b.hide()
        self.progress.hide()
        self._update_actions()

    # ------------------------------------------------------------ проверка с обходом
    def _verify(self):
        cand = self._candidates()
        name = self.strategy.currentData() or ""
        if not cand or not name or self.busy or self.verifying:
            return
        for d in self.model.rows:
            if d.listed == "exclude" and d.bypassable:
                d.verify, d.verify_note = "skip", "Сайт в исключениях — обход к нему не применяется"
        for d in cand:
            d.verify, d.verify_note = "busy", ""
        self.model.refresh()
        self.verifying = True
        self.warn.hide()
        self.verify_b.set_loading(True, "Проверяю…")
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText(f"Запускаю «{name}» и проверяю сайтов: {len(cand)}. Прежний обход вернётся сам")
        self._update_actions()
        self.ctl.testing = True
        self.ctl.set_busy_external(f"Проверка с обходом «{name}»")
        hosts = [d.host for d in cand]
        user_list = self.ctl.zap.lists_dir / "list-general-user.txt"
        timeout = float(self.ctl.settings.get("test_timeout") or 5)
        cancel = self._cancel
        cancel.clear()
        run_bg(lambda: verify_bypass(self.ctl.zap, name, hosts, user_list, timeout, cancel),
               lambda res: self.bridge.verified.emit((name, res)),
               lambda msg: self.bridge.verified.emit((name, msg)))

    def _on_verified(self, payload):
        name, res = payload
        self.verifying = False
        self.ctl.testing = False
        self.ctl.set_busy_external("")
        self.verify_b.set_loading(False)
        self.progress.hide()
        if isinstance(res, str):
            for d in self.model.rows:
                if d.verify == "busy":
                    d.verify, d.verify_note = "", ""
            self.status.setText(f"Проверка с обходом не удалась: {res}")
        else:
            ok = fail = 0
            for d in self.model.rows:
                if d.verify != "busy":
                    continue
                got = res.get(d.host.lower())
                if got is None:
                    d.verify, d.verify_note = "", ""
                    continue
                opened, tests = got
                d.verify = "ok" if opened else "fail"
                d.verify_note = f"Через «{name}»:\n{_tests_text(tests)}"
                ok += opened
                fail += not opened
            txt = f"С обходом «{name}»: открывается {ok}"
            if fail:
                txt += f", не открывается {fail} — попробуйте другую стратегию или «Подбор стратегии»"
            add = self._addable()
            if add:
                txt += f". Нет в списках: {len(add)} — «Добавить в список»"
            self.status.setText(txt)
            log.info(txt)
        self.model.refresh()
        self.ctl.refresh_status()
        self._on_status(self.ctl.status)

    # ------------------------------------------------------------ добавление в обход
    def _add_all(self):
        domains = [d.host for d in self._addable()]
        if not domains:
            return
        lm = self.ctl.list_manager()
        added, errors = lm.add("general", domains)
        if added:
            log.ok(f"Добавлено в обход: {', '.join(added[:6])}" + (f" и ещё {len(added) - 6}" if len(added) > 6 else ""))
            self.status.setText(f"Добавлено в «Сайты для обхода»: {len(added)}. Обход перезапустится, если включён")
            self.ctl.restart_if_running("списки изменены детектором")
        elif not errors:
            self.status.setText("Эти сайты уже есть в списке обхода")
        self._mark_listed(self.model.rows)
        self.model.refresh()
        self._update_actions()
