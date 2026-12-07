"""Перевод приёмов обхода из синтаксиса zapret (winws.exe, 1.x) в zapret2 (winws2.exe, 2.x).

Подбор стратегии собирает варианты из «кирпичиков» в привычном виде --dpi-desync=... Чтобы не дублировать
весь перебор, для zapret 2.x каждая секция переводится в Lua-приёмы прямо перед запуском winws2:

    --dpi-desync=fake,multisplit --dpi-desync-fake-tls="%BIN%tls_clienthello_max_ru.bin"
    --dpi-desync-repeats=6 --dpi-desync-fooling=badseq --dpi-desync-split-pos=1
  →
    --payload=tls_client_hello,http_req
    --lua-desync=fake:blob=tls_onetrust:repeats=6:tcp_seq=-10000:tcp_ack=-66000
    --lua-desync=multisplit:pos=1

Соответствие взято из описаний функций в lua/zapret-antidpi.lua и lua/zapret-lib.lua (apply_fooling).
Фейки берутся по именам из lua/blobs.lua, который грузят все стратегии 2.x. Параметры, уже записанные
в синтаксисе zapret2 (--lua-desync, --payload ...), проходят без изменений.
"""
from __future__ import annotations

import re
from pathlib import Path

LUA_INIT = ("blobs.lua", "zapret-lib.lua", "zapret-antidpi.lua")
DEFAULT_FAKE_TLS = "fake_default_tls"         # встроенный в zapret2 фейковый ClientHello

# имена из blobs.lua zapret-discord-youtube 2.0.0 — запасной вариант, если файл не прочитался
_BLOBS_DEFAULT = {
    "ACTIVE_DISCORD_UDP.bin": "ACTIVE_DISCORD", "ACTIVE_GAME_UDP.bin": "ACTIVE_GAME",
    "quic_initial_www_google_com.bin": "quic_google", "stun.bin": "stun",
    "tls_clienthello_4pda_to.bin": "tls_4pda", "tls_clienthello_5ka_ru.bin": "tls_5ka",
    "tls_clienthello_max_ru.bin": "tls_onetrust", "tls_clienthello_sochi_park.bin": "tls_sochi_park",
    "tls_clienthello_www_google_com.bin": "tls_google", "tls_clienthello_www_sferum_ru.bin": "tls_sferum",
    "tls_clienthello_awswaf_com.bin": "tls_awswaf", "tls_clienthello_steam_chat_com.bin": "tls_steam_chat",
    "tls_clienthello_steamstatic_com.bin": "tls_steamstatic", "tls_clienthello_teamspeak_com.bin": "tls_teamspeak",
}

# способы «испортить» фейк: zapret --dpi-desync-fooling → аргументы apply_fooling в zapret2
# (значения badseq/ts — как умолчания zapret: --dpi-desync-badseq-increment / -ts-increment)
FOOL_V2 = {
    "badseq": "tcp_seq=-10000:tcp_ack=-66000",
    "ts": "tcp_ts=-600000",
    "md5sig": "tcp_md5",
    "badsum": "badsum",
    "datanoack": "tcp_flags_unset=ack",
}
_SPLITS = ("multisplit", "multidisorder")
_FAKED = ("fakedsplit", "fakeddisorder", "hostfakesplit")


def blob_names(lua_dir: Path) -> dict[str, str]:
    """Имя файла фейка → имя переменной в blobs.lua."""
    try:
        text = (lua_dir / "blobs.lua").read_text(encoding="utf-8", errors="ignore")
        found = {f: n for n, f in re.findall(r'^\s*([A-Za-z_]\w*)\s*=\s*"([^"]+\.bin)"', text, flags=re.M)}
        if found:
            return found
    except OSError:
        pass
    return dict(_BLOBS_DEFAULT)


def lua_init_args(lua_dir: Path) -> list[str]:
    return [f"--lua-init=@{lua_dir / name}" for name in LUA_INIT]


def _file_of(val: str) -> str:
    """'"%BIN%tls_x.bin"' / 'C:\\...\\bin\\tls_x.bin' → 'tls_x.bin'."""
    return re.split(r"[\\/%]", val.strip('"'))[-1]


def _add_ipid(tok: str) -> str:
    return tok if ":ip_id=" in tok or not tok.startswith("--lua-desync=") else tok + ":ip_id=zero"


def translate_section(tokens: list[str], blobs: dict[str, str]) -> list[str]:
    """Секция zapret 1.x → секция zapret2. Фильтры и списки не меняются, приёмы становятся --lua-desync."""
    desync, opts, rest = "", {}, []
    ipid = False
    for t in tokens:
        name, eq, val = t.partition("=")
        if name == "--dpi-desync":
            desync = val
        elif name.startswith("--dpi-desync-"):
            opts[name[len("--dpi-desync-"):]] = val
        elif name == "--ip-id" and val == "zero":
            ipid = True
        elif name in ("--wf-tcp", "--wf-udp") and eq:
            rest.append(f"{name}-out={val}")
        else:
            rest.append(t)
    if not desync:                                   # уже zapret2 (подсказка из готовой стратегии)
        return [_add_ipid(t) for t in rest] if ipid else rest

    def blob(file: str, default: str = DEFAULT_FAKE_TLS) -> str:
        return blobs.get(file, default) if file else default

    rep = opts.get("repeats", "1")
    rep_s = f":repeats={rep}" if rep.isdigit() and int(rep) > 1 else ""
    fool = [FOOL_V2[f] for f in opts.get("fooling", "").split(",") if f in FOOL_V2]
    if opts.get("autottl"):
        # как в zapret 1: если автоопределение TTL не удалось, фейк уходит с фиксированным TTL (по умолчанию 1)
        d = opts["autottl"].lstrip("-")
        t = opts.get("ttl") if opts.get("ttl", "0") != "0" else "1"
        fool += [f"ip_ttl={t}", f"ip6_ttl={t}", f"ip_autottl=-{d},3-20", f"ip6_autottl=-{d},3-20"]
    elif opts.get("ttl") and opts["ttl"] != "0":
        fool += [f"ip_ttl={opts['ttl']}", f"ip6_ttl={opts['ttl']}"]
    fool_s = "".join(":" + f for f in fool)
    ip_s = ":ip_id=zero" if ipid else ""
    pos = opts.get("split-pos", "2")
    first_pos = pos.split(",")[0]          # fakedsplit/fakeddisorder в zapret2 берут одну позицию
    ovl = opts.get("split-seqovl", "0")
    pattern = _file_of(opts["split-seqovl-pattern"]) if opts.get("split-seqovl-pattern") else ""
    fake = _file_of(opts["fake-tls"]) if opts.get("fake-tls") else ""

    out = ["--payload=tls_client_hello,http_req"]
    for mode in desync.split(","):
        if mode == "fake":
            out.append(f"--lua-desync=fake:blob={blob(fake)}{rep_s}{fool_s}{ip_s}")
        elif mode in _SPLITS:
            ov = ""
            if ovl.isdigit() and int(ovl) > 0:
                ov = f":seqovl={ovl}" + (f":seqovl_pattern={blobs[pattern]}" if pattern in blobs else "")
            out.append(f"--lua-desync={mode}:pos={pos}{ov}{ip_s}")
        elif mode in _FAKED:
            pos_s = "" if mode == "hostfakesplit" else f":pos={first_pos}"
            ov = ""
            if mode != "hostfakesplit" and ovl.isdigit() and int(ovl) > 0:
                ov = f":seqovl={ovl}" + (f":seqovl_pattern={blobs[pattern]}" if pattern in blobs else "")
            out.append(f"--lua-desync={mode}{pos_s}{ov}{rep_s}{fool_s}{ip_s}")
        elif mode:
            out.append(f"--lua-desync={mode}{ip_s}")
    return rest + out


def desync_funcs(tokens: list[str]) -> list[str]:
    """Названия Lua-приёмов секции: ['fake', 'multidisorder']."""
    return [t.split("=", 1)[1].split(":", 1)[0] for t in tokens if t.startswith("--lua-desync=")]


def is_native(tokens: list[str]) -> bool:
    """Вариант уже записан приёмами zapret2 (а не «кирпичиками» zapret 1.x)."""
    return any(t.startswith("--lua-desync=") for t in tokens) and not any(t.startswith("--dpi-desync") for t in tokens)


# ---------------------------------------------------------------- проверка вариантов
def _args(tok: str) -> tuple[str, dict]:
    """'--lua-desync=fake:blob=x:repeats=6:tcp_md5' → ('fake', {'blob': 'x', 'repeats': '6', 'tcp_md5': ''})."""
    body = tok.split("=", 1)[1] if "=" in tok else tok
    parts = body.split(":")
    out = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        out[k] = v
    return parts[0], out


def _first_pos(spec: str) -> int | None:
    first = spec.split(",")[0].strip()
    return int(first) if first.isdigit() else None


def valid(tokens: list[str]) -> bool:
    """Сочетания, которые zapret2 заведомо не выполнит (ошибки Lua видны только на пакетах, а не при запуске,
    поэтому такие варианты отсеиваем заранее, чтобы не тратить на них раунды)."""
    for t in tokens:
        if not t.startswith("--lua-desync="):
            continue
        fn, a = _args(t)
        if fn in ("multidisorder", "fakeddisorder") and a.get("seqovl", "0").isdigit()                 and int(a.get("seqovl", "0")) > 0:
            # у «обратных» нарезок seqovl должен быть меньше первой позиции — иначе zapret2 молча его
            # отменяет, и вариант совпадает с уже проверенным без перекрытия
            p = _first_pos(a.get("pos", "2"))
            if p is not None and int(a["seqovl"]) >= p:
                return False
    return True


# ---------------------------------------------------------------- собственные приёмы zapret2
# То, чего в zapret 1.x не было или что подбор раньше не перебирал: цепочки из нескольких фейков,
# фейк из настоящего ClientHello с подменой имени (tls_mod), фейк с «разрешённым» доменом (hostfakesplit),
# новые искажения (tcp_ts_up, tcp_seq=2). Значения — те же, что в стратегиях zapret-discord-youtube 2.x.
SNIS = ("www.google.com", "ya.ru")
HOSTS = ("www.google.com", "ya.ru", "mail.ru", "ozon.ru")
FOOL_SETS = {
    "badseq": "tcp_seq=-10000:tcp_ack=-66000",
    "ts": "tcp_ts=-600000",
    "seq2": "tcp_seq=2:tcp_ack=-66000:tcp_ts_up",
    "seq1000": "tcp_seq=1000:tcp_ack=-66000:tcp_ts_up",
}
FOOL_TEXT = {"badseq": "неверный номер пакета", "ts": "старая метка времени",
             "seq2": "сдвиг номера + метка времени вверх", "seq1000": "сдвиг номера 1000 + метка вверх"}
FUNC_TEXT = {"fake": "фейк", "multisplit": "нарезка", "multidisorder": "нарезка в обратном порядке",
             "fakedsplit": "нарезка с фейками", "fakeddisorder": "обратная нарезка с фейками",
             "hostfakesplit": "подмена имени сайта", "syndata": "данные в SYN"}
GLOBAL_BLOBS = ("--blob=zero4:0x00000000",)      # пустой фейк, на который ссылаются цепочки


def _fools(ts_enabled: bool) -> list[str]:
    return [k for k in FOOL_SETS if ts_enabled or "tcp_ts" not in FOOL_SETS[k]]


def native_candidates(ts_enabled: bool, blobs: set[str]) -> list[tuple[list[str], str]]:
    """[(параметры, описание)] — приёмы, которых нет в «кирпичиках» zapret 1.x."""
    out: list[tuple[list[str], str]] = []
    pl = "--payload=tls_client_hello"
    have = lambda b: b in blobs or b in ("fake_default_tls", "zero4")  # noqa: E731
    for fk in _fools(ts_enabled):
        f = FOOL_SETS[fk]
        for sni in SNIS:
            for rep in (6, 11):
                out.append(([pl, f"--lua-desync=fake:blob=zero4:{f}:repeats={rep}",
                             f"--lua-desync=fake:blob=fake_default_tls:tls_mod=rnd,dupsid,sni={sni}:{f}:repeats={rep}",
                             "--lua-desync=multidisorder:pos=1,midsld"],
                            f"фейки zero4 + ClientHello с именем {sni}, обратная нарезка, ×{rep}, {FOOL_TEXT[fk]}"))
            if have("tls_google"):
                out.append(([pl, f"--lua-desync=fake:blob=fake_default_tls:tls_mod=rnd,dupsid,sni={sni}:{f}:repeats=8",
                             "--lua-desync=multisplit:pos=1:seqovl=681:seqovl_pattern=tls_google"],
                            f"ClientHello с именем {sni} + нарезка с перекрытием 681, ×8, {FOOL_TEXT[fk]}"))
        for blob in ("tls_sferum", "tls_google", "fake_default_tls"):
            if have(blob):
                out.append(([pl, f"--lua-desync=fake:blob={blob}:{f}:repeats=6", "--lua-desync=multidisorder:pos=1,midsld"],
                            f"фейк {blob} + обратная нарезка, ×6, {FOOL_TEXT[fk]}"))
        for fpos in ("1", "midsld"):          # у fakedsplit одна позиция (список обрезается до первой)
            out.append(([pl, f"--lua-desync=fakedsplit:pos={fpos}:nofake4:{f}:repeats=8"],
                        f"нарезка с фейками (поз {fpos}), ×8, {FOOL_TEXT[fk]}"))
        for host in HOSTS:
            for rep in (1, 5):
                rs = f":repeats={rep}" if rep > 1 else ""
                out.append(([pl, f"--lua-desync=hostfakesplit:host={host}:{f}{rs}"],
                            f"подмена имени сайта на {host}" + (f", ×{rep}" if rep > 1 else "") + f", {FOOL_TEXT[fk]}"))
    return [(a, lbl) for a, lbl in out if valid(a)]


def label(tokens: list[str]) -> str:
    """Короткое описание приёма zapret2 для журнала и карточек."""
    bits = []
    for t in tokens:
        if not t.startswith("--lua-desync="):
            continue
        fn, a = _args(t)
        b = FUNC_TEXT.get(fn, fn)
        if fn == "fake":
            b += " " + ("ClientHello " + a["tls_mod"].split("sni=")[-1] if "tls_mod" in a and "sni=" in a["tls_mod"]
                        else a.get("blob", ""))
        if fn == "hostfakesplit" and a.get("host"):
            b += " " + a["host"]
        if a.get("repeats"):
            b += f" ×{a['repeats']}"
        bits.append(b)
    return " + ".join(bits) or "приём zapret2"


def neighbors(tokens: list[str], ts_enabled: bool = True, limit: int = 40) -> list[list[str]]:
    """Соседи приёма zapret2: меняем по одной оси — повторы, искажение, имя в фейке, содержимое фейка."""
    out, seen = [], {" ".join(tokens)}

    def add(new):
        k = " ".join(new)
        if k not in seen and valid(new):
            seen.add(k)
            out.append(new)

    fools = [FOOL_SETS[k] for k in _fools(ts_enabled)]
    for i, t in enumerate(tokens):
        if not t.startswith("--lua-desync="):
            continue
        fn, a = _args(t)
        if fn not in ("fake", "fakedsplit", "fakeddisorder", "hostfakesplit"):
            continue
        for rep in ("4", "6", "8", "11"):
            if a.get("repeats", "1") != rep:
                add(tokens[:i] + [re.sub(r":repeats=\d+|$", f":repeats={rep}", t, count=1)] + tokens[i + 1:])
        cur = next((f for f in FOOL_SETS.values() if f in t), "")
        for f in fools:
            if f != cur:
                nt = t.replace(cur, f) if cur else t + ":" + f
                add(tokens[:i] + [nt] + tokens[i + 1:])
        if fn == "fake" and "sni=" in t:
            for sni in SNIS:
                if f"sni={sni}" not in t:
                    add(tokens[:i] + [re.sub(r"(?<=[:,=])sni=[^:,]+", f"sni={sni}", t)] + tokens[i + 1:])
        if fn == "hostfakesplit":
            for h in HOSTS:
                if f"host={h}" not in t:
                    add(tokens[:i] + [re.sub(r"(?<=:)host=[^:]+", f"host={h}", t)] + tokens[i + 1:])
    # одновременное изменение повторов во всех фейках цепочки (так их обычно и усиливают)
    for rep in ("8", "11"):
        new = [re.sub(r":repeats=\d+", f":repeats={rep}", t) if t.startswith("--lua-desync=fake") else t
               for t in tokens]
        add(new)
    return out[:limit]
