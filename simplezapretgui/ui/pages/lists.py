"""Списки: две вкладки — «Обход» (всё, к чему применяется обход) и «Исключения» (идёт напрямую).

Внутри zapret это несколько файлов (list-general, list-google, list-exclude, ipset-exclude и свои
категории прошлых версий), но пользователю они показаны единым списком. Записи, добавленные
пользователем, стоят сверху и отделены строкой-разделителем; источник у них — «пользовательский».
"""
from __future__ import annotations

import ipaddress
import re

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHeaderView, QLineEdit, QMessageBox,
                               QPlainTextEdit, QTableView, QVBoxLayout, QWidget)

from ...core import log, winutil
from .. import icons, theme
from ..widgets import Segmented, button, card, flow, hbox, label, run_bg, setup_rows, vbox

SOURCE_TEXT = {"builtin": "встроенный", "user": "пользовательский", "added": "пользовательский"}
# какие внутренние категории входят в вкладку
VIEWS = {
    "bypass": ("Обход", "Сайты, к которым применяется обход. Поддомены включаются автоматически."),
    "exclude": ("Исключения", "Сайты и IP, которые идут напрямую — обход их никогда не трогает "
                              "(банки, игры, Steam…)."),
}
GROUP_TITLE = {0: "Добавлены вами", 1: "Встроенные (из zapret)"}


def view_of(cat) -> str:
    """Вкладка для категории: исключения (сайты и IP, включая свои категории-исключения) или обход."""
    target = cat.target if cat.custom else cat.key
    return "exclude" if target in ("exclude", "ipexclude") else "bypass"


def is_ip(value: str) -> bool:
    try:
        ipaddress.ip_network(value.strip(), strict=False)
        return True
    except ValueError:
        return False


class EntryModel(QAbstractTableModel):
    """Строки: (значение, источник, категория) и строки-разделители (None, группа, число)."""

    def __init__(self):
        super().__init__()
        self.rows: list[tuple] = []

    def set_rows(self, entries: list[tuple[str, str, str]]):
        user = [e for e in entries if e[1] != "builtin"]
        builtin = [e for e in entries if e[1] == "builtin"]
        rows: list[tuple] = []
        for g, part in ((0, user), (1, builtin)):
            if part:
                rows.append((None, g, len(part)))
                rows.extend(part)
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    @staticmethod
    def group(row: tuple) -> int:
        return row[1] if row[0] is None else (1 if row[1] == "builtin" else 0)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 2

    def headerData(self, section, orient, role=Qt.DisplayRole):
        if orient == Qt.Horizontal and role == Qt.DisplayRole:
            return ("Ресурс", "Источник")[section]
        if orient == Qt.Horizontal and role == Qt.ToolTipRole and section == 1:
            return "встроенный — из zapret; пользовательский — добавлен вами (сохраняется при обновлениях)"
        return None

    def flags(self, idx):
        if idx.isValid() and self.rows[idx.row()][0] is None:
            return Qt.ItemIsEnabled                     # разделитель не выделяется
        return super().flags(idx)

    def data(self, idx, role=Qt.DisplayRole):
        if not idx.isValid():
            return None
        row = self.rows[idx.row()]
        if row[0] is None:                               # разделитель
            if role == Qt.DisplayRole and idx.column() == 0:
                return f"{GROUP_TITLE[row[1]]}  ·  {row[2]}"
            if role == Qt.ForegroundRole:
                return QColor(theme.ACCENT if row[1] == 0 else theme.FAINT)
            if role == Qt.FontRole:
                f = QFont()
                f.setBold(True)
                f.setPointSizeF(8.5)
                return f
            if role == Qt.BackgroundRole:
                return QColor(theme.BG)
            return None
        v, src, _cat = row
        if role == Qt.DisplayRole:
            return (v, SOURCE_TEXT.get(src, src))[idx.column()]
        if role == Qt.ForegroundRole and idx.column() == 1:
            return QColor(theme.ACCENT if src != "builtin" else theme.MUTED)
        return None


class GroupedProxy(QSortFilterProxyModel):
    """Сортировка и поиск внутри групп: пользовательские записи всегда сверху, разделители — над группой."""

    def filterAcceptsRow(self, r, parent):
        row = self.sourceModel().rows[r]
        if row[0] is None:
            return not self.filterRegularExpression().pattern()     # при поиске разделители не нужны
        return super().filterAcceptsRow(r, parent)

    def lessThan(self, a, b):
        m = self.sourceModel()
        ra, rb = m.rows[a.row()], m.rows[b.row()]
        asc = self.sortOrder() == Qt.AscendingOrder
        ga, gb = m.group(ra), m.group(rb)
        if ga != gb:                         # порядок групп не зависит от направления сортировки
            return (ga < gb) if asc else (ga > gb)
        ha, hb = ra[0] is None, rb[0] is None
        if ha or hb:                         # разделитель — всегда первым в своей группе
            return ha if asc else hb
        col = a.column()
        va = ra[0].lower() if col == 0 else SOURCE_TEXT.get(ra[1], ra[1])
        vb = rb[0].lower() if col == 0 else SOURCE_TEXT.get(rb[1], rb[1])
        return va < vb


class AddDialog(QDialog):
    """Добавление ресурсов: одним или сразу списком."""

    def __init__(self, parent, view: str):
        super().__init__(parent)
        title = VIEWS[view][0]
        self.setWindowTitle(f"Добавить: {title}")
        self.resize(460, 380)
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText("example.com\nsub.example.org\n\nПо одному в строке, можно через пробел или "
                                     "запятую. Ссылки тоже подойдут — домен выделится сам.")
        hint = ("Обход включится для этих сайтов. Поддомены включаются автоматически." if view == "bypass" else
                "Эти сайты пойдут напрямую, без обхода. Можно указать и IP-адреса или подсети (1.2.3.4, 10.0.0.0/8).")
        ok = button("Добавить", "primary", icons.icon("plus", "#06111D"))
        ok.clicked.connect(self.accept)
        cancel = button("Отмена")
        cancel.clicked.connect(self.reject)
        lay.addWidget(self.text, 1)
        lay.addWidget(label(hint, "faint", wrap=True))
        lay.addLayout(hbox(None, cancel, ok))
        self.text.setFocus()

    def values(self) -> list[str]:
        return [v for v in re.split(r"[\s,;]+", self.text.toPlainText()) if v.strip()]


class ListsPage(QWidget):
    def __init__(self, ctl):
        super().__init__()
        self.setObjectName("page")
        self.ctl = ctl
        self.view = "bypass"
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 14)
        root.setSpacing(10)
        root.addWidget(label("Списки ресурсов", "h1"))
        root.addWidget(label("Какие сайты обходят блокировку, а какие идут напрямую. Ваши добавления и удаления "
                             "сохраняются при обновлении zapret.", "muted", wrap=True))

        self.tabs = Segmented([("bypass", "Обход"), ("exclude", "Исключения")])
        self.tabs.changed.connect(self._show)
        self.desc = label("", "muted", wrap=True)

        # проверка домена
        self.check_box = card()
        cl = vbox(margins=(12, 10, 12, 10), spacing=6)
        self.check_box.setLayout(cl)
        self.check_edit = QLineEdit()
        self.check_edit.setPlaceholderText("Проверить сайт, например cdn.discordapp.com")
        self.check_edit.returnPressed.connect(self._check)
        self.check_btn = button("Проверить", icon=icons.icon("search"))
        self.check_btn.clicked.connect(self._check)
        self.check_res = label("", "muted", wrap=True)
        self.check_res.hide()
        cl.addLayout(hbox(self.check_edit, self.check_btn))
        cl.addWidget(self.check_res)

        # IPSet — тоже про «что обходится», поэтому во вкладке «Обход»
        self.ipset_box = card()
        il = vbox(margins=(12, 10, 12, 10), spacing=6)
        self.ipset_box.setLayout(il)
        self.ipset_mode = Segmented([("loaded", "По списку IP"), ("none", "Выкл"), ("any", "Все IP")])
        self.ipset_mode.changed.connect(self._set_ipset)
        self.ipset_upd = button("Обновить список IP", icon=icons.icon("download"))
        self.ipset_upd.clicked.connect(self._update_ipset)
        il.addWidget(flow(label("Обход по IP (IPSet):"), self.ipset_mode, self.ipset_upd, spacing=8))
        il.addWidget(label("По списку — ещё и для IP-подсетей из большого списка zapret; Выкл — только по доменам; "
                           "Все IP — для всех адресов (может ломать другие сайты).", "faint", wrap=True))

        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по списку")
        self.search.textChanged.connect(lambda t: self.proxy.setFilterFixedString(t.strip()))

        self.model = EntryModel()
        self.proxy = GroupedProxy()
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.proxy.setFilterKeyColumn(0)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.AscendingOrder)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().hide()
        setup_rows(self.table, hover=True, select=True, row_height=30)
        self.table.horizontalHeader().setHighlightSections(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setMinimumHeight(280)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)

        self.add_b = button("Добавить", "primary", icons.icon("plus", "#06111D"))
        self.add_b.clicked.connect(self._add)
        self.rm_b = button("Убрать выбранные", "danger", icons.icon("minus", theme.ERR))
        self.rm_b.clicked.connect(self._remove)
        self.open_dir = button("Папка", icon=icons.icon("folder"), tip="Открыть папку со списками zapret")
        self.open_dir.clicked.connect(lambda: winutil.open_path(str(self.ctl.zap.lists_dir)))

        root.addWidget(flow(self.tabs))
        root.addWidget(self.desc)
        root.addWidget(self.check_box)
        root.addWidget(self.ipset_box)
        root.addWidget(self.search)
        root.addWidget(self.table, 1)
        root.addWidget(flow(self.add_b, self.rm_b, self.open_dir, spacing=6))

        self._restart_timer = QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.setInterval(1500)
        self._restart_timer.timeout.connect(lambda: self.ctl.restart_if_running("списки изменены"))

        ctl.installed_changed.connect(lambda _: self.reload())
        self.reload()

    # ------------------------------------------------------------ данные
    def lm(self):
        return self.ctl.list_manager()

    def _entries(self, view: str, lm=None) -> list[tuple[str, str, str]]:
        """Все записи вкладки из всех её файлов, без повторов (первое вхождение — пользовательское)."""
        lm = lm or self.lm()
        out, seen = [], {}
        for c in lm.categories():
            if c.key == "ipset" or view_of(c) != view:
                continue
            for e in lm.entries(c.key):
                if e.value in seen:
                    if e.source != "builtin" and out[seen[e.value]][1] == "builtin":
                        out[seen[e.value]] = (e.value, e.source, e.category)
                    continue
                seen[e.value] = len(out)
                out.append((e.value, e.source, e.category))
        return out

    def reload(self):
        if not self.ctl.zap.lists_dir.exists():
            return
        lm = self.lm()
        for key, (title, _d) in VIEWS.items():
            self.tabs.buttons[key].setText(f"{title}  ·  {len(self._entries(key, lm))}")
        self.tabs.set_value(self.view)
        self._show(self.view)

    def _show(self, view: str):
        self.view = view or "bypass"
        self.desc.setText(VIEWS[self.view][1])
        self.model.set_rows(self._entries(self.view))
        self.proxy.sort(self.proxy.sortColumn() if self.proxy.sortColumn() >= 0 else 0, self.proxy.sortOrder())
        self.ipset_box.setVisible(self.view == "bypass")
        if self.view == "bypass":
            self.ipset_mode.set_value(self.ctl.zap.ipset_mode())

    # ------------------------------------------------------------ действия
    def _changed(self):
        self.reload()
        self._restart_timer.start()

    def _add(self):
        d = AddDialog(self, self.view)
        if not d.exec():
            return
        vals = d.values()
        if not vals:
            return
        ips = [v for v in vals if is_ip(v)]
        domains = [v for v in vals if not is_ip(v)]
        lm = self.lm()
        added, errors = [], []
        if self.view == "bypass":
            if ips:
                errors.append("IP-адреса в обход добавить нельзя — zapret обходит IP только через IPSet. "
                              "Добавьте домен сайта: " + ", ".join(ips[:5]))
            if domains:
                a, e = lm.add("general", domains)
                added += a
                errors += e
        else:
            for key, part in (("exclude", domains), ("ipexclude", ips)):
                if part:
                    a, e = lm.add(key, part)
                    added += a
                    errors += e
        if added:
            log.ok(f"Добавлено в «{VIEWS[self.view][0]}»: {', '.join(added[:5])}"
                   + (f" и ещё {len(added) - 5}" if len(added) > 5 else ""))
            self._changed()
        elif not errors:
            log.info("Эти ресурсы уже есть в списке")
        if errors:
            QMessageBox.warning(self, "Не всё добавлено", "\n".join(errors[:10]))

    def _remove(self):
        rows = sorted({self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()})
        picked = [self.model.rows[r] for r in rows if self.model.rows[r][0] is not None]
        if not picked:
            QMessageBox.information(self, "Убрать", "Выделите строки, которые нужно убрать.")
            return
        builtin = sum(1 for _, src, _c in picked if src == "builtin")
        msg = f"Убрать записей: {len(picked)}?"
        if builtin:
            msg += (f"\n\n{builtin} из них встроенные — приложение запомнит удаление и будет применять его "
                    "после каждого обновления zapret.")
        if QMessageBox.question(self, "Убрать", msg) != QMessageBox.Yes:
            return
        lm = self.lm()
        # одна и та же запись может лежать в нескольких файлах вкладки — убираем отовсюду
        vals = {v for v, _s, _c in picked}
        for c in lm.categories():
            if c.key != "ipset" and view_of(c) == self.view:
                hit = [e.value for e in lm.entries(c.key) if e.value in vals]
                if hit:
                    lm.remove(c.key, hit)
        log.ok(f"Убрано записей: {len(picked)}")
        self._changed()

    def _check(self):
        d = self.check_edit.text().strip()
        if not d:
            return
        self.check_btn.set_loading(True, "Проверка…")
        self.check_res.hide()

        def done(hits):
            self.check_btn.set_loading(False)
            self.check_res.show()
            if not hits:
                self.check_res.setText(f"«{d}» нет в списках. Обход может применяться к нему только через "
                                       "IPSet (по IP-адресу).")
                return
            incl = sorted({v for _t, v, ex in hits if not ex})
            excl = sorted({v for _t, v, ex in hits if ex})
            parts = []
            if incl:
                parts.append("✓ Обход применяется (запись: " + ", ".join(incl) + ")")
            if excl:
                parts.append("✕ Но есть в исключениях — идёт напрямую (запись: " + ", ".join(excl) + ")")
            self.check_res.setText("\n".join(parts))

        run_bg(lambda: self.lm().lookup_ex(d), done,
               lambda e: (self.check_btn.set_loading(False), self.ctl.push_error(e)))

    def _set_ipset(self, mode: str):
        try:
            self.ctl.zap.set_ipset_mode(mode)
            log.ok(f"Режим IPSet: {mode}")
            self._changed()
        except Exception as e:  # noqa: BLE001
            self.ctl.push_error(f"IPSet: {e}")
            self.ipset_mode.set_value(self.ctl.zap.ipset_mode())

    def _update_ipset(self):
        self.ipset_upd.set_loading(True, "Загрузка…")

        def fin():
            self.ipset_upd.set_loading(False)
            self._changed()
        self.ctl.update_ipset(fin)
