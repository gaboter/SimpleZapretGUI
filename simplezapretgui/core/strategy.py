"""Разбор и генерация батников стратегий (general*.bat).

Приложение не запускает батники напрямую: оно вытаскивает из них аргументы winws,
подставляет переменные (%BIN%, %LISTS%, %GameFilterTCP% ...) и запускает winws само.
Так не появляется окно консоли и не срабатывает встроенная проверка обновлений,
открывающая браузер.

Два поколения zapret-discord-youtube:
  * 1.x — bin\\winws.exe (ядро zapret), параметры --dpi-desync=...;
  * 2.x — bin\\winws2.exe (ядро zapret2), стратегии на Lua: --lua-init, --lua-desync=..., папка lua\\,
    переменные %LUA%, %YoutubeWSOptions%, %YoutubeWSProfile%. Батники 2.x разделяют блоки пустыми строками
    после «^» — для cmd это всё ещё одна команда.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

PLACEHOLDERS = ("%BIN%", "%LISTS%", "%LUA%", "%GameFilterTCP%", "%GameFilterUDP%", "%GameFilter%",
                "%YoutubeWSOptions%", "%YoutubeWSProfile%", "%~dp0")
# имя exe -> поколение zapret. winws2.exe первым: «winws.exe» не входит в «winws2.exe», но порядок нагляднее
ENGINE_EXE = {"winws2.exe": 2, "winws.exe": 1}
EXE_OF = {v: k for k, v in ENGINE_EXE.items()}


@dataclass
class Strategy:
    name: str                 # имя файла без .bat
    path: Path
    template: str             # аргументы winws с плейсхолдерами
    user: bool = False        # пользовательская (создана в редакторе)
    error: str = ""
    engine: int = 1           # 1 — для winws.exe (zapret 1.x), 2 — для winws2.exe (zapret 2.x)

    @property
    def display(self) -> str:
        return self.name


def read_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1251", "cp866"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _find_exe(line: str) -> str:
    low = line.lower()
    return next((exe for exe in ENGINE_EXE if exe in low), "")


def extract(text: str) -> tuple[str, int]:
    """Строка аргументов winws и поколение zapret (1 — winws.exe, 2 — winws2.exe).

    Учитывает переносы через ^. Как и cmd, пропускает пустые строки после «^» (в стратегиях 2.x
    так отделены блоки параметров).
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start, exe = None, ""
    for i, ln in enumerate(lines):
        exe = _find_exe(ln)
        if exe and not ln.strip().lower().startswith(("::", "rem ")):
            start = i
            break
    if start is None:
        raise ValueError("в файле не найден вызов winws.exe / winws2.exe")
    chunks = []
    i = start
    while i < len(lines):
        ln = lines[i].rstrip()
        cont = ln.endswith("^")
        if cont:
            ln = ln[:-1]
        chunks.append(ln.strip())
        i += 1
        if not cont:
            break
        while i < len(lines) and not lines[i].strip():     # «^» + пустая строка — продолжение
            i += 1
    joined = " ".join(c for c in chunks if c)
    idx = joined.lower().find(exe)
    rest = joined[idx + len(exe):]
    if rest.startswith('"'):
        rest = rest[1:]
    return rest.strip(), ENGINE_EXE[exe]


def extract_template(text: str) -> str:
    return extract(text)[0]


def load_strategy(path: Path, user: bool = False) -> Strategy:
    try:
        tpl, engine = extract(read_text(path))
        return Strategy(path.stem, path, tpl, user, engine=engine)
    except Exception as e:  # noqa: BLE001
        return Strategy(path.stem, path, "", user, error=str(e))


# ---------------------------------------------------------------- сортировка
def natural_key(name: str):
    """Та же логика, что в service.bat: числа дополняются нулями; general — первым."""
    base = name.lower()
    padded = re.sub(r"\d+", lambda m: m.group(0).zfill(8), base)
    return (0 if base == "general" else 1, padded)


# ---------------------------------------------------------------- токены / секции
def tokenize(template: str) -> list[str]:
    """Разбивает по пробелам вне кавычек, кавычки сохраняются внутри токена."""
    tokens, cur, q = [], [], False
    for ch in template:
        if ch == '"':
            q = not q
            cur.append(ch)
        elif ch.isspace() and not q:
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return [t for t in tokens if t not in ("^", "^^")]


def split_sections(tokens: list[str]) -> list[list[str]]:
    sections: list[list[str]] = [[]]
    for t in tokens:
        if t == "--new":
            sections.append([])
        elif t.startswith("--new="):                # zapret2: --new=ИМЯ — новый профиль с именем
            sections.append([f"--name={t.split('=', 1)[1]}"])
        else:
            sections[-1].append(t)
    return [s for s in sections if s] or [[]]


def template_to_editor(template: str) -> str:
    """Человекочитаемый вид: по параметру в строке, секции разделены строкой --new."""
    secs = split_sections(tokenize(template))
    out = []
    for i, sec in enumerate(secs):
        if i:
            out.append("--new")
        out.extend(sec)
    return "\n".join(out)


def editor_to_template(text: str) -> str:
    tokens: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("::"):
            continue
        tokens.extend(tokenize(s))
    # убираем повторные/крайние --new
    clean: list[str] = []
    for t in tokens:
        if t == "--new" and (not clean or clean[-1] == "--new"):
            continue
        clean.append(t)
    while clean and clean[-1] == "--new":
        clean.pop()
    return " ".join(clean)


def validate_template(template: str, bin_dir: Path, lists_dir: Path, engine: int = 1) -> list[str]:
    problems = []
    if not template.strip():
        return ["стратегия пустая"]
    secs = split_sections(tokenize(template))
    if engine == 2:
        if "--dpi-desync" in template:
            problems.append("параметры --dpi-desync от zapret 1.x не работают в zapret 2 — используйте "
                            "--lua-desync=...")
        for n, sec in enumerate(secs, 1):
            # секции-шаблоны (--template=...) и общий блок с --lua-init обходом не занимаются
            if any(t.startswith("--template") for t in sec) or not any(t.startswith("--lua-desync") for t in sec):
                continue
            if not any(t.startswith(("--filter-", "--wf-")) or t.startswith("%") for t in sec):
                problems.append(f"секция {n}: нет фильтра (--filter-tcp / --filter-udp)")
        if not any(t.startswith("--lua-desync") for t in tokenize(template)):
            problems.append("не задан ни один приём обхода (--lua-desync=...)")
    else:
        if "--lua-desync" in template or "--lua-init" in template:
            problems.append("параметры --lua-desync/--lua-init от zapret 2 не работают в zapret 1.x")
        for n, sec in enumerate(secs, 1):
            if not any(t.startswith(("--filter-", "--wf-")) for t in sec):
                problems.append(f"секция {n}: нет фильтра (--filter-tcp / --filter-udp)")
            if not any(t.startswith("--dpi-desync") for t in sec) and                     not any(t.startswith("--hostlist-domains=") for t in sec):
                # секция «только для этих адресов» без приёма — законный пропуск без обхода
                problems.append(f"секция {n}: не задан метод обхода (--dpi-desync=...)")
    lua_dir = bin_dir.parent / "lua"
    for m in re.finditer(r"%(BIN|LISTS|LUA)%([^\"\s]+)", template, flags=re.I):
        base = {"BIN": bin_dir, "LISTS": lists_dir, "LUA": lua_dir}[m.group(1).upper()]
        fname = m.group(2)
        if fname.lower().endswith("-user.txt"):
            continue
        if not (base / fname).exists():
            problems.append(f"файл не найден: {m.group(1).lower()}\\{fname}")
    for m in re.finditer(r"%[^%\s\"]+%", template):
        if m.group(0).lower() not in [p.lower() for p in PLACEHOLDERS]:
            problems.append(f"неизвестная переменная {m.group(0)}")
    return problems


# ---------------------------------------------------------------- подстановка
@dataclass
class ResolveContext:
    root: Path
    game_tcp: str = "12"
    game_udp: str = "12"
    extra: dict = field(default_factory=dict)
    yt_options: str = ""      # %YoutubeWSOptions% (zapret 2.x, режим YouTube WS)
    yt_profile: str = ""      # %YoutubeWSProfile%


def resolve(template: str, ctx: ResolveContext) -> str:
    root = str(ctx.root).rstrip("\\/")
    repl = {
        "%bin%": root + "\\bin\\",
        "%lists%": root + "\\lists\\",
        "%lua%": root + "\\lua\\",
        "%gamefiltertcp%": ctx.game_tcp,
        "%gamefilterudp%": ctx.game_udp,
        "%gamefilter%": ctx.game_tcp if ctx.game_tcp != "12" else ctx.game_udp,
        "%youtubewsoptions%": ctx.yt_options,
        "%youtubewsprofile%": ctx.yt_profile,
        "%~dp0": root + "\\",
    }

    def sub(m: re.Match) -> str:
        return repl.get(m.group(0).lower(), m.group(0))

    out = re.sub(r"%~dp0|%[A-Za-z]+%", sub, template)
    out = out.replace("^!", "!").replace("%%", "%")
    return re.sub(r"  +", " ", out).strip()     # пустые переменные (YouTube WS выкл.) оставляют пробелы


def normalize_cmd(cmd: str) -> list[str]:
    """Для сравнения командных строк: без кавычек, в нижнем регистре, без пути к exe и --chdir."""
    toks = [t.replace('"', "").lower() for t in tokenize(cmd)]
    if toks and toks[0].endswith(tuple(ENGINE_EXE)):
        toks = toks[1:]
    return [t for t in toks if t != "--chdir"]


# ---------------------------------------------------------------- запись батника
BAT_HEADER = """@echo off
chcp 65001 > nul
:: 65001 - UTF-8
:: Created with SimpleZapretGUI

cd /d "%~dp0"
call service.bat status_zapret
call service.bat check_updates
call service.bat load_game_filter
call service.bat load_user_lists
echo:

set "BIN=%~dp0bin\\"
set "LISTS=%~dp0lists\\"
cd /d %BIN%

"""

BAT_HEADER_2 = """@echo off
chcp 65001 > nul
:: 65001 - UTF-8
:: Created with SimpleZapretGUI

cd /d "%~dp0"
call service.bat status_zapret
call service.bat check_updates
call service.bat load_game_filter
call service.bat load_youtube_ws
call service.bat load_user_lists
echo:

set "BIN=%~dp0bin\\"
set "LISTS=%~dp0lists\\"
set "LUA=%~dp0lua\\"
cd /d %BIN%

"""


def build_bat(template: str, engine: int = 1) -> str:
    secs = split_sections(tokenize(template))
    lines = []
    for i, sec in enumerate(secs):
        body = " ".join(sec)
        if i == 0:
            body = f'start "zapret: %~n0" /min "%BIN%{EXE_OF[engine]}" ' + body
        if i < len(secs) - 1:
            body += " --new ^"
        lines.append(body)
    header = BAT_HEADER_2 if engine == 2 else BAT_HEADER
    return (header + "\n".join(lines) + "\n").replace("\n", "\r\n")


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(".")
    return name or "custom"
