"""Автоматический подбор стратегии под сеть пользователя — комбинаторный поиск.

Подбор НЕ копирует готовые стратегии, а собирает приём обхода из элементарных «кирпичиков»
и находит сочетание, которое пробивает DPI именно у этого провайдера. Оси перебора:
  • метод рассинхронизации (fake / multisplit / multidisorder / fakedsplit / fakeddisorder);
  • содержимое фейкового пакета — ВСЕ .bin из папки bin (google, max.ru, sferum, 5ka, 4pda, sochi…),
    у российских ТСПУ часто работает только «отечественный» ClientHello;
  • число повторов фейка (1, 2, 6, 8, 11 — многие ТСПУ ловят лишь при многих повторах);
  • позиция и перекрытие нарезки (seqovl), способ «испортить» фейк (badseq, ts, md5sig…), TTL.

Чтобы это не превратилось в часы перебора:
1. Много вариантов за один запуск winws: ТСПУ решает судьбу соединения по имени сайта (SNI) в первом
   пакете, а winws держит много секций с фильтром по домену. На разных заблокированных адресах группы
   одновременно проверяются разные варианты — один раунд (~3 с) проверяет десятки.
2. Быстрый отсев (только установление TLS), полная проверка (TLS 1.2/1.3, обрыв 16 КБ, трижды) —
   лишь для прошедших отсев; финалисты разных групп проверяются одновременно.
3. «Умная лесенка»: сначала по отдельности выясняем, какой МЕТОД и какой ФЕЙК вообще что-то дают,
   затем комбинируем повторы/seqovl/искажение/TTL ВОКРУГ найденного — без комбинаторного взрыва.
4. Готовые стратегии в поиске не участвуют вовсе — приём собирается с нуля. Они используются
   только для честного итогового сравнения с лучшей по автотесту.
5. Найденный приём докручивается по соседним значениям осей ради большей стабильности.
6. Неподдерживаемые этой сборкой winws параметры находятся делением пачки пополам и запоминаются.

В конце из победителей собирается полная стратегия в формате zapret-discord-youtube и честно
сравнивается с лучшей по автотесту стратегией на тех же целях.

Если автотест уже запускался, подбор сначала опирается на его результаты (knowledge.py): основой берётся
стратегия, открывшая больше всего адресов, недостающие адреса закрываются приёмами из тех стратегий, где
они у пользователя открылись (отдельными секциями только для этих адресов), а перебор с нуля идёт лишь
для адресов, которые не открыла ни одна стратегия.

zapret 2.x (winws2.exe) понимает только Lua-приёмы (--lua-desync=...). Перебор по-прежнему ведётся
в «кирпичиках» zapret 1.x, а перед запуском winws2 и при сборке итоговой стратегии каждая секция
переводится в синтаксис zapret2 (см. engine2.py).
"""
from __future__ import annotations

import random
import re
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import engine2, knowledge, log, winutil
from .lists import ListManager
from .strategy import ResolveContext, resolve, split_sections, tokenize
from .tester import check_https as _check_https_raw, resolve_all_ipv4

# Адреса сайтов определяются ОДИН раз за подбор: при десятках одновременных соединений Windows
# начинает отвечать на DNS-запросы отказом, и рабочий вариант проваливался бы из-за «DNS», а не DPI.
_PIN: dict[str, list] = {}               # адрес сайта -> все его IPv4 (чередуются, как в браузере)


def check_https(host, path, version, timeout, read_body=0):
    return _check_https_raw(host, path, version, timeout, read_body, ip=_PIN.get(host))


def pin_hosts(hosts) -> dict[str, Optional[str]]:
    """Определить и запомнить IPv4 для каждого адреса (параллельно). None — адрес не определился."""
    hosts = [h for h in dict.fromkeys(hosts) if h not in _PIN]
    with ThreadPoolExecutor(max_workers=8) as ex:          # умеренно: сам DNS тоже не любит шторм
        for h, ips in zip(hosts, ex.map(resolve_all_ipv4, hosts)):
            if ips:
                _PIN[h] = ips
    return {h: _PIN.get(h) for h in hosts}

# ---------------------------------------------------------------- группы ресурсов
DISCORD_DOMAINS = ["discord.com", "discord.gg", "discordapp.com", "discordapp.net", "discord.media",
                   "discord.co", "discord.dev", "discord.new", "discord.gift", "discordstatus.com",
                   "dis.gd", "discordcdn.com"]
YOUTUBE_DOMAINS = ["youtube.com", "youtu.be", "ytimg.com", "ggpht.com", "googlevideo.com",
                   "youtubei.googleapis.com", "yt3.ggpht.com", "googleusercontent.com"]
SKIP_FOR_SITES = ("discord", "dis.gd", "youtube", "ytimg", "ggpht", "googlevideo", "google", "gstatic",
                  "cloudflare", "cloudfront", "encryptedsni", "dns.", "doh.", "quad9", "nextdns")
# так провайдерский DPI блокирует TLS: сбрасывает соединение, молчит или обрывает после ~16 КБ.
# Ошибка сертификата или DNS — не блокировка, такой сайт для проверки не годится.
BLOCKED_CODES = ("RESET", "TIMEOUT", "CUT")
SITE_STATUS = {
    "OK": ("открывается", "ok"),
    "RESET": ("заблокирован — соединение сбрасывается", "blocked"),
    "TIMEOUT": ("заблокирован — нет ответа", "blocked"),
    "CUT": ("заблокирован — обрыв после 16 КБ", "blocked"),
    "SSL": ("ошибка сертификата — для проверки не подходит", "skip"),
    "DNS": ("адрес не найден — для проверки не подходит", "skip"),
    "UNSUP": ("открывается", "ok"),
}


@dataclass
class Group:
    key: str
    title: str
    targets: list[str]                       # что проверяем
    filter_domains: list[str]                # на что действует winws во время проверки
    big: set = field(default_factory=set)    # где проверяем обрыв после 16 КБ
    probes: list = field(default_factory=list)  # адреса для быстрого отсева (каждый — свой вариант)
    # параметры, с которыми секция группы стоит в итоговой стратегии: проверять нужно в тех же условиях
    extra: list = field(default_factory=list)
    # если DNS не отдал адрес сайта группы — берём адрес другого её сервера (тот же фронтенд, другое имя)
    ip_donors: list = field(default_factory=list)


def default_groups() -> dict[str, Group]:
    return {
        "youtube": Group("youtube", "YouTube",
                         ["www.youtube.com", "i.ytimg.com", "redirector.googlevideo.com", "www.gstatic.com"],
                         YOUTUBE_DOMAINS + ["gstatic.com"], {"www.youtube.com"},
                         ["www.youtube.com", "i.ytimg.com", "redirector.googlevideo.com", "m.youtube.com",
                          "yt3.ggpht.com", "music.youtube.com", "s.ytimg.com", "youtubei.googleapis.com"],
                         ["--ip-id=zero"],        # секция Google в стратегии всегда с --ip-id=zero
                         # фронтенды Google обслуживают все домены YouTube — их адрес годится для www.youtube.com
                         ["youtubei.googleapis.com", "yt3.ggpht.com", "i.ytimg.com", "www.gstatic.com"]),
        "discord": Group("discord", "Discord",
                         ["discord.com", "gateway.discord.gg", "cdn.discordapp.com", "updates.discord.com"],
                         DISCORD_DOMAINS, {"discord.com"},
                         ["discord.com", "gateway.discord.gg", "cdn.discordapp.com", "media.discordapp.net",
                          "dl.discordapp.net", "discord.gg", "discordstatus.com"]),
        "cloudflare": Group("cloudflare", "Cloudflare", ["www.cloudflare.com", "cdnjs.cloudflare.com"],
                            ["cloudflare.com"], {"www.cloudflare.com"},
                            ["www.cloudflare.com", "cdnjs.cloudflare.com", "dash.cloudflare.com",
                             "developers.cloudflare.com", "blog.cloudflare.com"]),
        "sites": Group("sites", "Другие сайты", [], [], set()),
    }


# ---------------------------------------------------------------- проверки
@dataclass
class Probe:
    ok: int = 0
    total: int = 0
    time: float = 0.0
    fails: list = field(default_factory=list)
    start_failed: bool = False       # стратегия не запустилась — результат проверки ничего не значит

    @property
    def perfect(self) -> bool:
        return self.total > 0 and self.ok == self.total

    @property
    def score(self) -> float:
        return self.ok / self.total if self.total else 0.0


def _resolves(host: str) -> bool:
    if host in _PIN:
        return True
    ips = resolve_all_ipv4(host)
    if ips:
        _PIN[host] = ips
        return True
    return False


def site_pool(lists_dir, limit: int = 40) -> list[str]:
    """Сайты из списка обхода, среди которых подбор ищет заблокированные («Другие сайты»).

    Discord, YouTube/Google, Cloudflare и DNS-сервисы исключены — для них свои группы.
    """
    lm = ListManager(lists_dir)
    general = [e.value for e in lm.entries("general")]
    own = [e.value for c in lm.categories() if c.custom and c.target == "general" for e in lm.entries(c.key)]
    pool, seen = [], set()
    for d in own + general:                           # свои сайты пользователя — в первую очередь
        d = d.lstrip("^").lower()
        if d in seen or d.count(".") < 1 or any(s in d for s in SKIP_FOR_SITES):
            continue
        seen.add(d)
        pool.append(d)
    head, tail = pool[:len(own)], pool[len(own):]
    random.Random(7).shuffle(tail)
    return (head + tail)[:limit]


def check_site(domain: str, timeout: float = 3.0) -> str:
    """OK — открывается, DNS — адрес не найден, иначе — код ошибки (сайт заблокирован)."""
    if not _resolves(domain):
        return "DNS"
    return check_https(domain, "/", ssl.TLSVersion.TLSv1_3, timeout, 0)


def probe_group(g: Group, timeout: float, cancel: threading.Event, retry: bool = False) -> Probe:
    """TLS 1.2 + TLS 1.3 для каждой цели, для «больших» — ещё загрузка ~64 КБ (обрыв 16 КБ).
    retry — упавшую проверку повторить один раз (для проверки стратегии целиком, где важен итог, а не
    устойчивость отдельного варианта)."""
    jobs = []
    for host in g.targets:
        jobs.append((host, "TLS1.2", ssl.TLSVersion.TLSv1_2, 0))
        jobs.append((host, "TLS1.3", ssl.TLSVersion.TLSv1_3, 0))
        if host in g.big:
            jobs.append((host, "HTTP", None, 64 * 1024))
    pr = Probe()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=min(16, len(jobs) or 1)) as ex:
        futs = [(h, lab, ex.submit(check_https, h, "/", v, timeout, body)) for h, lab, v, body in jobs]
        for h, lab, f in futs:
            if cancel.is_set():
                break
            try:
                r = f.result()
            except Exception:  # noqa: BLE001
                r = "ERROR"
            if retry and r not in ("OK", "UNSUP", "CERT", "DNS") and not cancel.is_set():
                v = next((v for hh, lab2, v, _b in jobs if hh == h and lab2 == lab), None)
                body = 64 * 1024 if lab == "HTTP" else 0
                try:
                    r = check_https(h, "/", v, timeout, body)
                except Exception:  # noqa: BLE001
                    pass
            if r in ("UNSUP", "CERT"):
                continue
            pr.total += 1
            if r == "OK":
                pr.ok += 1
            else:
                pr.fails.append(f"{h} {lab}: {r}")
    pr.time = time.time() - t0
    return pr


# ---------------------------------------------------------------- варианты
@dataclass
class Candidate:
    args: list[str]          # параметры в виде шаблона (%BIN% ...)
    label: str               # понятное описание
    cost: int                # «сложность» — при равенстве выбираем более простой
    phase: str

    def key(self) -> str:
        return " ".join(self.args)


GOOGLE_TLS = '"%BIN%tls_clienthello_www_google_com.bin"'
PDA_TLS = '"%BIN%tls_clienthello_4pda_to.bin"'

SPLITS_TLS = ["2", "1", "sniext+1", "sniext+4", "host+1", "midsld", "1,midsld",
              "1,sniext+1,host+1,midsld-2,midsld,midsld+2,endhost-1"]
FOOLINGS = ["badseq", "ts", "md5sig", "badsum", "datanoack"]
FOOL_TEXT = {"badseq": "неверный номер пакета", "ts": "старая метка времени", "md5sig": "подпись MD5",
             "badsum": "неверная контрольная сумма", "datanoack": "без флага ACK"}
DESYNC_TEXT = {"multisplit": "нарезка", "multidisorder": "нарезка в обратном порядке", "fake": "фейк",
               "fakedsplit": "нарезка с фейками", "fakeddisorder": "обратная нарезка с фейками",
               "hostfakesplit": "подмена имени сайта"}


def _desync_label(desync: str) -> str:
    return " + ".join(DESYNC_TEXT.get(d, d) for d in desync.split(","))


def _has(desync: str, *names) -> bool:
    parts = desync.split(",")
    return any(n in parts for n in names)


# Содержимое фейка решает исход у российских ТСПУ: для многих провайдеров работает только
# «отечественный» ClientHello (max.ru, sferum, 5ka…), поэтому перебираем их все, а не только google.
FAKE_TLS = [
    ("tls_clienthello_www_google_com.bin", "google"),
    ("tls_clienthello_max_ru.bin", "max.ru"),
    ("tls_clienthello_www_sferum_ru.bin", "sferum"),
    ("tls_clienthello_5ka_ru.bin", "5ka"),
    ("tls_clienthello_4pda_to.bin", "4pda"),
    ("tls_clienthello_sochi_park.bin", "sochi"),
]
REPEATS = [1, 2, 6, 8, 11]        # число повторов фейка: ТСПУ часто ловят лишь при многих повторах
SPLIT_POS = ["1", "2", "midsld", "sniext+1", "host+1", "1,midsld"]
SEQOVL = ["0", "1", "336", "568", "664", "681"]       # перекрытие sequence
FOOL = ["none", "badseq", "ts", "md5sig", "badsum", "datanoack"]
TTL = ["0", "1", "2", "3", "4", "5", "6", "a2", "a3", "a4"]   # aN = autottl -N


def _bins_present(bin_dir) -> set:
    try:
        return {p.name for p in bin_dir.glob("*.bin")}
    except Exception:
        return set()


FAKE_SHORT = {f: n for f, n in FAKE_TLS}


def axis_label(desync, fake, rep, pos, ovl, fool, ttl) -> str:
    bits = [_desync_label(desync)]
    if fake:
        bits.append("шаблон " + FAKE_SHORT.get(fake, fake.replace("tls_clienthello_", "").replace(".bin", "")))
    if rep and rep != 1:
        bits.append(f"×{rep}")
    if pos and _has(desync, "multisplit", "multidisorder", "fakedsplit", "fakeddisorder"):
        bits.append("поз " + pos)
    if ovl and ovl != "0":
        bits.append("seqovl " + ovl)
    if fool and fool != "none":
        bits.append(FOOL_TEXT.get(fool, fool))
    if ttl and ttl != "0":
        bits.append(("авто-TTL −" + ttl[1:]) if ttl.startswith("a") else "TTL " + ttl)
    return ", ".join(bits)


def make_candidate(desync, fake="", rep=1, pos="1", ovl="0", fool="none", ttl="0",
                   bin_dir=None) -> Optional[Candidate]:
    """Собрать вариант из элементарных «кирпичиков». None — если нужного .bin нет в сборке."""
    args = [f"--dpi-desync={desync}"]
    split = _has(desync, "multisplit", "multidisorder", "fakedsplit", "fakeddisorder")
    if split:
        args.append(f"--dpi-desync-split-pos={pos}")
        if ovl and ovl != "0":
            args.append(f"--dpi-desync-split-seqovl={ovl}")
            if fake:
                args.append(f'--dpi-desync-split-seqovl-pattern="%BIN%{fake}"')
    if _has(desync, "fake") and fake:
        args.append(f'--dpi-desync-fake-tls="%BIN%{fake}"')
    if fake and bin_dir is not None and fake not in _bins_present(bin_dir):
        return None
    if rep and rep != 1:
        args.append(f"--dpi-desync-repeats={rep}")
    if fool and fool != "none":
        args.append(f"--dpi-desync-fooling={fool}")
    if ttl and ttl != "0":
        if ttl.startswith("a"):
            args += ["--dpi-desync-ttl=1", f"--dpi-desync-autottl=-{ttl[1:]}"]
        else:
            args.append(f"--dpi-desync-ttl={ttl}")
    cost = len(args) + (REPEATS.index(rep) if rep in REPEATS else 0)
    return Candidate(args, axis_label(desync, fake, rep, pos, ovl, fool, ttl), cost, "перебор")


def axis_pools(ts_enabled: bool, bin_dir, engine: int = 1,
               blobs: Optional[set] = None) -> list[tuple[str, list[Candidate]]]:
    """«Лесенка»: сначала каждую ось по отдельности (быстрый отсев), сильные сочетаем потом.

    Возвращает именованные этапы по возрастанию стоимости. Runner комбинирует находки сам.
    """
    bins = _bins_present(bin_dir)
    fakes = [(f, n) for f, n in FAKE_TLS if f in bins] or [("tls_clienthello_www_google_com.bin", "google")]
    seen: set = set()

    def uniq(cands):
        out = []
        for c in cands:
            if c and c.key() not in seen:
                seen.add(c.key())
                out.append(c)
        return out

    stages: list[tuple[str, list[Candidate]]] = []
    # 1. базовые методы без фейка — какой вообще тип рассинхронизации пробивает DPI
    base = []
    for desync in ("multisplit", "multidisorder", "fake", "fakedsplit", "fakeddisorder"):
        for pos in ("1", "midsld", "2"):
            base.append(make_candidate(desync, pos=pos, bin_dir=bin_dir))
    stages.append(("метод рассинхронизации", uniq(base)))
    if engine == 2:
        # приёмы, которые есть только в zapret2: цепочки фейков, tls_mod, hostfakesplit, новые искажения
        native = [Candidate(a, lbl, len(a) + 2, "zapret2")
                  for a, lbl in engine2.native_candidates(ts_enabled, blobs or set())]
        stages.append(("приёмы zapret2", uniq(native)))
    # 2. фейк + содержимое: для fake/fakedsplit прогоняем все .bin с умеренными повторами
    fk = []
    for desync in ("fake", "fakedsplit", "fake,multisplit"):
        for fake, _n in fakes:
            for rep in (6, 11):
                fk.append(make_candidate(desync, fake=fake, rep=rep, pos="1", bin_dir=bin_dir))
    stages.append(("содержимое фейка", uniq(fk)))
    # 3. нарезка с перекрытием и шаблоном-фейком
    ov = []
    for desync in ("multisplit", "multidisorder"):
        for pos in ("1", "2"):
            for ovl in ("1", "568", "664", "681"):
                for fake, _n in fakes[:3]:
                    ov.append(make_candidate(desync, fake=fake, pos=pos, ovl=ovl, bin_dir=bin_dir))
    stages.append(("перекрытие sequence", uniq(ov)))
    # 4. способы «испортить» фейк
    fo = []
    for fool in FOOL[1:]:
        if fool == "ts" and not ts_enabled:
            continue
        for desync in ("fake", "fake,multisplit"):
            for fake, _n in fakes[:3]:
                fo.append(make_candidate(desync, fake=fake, rep=6, fool=fool, pos="1", bin_dir=bin_dir))
    stages.append(("искажение фейка", uniq(fo)))
    # 5. TTL
    tt = []
    for ttl in TTL[1:]:
        for fake, _n in fakes[:2]:
            tt.append(make_candidate("fake", fake=fake, rep=6, ttl=ttl, bin_dir=bin_dir))
    stages.append(("TTL", uniq(tt)))
    return stages


def promising_fakes(cands_passed: list[Candidate]) -> list[str]:
    """Из прошедших отсев вариантов — какие .bin-фейки реально работают (их и крутим дальше)."""
    fakes = []
    for c in cands_passed:
        for t in c.args:
            if t.startswith("--dpi-desync-fake-tls=") or t.startswith("--dpi-desync-split-seqovl-pattern="):
                f = t.split("%BIN%", 1)[1].rstrip('"')
                if f not in fakes:
                    fakes.append(f)
    return fakes


def promising_desyncs(cands_passed: list[Candidate]) -> list[str]:
    out = []
    for c in cands_passed:
        d = next((t.split("=", 1)[1] for t in c.args if t.startswith("--dpi-desync=")), "")
        if d and d not in out:
            out.append(d)
    return out


def combo_stage(fakes: list[str], desyncs: list[str], ts_enabled: bool, bin_dir,
                thorough: bool) -> list[Candidate]:
    """Главный комбинаторный этап: вокруг работающих фейков и методов крутим повторы, seqovl,
    искажение и TTL ВМЕСТЕ. Запускается только для перспективных фейков, поэтому не взрывается."""
    if not fakes:
        # ни один шаблон не прошёл простой отсев — пробуем все доступные .bin
        fakes = [f for f, _n in FAKE_TLS if bin_dir is None or f in _bins_present(bin_dir)]
        fakes = fakes or ["tls_clienthello_www_google_com.bin"]
    if not desyncs:
        desyncs = ["fake", "fake,multisplit"]
    reps = REPEATS if thorough else [2, 6, 8, 11]
    ttls = ["0"] + (TTL[1:] if thorough else ["2", "3", "4", "5", "a2", "a3"])
    fools = FOOL if ts_enabled else [f for f in FOOL if f != "ts"]
    out = []
    for desync in desyncs:
        split = _has(desync, "multisplit", "multidisorder", "fakedsplit", "fakeddisorder")
        ovls = (["0", "568", "664", "681"] if split else ["0"])
        for fake in fakes:
            for rep in reps:
                for fool in fools:
                    for ttl in ttls:
                        for ovl in ovls:
                            out.append(make_candidate(desync, fake=fake, rep=rep, pos="1", ovl=ovl,
                                                      fool=fool, ttl=ttl, bin_dir=bin_dir))
    out = [c for c in out if c]
    # от простого к сложному; в худшем случае ограничиваем объём, чтобы подбор не растянулся на часы
    out.sort(key=lambda c: c.cost)
    return out[:1200 if thorough else 600]


def _axes_of(c: Candidate) -> dict:
    """Разобрать вариант обратно на оси (метод, фейк, повторы, позиция, seqovl, искажение, TTL)."""
    ax = {"desync": "fake", "fake": "", "rep": 1, "pos": "1", "ovl": "0", "fool": "none", "ttl": "0"}
    for t in c.args:
        name, _, val = t.partition("=")
        if name == "--dpi-desync":
            ax["desync"] = val
        elif name in ("--dpi-desync-fake-tls", "--dpi-desync-split-seqovl-pattern") and "%BIN%" in val and not ax["fake"]:
            ax["fake"] = val.split("%BIN%", 1)[1].rstrip('"')
        elif name == "--dpi-desync-repeats":
            ax["rep"] = int(val) if val.isdigit() else 1
        elif name == "--dpi-desync-split-pos":
            ax["pos"] = val
        elif name == "--dpi-desync-split-seqovl":
            ax["ovl"] = val
        elif name == "--dpi-desync-fooling":
            ax["fool"] = val
        elif name == "--dpi-desync-autottl":
            ax["ttl"] = "a" + val.lstrip("-")
        elif name == "--dpi-desync-ttl" and ax["ttl"] == "0":
            ax["ttl"] = val
    return ax


_TS = {"on": True}       # включены ли TCP timestamps в Windows (без них искажение tcp_ts не работает)


def _native_neighbors(c: Candidate, limit: int) -> list[Candidate]:
    return [Candidate(n, engine2.label(n), len(n), "доводка")
            for n in engine2.neighbors(c.args, ts_enabled=_TS["on"], limit=limit)]


def near_miss_candidates(c: Candidate, bin_dir, limit: int = 40) -> list[Candidate]:
    """Соседи «почти рабочего» варианта: меняем по одной-две оси, от ближайших к дальним.

    Так подбор доходит, например, от «фейк + нарезка, google ×6, ts» до «… seqovl 681, ×8» —
    именно таких небольших доводок обычно и не хватает до 100%.
    """
    if engine2.is_native(c.args):
        return _native_neighbors(c, limit)
    ax = _axes_of(c)
    desyncs = [ax["desync"]] + [d for d in ("fake,multisplit", "fake,multidisorder", "fakedsplit")
                                if d != ax["desync"] and _has(ax["desync"], "fake")]
    fakes = [ax["fake"]] + [f for f, _n in FAKE_TLS[:3] if f != ax["fake"]]
    reps = sorted({ax["rep"], 6, 8, 11})
    fools = [ax["fool"]] + [f for f in ("ts", "badseq", "none") if f != ax["fool"]]
    out, seen = [], {c.key()}
    for d in desyncs:
        split = _has(d, "multisplit", "multidisorder", "fakedsplit", "fakeddisorder")
        ovls = [ax["ovl"]] + ([o for o in ("681", "664", "568") if o != ax["ovl"]] if split else [])
        for f in fakes:
            for rp in reps:
                for fo in fools:
                    for ov in ovls:
                        cand = make_candidate(d, fake=f, rep=rp, pos=ax["pos"], ovl=ov, fool=fo,
                                              ttl=ax["ttl"], bin_dir=bin_dir)
                        if not cand or cand.key() in seen:
                            continue
                        seen.add(cand.key())
                        dist = ((d != ax["desync"]) + (f != ax["fake"]) + (rp != ax["rep"])
                                + (fo != ax["fool"]) + (ov != ax["ovl"]))
                        out.append((dist, cand.cost, cand))
    out.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in out[:limit]]


def strengthen_candidates(c: Candidate, bin_dir) -> list[Candidate]:
    """«Усилить» приём, который проходит на грани: больше повторов фейка и перекрытие с шаблоном.
    Так обычно и доводят нестабильный обход видеопотока до надёжного (например, ×6 → ×8 + seqovl 681)."""
    if engine2.is_native(c.args):
        return _native_neighbors(c, 12)
    ax = _axes_of(c)
    out, seen = [], {c.key()}
    desyncs = [ax["desync"]]
    if ax["desync"] == "fake":
        desyncs.append("fake,multisplit")              # у одиночного фейка перекрытия нет — добавим нарезку
    for d in desyncs:
        split = _has(d, "multisplit", "multidisorder", "fakedsplit", "fakeddisorder")
        for rp in (8, 11):
            if rp <= ax["rep"]:
                continue
            for ov in (["681", "664"] if split else ["0"]):
                for f in [ax["fake"]] + [x for x, _n in FAKE_TLS[:2] if x != ax["fake"]]:
                    cand = make_candidate(d, fake=f, rep=rp, pos=ax["pos"], ovl=ov, fool=ax["fool"],
                                          ttl=ax["ttl"], bin_dir=bin_dir)
                    if cand and cand.key() not in seen:
                        seen.add(cand.key())
                        out.append(cand)
    return out


def refine_candidates(winner: Candidate, bin_dir) -> list[Candidate]:
    """Докрутить найденный приём по соседним значениям осей — вдруг станет ещё стабильнее.

    Разбираем аргументы победителя и варьируем повторы, seqovl, fooling и содержимое вокруг них.
    """
    if engine2.is_native(winner.args):
        return _native_neighbors(winner, 24)
    desync = next((t.split("=", 1)[1] for t in winner.args if t.startswith("--dpi-desync=")), "fake")
    cur_fake = ""
    for t in winner.args:
        if t.startswith("--dpi-desync-fake-tls="):
            cur_fake = t.split("%BIN%", 1)[1].rstrip('"')
    pos = next((t.split("=", 1)[1] for t in winner.args if t.startswith("--dpi-desync-split-pos=")), "1")
    ovl = next((t.split("=", 1)[1] for t in winner.args if t.startswith("--dpi-desync-split-seqovl=")), "0")
    fool = next((t.split("=", 1)[1] for t in winner.args if t.startswith("--dpi-desync-fooling=")), "none")
    out, seen = [], {winner.key()}
    for rep in REPEATS:
        for ov in ({ovl, "0", "664", "681"} if "multisplit" in desync or "multidisorder" in desync else {ovl}):
            for fo in {fool, "none", "ts", "badseq"}:
                c = make_candidate(desync, fake=cur_fake, rep=rep, pos=pos, ovl=ov, fool=fo, bin_dir=bin_dir)
                if c and c.key() not in seen:
                    seen.add(c.key())
                    out.append(c)
    return out[:24]


# ---------------------------------------------------------------- итоговая стратегия
LG = '"%LISTS%'
GEN = (f'--hostlist={LG}list-general.txt" --hostlist={LG}list-general-user.txt" '
       f'--hostlist-exclude={LG}list-exclude.txt" --hostlist-exclude={LG}list-exclude-user.txt" '
       f'--ipset-exclude={LG}ipset-exclude.txt" --ipset-exclude={LG}ipset-exclude-user.txt"')
EXCL = (f'--hostlist-exclude={LG}list-exclude.txt" --hostlist-exclude={LG}list-exclude-user.txt" '
        f'--ipset-exclude={LG}ipset-exclude.txt" --ipset-exclude={LG}ipset-exclude-user.txt"')
STD_SITES = ('--dpi-desync=multisplit --dpi-desync-split-seqovl=568 --dpi-desync-split-pos=1 '
             f'--dpi-desync-split-seqovl-pattern={PDA_TLS}')
STD_GOOGLE = ('--dpi-desync=multisplit --dpi-desync-split-seqovl=681 --dpi-desync-split-pos=1 '
              f'--dpi-desync-split-seqovl-pattern={GOOGLE_TLS}')


# параметры приёма в секции готовой стратегии: zapret 1.x (--dpi-desync...) и zapret2 (--payload/--lua-desync)
DESYNC_PREFIXES = ("--dpi-desync", "--orig-", "--dup", "--payload", "--lua-desync", "--out-range")


def section_args(template: str) -> dict[str, str]:
    """Приёмы обхода по секциям готовой стратегии: google, general, ipset (TCP), media (discord.media)."""
    out: dict[str, str] = {}
    for sec in split_sections(tokenize(template)):
        text = " ".join(sec)
        if "--filter-udp" in text and "--filter-tcp" not in text:
            continue
        args = " ".join(t for t in sec if t.startswith(DESYNC_PREFIXES))
        if not args:
            continue
        if "list-google.txt" in text:
            out.setdefault("google", args)
        elif "list-general.txt" in text:
            out.setdefault("general", args)
        elif "ipset-all.txt" in text and "GameFilter" not in text:
            out.setdefault("ipset", args)
        elif "discord.media" in text:
            out.setdefault("media", args)
    return out


def all_section_args(template: str) -> dict[str, list[str]]:
    """Как section_args, но все секции каждого вида (у стратегий бывает по несколько)."""
    out: dict[str, list[str]] = {}
    for sec in split_sections(tokenize(template)):
        text = " ".join(sec)
        if "--filter-udp" in text and "--filter-tcp" not in text:
            continue
        args = " ".join(t for t in sec if t.startswith(DESYNC_PREFIXES))
        if not args:
            continue
        kind = ("google" if "list-google.txt" in text else "general" if "list-general.txt" in text else
                "ipset" if "ipset-all.txt" in text and "GameFilter" not in text else
                "media" if "discord.media" in text else "")
        if kind and args not in out.setdefault(kind, []):
            out[kind].append(args)
    return out


POOL_KINDS = {"youtube": ("google", "general"), "discord": ("general", "media"),
              "cloudflare": ("ipset", "general"), "sites": ("general", "ipset")}


def build_pool(key: str, named_templates: list[tuple[str, str]], ts_enabled: bool,
               thorough: bool, bin_dir=None, engine: int = 1,
               blobs: Optional[set] = None) -> list[tuple[str, list[Candidate]]]:
    """Этапы перебора для группы: сначала самые вероятные приёмы, затем систематические оси.

    Возвращает список (название этапа, варианты). Runner идёт по этапам и внутри каждого проверяет
    варианты пачками; найдя рабочий, может докрутить его соседними значениями (refine_candidates).

    Секции готовых стратегий добавляются только как ОДИН быстрый этап-подсказка, а не как основа:
    дальше подбор собирает приём из «кирпичиков» сам, независимо от того, есть ли похожая стратегия.
    """
    stages: list[tuple[str, list[Candidate]]] = []
    seen: set = set()

    def uniq(cands):
        out = []
        for c in cands:
            if c and c.key() not in seen:
                seen.add(c.key())
                out.append(c)
        return out

    hint = []
    for name, tpl in named_templates:
        secs = all_section_args(tpl)
        for kind in POOL_KINDS.get(key, ("general",)):
            for args_s in secs.get(kind, []):
                args = tokenize(args_s)
                desync = next((a.split("=", 1)[1] for a in args if a.startswith("--dpi-desync=")), "")
                desync = desync or ",".join(dict.fromkeys(engine2.desync_funcs(args))) or "?"
                hint.append(Candidate(args, f"из «{name}»: {_desync_label(desync)}", len(args), "подсказка"))
    if hint:
        stages.append(("готовые приёмы (подсказка)", uniq(hint)))
    for name, cands in axis_pools(ts_enabled, bin_dir, engine, blobs):
        st = uniq(cands)
        if st:
            stages.append((name, st))
    return stages


def compose(winners: dict[str, Optional[Candidate]], inherit: Optional[dict[str, str]] = None,
            engine: int = 1, blobs: Optional[dict[str, str]] = None) -> str:
    """Собрать полную стратегию. winners[key] = None — группа не подбиралась / не блокируется / не найдено.

    Всё, что не подбиралось, берётся из inherit — секций лучшей по автотесту стратегии пользователя
    (она уже доказала, что работает), а если её нет — из стандартных приёмов zapret-discord-youtube.
    """
    inherit = inherit or {}
    if engine == 2:
        return compose_v2(winners, inherit, blobs or {})

    def win(k: str) -> Optional[str]:
        c = winners.get(k)
        return " ".join(c.args) if c else None

    sites = win("sites") or inherit.get("general") or win("discord") or STD_SITES
    discord = win("discord") or sites
    google = win("youtube") or inherit.get("google") or STD_GOOGLE
    ipset = win("cloudflare") or win("sites") or inherit.get("ipset") or sites
    media = win("discord") or inherit.get("media") or discord
    parts = [
        "--wf-tcp=80,443,2053,2083,2087,2096,8443,%GameFilterTCP% --wf-udp=443,19294-19344,50000-50100,%GameFilterUDP%",
        f'--filter-udp=443 {GEN} --dpi-desync=fake --dpi-desync-repeats=6 '
        '--dpi-desync-fake-quic="%BIN%quic_initial_www_google_com.bin"',
        '--filter-udp=19294-19344,50000-50100 --filter-l7=discord,stun --dpi-desync=fake '
        '--dpi-desync-fake-discord="%BIN%ACTIVE_DISCORD_UDP.bin" --dpi-desync-fake-stun="%BIN%ACTIVE_DISCORD_UDP.bin" '
        '--dpi-desync-repeats=6',
        f"--filter-tcp=2053,2083,2087,2096,8443 --hostlist-domains=discord.media {media}",
        f'--filter-tcp=443 --hostlist={LG}list-google.txt" --ip-id=zero {google}',
    ]
    if discord != sites:
        parts.append(f"--filter-tcp=80,443 --hostlist-domains={','.join(DISCORD_DOMAINS)} {EXCL} {discord}")
    parts += [
        f"--filter-tcp=80,443 {GEN} {sites}",
        f'--filter-udp=443 --ipset={LG}ipset-all.txt" {EXCL} --dpi-desync=fake --dpi-desync-repeats=6 '
        '--dpi-desync-fake-quic="%BIN%quic_initial_www_google_com.bin"',
        f'--filter-tcp=80,443,8443 --ipset={LG}ipset-all.txt" {EXCL} {ipset}',
        f'--filter-tcp=%GameFilterTCP% --ipset={LG}ipset-all.txt" --ipset-exclude={LG}ipset-exclude.txt" '
        f'--ipset-exclude={LG}ipset-exclude-user.txt" --dpi-desync=multisplit --dpi-desync-any-protocol=1 '
        f'--dpi-desync-cutoff=n3 --dpi-desync-split-seqovl=568 --dpi-desync-split-pos=1 '
        f'--dpi-desync-split-seqovl-pattern={PDA_TLS}',
        f'--filter-udp=%GameFilterUDP% --ipset={LG}ipset-all.txt" --ipset-exclude={LG}ipset-exclude.txt" '
        f'--ipset-exclude={LG}ipset-exclude-user.txt" --dpi-desync=fake --dpi-desync-repeats=12 '
        '--dpi-desync-any-protocol=1 --dpi-desync-fake-unknown-udp="%BIN%ACTIVE_GAME_UDP.bin" --dpi-desync-cutoff=n2',
    ]
    # --wf-* идут в одной секции с первым фильтром, как в стратегиях zapret-discord-youtube
    return " --new ".join([parts[0] + " " + parts[1]] + parts[2:])


STD2_SITES = "--payload=tls_client_hello,http_req --lua-desync=multisplit:pos=1:seqovl=568:seqovl_pattern=tls_4pda"
STD2_GOOGLE = ("--payload=tls_client_hello "
               "--lua-desync=multisplit:pos=1:seqovl=681:seqovl_pattern=tls_google:ip_id=zero")


def compose_v2(winners: dict[str, Optional[Candidate]], inherit: dict[str, str], blobs: dict[str, str]) -> str:
    """То же, что compose, но в формате zapret-discord-youtube 2.x (winws2.exe, Lua-приёмы).

    Каркас — как у general.bat 2.0.0: общий блок с --lua-init и шаблонами исключений (i — IP, h — домены),
    YouTube WS, Discord голос, QUIC и Game Filter — штатные; подобранные приёмы ставятся в секции сайтов.
    """
    def win(k: str, *extra: str) -> Optional[str]:
        c = winners.get(k)
        return " ".join(engine2.translate_section(list(c.args) + list(extra), blobs)) if c else None

    def v2(args: Optional[str]) -> Optional[str]:      # наследуемый приём — только если он уже zapret2
        return args if args and "--lua-desync" in args else None

    sites = win("sites") or v2(inherit.get("general")) or win("discord") or STD2_SITES
    discord = win("discord") or sites
    google = win("youtube", "--ip-id=zero") or v2(inherit.get("google")) or STD2_GOOGLE
    ipset = win("cloudflare") or win("sites") or v2(inherit.get("ipset")) or sites
    media = win("discord") or v2(inherit.get("media")) or discord
    gen = f'--hostlist={LG}list-general.txt" --hostlist={LG}list-general-user.txt" --import=h'
    parts = [
        '--wf-tcp-out=80,443,2053,2083,2087,2096,8443,%GameFilterTCP% '
        '--wf-udp-out=443,19294-19344,50000-50100,%GameFilterUDP% %YoutubeWSOptions% '
        + " ".join(engine2.GLOBAL_BLOBS) + ' '
        '--lua-init=@"%LUA%blobs.lua" --lua-init=@"%LUA%zapret-lib.lua" --lua-init=@"%LUA%zapret-antidpi.lua" '
        f'--template=i --ipset-exclude={LG}ipset-exclude.txt" --ipset-exclude={LG}ipset-exclude-user.txt"',
        f'--template=h --hostlist-exclude={LG}list-exclude.txt" --hostlist-exclude={LG}list-exclude-user.txt" '
        '--import=i',
        f'%YoutubeWSProfile% --name="Domain Quic" --filter-udp=443 {gen} --payload=quic_initial '
        '--lua-desync=fake:blob=quic_google:repeats=6',
        '--name="Discord Voice" --filter-udp=19294-19344,50000-50100 --filter-l7=discord,stun '
        '--payload=discord_ip_discovery,stun --lua-desync=fake:blob=ACTIVE_DISCORD:repeats=6',
        f'--name="Discord Media" --filter-tcp=2053,2083,2087,2096,8443 --hostlist-domains=discord.media {media}',
        f'--name="Youtube" --filter-tcp=443 --hostlist={LG}list-google.txt" {google}',
    ]
    if discord != sites:
        parts.append(f'--name="Discord TLS" --filter-tcp=80,443 --hostlist-domains={",".join(DISCORD_DOMAINS)} '
                     f'--import=h {discord}')
    parts += [
        f'--name="Domain TLS" --filter-tcp=80,443 {gen} {sites}',
        f'--name="IP Quic" --filter-udp=443 --ipset={LG}ipset-all.txt" --import=h --payload=quic_initial '
        '--lua-desync=fake:blob=quic_google:repeats=6',
        f'--name="IP TLS" --filter-tcp=80,443,8443 --ipset={LG}ipset-all.txt" --import=h {ipset}',
        f'--name="GameFilter TCP" --filter-tcp=%GameFilterTCP% --ipset={LG}ipset-all.txt" --import=i '
        '--out-range=-n3 --payload=all --lua-desync=multisplit:pos=1:seqovl=568:seqovl_pattern=tls_4pda:payload=all',
        f'--name="GameFilter UDP" --filter-udp=%GameFilterUDP% --ipset={LG}ipset-all.txt" --import=i '
        '--out-range=-n2 --payload=all --lua-desync=fake:blob=ACTIVE_GAME:repeats=12:payload=all',
    ]
    return " --new ".join(parts)


# ---------------------------------------------------------------- подбор
@dataclass
class GroupResult:
    key: str
    title: str
    state: str = "ожидание"          # ожидание | проверка | не блокируется | найдено | не найдено | пропущено
    targets: list = field(default_factory=list)
    baseline: str = ""
    tried: int = 0
    working: list = field(default_factory=list)      # [(Candidate, Probe)]
    winner: Optional[Candidate] = None
    stability: float = 0.0
    note: str = ""


def batch_has(batch: list, key: str) -> bool:
    return any(k == key for k, _ in batch)


class Builder:
    """Подбор. Колбэки вызываются из рабочего потока."""

    def __init__(self, zap, groups: list[str], thorough: bool = False, timeout: float = 5.0,
                 proven_templates: Optional[list[str]] = None, custom_sites: Optional[list[str]] = None,
                 best_existing: Optional[tuple[str, str]] = None, inherit_template: str = "",
                 autotest: Optional[dict] = None, version: str = "",
                 on_progress: Callable[[str, int, int], None] = lambda s, i, n: None,
                 on_group: Callable[[GroupResult], None] = lambda r: None,
                 on_log: Callable[[str], None] = lambda s: None):
        self.zap = zap
        self.keys = groups
        self.thorough = thorough
        self.timeout = timeout
        self.proven_templates = proven_templates or []
        self.custom_sites = custom_sites or []
        self.best_existing = best_existing        # (имя, шаблон) лучшей по автотесту — для сравнения
        self.inherit_template = inherit_template  # хорошая стратегия, из которой брать неподобранное
        self.autotest = autotest or {}            # результаты автотеста {стратегия: {details, ...}}
        self.version = version
        self.plan: Optional[knowledge.Plan] = None     # подбор по автотесту: основа + заплатки
        self.overrides: list = []                 # (адреса, порты, приём, --blob) из готовых стратегий
        self.gap_overrides: list = []             # то же — для найденного перебором
        self.nothing_to_do = False                # основа и так открывает всё — новая стратегия не нужна
        self.bad_keys: set = set()                # варианты, на которых winws2 падал
        self.exact_hosts: set = set()             # при проверке — точная запись ^адрес (есть его поддомены)
        self.unsolved: list[str] = []             # по автотесту: адреса, которые открыть не удалось
        self.skipped_hosts: dict[str, str] = {}   # адрес -> почему не проверялся
        self.cancelled = False
        self._pre_plan: Optional[knowledge.Plan] = None
        self.base_globals: list[str] = []         # общие параметры стратегии-основы — при отборе вариантов
        self.no_gain = False                      # находки в составе стратегии не дали выигрыша
        self.engine = getattr(zap, "engine", 1)
        self.lua_blobs: dict[str, str] = {}
        self.blob_defs: list[str] = []
        if self.engine == 2:
            self.lua_blobs = engine2.blob_names(zap.lua_dir)
            seen = set()
            tpls = []
            try:
                tpls = [st.template for st in zap.strategies() if not st.error]
            except Exception:
                pass
            for b in list(engine2.GLOBAL_BLOBS) + [t for tpl in tpls for t in tokenize(tpl) if t.startswith("--blob=")]:
                b = b.replace('"', "")
                n = knowledge.blob_def_name(b)
                if n not in seen:
                    seen.add(n)
                    self.blob_defs.append(b)
        self.screen_timeout = min(2.0, self.timeout)   # для отсева: TLS с фейками устанавливается < 1 с
        self.good_features: set = set()      # параметры, которые winws точно понимает
        self.bad_features: set = set()       # параметры, которые этот winws не поддерживает
        # все установленные стратегии: сначала лучшие по автотесту, потом остальные
        named = [("лучшей по автотесту", t) for t in self.proven_templates]
        try:
            named += [(s.name, s.template) for s in zap.strategies() if not s.error]
        except Exception:
            pass
        self.named_templates = named
        self.compare: dict = {}
        self.dns_borrowed: set = set()       # адреса, которые DNS не отдал (проверены через соседний сервер)
        self.on_progress = on_progress
        self.on_group = on_group
        self.on_log = on_log
        self.cancel = threading.Event()
        self.results: dict[str, GroupResult] = {}
        self._done = 0
        self._total = 1

    def log_detail(self, text: str) -> None:
        """Ход подбора: в окно (как было) и подробно в файл журнала — для диагностики."""
        self.on_log(text)
        log.detail(text)

    # ------------------------------------------------------------ запуск winws
    def _start(self, sections: list[list[str]]) -> bool:
        """winws с несколькими секциями. False — winws не принял параметры."""
        ctx = self.zap.context()
        if self.engine == 2:
            args = (["--wf-tcp-out=80,443"] + [resolve(b, ctx).replace('"', "") for b in self.blob_defs]
                    + engine2.lua_init_args(self.zap.lua_dir) + self.base_globals)
            sections = [engine2.translate_section(sec, self.lua_blobs) for sec in sections]
        else:
            args = ["--wf-tcp=80,443"]
        for i, sec in enumerate(sections):
            if i:
                args.append("--new")
            args += [resolve(a, ctx).replace('"', "") for a in sec]
        try:
            self.zap.start_raw(args, wait=0.15)
            if not self.zap.wait_ready(3.0):
                raise RuntimeError("не запустился")
        except Exception:  # noqa: BLE001
            self.zap.stop_process()
            return False
        time.sleep(0.12)
        return True

    @staticmethod
    def _screen_check(host: str, mode: str, timeout: float) -> bool:
        if mode == "data":                      # провайдер обрывает загрузку, а не соединение
            return check_https(host, "/", None, timeout, 40 * 1024) == "OK"
        r = check_https(host, "/", ssl.TLSVersion.TLSv1_3, timeout, 0)
        if r == "UNSUP":
            r = check_https(host, "/", ssl.TLSVersion.TLSv1_2, timeout, 0)
        return r == "OK"

    # ------------------------------------------------------------ «другие сайты»
    def _pick_sites(self) -> list[str]:
        """Несколько сайтов из списка обхода, которые у пользователя реально блокируются."""
        if self.custom_sites:
            self.on_log("проверяю выбранные вами сайты: " + ", ".join(self.custom_sites))
            pool = self.custom_sites
        else:
            pool = site_pool(self.zap.lists_dir)
            self.on_log(f"ищу заблокированные сайты среди {len(pool)} из списка…")
        blocked = []
        with ThreadPoolExecutor(max_workers=12) as ex:
            for d, r in zip(pool, ex.map(lambda x: check_site(x, self.timeout), pool)):
                if r in BLOCKED_CODES:
                    blocked.append(d)
        return blocked[:8]

    # ------------------------------------------------------------ шаги
    def _tick(self, text: str):
        self._done += 1
        self.on_progress(text, self._done, max(self._total, self._done + 1))
        log.detail(text)                 # раунды с отметкой времени — видно, куда уходят минуты

    def _pin_with_donors(self, hosts, groups) -> list[str]:
        """Определить адреса; если DNS не отдал адрес сайта, взять адрес «донора» из той же группы.
        Возвращает адреса, которые пришлось взять у донора (о них стоит сказать пользователю)."""
        pin_hosts(hosts)
        borrowed = []
        for h in dict.fromkeys(hosts):
            if _PIN.get(h):
                continue
            for g in groups:
                if not any(h == d or h.endswith("." + d) for d in (g.filter_domains or g.targets)):
                    continue
                pin_hosts(g.ip_donors)
                donor = next((d for d in g.ip_donors if _PIN.get(d)), None)
                if donor:
                    _PIN[h] = _PIN[donor]
                    borrowed.append(h)
                    break
        if borrowed:
            self.dns_borrowed |= set(borrowed)
            self.log_detail("DNS не отдал адрес " + ", ".join(borrowed)
                            + " — проверяю через адрес соседних серверов той же группы")
        return borrowed

    def _baseline(self, st: dict) -> None:
        """Какие адреса заблокированы и как: это и пробные адреса для отсева, и режим проверки."""
        # адреса определяем один раз; сайты без адреса исключаем — обход их всё равно не откроет
        hosts = [h for g, _r in st.values() for h in g.probes + g.targets]
        self._pin_with_donors(hosts, [g for g, _r in st.values()])
        pinned = None
        lost = sorted(h for h in set(hosts) if not _PIN.get(h))
        if lost:
            self.log_detail("не удалось определить адрес (исключены из проверки): " + ", ".join(lost))
        log.detail("адреса: " + "; ".join(f"{h} → {', '.join(_PIN[h][:4])}" for h in dict.fromkeys(hosts)
                                          if _PIN.get(h)))
        for g, _r in st.values():
            g.targets = [h for h in g.targets if _PIN.get(h)]
            g.probes = [h for h in g.probes if _PIN.get(h)]
            g.big = {h for h in g.big if _PIN.get(h)}
        del pinned
        jobs = []
        for k, (g, r) in st.items():
            for h in dict.fromkeys(g.probes + g.targets):
                jobs.append((k, h))

        def one(job):
            k, h = job
            if not _resolves(h):
                return k, h, "DNS", "DNS"
            tls = check_https(h, "/", ssl.TLSVersion.TLSv1_3, self.screen_timeout, 0)
            data = check_https(h, "/", None, self.screen_timeout, 40 * 1024) if tls in ("OK", "UNSUP") else tls
            return k, h, tls, data

        with ThreadPoolExecutor(max_workers=24) as ex:
            res = list(ex.map(one, jobs))
        for k, h, tls, data in res:
            g, r = st[k]
            if not hasattr(g, "base_codes"):
                g.base_codes = {}
            g.base_codes[h] = (tls, data)
            if tls in BLOCKED_CODES:
                g.probes_ready.append((h, "tls"))
            elif tls in ("OK", "UNSUP") and data == "CUT":
                g.probes_ready.append((h, "data"))
        for k, (g, r) in st.items():
            g.blocked = {h for h, _m in g.probes_ready}
        # секции winws не должны пересекаться: «discord.gg» поймал бы и «gateway.discord.gg».
        # Оставляем более конкретный адрес.
        for k, (g, r) in st.items():
            hosts = [h for h, _ in g.probes_ready]
            g.probes_ready = [(h, m) for h, m in g.probes_ready
                              if not any(o != h and o.endswith("." + h) for o in hosts)]

    def _screen(self, st: dict, need: int, max_rounds: int = 10_000) -> None:
        """Раунды отсева: в каждом — по варианту на каждый заблокированный адрес каждой группы."""
        rnd = 0
        while not self.cancel.is_set() and rnd < max_rounds:
            assign = []                  # (группа, адрес, режим, вариант)
            for k, (g, r) in st.items():
                if g.done or len(g.finalists) - g.cpos >= need:      # ещё не перепроверенные финалисты
                    continue
                for host, mode in g.probes_ready:
                    while g.pos < len(g.pool) and not self._supported(g.pool[g.pos]):
                        g.pos += 1
                        r.tried += 1
                    if g.pos >= len(g.pool):
                        break
                    assign.append((k, host, mode, g.pool[g.pos]))
                    g.pos += 1
            if not assign:
                return
            rnd += 1
            self._tick(f"Раунд {rnd}: проверяю {len(assign)} вариантов одновременно")
            self._screen_batch(st, assign)
            for k, (g, r) in st.items():
                self.on_group(r)

    @staticmethod
    def _features(c: Candidate) -> set:
        """Из чего состоит вариант: названия параметров и режимы --dpi-desync."""
        f = set()
        for t in c.args:
            name, _, val = t.partition("=")
            if name == "--lua-desync":                 # zapret2: важна сама Lua-функция
                f.add("mode:" + val.split(":", 1)[0])
                continue
            if name == "--payload":
                continue
            f.add(name)
            if name == "--dpi-desync":
                f |= {"mode:" + m for m in val.split(",")}
        return f

    def _supported(self, c: Candidate) -> bool:
        if c.key() in self.bad_keys or self._features(c) & self.bad_features:
            return False
        if self.engine == 2:
            return engine2.valid(engine2.translate_section(c.args, self.lua_blobs))
        return True

    def _screen_batch(self, st: dict, assign: list) -> None:
        assign = [a for a in assign if self._supported(a[3])]
        if not assign:
            return
        sections = [["--filter-tcp=443", f"--hostlist-domains={self._dom(host)}"] + st[k][0].extra + c.args
                    for k, host, _m, c in assign]
        if not self._start(sections):
            if len(assign) == 1 and self.engine == 2:
                # zapret2 падает и на несуществующей Lua-функции уже после запуска — виноват сам вариант,
                # а не «параметр», и запрещать похожие варианты нельзя
                k, _h, _m, c = assign[0]
                st[k][1].tried += 1
                self.bad_keys.add(c.key())
                self.on_log(f"вариант не запускается — пропущен: {c.label}")
                return
            if len(assign) == 1:          # этот вариант winws не понимает — пропускаем
                c = assign[0][3]
                st[assign[0][0]][1].tried += 1
                # запоминаем непонятый параметр, чтобы больше не тратить на него запуски
                bad = self._features(c) - self.good_features
                if bad:
                    self.bad_features |= bad
                    self.on_log("winws не поддерживает " + ", ".join(sorted(b.replace("mode:", "")
                                                                                 for b in bad))
                                + " — варианты с этим пропускаются")
                else:
                    self.on_log(f"пропущен вариант (не поддерживается): {c.label}")
                return
            half = len(assign) // 2       # ищем виновника делением пополам
            self._screen_batch(st, assign[:half])
            self._screen_batch(st, assign[half:])
            return
        try:
            with ThreadPoolExecutor(max_workers=min(32, len(assign))) as ex:
                oks = list(ex.map(lambda a: self._screen_check(a[1], a[2], self.screen_timeout), assign))
            died = not self.zap.own_process_alive()
            tail = [ln for ln in self.zap.process_output()[-6:] if ln.strip()]
        finally:
            self.zap.stop_process()
        lua_err = [ln for ln in tail if "LUA ERROR" in ln or "desync function" in ln]
        if lua_err and not died:
            log.detail("winws2: " + " | ".join(lua_err[-2:]))
        if died:
            # zapret2 сообщает о несуществующей Lua-функции уже после «capture is started» и завершается.
            # Ищем виновника делением пополам, как при ошибке запуска.
            if tail:
                log.detail("winws завершился во время проверки: " + " | ".join(tail))
            if len(assign) == 1:
                k, _h, _m, c = assign[0]
                st[k][1].tried += 1
                self.bad_keys.add(c.key())
                self.on_log(f"вариант роняет winws — пропущен: {c.label}")
                return
            half = len(assign) // 2
            self._screen_batch(st, assign[:half])
            self._screen_batch(st, assign[half:])
            return
        for _k, _h, _m, c in assign:
            self.good_features |= self._features(c)
        for (k, host, _m, c), ok in zip(assign, oks):
            g, r = st[k]
            r.tried += 1
            if ok:
                if not hasattr(g, "passed"):
                    g.passed = []
                g.passed.append(c)
                if c.key() not in {f.key() for f in g.finalists}:
                    g.finalists.append(c)
                    self.log_detail(f"{g.title}: прошёл отсев — {c.label}")
                    self._share(st, k, c)

    def _share(self, st: dict, src: str, c: Candidate) -> None:
        """ТСПУ применяет одну логику ко всем заблокированным сайтам, поэтому вариант, сработавший
        в одной группе, почти наверняка подойдёт и другим — ставим его первым в их очередь."""
        for k, (g, r) in st.items():
            if k == src or g.done:
                continue
            keys = [x.key() for x in g.pool]
            if c.key() in keys[:g.pos]:
                continue                       # уже проверяли
            if c.key() in keys:
                g.pool.pop(keys.index(c.key()))
            g.pool.insert(g.pos, c)

    def _confirm(self, st: dict, rounds: int) -> None:
        """Полная проверка финалистов (TLS 1.2, TLS 1.3, обрыв 16 КБ) на всех адресах группы.
        Финалисты разных групп проверяются одновременно — их домены не пересекаются."""
        while not self.cancel.is_set():
            batch = []
            for k, (g, r) in st.items():
                if g.done or (r.winner and r.stability >= 1.0):
                    continue                     # уже есть вариант, прошедший 3 из 3 — хватит
                while g.cpos < len(g.finalists) and not batch_has(batch, k):
                    batch.append((k, g.finalists[g.cpos]))
                    g.cpos += 1
            if not batch:
                return
            passes = {k: 0 for k, _ in batch}
            times = {k: [] for k, _ in batch}
            why = {k: [] for k, _ in batch}
            oks = {k: 0 for k, _ in batch}
            tots = {k: 0 for k, _ in batch}
            tried_batch = list(batch)
            need_ok = 2 if rounds >= 3 else rounds         # сколько раз из rounds нужно пройти
            for i in range(rounds):
                if self.cancel.is_set():
                    return
                # кто уже не может набрать нужное — дальше не перепроверяем (ранний выход)
                batch = [(k, c) for k, c in batch if passes[k] + (rounds - i) >= need_ok]
                if not batch:
                    break
                self._tick("Перепроверка: " + "; ".join(f"{st[k][0].title} — {c.label}" for k, c in batch))
                sections = [["--filter-tcp=80,443",
                             "--hostlist-domains=" + ",".join(self._dom(d) for d in
                                                              (st[k][0].filter_domains or st[k][0].targets))]
                            + st[k][0].extra + c.args for k, c in batch]
                if not self._start(sections):
                    break
                try:
                    with ThreadPoolExecutor(max_workers=len(batch)) as ex:
                        probes = list(ex.map(lambda kc: probe_group(st[kc[0]][0], self.timeout, self.cancel), batch))
                finally:
                    self.zap.stop_process()
                for (k, _c), pr in zip(batch, probes):
                    oks[k] += pr.ok
                    tots[k] += pr.total
                    if pr.perfect:
                        passes[k] += 1
                        times[k].append(pr.time)
                    else:
                        why[k] += [f for f in pr.fails if f not in why[k]]
            for k, c in tried_batch:
                g, r = st[k]
                stab = passes[k] / rounds
                if stab >= 0.6:
                    avg = sum(times[k]) / len(times[k])
                    r.working.append((c, Probe(ok=1, total=1, time=avg)))
                    self.log_detail(f"{g.title}: подтверждён — {c.label} (прошёл {passes[k]} из {rounds})")
                    best = r.winner is None or (stab, -avg, -c.cost) > (r.stability, -g.best_time, -r.winner.cost)
                    if best:
                        r.winner, r.stability, g.best_time = c, stab, avg
                else:
                    frac = oks[k] / tots[k] if tots[k] else 0.0
                    g.partials.append((frac, c))          # «почти рабочие» — кандидаты на доводку
                    self.log_detail(f"{g.title}: не подтвердился — {c.label} (прошёл {passes[k]} из {rounds}, "
                                    f"проверок {round(frac * 100)}%)"
                                    + (f"; не прошло: {', '.join(why[k][:4])}" if why[k] else ""))
                self.on_group(r)

    def _harden(self, st: dict, bin_dir, rounds: int) -> None:
        """Победитель прошёл не все перепроверки — пробуем его «усиленные» версии и ближайших соседей
        и оставляем самый стабильный (у прошедшего 3 из 3 дальше ничего не крутим)."""
        todo = {}
        for k, (g, r) in st.items():
            if not r.winner or r.stability >= 1.0:
                continue
            seen, cands = set(), []
            for c in strengthen_candidates(r.winner, bin_dir) + refine_candidates(r.winner, bin_dir):
                if c.key() not in seen and self._supported(c):
                    seen.add(c.key())
                    cands.append(c)
            if not cands:
                continue
            g.pool, g.pos, g.cpos, g.finalists = cands[:30], 0, 0, []
            self.log_detail(f"{g.title}: найденное прошло {round(r.stability * 100)}% перепроверок — "
                            f"укрепляю ({len(g.pool)} вариантов)")
            todo[k] = (g, r)
        if todo and not self.cancel.is_set():
            self._screen(todo, 3)
            self._confirm(todo, rounds)
            for k, (g, r) in todo.items():
                self.log_detail(f"{g.title}: после укрепления — {r.winner.label} "
                                f"({round(r.stability * 100)}% перепроверок)")

    def _near_miss(self, st: dict, bin_dir, rounds: int) -> None:
        todo = {}
        for k, (g, r) in st.items():
            if r.winner or g.done:
                continue
            best = sorted(g.partials, key=lambda t: -t[0])
            seeds = [c for frac, c in best if frac >= 0.5][:2]
            if not seeds:
                continue
            cands, seen = [], set()
            for sd in seeds:
                for c in near_miss_candidates(sd, bin_dir):
                    if c.key() not in seen and self._supported(c):
                        seen.add(c.key())
                        cands.append(c)
            g.pool, g.pos, g.cpos, g.finalists = cands, 0, 0, []
            g.partials = [t for t in g.partials if t[1] not in seeds]
            self.log_detail(f"{g.title}: доводка почти рабочих ({', '.join(s.label for s in seeds)}) — "
                            f"{len(cands)} соседних вариантов")
            todo[k] = (g, r)
        if todo and not self.cancel.is_set():
            self._screen(todo, 3)
            self._confirm(todo, rounds)
            self._harden({k: v for k, v in todo.items() if v[1].winner}, bin_dir, rounds)
            for k, (g, r) in todo.items():
                if r.winner:
                    g.done = True

    def _dom(self, host: str) -> str:
        return ("^" + host) if host in self.exact_hosts else host

    def _search(self, active: dict, state: dict, ts: bool, bin_dir, rounds: int) -> None:
        """Перебор по этапам для групп active (общий для обычного подбора и подбора по автотесту)."""
        _TS["on"] = ts
        total_variants = sum(sum(len(c) for _n, c in g.stages) for g, _ in active.values())
        per_round = max(1, sum(len(g.probes_ready) for g, _ in active.values()))
        self._total = 3 + total_variants // per_round + 8 * rounds
        n_stages = max((len(g.stages) for g, _ in active.values()), default=0)

        # идём по этапам (метод → фейк → seqovl → искажение → TTL); после каждого подтверждаем.
        for si in range(n_stages):
            if not active or self.cancel.is_set():
                break
            round_active = {}
            for k, (g, r) in active.items():
                if g.done or si >= len(g.stages):
                    continue
                name, cands = g.stages[si]
                g.pool = [c for c in cands if self._supported(c)]
                g.pos, g.cpos, g.finalists = 0, 0, []
                self.log_detail(f"{g.title}: этап «{name}» — {len(g.pool)} вариантов")
                round_active[k] = (g, r)
            if not round_active:
                continue
            self._screen(round_active, 6 if self.thorough else 3)
            self._confirm(round_active, rounds)
            # нашли рабочий — пробуем докрутить до большей стабильности, затем группа готова
            found = {k: v for k, v in round_active.items() if v[1].winner and not v[0].done}
            self._harden(found, bin_dir, rounds)
            for k, (g, r) in found.items():
                g.done = True
            active = {k: v for k, v in active.items() if not v[0].done}

        # доводка «почти рабочих»: варианты, прошедшие большую часть проверок, улучшаем соседними
        # значениями осей — дешевле и точнее, чем перебирать всё заново
        self._near_miss(active, bin_dir, rounds)
        active = {k: v for k, v in active.items() if not v[0].done}

        # комбинаторный добор: вокруг фейков/методов, что хоть раз прошли отсев, крутим
        # повторы, seqovl, искажение и TTL ВМЕСТЕ — так находятся редкие рабочие сочетания
        combo = {k: v for k, v in active.items() if not v[0].done}
        if combo and not self.cancel.is_set():
            allpassed = []
            for _k, (g, _r) in state.items():           # находки любых групп — ТСПУ один на всех
                allpassed += getattr(g, "passed", [])
            fakes = promising_fakes(allpassed)
            desyncs = promising_desyncs(allpassed)
            for k, (g, r) in combo.items():
                cands = [c for c in combo_stage(fakes, desyncs, ts, bin_dir, self.thorough)
                         if self._supported(c)]
                g.pool, g.pos, g.cpos, g.finalists = cands, 0, 0, []
                self.log_detail(f"{g.title}: комбинаторный добор — {len(cands)} вариантов "
                                f"(фейки: {len(fakes)}, методы: {len(desyncs)})")
            # если в группе ни один вариант не прошёл даже отсев — вероятна блокировка по IP:
            # ограничиваем добор парой минут, а не перебираем сотни вариантов
            hopeless = all(not getattr(g, "passed", []) for g, _r in combo.values())
            if hopeless:
                self.log_detail("ни один вариант не прошёл даже отсев — добор ограничен (похоже на блокировку по IP)")
            self._screen(combo, 4 if self.thorough else 2, max_rounds=60 if hopeless else 80)
            self._confirm(combo, rounds)
            self._near_miss({k: v for k, v in combo.items() if not v[1].winner}, bin_dir, rounds)
            self._harden({k: v for k, v in combo.items() if v[1].winner and not v[0].done}, bin_dir, rounds)
            for k, (g, r) in combo.items():
                g.done = True

    # ------------------------------------------------------------ подбор по результатам автотеста
    def _loaded_strategies(self) -> list:
        try:
            return [s for s in self.zap.strategies() if not s.error and s.template]
        except Exception:
            return []

    def can_assemble(self) -> bool:
        """Есть ли пригодные результаты автотеста: на этой версии zapret, для установленных стратегий и при тех
        же настройках IPSet / YouTube WS."""
        if not self.autotest:
            return False
        ver = self.version or self.zap.version()
        try:
            self._pre_plan = knowledge.build_plan(self._loaded_strategies(), self.autotest, ver, self.zap.context(),
                                                  {}, context=knowledge.context_fingerprint(self.zap))
        except Exception as e:  # noqa: BLE001
            log.detail(f"разбор автотеста не удался: {e}")
            return False
        if not self._pre_plan.usable and self._pre_plan.note:
            self.on_log(f"подбор без опоры на автотест: {self._pre_plan.note}")
        return self._pre_plan.usable

    def _hint_candidates(self, plan: knowledge.Plan) -> list[Candidate]:
        """Приёмы всех проверенных стратегий — первыми в очереди перебора для «пробелов»: сочетание, которое
        у пользователя открыло хоть что-то, вероятнее сработает и на соседнем адресе (ТСПУ один)."""
        ctx = self.zap.context()
        by_name = {s.name: s for s in self._loaded_strategies()}
        opened: dict[str, int] = {}
        for h, per in plan.per_host.items():
            for n, ok in per.items():
                if ok:
                    opened[n] = opened.get(n, 0) + 1
        out, seen = [], set()
        for n in sorted(plan.tested, key=lambda x: -opened.get(x, 0)):
            if n not in by_name:
                continue
            for sec in knowledge.parse_sections(by_name[n].template, ctx):
                if not sec.is_action or not sec.transferable:
                    continue
                if any(t.startswith("--filter-udp=") for t in sec.resolved) and \
                        not any(t.startswith("--filter-tcp=") for t in sec.resolved):
                    continue
                el = self._own_blobs(list(sec.element), by_name[n].template)
                k = " ".join(el)
                if k in seen or "%" in k.replace("%BIN%", "").replace("%LUA%", ""):
                    continue
                seen.add(k)
                lab = engine2.label(el) if engine2.is_native(el) else \
                    _desync_label(next((t.split("=", 1)[1] for t in el if t.startswith("--dpi-desync=")), "?"))
                out.append(Candidate(el, f"из «{n}»: {lab}", len(el), "из ваших стратегий"))
        return out

    def _emit_plan(self, plan: knowledge.Plan) -> None:
        base = GroupResult("base", f"Основа: «{plan.base}»", state="найдено", targets=list(plan.base_ok))
        base.winner = Candidate([], f"«{plan.base}» без изменений", 0, "основа")
        base.stability = 1.0
        base.note = (f"По автотесту открывает {len(plan.base_ok)} из {len(plan.hosts)} адресов. "
                     "Всё, что она уже умеет (QUIC, голос Discord, игры), остаётся как есть.")
        if plan.ws_hosts:
            base.note += (" Видеопоток (" + ", ".join(plan.ws_hosts) + ") обслуживает режим YouTube WS — его "
                          "подбор не трогает; автотест для него может ошибаться, проверяйте видео по факту.")
        self.results["base"] = base
        self.on_group(base)
        for i, el in enumerate(plan.borrowed):
            r = GroupResult(f"b{i}", f"Из «{el.strategy}»", state="найдено", targets=list(el.hosts))
            lab = engine2.label(el.tokens) if engine2.is_native(el.tokens) else \
                _desync_label(next((t.split("=", 1)[1] for t in el.tokens if t.startswith("--dpi-desync=")), "?"))
            r.winner = Candidate(list(el.tokens), f"из «{el.strategy}»: {lab}", len(el.tokens), "из автотеста")
            r.stability = 1.0
            r.note = "В автотесте эти адреса открылись именно с этой стратегией — её приём переносится для них."
            self.results[r.key] = r
            self.on_group(r)
        self.log_detail(f"по автотесту: основа «{plan.base}» ({len(plan.base_ok)} из {len(plan.hosts)}), "
                        f"из других стратегий — {sum(len(e.hosts) for e in plan.borrowed)} адресов, "
                        f"подобрать заново — {len(plan.gap_hosts())}")
        for el in plan.borrowed:
            self.log_detail(f"  из «{el.strategy}»: {', '.join(el.hosts)}")
        if plan.gap_hosts():
            self.log_detail("  не открыла ни одна стратегия: " + ", ".join(plan.gap_hosts()))

    def _own_blobs(self, element: list[str], template: str) -> list[str]:
        """Если приём ссылается на фейк, который в его стратегии определён иначе, чем у нас при проверке
        (например, zero4 = 0x0F против 0x00000000), — проверяем его с его фейком под другим именем."""
        if self.engine != 2:
            return element
        mine = {knowledge.blob_def_name(b): b for b in self.blob_defs}
        for d in knowledge._blobs_for(element, template):
            n = knowledge.blob_def_name(d)
            if n not in mine:
                self.blob_defs.append(d)
                mine[n] = d
            elif mine[n] != d and d.startswith("--blob="):
                same = next((x for x, v in mine.items() if v.split(":", 1)[1:] == d.split(":", 1)[1:]
                             and x.startswith(n)), None)
                if not same:
                    k = 2
                    while f"{n}_{k}" in mine:
                        k += 1
                    same = f"{n}_{k}"
                    nd = d.replace(f"--blob={n}:", f"--blob={same}:", 1)
                    self.blob_defs.append(nd)
                    mine[same] = nd
                element = knowledge._rename_blob(element, n, same)
        return element

    def _blobs_needed(self, tokens: list[str]) -> list[str]:
        names = {m for t in tokens for m in re.findall(r"(?:blob|seqovl_pattern|pattern)=([A-Za-z_]\w*)", t)}
        return [b for b in self.blob_defs if knowledge.blob_def_name(b) in names]

    def _override_tokens(self, c: Candidate) -> list[str]:
        """Параметры найденного варианта в синтаксисе установленного zapret."""
        if self.engine == 2:
            return engine2.translate_section(list(c.args), self.lua_blobs)
        return list(c.args)

    def _ab_overrides(self) -> None:
        """Каждую заплатку проверяем в составе стратегии против той же стратегии без неё — на её адресах, трижды.
        Остаётся только то, что даёт больше открытых проверок: одиночный успех при отборе или в автотесте мог
        быть случайностью, а в составе стратегии приём может вести себя иначе."""
        assert self.plan is not None
        items = [o for o in self.overrides + self.gap_overrides]
        if not items:
            return
        for o in items:
            if self.cancel.is_set():
                return
            hosts = [h for h in o[0] if _PIN.get(h)]
            if not hosts:
                continue
            g = Group("ab", "ab", hosts, [], set(hosts))
            cur = [x for x in self.overrides + self.gap_overrides]
            without = [x for x in cur if x is not o]
            self._tick(f"Проверяю в составе стратегии: {', '.join(hosts[:3])}" + ("…" if len(hosts) > 3 else ""))
            all_hosts = self.plan.hosts + self.plan.base_ok
            t_with = knowledge.patch_template(self.plan.base_template, knowledge.order_overrides(cur), self.engine,
                                              all_hosts)
            t_without = knowledge.patch_template(self.plan.base_template, knowledge.order_overrides(without),
                                                 self.engine, all_hosts)
            w = self._full_probe(t_with, g, rounds=3)
            wo = self._full_probe(t_without, g, rounds=3)
            if self.cancel.is_set():
                return
            gain = (not w.start_failed and w.total and
                    w.ok / w.total > (wo.ok / wo.total if wo.total and not wo.start_failed else 0))
            label = "пропуск без обхода" if not o[2] else (engine2.label(o[2]) if engine2.is_native(o[2]) else
                                                           " ".join(o[2])[:80])
            self.log_detail(f"в составе стратегии {', '.join(hosts)}: с находкой {w.ok} из {w.total}, без неё "
                            f"{wo.ok} из {wo.total} — " + ("оставляю" if gain else "убираю") + f" ({label})")
            if gain:
                continue
            if o in self.overrides:
                self.overrides.remove(o)
            else:
                self.gap_overrides.remove(o)
            for r in self.results.values():
                if r.key != "base" and r.winner and set(r.targets) & set(o[0]):
                    r.note = ((r.note + " ") if r.note else "") + (
                        f"В составе стратегии не дала выигрыша ({w.ok} из {w.total} против {wo.ok} из {wo.total}) — "
                        "не включена.")
                    r.state = "не найдено"
                    self.on_group(r)

    def _starts(self, template: str) -> bool:
        """Запускается ли стратегия вообще (без проверки сайтов)."""
        from .strategy import Strategy
        try:
            self.zap.start(Strategy("проверка запуска", self.zap.root / "_compare.bat", template), wait=2.5)
            return True
        except Exception as e:  # noqa: BLE001
            log.detail(f"не запускается: {e}")
            return False
        finally:
            self.zap.stop_process()

    @staticmethod
    def _handles_http(tokens: list[str]) -> bool:
        """Действует ли приём и на обычный HTTP (порт 80). Приёмы zapret2 — только если в --payload есть http."""
        if not engine2.is_native(tokens):
            return True
        pays = [t.split("=", 1)[1] for t in tokens if t.startswith("--payload=")]
        return any(p in ("all", "known") or "http" in p for v in pays for p in v.split(","))

    def _run_assembled(self) -> dict[str, GroupResult]:
        _PIN.clear()
        st = self.zap.status()
        prev_service = st.service_state == "RUNNING"
        prev_session = st.strategy if st.source in ("app", "external") else ""
        ts = winutil.tcp_timestamps() is not False
        _TS["on"] = ts
        bin_dir = self.zap.bin_dir
        ver = self.version or self.zap.version()
        strategies = self._loaded_strategies()
        fp = knowledge.context_fingerprint(self.zap)
        rounds = 3
        try:
            self.zap.stop_all(unload_driver=False)
            self._total = 12
            self._tick("Разбираю результаты автотеста")
            extra = []
            if "sites" in self.keys:
                extra = self._pick_sites()
                if extra:
                    self.on_log("свои сайты (автотест их не проверял): " + ", ".join(extra))
            pre = self._pre_plan or knowledge.build_plan(strategies, self.autotest, ver, self.zap.context(), {},
                                                         extra, context=fp)
            # адреса нужны, чтобы понять, какие сайты обслуживает секция IPSet
            self._pin_with_donors(list(pre.hosts) + extra, list(default_groups().values()))
            ips = {h: _PIN.get(h) or [] for h in list(pre.hosts) + extra}
            plan = knowledge.build_plan(strategies, self.autotest, ver, self.zap.context(), ips, extra, context=fp)
            self.plan = plan
            self.skipped_hosts.update(plan.skipped)
            if self.engine == 2:
                std = {Path(a.split("@", 1)[1]).name for a in engine2.lua_init_args(self.zap.lua_dir)}
                g0 = knowledge.split_globals(split_sections(tokenize(plan.base_template))[0])[0]
                self.base_globals = [
                    t for t in tokenize(resolve(" ".join(g0), self.zap.context())) if
                    not t.startswith(("--wf-tcp", "--wf-udp", "--wf-raw", "--blob"))
                    and not (t.startswith("--lua-init=@") and Path(t.split("@", 1)[1].strip('"')).name in std)]
                self.base_globals = [t.replace('"', "") for t in self.base_globals]
            self.overrides = [(list(el.hosts), el.filter_tcp, list(el.tokens), list(el.blobs))
                              for el in plan.borrowed]
            self._emit_plan(plan)
            gaps: dict[str, list[str]] = {r: list(h) for r, h in plan.gaps.items()}
            if not plan.borrowed and not plan.gaps and not extra:
                self.nothing_to_do = True
                self.log_detail(f"«{plan.base}» по автотесту открывает все адреса — дособирать нечего")
                return self.results

            # 1. собранная стратегия целиком: запускается ли и подтвердились ли перенесённые приёмы
            allg = Group("all", "Все адреса", list(plan.hosts), [], set(plan.hosts))
            self._pin_with_donors(allg.targets, list(default_groups().values()))
            for h in allg.targets:
                if not _PIN.get(h):
                    self.skipped_hosts[h] = "адрес не определился (DNS) — проверить нельзя"
            allg.targets = [h for h in allg.targets if _PIN.get(h)]
            allg.big = set(allg.targets)
            ctx = self.zap.context()
            base_secs = knowledge.parse_sections(plan.base_template, ctx)
            cache = knowledge.ListCache()

            def role_of(h: str) -> str:
                sec, _ = knowledge.section_for(base_secs, h, _PIN.get(h) or [], cache)
                return sec.role if sec else knowledge.NONE_ROLE

            moved: list[str] = []
            if self.overrides and not self._starts(self.strategy_template()):
                # какая-то заплатка не даёт стратегии запуститься — оставляем только те, с которыми запускается
                self.log_detail("собранная стратегия не запускается — проверяю заплатки по одной")
                if not self._starts(plan.base_template):
                    raise RuntimeError(f"стратегия-основа «{plan.base}» не запускается — проверьте её автотестом")
                kept, all_ov = [], list(self.overrides)
                for o in all_ov:
                    self.overrides = kept + [o]
                    if self._starts(self.strategy_template()):
                        kept.append(o)
                    else:
                        moved += o[0]
                        self.log_detail("заплатка не запускается, её адреса подбираю заново: " + ", ".join(o[0]))
                self.overrides = kept
            if self.cancel.is_set():
                self.cancelled = True
                return self.results
            self._tick("Проверяю собранную стратегию целиком")
            pr = self._full_probe(self.strategy_template(), allg, rounds=1)
            if pr.start_failed:
                raise RuntimeError("собранная стратегия не запустилась — подбор остановлен, чтобы не сохранить "
                                   "неработающую стратегию")
            if self.cancel.is_set():
                self.cancelled = True
                return self.results
            bad = {f.split(" ", 1)[0] for f in pr.fails}
            self.log_detail(f"собранная стратегия: {pr.ok} из {pr.total} проверок"
                            + (f"; не открылись: {', '.join(sorted(bad))}" if bad else ""))
            ws = set(plan.ws_served) | {h for h in bad if role_of(h) == knowledge.WS_ROLE}
            for i, (hosts, ports, toks, blobs) in enumerate(self.overrides):
                fail = [h for h in hosts if h in bad]
                if fail:
                    self.overrides[i] = ([h for h in hosts if h not in bad], ports, toks, blobs)
                    moved += fail
            for i, el in enumerate(plan.borrowed):
                r = self.results.get(f"b{i}")
                left = [h for h in el.hosts if h not in moved]
                if r and left != el.hosts:
                    gone = [h for h in el.hosts if h in moved]
                    r.targets = left
                    r.note = ("В составе новой стратегии не открылись " + ", ".join(gone) + " — их подбираю заново."
                              if left else "В составе новой стратегии приём не сработал — эти адреса подбираю заново.")
                    if not left:
                        r.state, r.winner = "не найдено", None
                    self.on_group(r)
            self.overrides = [o for o in self.overrides if o[0]]
            # видеопоток в режиме YouTube WS не трогаем: заплатка перед профилем WS отняла бы у него трафик
            for h in moved + [h for h in plan.base_ok if h in bad]:
                if h not in ws:
                    gaps.setdefault(role_of(h), []).append(h)
            for role in list(gaps):
                # в пробелах остаётся только то, что не открылось и в собранной стратегии
                gaps[role] = [h for h in dict.fromkeys(gaps[role]) if h in bad and h not in ws]
                if not gaps[role]:
                    del gaps[role]

            # 2. перебор только для того, что не открыла ни одна стратегия
            state: dict = {}
            hints = self._hint_candidates(plan)
            gap_all = [h for hs in gaps.values() for h in hs]
            # проверочные секции разных адресов не должны перехватывать друг друга
            self.exact_hosts = {h for h in gap_all if any(o != h and o.endswith("." + h) for o in gap_all)}
            # каждый адрес подбирается отдельно: вариант засчитывается, если открыл ЭТОТ адрес, — один
            # неоткрываемый адрес больше не «топит» рабочие приёмы для остальных; одинаковые находки потом
            # сливаются в одну секцию
            per_host = [(role, [h]) for role, hosts in gaps.items() for h in hosts]
            for i, (role, hosts) in enumerate(per_host):
                k = f"gap{i}"
                title = hosts[0] if len(hosts) == 1 else knowledge.role_title(role, hosts)
                g = Group(k, title, list(hosts), list(hosts), set(hosts), probes=list(hosts))
                g.stages = ([("приёмы из ваших стратегий", hints)] if hints else []) + \
                    build_pool("sites", [], ts, self.thorough, bin_dir, self.engine, set(self.lua_blobs.values()))
                g.pool, g.pos, g.cpos = [], 0, 0
                g.finalists, g.probes_ready, g.done, g.best_time = [], [], False, 0.0
                g.passed, g.partials, g.base_codes = [], [], {}
                r = GroupResult(k, f"Подобрать: {g.title}", targets=list(hosts))
                r.note = knowledge.role_title(role, hosts) if len(hosts) == 1 else ""
                self.results[k] = r
                state[k] = (g, r)
            passthrough: set = set()
            if state:
                self._tick("Проверка без обхода: что и как заблокировано")
                self._baseline(state)
                active = {}
                for k, (g, r) in state.items():
                    if g.probes_ready:
                        r.state = "проверка"
                        r.baseline = f"Без обхода заблокировано адресов: {len(g.probes_ready)}"
                        self.on_group(r)
                        active[k] = (g, r)
                        continue
                    codes = [g.base_codes.get(h, ("?", "?")) for h in g.targets]
                    if codes and all(t in ("OK", "UNSUP") and d == "OK" for t, d in codes):
                        # без обхода открываются, а со стратегией — нет: их ломает сама основа.
                        # Секция без приёма пропускает их как есть (zapret это допускает).
                        r.state = "найдено"
                        r.winner = Candidate([], "пропускать без обхода", 0, "пропуск")
                        r.stability = 1.0
                        r.note = ("без обхода эти адреса открываются, а стратегия им мешала — в новой стратегии "
                                  "они идут напрямую (HTTPS)")
                        same = next((o for o in self.gap_overrides if o[1] == "443" and not o[2]), None)
                        if same:
                            same[0].extend(h for h in g.targets if h not in same[0])
                        else:
                            self.gap_overrides.append((list(g.targets), "443", [], []))
                        passthrough.add(k)
                    else:
                        why = {"SSL": "ошибка сертификата — похоже на заглушку провайдера или подмену DNS",
                               "DNS": "адрес не определяется", "ERROR": "соединение обрывается",
                               "CERT": "сертификат выдан не на это имя — сайта по этому адресу нет"}
                        reasons = sorted({why.get(t, t) for t, _d in codes if t not in ("OK", "UNSUP")}
                                         | {why.get(d, d) for t, d in codes if t in ("OK", "UNSUP") and d != "OK"})
                        r.state = "не найдено"
                        r.note = ("не открываются и без обхода (" + "; ".join(reasons) + ") — это не блокировка "
                                  "DPI, обходом не исправить")
                        self.unsolved += list(g.targets)
                    self.on_group(r)
                self._search(active, state, ts, bin_dir, rounds)
                for k, (g, r) in active.items():
                    if r.state == "проверка":
                        r.state = "найдено" if r.winner else ("остановлено" if self.cancel.is_set() else "не найдено")
                        if not r.winner and not self.cancel.is_set():
                            r.note = ("ни один вариант не открыл эти адреса — возможно, они заблокированы по IP "
                                      "(обходом такое не пробивается)")
                    if r.winner and k not in passthrough:
                        toks = self._override_tokens(r.winner)
                        ports = "80,443" if self._handles_http(toks) else "443"
                        same = next((o for o in self.gap_overrides if o[1] == ports and o[2] == toks), None)
                        if same:
                            same[0].extend(h for h in g.targets if h not in same[0])
                        else:
                            self.gap_overrides.append((list(g.targets), ports, toks, self._blobs_needed(toks)))
                    elif not r.winner:
                        self.unsolved += list(g.targets)
                    self.on_group(r)
            if self.cancel.is_set():
                self.cancelled = True
                return self.results

            # 3. каждая находка — в составе стратегии против той же стратегии без неё
            self._ab_overrides()
            if self.cancel.is_set():
                self.cancelled = True
                return self.results
            # 4. честное сравнение: собранная стратегия против основы на тех же адресах
            if self.overrides or self.gap_overrides:
                self._tick("Сравнение с основой")
                new = self._full_probe(self.strategy_template(), allg, rounds=3)
                old = self._full_probe(plan.base_template, allg, rounds=3)
                if not self.cancel.is_set() and not new.start_failed and new.total and old.total:
                    self.compare = {"new": (new.ok, new.total), "best": (plan.base, old.ok, old.total)}
                    self.log_detail(f"сравнение: собранная {new.ok} из {new.total}, «{plan.base}» {old.ok} из {old.total}")
                    if new.ok / new.total <= old.ok / old.total:
                        # хуже или так же — новая стратегия не нужна
                        self.no_gain = True
                        self.log_detail("собранная стратегия не лучше основы — не сохраняю")
                        self.overrides, self.gap_overrides = [], []
                if self.cancel.is_set():
                    self.cancelled = True
            elif not self.unsolved and not state:
                # всё, что казалось пробелом, в собранной (= основе) стратегии открылось
                self.nothing_to_do = True
        finally:
            self.zap.stop_process()
            restored = False
            try:
                if prev_service:
                    self.zap.service_start()
                    restored = True
                elif prev_session:
                    s = self.zap.strategy(prev_session)
                    if s:
                        self.zap.start(s)
                        restored = True
            except Exception:
                pass
            if not restored:
                self.zap.unload_driver()
        self.on_progress("", self._total, self._total)
        return self.results

    def run(self) -> dict[str, GroupResult]:
        if self.can_assemble():
            return self._run_assembled()
        _PIN.clear()                              # адреса могли смениться с прошлого подбора
        groups = default_groups()
        st = self.zap.status()
        prev_service = st.service_state == "RUNNING"
        prev_session = st.strategy if st.source in ("app", "external") else ""
        ts = winutil.tcp_timestamps() is not False
        # готовые стратегии в поиске НЕ участвуют: приём собирается из «кирпичиков» с нуля,
        # чтобы результат не был копией существующей стратегии (они нужны только для сравнения в конце)
        named: list = []
        bin_dir = getattr(self.zap, "bin_dir", None)
        state: dict = {}
        for k in self.keys:
            g = groups[k]
            self.results[k] = GroupResult(k, g.title, targets=list(g.targets))
            g.stages = build_pool(k, named, ts, self.thorough, bin_dir, self.engine, set(self.lua_blobs.values()))
            g.pool, g.pos, g.cpos = [], 0, 0
            g.finalists, g.probes_ready, g.done, g.best_time = [], [], False, 0.0
            g.passed = []
            g.partials = []
            state[k] = (g, self.results[k])
        rounds = 3
        try:
            self.zap.stop_all(unload_driver=False)
            if "sites" in state:
                g, r = state["sites"]
                g.targets = self._pick_sites()
                g.filter_domains = list(g.targets)
                g.big = set(g.targets)
                g.probes = list(g.targets)
                r.targets = list(g.targets)
            self._tick("Проверка без обхода: что и как заблокировано")
            self._baseline(state)
            active = {}
            for k, (g, r) in state.items():
                main_blocked = set(g.targets) & g.blocked
                if not g.probes_ready or not main_blocked:
                    r.state = "не блокируется"
                    if k == "sites" and not g.targets:
                        r.note = "среди сайтов из списка не нашлось заблокированных"
                    elif g.probes_ready:
                        # основные адреса (их проверяет автотест) открываются; закрыты только второстепенные —
                        # скорее всего по IP-адресу, обход такое не пробивает, и тратить время незачем
                        r.note = ("основные адреса открываются без обхода; заблокированы только "
                                  + ", ".join(h for h, _m in g.probes_ready))
                    else:
                        r.note = "открывается и без обхода"
                    self.on_group(r)
                    continue
                r.state = "проверка"
                r.baseline = f"Без обхода заблокировано адресов: {len(g.probes_ready)}"
                log.detail(f"{g.title}: заблокированы " + ", ".join(f"{h} ({m})" for h, m in g.probes_ready))
                self.on_group(r)
                active[k] = (g, r)
            self._search(active, state, ts, bin_dir, rounds)

            for k, (g, r) in state.items():
                if r.state == "проверка":
                    r.state = "найдено" if r.winner else ("остановлено" if self.cancel.is_set() else "не найдено")
                    if not r.winner and not self.cancel.is_set():
                        r.note = "ни один вариант не открыл все проверки — возможно, блокировка по IP"
                        if self.inherit_template and self.best_existing:
                            r.note += (f". В итоговую стратегию для этой группы взяты приёмы из "
                                       f"«{self.best_existing[0]}»")
                    self.on_group(r)
            if not self.cancel.is_set() and any(r.winner or groups[k].partials for k, r in self.results.items()):
                self._finalize(groups, bin_dir)
            if not self.cancel.is_set() and any(r.winner for r in self.results.values()):
                self._compare(groups)
        finally:
            self.zap.stop_process()
            restored = False
            try:
                if prev_service:
                    self.zap.service_start()
                    restored = True
                elif prev_session:
                    s = self.zap.strategy(prev_session)
                    if s:
                        self.zap.start(s)
                        restored = True
            except Exception:
                pass
            if not restored:
                self.zap.unload_driver()
        self.on_progress("", self._total, self._total)
        return self.results

    def _full_probe(self, template: str, g: Group, rounds: int = 2) -> Probe:
        """Запустить стратегию целиком (как при обычном включении) и проверить цели."""
        from .strategy import Strategy
        total = Probe()
        for _ in range(rounds):
            if self.cancel.is_set():
                break
            try:
                self.zap.start(Strategy("сравнение", self.zap.root / "_compare.bat", template), wait=2.5)
                time.sleep(0.5)
                pr = probe_group(g, self.timeout, self.cancel, retry=True)
            except Exception as e:  # noqa: BLE001
                self.on_log(f"сравнение: не удалось запустить стратегию — {e}")
                pr = Probe(total=1, start_failed=True)
                total.start_failed = True
            finally:
                self.zap.stop_process()
            total.ok += pr.ok
            total.total += pr.total
            total.fails += [f for f in pr.fails if f not in total.fails]
        return total

    def _autotest_group(self, groups: dict) -> Optional[Group]:
        """Те же цели, что в автотесте (Discord, YouTube, Google, Cloudflare…), плюс сайты из подбора —
        чтобы итог совпадал с тем, что потом покажет автотест."""
        from .tester import load_targets
        targets, big = [], set()
        for t in load_targets():
            if not t.ping_only and t.host not in targets:
                targets.append(t.host)
                big.add(t.host)
        self._pin_with_donors(targets, list(groups.values()))
        targets = [h for h in targets if _PIN.get(h)]
        big = {h for h in big if _PIN.get(h)}
        for k in self.keys:
            g = groups[k]
            targets += [t for t in g.targets if t not in targets]
            big |= g.big
        return Group("compare", "Сравнение", targets, [], big) if targets else None

    @staticmethod
    def _host_group(host: str, groups: dict) -> Optional[str]:
        for k, g in groups.items():
            if any(host == d or host.endswith("." + d) for d in (g.filter_domains or g.targets)):
                return k
        return None

    def _finalize(self, groups: dict, bin_dir) -> None:
        """Итоговая доводка по образцу автотеста: стратегия проверяется ЦЕЛИКОМ; если какая-то группа там
        проваливается, пробуем её запасные варианты и ближайших соседей прямо в составе стратегии."""
        allg = self._autotest_group(groups)
        if not allg:
            return
        self._tick("Итоговая проверка: стратегия целиком, как в автотесте")
        pr = self._full_probe(self.strategy_template(), allg, rounds=1)
        bad_hosts = {f.split(" ", 1)[0] for f in pr.fails}
        bad_groups = {self._host_group(h, groups) for h in bad_hosts} & set(self.results)
        if not bad_groups:
            self.log_detail(f"итоговая проверка: всё прошло ({pr.ok} из {pr.total})")
            return
        for k in bad_groups:
            if self.cancel.is_set():
                return
            g, r = groups[k], self.results[k]
            hosts = [h for h in allg.targets if self._host_group(h, groups) == k]
            sub = Group(k, g.title, hosts, [], {h for h in allg.big if h in hosts})
            seed = r.winner or (max(g.partials, key=lambda t: t[0])[1] if g.partials else None)
            if seed is None:
                continue
            alts = [c for c, _p in r.working if c is not r.winner]
            alts += strengthen_candidates(seed, bin_dir)              # сначала — «усиление» приёма
            alts += near_miss_candidates(seed, bin_dir, limit=12)
            uniq, seen_k = [], set()
            for c in alts:
                if c.key() not in seen_k and self._supported(c):
                    seen_k.add(c.key())
                    uniq.append(c)
            alts = uniq[:24]
            self.log_detail(f"{g.title}: в стратегии целиком не прошло "
                            + ", ".join(sorted(h for h in bad_hosts if h in hosts))
                            + f" — пробую {len(alts)} вариантов прямо в составе стратегии")
            cur = r.winner
            base = self._full_probe(self.strategy_template(), sub, rounds=1) if cur else Probe(total=1)
            best_c, best_score = cur, base.score
            for alt in alts:
                if self.cancel.is_set() or best_score >= 1.0:
                    break
                r.winner = alt
                self._tick(f"Итоговая доводка — {g.title}: {alt.label}")
                p1 = self._full_probe(self.strategy_template(), sub, rounds=1)
                if p1.score > best_score:
                    if p1.perfect:                         # убедимся, что не случайность
                        p2 = self._full_probe(self.strategy_template(), sub, rounds=1)
                        score = (p1.ok + p2.ok) / max(1, p1.total + p2.total)
                    else:
                        score = p1.score
                    if score > best_score:
                        best_c, best_score = alt, score
            if cur is None and best_score < 0.9:
                best_c = None                       # без победителя посредственный вариант не ставим
            r.winner = best_c
            if best_c is not cur:
                r.stability = max(r.stability, best_score)
                if r.state != "найдено":
                    r.state = "найдено"
                    r.note = ""
                self.log_detail(f"{g.title}: в стратегии целиком лучше всего — {best_c.label} "
                                f"({round(best_score * 100)}% проверок)")
            self.on_group(r)

    def _compare(self, groups: dict):
        """Честное сравнение: подобранная стратегия против лучшей по автотесту, в одних условиях."""
        g = self._autotest_group(groups)
        if not g:
            return
        self._tick("Сравнение с вашей лучшей стратегией: подобранная")
        new = self._full_probe(self.strategy_template(), g)
        self.compare = {"new": (new.ok, new.total)}
        if self.best_existing:
            name, tpl = self.best_existing
            self._tick(f"Сравнение с вашей лучшей стратегией: {name}")
            old = self._full_probe(tpl, g)
            self.compare["best"] = (name, old.ok, old.total)
            self.on_log(f"сравнение: подобранная {new.ok} из {new.total}, «{name}» {old.ok} из {old.total}")
            # группа не подобрана, и лучшая готовая стратегия её сейчас тоже не открывает — значит, дело не
            # в подборе: провайдер сейчас блокирует жёстче (так бывает в часы нагрузки) или блокирует по IP
            old_bad = {f.split(" ", 1)[0] for f in old.fails}
            for k, r in self.results.items():
                hosts = [h for h in g.targets if self._host_group(h, groups) == k]
                if r.winner or not hosts or not all(h in old_bad for h in hosts):
                    continue
                r.note = (f"Даже ваша лучшая стратегия «{name}» сейчас не открывает {r.title}. Похоже, провайдер "
                          "сейчас блокирует жёстче обычного (так бывает в часы нагрузки) или закрыл адреса по IP. "
                          "Повторите подбор позже.")
                self.log_detail(f"{r.title}: лучшая готовая стратегия «{name}» сейчас тоже не открывает эту группу")
                self.on_group(r)
        else:
            self.on_log(f"проверка подобранной стратегии целиком: {new.ok} из {new.total}")

    def strategy_template(self) -> str:
        if self.plan is not None:
            return knowledge.patch_template(self.plan.base_template,
                                            knowledge.order_overrides(self.overrides + self.gap_overrides),
                                            self.engine, self.plan.hosts + self.plan.base_ok)
        inherit = section_args(self.inherit_template) if self.inherit_template else {}
        engine = getattr(self.zap, "engine", 1)
        blobs = engine2.blob_names(self.zap.lua_dir) if engine == 2 else None
        return compose({k: r.winner for k, r in self.results.items()}, inherit, engine, blobs)


def resolve_ctx_template(template: str, ctx: ResolveContext) -> str:
    return resolve(template, ctx)
