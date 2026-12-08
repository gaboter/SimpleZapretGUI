"""Линейные иконки (SVG), перекрашиваемые под тему, и логотип приложения."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


_P = {
    "power": '<path d="M12 3v8"/><path d="M6.3 6.8a8 8 0 1 0 11.4 0"/>',
    "sliders": '<path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/>',
    "globe": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.7 3.8 5.7 3.8 9s-1.3 6.3-3.8 9c-2.5-2.7-3.8-5.7-3.8-9S9.5 5.7 12 3z"/>',
    "gauge": '<path d="M4.5 17a8.5 8.5 0 1 1 15 0"/><path d="M12 13l4-4"/><circle cx="12" cy="13" r="1.2"/>',
    "tools": ('<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 '
              '6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>'
              '<path d="M3 3.2l1.8-.2 5.6 5.6-1.6 1.6L3.2 4.6z"/>'
              '<path d="M14 15.6l1.6-1.6 5 5a1.13 1.13 0 0 1 0 1.6 1.13 1.13 0 0 1-1.6 0z"/>'),
    "cog": ('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 '
            '2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 '
            '2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 '
            '1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 '
            '1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 '
            '0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 '
            '1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 '
            '1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/>'),
    "log": ('<path d="M14 2.5H6.5a2 2 0 0 0-2 2v15a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V8z"/><path d="M14 2.5V8h5.5"/>'
            '<path d="M8.5 12.5h7M8.5 16h7M8.5 9h3"/>'),
    "list": '<path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4" cy="6" r=".8"/><circle cx="4" cy="12" r=".8"/><circle cx="4" cy="18" r=".8"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "minus": '<path d="M5 12h14"/>',
    "trash": '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    "play": '<path d="M7 5l12 7-12 7z"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    "refresh": '<path d="M20 11a8 8 0 0 0-14.7-4.3L4 8M4 4v4h4M4 13a8 8 0 0 0 14.7 4.3L20 16M20 20v-4h-4"/>',
    "download": '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "alert": '<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17v.5"/>',
    "search": '<circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/>',
    "copy": '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/>',
    "save": '<path d="M5 4h11l4 4v11a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z"/><path d="M8 4v5h7V4M8 20v-6h8v6"/>',
    "star": '<path d="M12 4l2.5 5.2 5.5.8-4 3.9 1 5.6-5-2.7-5 2.7 1-5.6-4-3.9 5.5-.8z"/>',
    "book": '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5z"/><path d="M4 20.5A2.5 2.5 0 0 0 6.5 23H20v-5"/>',
    "broom": '<path d="M14 4l6 6M12.5 5.5l6 6-3 3-6-6z"/><path d="M9.5 8.5L4 14l6 6 5.5-5.5"/><path d="M6 16l2 2"/>',
    "external": '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
    "chevron": '<path d="M6 9l6 6 6-6"/>',
    "chevron_left": '<path d="M15 6l-6 6 6 6"/>',
    "chevron_up": '<path d="M6 15l6-6 6 6"/>',
    "wand": ('<path d="M4 20L14.5 9.5"/><path d="M13 8l3 3"/><path d="M17 3v3M15.5 4.5h3"/>'
             '<path d="M20 9.5v2M19 10.5h2"/><path d="M9.5 3.5v2M8.5 4.5h2"/>'),
    "more": '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    "close": '<path d="M6 6l12 12M18 6L6 18"/>',
    "shield": '<path d="M12 3l7 3v5c0 4.3-3 7.5-7 9-4-1.5-7-4.7-7-9V6z"/><path d="M9 12l2 2 4-4"/>',
}


def svg(name: str, color: str, stroke: float = 1.8) -> bytes:
    body = _P.get(name, _P["list"])
    fill = color if name in ("play",) else "none"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="{fill}" stroke="{color}" '
            f'stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round">{body}</svg>').encode()


def pixmap(name: str, color: str, size: int = 20) -> QPixmap:
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    r = QSvgRenderer(QByteArray(svg(name, color)))
    p = QPainter(pm)
    r.render(p, QRectF(0, 0, size * 2, size * 2))
    p.end()
    pm.setDevicePixelRatio(2)
    return pm


def icon(name: str, color: str = "#8A9AAD", active: str | None = None, size: int = 20) -> QIcon:
    ic = QIcon()
    ic.addPixmap(pixmap(name, color, size), QIcon.Normal, QIcon.Off)
    ic.addPixmap(pixmap(name, active or color, size), QIcon.Normal, QIcon.On)
    ic.addPixmap(pixmap(name, "#4A5868", size), QIcon.Disabled, QIcon.Off)
    return ic


# ---------------------------------------------------------------- логотип и иконка окна
LOGO_ON = "#3FD49B"
LOGO_OFF = "#6B7B8E"


# Знак приложения: «разделённый пакет» — красная и зелёная половинки (выключено → включено),
# тёмный фон между ними складывается в букву Z. Макет 104×104, подложка со скруглением 18,
# у треугольников скруглён только острый угол внутри подложки (радиус 4). Синяя внешняя обводка
# замыкает верхнюю и нижнюю полосы Z — без неё на тёмном фоне они сливались с ним.
LOGO_OUTLINE = "#5AB0FF"


def logo_svg(px: float = 104) -> str:
    """SVG знака для отрисовки в px точек: обводка не тоньше ~1,6 px, иначе на 16–32 px она пропадает."""
    w = max(4.0, 1.6 * 104 / max(px, 1))
    h = w / 2
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 104 104">'
        '<defs><clipPath id="p"><rect width="104" height="104" rx="18"/></clipPath></defs>'
        '<rect width="104" height="104" rx="18" fill="#151D27"/>'
        '<g clip-path="url(#p)">'
        '<path d="M0 16 H76.79 A4 4 0 0 1 79.07 23.29 L0 78 Z" fill="#DD4C4C"/>'
        '<path d="M104 88 H27.21 A4 4 0 0 1 24.93 80.71 L104 26 Z" fill="#3FD49B"/>'
        '</g>'
        f'<rect x="{h:.2f}" y="{h:.2f}" width="{104 - w:.2f}" height="{104 - w:.2f}" rx="{18 - h:.2f}" '
        f'fill="none" stroke="{LOGO_OUTLINE}" stroke-width="{w:.2f}"/>'
        '</svg>')


def logo_pixmap(size: int, dpr: int = 2) -> QPixmap:
    """Знак приложения: size — логический размер, dpr — плотность (для файла .ico — 1)."""
    px = size * dpr
    pm = QPixmap(px, px)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    QSvgRenderer(QByteArray(logo_svg(px).encode())).render(p, QRectF(0, 0, px, px))
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


def app_icon(arrow: Optional[str] = None, progress: Optional[float] = None) -> QIcon:
    """Иконка окна/трея — свич обхода: LOGO_OFF — выключен (крест слева), LOGO_ON — включён
    (глобус справа), другой цвет — включён вне приложения. progress — ход автотеста по дорожке."""
    from .switch import switch_pixmap
    state = "off" if (arrow or LOGO_OFF) == LOGO_OFF else "on" if arrow == LOGO_ON else "external"
    ic = QIcon()
    for s in (16, 20, 24, 32, 48, 64, 128, 256):
        ic.addPixmap(switch_pixmap(s, state, progress))
    return ic
