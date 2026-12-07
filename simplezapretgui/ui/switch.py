"""Свич обхода — общий рисунок для кнопки включения и иконок приложения (окно, трей, ярлык).

Макет 64×64 (Figma «internet switch»): подложка #151D27 со скруглением 10 (в макете 8 — подобрано
концентрично клавише, чтобы полоса загрузки в зазоре не давала щелей на углах), внутри «клавиша»
40×52 со скруглением 4 и отступом 6. Слева красная с крестом — обход выключен, справа зелёная
с глобусом — включён. Пока zapret не установлен — синяя клавиша 52×52 со стрелкой загрузки.
Глифы — файлы из assets/switch, внутри клавиши всегда цвета подложки. Все размеры считаются
в долях макета (u = сторона / 64), поэтому один рисунок годится и для 16 px, и для кнопки.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Property, QByteArray, QEasingCurve, QPropertyAnimation, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QAbstractButton

from . import theme

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "switch"
PLATE = "#151D27"                 # подложка; глифы внутри клавиши — этого же цвета
SKELETON = "#3B506B"              # клавиша-квадрат, пока обход включается или выключается
# скругления концентричны: подложка = клавиша + зазор 6, иначе полоса загрузки в зазоре даёт щели на углах
KNOB_R = 4.0
PLATE_R = KNOB_R + 6.0
OFF, ON, DOWNLOAD = "#DD4C4C", "#3FD49B", "#5AB0FF"
INSTALLING = "#4078AD"            # синий клавиши, притушенный к подложке: идёт загрузка, нажимать не нужно
DISABLED_KNOB, DISABLED_GLYPH = "#253141", "#5A6878"

# положения клавиши в единицах макета: (x, y, w, h)
KNOB_OFF = (6.0, 6.0, 40.0, 52.0)
KNOB_ON = (18.0, 6.0, 40.0, 52.0)
KNOB_DL = (6.0, 6.0, 52.0, 52.0)
ARROW_SPLIT = 31.5                # в глифе загрузки: выше — стрелка, ниже — черта

_renderers: dict[tuple[str, str], QSvgRenderer] = {}


def _renderer(name: str, color: str) -> QSvgRenderer:
    key = (name, color)
    r = _renderers.get(key)
    if r is None:
        data = (ASSETS / f"{name}.svg").read_text(encoding="utf-8")
        data = re.sub(r'stroke="[^"]*"', f'stroke="{color}"', data)
        r = QSvgRenderer(QByteArray(data.encode("utf-8")))
        _renderers[key] = r
    return r


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(round(a.red() + (b.red() - a.red()) * t), round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t), round(a.alpha() + (b.alpha() - a.alpha()) * t))


def gutter_path(r: QRectF) -> QPainterPath:
    """Дорожка между клавишей и краем подложки (по середине отступа), от верхней середины по часовой."""
    u = r.width() / 64
    g = r.adjusted(3 * u, 3 * u, -3 * u, -3 * u)
    rad = (PLATE_R - 3) * u            # середина зазора: внешний край = PLATE_R, внутренний = KNOB_R
    p = QPainterPath()
    p.moveTo(g.center().x(), g.top())
    p.lineTo(g.right() - rad, g.top())
    p.arcTo(QRectF(g.right() - 2 * rad, g.top(), 2 * rad, 2 * rad), 90, -90)
    p.lineTo(g.right(), g.bottom() - rad)
    p.arcTo(QRectF(g.right() - 2 * rad, g.bottom() - 2 * rad, 2 * rad, 2 * rad), 0, -90)
    p.lineTo(g.left() + rad, g.bottom())
    p.arcTo(QRectF(g.left(), g.bottom() - 2 * rad, 2 * rad, 2 * rad), -90, -90)
    p.lineTo(g.left(), g.top() + rad)
    p.arcTo(QRectF(g.left(), g.top(), 2 * rad, 2 * rad), 180, -90)
    p.closeSubpath()
    return p


def paint_plate(p: QPainter, r: QRectF, border: Optional[QColor] = None) -> None:
    u = r.width() / 64
    p.setPen(Qt.NoPen if border is None else QPen(border, max(1.0, u * 0.75)))
    p.setBrush(QColor(PLATE))
    inset = 0 if border is None else max(0.5, u * 0.375)
    p.drawRoundedRect(r.adjusted(inset, inset, -inset, -inset), PLATE_R * u - inset, PLATE_R * u - inset)


def paint_knob(p: QPainter, r: QRectF, knob: tuple, color: QColor) -> QRectF:
    u = r.width() / 64
    x, y, w, h = knob
    kr = QRectF(r.left() + x * u, r.top() + y * u, w * u, h * u)
    p.setPen(Qt.NoPen)
    p.setBrush(color)
    p.drawRoundedRect(kr, KNOB_R * u, KNOB_R * u)
    return kr


def paint_glyph(p: QPainter, kr: QRectF, u: float, name: str, color: str, opacity: float = 1.0,
                scale: float = 1.0, rotate: float = 0.0) -> None:
    if opacity <= 0.01 or not name:
        return
    s = 40 * u * scale
    p.save()
    p.setOpacity(p.opacity() * opacity)
    c = kr.center()
    p.translate(c)
    if rotate:
        p.rotate(rotate)
    _renderer(name, color).render(p, QRectF(-s / 2, -s / 2, s, s))
    p.restore()


def switch_pixmap(size: int, state: str = "off", progress: Optional[float] = None) -> QPixmap:
    """Иконка приложения: off — крест слева, on — глобус справа, external — глобус справа жёлтый."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    r = QRectF(0, 0, size, size)
    u = size / 64
    paint_plate(p, r)
    if state in ("on", "external"):
        kr = paint_knob(p, r, KNOB_ON, QColor(ON if state == "on" else theme.WARN))
        paint_glyph(p, kr, u, "globe", PLATE)
    else:
        kr = paint_knob(p, r, KNOB_OFF, QColor(OFF))
        paint_glyph(p, kr, u, "cross", PLATE)
    if progress is not None:
        # прогресс автотеста — по дорожке вокруг клавиши
        _paint_track(p, r, max(0.0, min(1.0, progress)), None)
    p.end()
    return pm


def _arc(path: QPainterPath, start: float, span: float, step: float) -> QPainterPath:
    """Кусок замкнутого пути от доли start длиной span (доли длины), с переходом через начало."""
    n = max(2, int(span * path.length() / step) + 1)
    out = QPainterPath()
    for i in range(n + 1):
        pt = path.pointAtPercent((start + span * i / n) % 1.0)
        if i == 0:
            out.moveTo(pt)
        else:
            out.lineTo(pt)
    return out


def _paint_track(p: QPainter, r: QRectF, frac: Optional[float], phase: Optional[float],
                 color: str = theme.ACCENT) -> None:
    """Дорожка вокруг клавиши: frac — заполнение от верхней середины; phase — бегущий отрезок."""
    u = r.width() / 64
    path = gutter_path(r)
    pw = 6 * u                     # весь зазор между клавишей и краем подложки
    p.setBrush(Qt.NoBrush)
    if phase is None:
        track = QColor(color)
        track.setAlpha(36)
        p.setPen(QPen(track, pw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(path)
    p.setPen(QPen(QColor(color), pw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    if phase is not None:
        p.drawPath(_arc(path, phase, 0.28, max(1.0, u)))
    elif frac and frac >= 0.999:
        p.drawPath(path)
    elif frac and frac > 0.002:
        p.drawPath(_arc(path, 0.0, frac, max(1.0, u)))


# ================================================================ кнопка включения
class PowerButton(QAbstractButton):
    """Свич обхода. Состояния: off | busy | on | error | external | download | installing.

    off / on — клавиша слева с крестом / справа с глобусом, переезд с «растяжкой» и сменой цвета;
    busy — клавиша стоит, по дорожке вокруг неё бежит отрезок (как раньше по кольцу);
    error — как off, плюс красная обводка подложки; external — справа, жёлтая (обход вне приложения);
    download — zapret не установлен: синяя клавиша со стрелкой; installing — стрелка «проваливается»
    вниз и появляется сверху, по дорожке — прогресс загрузки (или бегущий отрезок, если размер неизвестен).
    """

    KNOB = {"off": KNOB_OFF, "error": KNOB_OFF, "on": KNOB_ON, "external": KNOB_ON,
            "download": KNOB_DL, "installing": KNOB_DL, "busy": KNOB_DL}
    COLOR = {"off": OFF, "error": OFF, "on": ON, "external": theme.WARN, "download": DOWNLOAD,
             "installing": INSTALLING, "busy": SKELETON}
    GLYPH = {"off": "cross", "error": "cross", "on": "globe", "external": "globe", "download": "download",
             "installing": "download", "busy": None}

    def __init__(self, size: int = 128):
        super().__init__()
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self._state = "off"
        self.busy_dir = 1             # блик скелетона: 1 — слева направо (включение), -1 — справа налево
        self._shown = "off"           # что нарисовано на клавише (busy держит прошлое положение)
        self._from = "off"
        self._t = 1.0                 # ход перехода _from → _shown
        self._phase = 0.0             # бегущий отрезок / падение стрелки
        self._progress: Optional[float] = None
        self._pressed = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._pending: Optional[str] = None
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(700)
        self._settle.timeout.connect(self._apply_pending)
        self._anim = QPropertyAnimation(self, b"t", self)
        self._anim.setDuration(380)
        self._anim.setEasingCurve(QEasingCurve.Linear)   # кривые — свои у каждого края клавиши
        self.pressed.connect(lambda: self._press(True))
        self.released.connect(lambda: self._press(False))

    # ------------------------------------------------------------ свойства
    def get_t(self):
        return self._t

    def set_t(self, v):
        self._t = v
        self.update()

    t = Property(float, get_t, set_t)

    def _press(self, on: bool):
        self._pressed = 1.0 if on else 0.0
        self.update()

    def _tick(self):
        self._phase = (self._phase + 0.012) % 1.0
        self.update()

    def state(self) -> str:
        return self._state

    def set_state(self, s: str):
        """Сменить состояние. Выход из busy откладывается: после подключения статус обновляется не сразу,
        и без задержки скелетон на миг уходил в «выключено» (красный) и только потом в зелёный."""
        self._pending = None
        if s == self._state:
            self._settle.stop()
            return
        if self._state == "busy" and s != "busy":
            self._pending = s
            self._settle.start()
            return
        self._apply(s)

    def _apply_pending(self):
        if self._pending is not None:
            s, self._pending = self._pending, None
            self._apply(s)

    def _apply(self, s: str):
        if s == "busy" and self._state != "busy":
            # направление блика — от того, что было до нажатия: из выключенного — включение
            self.busy_dir = -1 if self._shown in ("on", "external") else 1
        self._state = s
        if s != self._shown:
            self._from, self._shown = self._shown, s
            self._anim.stop()
            self._anim.setStartValue(0.0)
            self._anim.setEndValue(1.0)
            self._anim.start()
        running = s in ("busy", "installing")
        if running and not self._timer.isActive():
            self._phase = 0.0
            self._timer.start()
        elif not running:
            self._timer.stop()
        self.update()

    def set_progress(self, frac: Optional[float]):
        """Доля загрузки zapret (None — неизвестна, бежит отрезок)."""
        self._progress = frac
        self.update()

    def changeEvent(self, e):
        super().changeEvent(e)
        self.update()

    def enterEvent(self, e):
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.update()
        super().leaveEvent(e)

    # ------------------------------------------------------------ рисование
    def _knob_geometry(self) -> tuple:
        a, b = self.KNOB[self._from], self.KNOB[self._shown]
        t = self._t
        if t >= 1.0:
            return b
        # ведущий край клавиши уходит раньше, хвост догоняет — клавиша на ходу вытягивается
        lead = QEasingCurve(QEasingCurve.OutCubic).valueForProgress(t)
        tail = QEasingCurve(QEasingCurve.InOutCubic).valueForProgress(t)
        right_moves_first = (b[0] + b[2]) >= (a[0] + a[2])
        lt, rt = (tail, lead) if right_moves_first else (lead, tail)
        left = a[0] + (b[0] - a[0]) * lt
        right = a[0] + a[2] + (b[0] + b[2] - a[0] - a[2]) * rt
        top = a[1] + (b[1] - a[1]) * tail
        bottom = a[1] + a[3] + (b[1] + b[3] - a[1] - a[3]) * tail
        return (left, top, right - left, bottom - top)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect())
        u = r.width() / 64
        enabled = self.isEnabled()
        hover = enabled and self.underMouse()
        border = None
        if self._shown == "error" or (self._state == "error"):
            border = QColor(theme.ERR)
            border.setAlpha(150)
        elif self.hasFocus():
            border = QColor(theme.ACCENT)
        elif hover:
            border = QColor(255, 255, 255, 26)
        else:
            border = QColor(255, 255, 255, 14)
        paint_plate(p, r, border)

        busy = self._state == "busy"
        installing = self._state == "installing"
        dim = not enabled and not (busy or installing)        # выключена, но не потому что работает
        # клавиша
        def tone(c: QColor) -> QColor:
            if dim:
                return QColor(DISABLED_KNOB)
            if hover and not (installing or busy):
                return _mix(c, QColor("#FFFFFF"), 0.1)
            return c

        ca, cb = tone(QColor(self.COLOR[self._from])), tone(QColor(self.COLOR[self._shown]))
        x, y, w, h = self._knob_geometry()
        if self._pressed and enabled and not installing:
            x, y, w, h = x + 1.5, y + 1.5, w - 3, h - 3
        kr = paint_knob(p, r, (x, y, w, h), ca if self._t < 1.0 else cb)
        if self._t < 1.0 and ca != cb:
            # новый цвет вливается со стороны движения — без промежуточных оттенков
            wipe = QEasingCurve(QEasingCurve.InOutCubic).valueForProgress(self._t)
            a, b = self.KNOB[self._from], self.KNOB[self._shown]
            to_right = (b[0] + b[2] / 2) >= (a[0] + a[2] / 2)
            ww = kr.width() * wipe
            clip = QRectF(kr.right() - ww, kr.top(), ww, kr.height()) if to_right else                 QRectF(kr.left(), kr.top(), ww, kr.height())
            p.save()
            p.setClipRect(clip)
            paint_knob(p, r, (x, y, w, h), cb)
            p.restore()

        # глифы: старый гаснет и уменьшается, новый проявляется; глобус при включении докручивается
        ink = DISABLED_GLYPH if dim else PLATE
        t = self._t
        g_from, g_to = self.GLYPH[self._from], self.GLYPH[self._shown]
        if g_from != g_to and t < 1.0:
            fade_out = max(0.0, 1 - t / 0.45)
            fade_in = max(0.0, min(1.0, (t - 0.4) / 0.6))
            paint_glyph(p, kr, u, g_from, ink, fade_out, 1 - 0.25 * (1 - fade_out))
            back = QEasingCurve(QEasingCurve.OutCubic).valueForProgress(fade_in)   # без перелёта и вращения
            spin = 0.0
            if g_to != "download" or not installing:
                paint_glyph(p, kr, u, g_to, ink, fade_in, 0.75 + 0.25 * back, spin)
        elif g_to == "download" and installing:
            self._paint_falling_arrow(p, kr, u, ink)
        else:
            paint_glyph(p, kr, u, g_to, ink)

        if self._shown == "busy":
            self._paint_shimmer(p, kr, u)

        # бегущая загрузка по дорожке вокруг клавиши (на всю ширину зазора)
        if busy:
            _paint_track(p, r, None, self._phase)
        elif installing:
            if self._progress is None:
                _paint_track(p, r, None, self._phase)
            else:
                _paint_track(p, r, self._progress, None)

    def _paint_shimmer(self, p: QPainter, kr: QRectF, u: float):
        """Скелетон: по квадрату бежит светлая полоса — при включении слева направо, при выключении наоборот."""
        band = kr.width() * 0.95
        pos = self._phase if self.busy_dir > 0 else 1.0 - self._phase
        cx = kr.left() - band / 2 + (kr.width() + band) * pos
        g = QLinearGradient(cx - band / 2, 0, cx + band / 2, 0)
        light = QColor("#FFFFFF")
        light.setAlpha(round(40 * min(1.0, self._t * 1.5)))     # проявляется, пока клавиша раздувается
        # мягкий край: яркость нарастает плавно (как гауссиана), без резкой середины
        for pos_, k in ((0.0, 0.0), (0.2, 0.12), (0.35, 0.5), (0.5, 1.0), (0.65, 0.5), (0.8, 0.12), (1.0, 0.0)):
            c = QColor(light)
            c.setAlpha(round(light.alpha() * k))
            g.setColorAt(pos_, c)
        clip = QPainterPath()
        clip.addRoundedRect(kr, KNOB_R * u, KNOB_R * u)
        p.save()
        p.setClipPath(clip)
        p.fillRect(kr, g)
        p.restore()

    def _paint_falling_arrow(self, p: QPainter, kr: QRectF, u: float, ink: str):
        """Загрузка: черты нет, стрелка бесконечно «ныряет» за нижний край клавиши и выныривает из-за верхнего."""
        s = 40 * u
        g = QRectF(kr.center().x() - s / 2, kr.center().y() - s / 2, s, s)
        ren = _renderer("download", ink)
        arrow = QRectF(kr.left(), g.top() - 4 * u, kr.width(), ARROW_SPLIT * u + 4 * u)   # стрелка без черты
        travel = kr.height() + 4 * u
        e = QEasingCurve(QEasingCurve.InOutSine).valueForProgress(self._phase * 1.6 % 1.0)
        dy = e * travel
        clip = QPainterPath()
        clip.addRoundedRect(kr, KNOB_R * u, KNOB_R * u)
        for off in (dy, dy - travel):
            p.save()
            p.setClipPath(clip)
            p.setClipRect(arrow.translated(0, off), Qt.IntersectClip)
            ren.render(p, g.translated(0, off))
            p.restore()
