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
        fool.append(f"ip_autottl=-{opts['autottl'].lstrip('-')},3-20")
    elif opts.get("ttl") and opts["ttl"] != "0":
        fool.append(f"ip_ttl={opts['ttl']}")
    fool_s = "".join(":" + f for f in fool)
    ip_s = ":ip_id=zero" if ipid else ""
    pos = opts.get("split-pos", "2")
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
            pos_s = "" if mode == "hostfakesplit" else f":pos={pos}"
            out.append(f"--lua-desync={mode}{pos_s}{rep_s}{fool_s}{ip_s}")
        elif mode:
            out.append(f"--lua-desync={mode}{ip_s}")
    return rest + out


def desync_funcs(tokens: list[str]) -> list[str]:
    """Названия Lua-приёмов секции: ['fake', 'multidisorder']."""
    return [t.split("=", 1)[1].split(":", 1)[0] for t in tokens if t.startswith("--lua-desync=")]
