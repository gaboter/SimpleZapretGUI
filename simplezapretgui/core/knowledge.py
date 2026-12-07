"""Знания из автотеста: какой приём какой стратегии у этого пользователя реально открывает какой адрес.

Автотест хранит по каждой стратегии результат каждой цели (HTTP, TLS 1.2, TLS 1.3). Стратегия же — это
набор секций (профилей winws), и адрес обслуживает ПЕРВАЯ подходящая ему секция: по портам, спискам
доменов, IPSet. Повторяя этот выбор так же, как winws/winws2, мы узнаём, какой именно приём (секция)
открыл или не открыл адрес.

Из этого строится план подбора:
  * основа — стратегия, которая открывает больше всего адресов;
  * то, что основа не открывает, берётся из других стратегий, где этот адрес открылся, — их приём
    переносится отдельной секцией только для этого адреса (--hostlist-domains);
  * подбирать с нуля нужно только адреса, которые не открыла ни одна проверенная стратегия.

Всё работает для любого пользователя: любой набор стратегий (встроенные, свои, подобранные), любые цели
автотеста (targets.txt или «все ресурсы»), zapret 1.x и 2.x. Правила выбора профиля сверены с исходниками
bol-van/zapret и zapret2 (nfq/desync.c dp_match, hostlist.c, ipset.c). Модуль не ходит в сеть.
"""
from __future__ import annotations

import bisect
import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .strategy import ResolveContext, resolve, split_sections, tokenize

# параметры, которые описывают сам приём обхода (переносятся в чужую стратегию);
# всё остальное в секции — это «к чему применять» (фильтры, списки, имя, шаблоны)
ELEMENT_PREFIXES = ("--dpi-desync", "--ip-id", "--orig-", "--dup", "--payload", "--lua-desync",
                    "--out-range", "--in-range")
# параметры, общие для всего winws (а не для секции): могут стоять где угодно
GLOBAL_PREFIXES = ("--wf-", "--lua-init", "--blob", "--ipcache", "--ctrack", "--debug", "--chdir",
                   "%YoutubeWSOptions%")
OK_CODES = {"OK"}
NEUTRAL = {"UNSUP"}           # сервер не поддерживает версию TLS — от стратегии не зависит
# адрес не определился / проверку прервали / сертификат не на это имя — о стратегии ничего не говорит
UNKNOWN = {"DNS", "CANCEL", "CERT"}
WS_ROLE = "ws"
NONE_ROLE = "none"

# встроенные в zapret2 фейки (не нужны в blobs.lua)
BUILTIN_BLOBS = {"fake_default_tls", "fake_default_http", "fake_default_quic"}
_BLOB_REF = r"(?:blob|seqovl_pattern|pattern)=({name})(?=:|$|,)"


def host_of(url: str) -> str:
    """Имя сайта из адреса цели — в том виде, в каком его видит winws (SNI): нижний регистр, punycode."""
    h = re.sub(r"^https?://", "", url.strip(), flags=re.I).split("/")[0]
    if h.startswith("["):
        return h[1:].split("]")[0].lower()
    h = h.split(":")[0].strip().rstrip(".").lower()
    try:
        h = h.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return h


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _val(tok: str) -> str:
    return tok.split("=", 1)[1].strip('"') if "=" in tok else ""


def _ports(spec: str) -> list[tuple[int, int]]:
    out = []
    for item in spec.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", item)
        if m:
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            out.append((a, b))
    return out


def _port_in(port: int, spec: str) -> bool:
    if spec.strip() == "*":
        return True
    neg = spec.startswith("~")
    hit = any(a <= port <= b for a, b in _ports(spec.lstrip("~")))
    return hit != neg


# ---------------------------------------------------------------- списки
@dataclass
class HostFilter:
    """Записи хостлиста: обычные (с поддоменами), точные (^), исключения внутри списка (!, только zapret2)."""
    plain: set = field(default_factory=set)
    exact: set = field(default_factory=set)
    ex_plain: set = field(default_factory=set)
    ex_exact: set = field(default_factory=set)

    def add(self, entry: str) -> None:
        e = entry.strip().lower()
        strict = exempt = False
        while e[:1] in ("^", "!"):
            strict |= e[0] == "^"
            exempt |= e[0] == "!"
            e = e[1:]
        if not e:
            return
        if exempt:
            (self.ex_exact if strict else self.ex_plain).add(e)
        else:
            (self.exact if strict else self.plain).add(e)

    def merge(self, other: "HostFilter") -> None:
        self.plain |= other.plain
        self.exact |= other.exact
        self.ex_plain |= other.ex_plain
        self.ex_exact |= other.ex_exact

    def empty(self) -> bool:
        return not (self.plain or self.exact)


def parse_hostlist_line(line: str) -> str:
    """Запись строки хостлиста так, как её читает winws2: пробелы по краям, комментарии # ; /, конец записи
    на первом пробеле."""
    s = line.strip()
    if not s or s[0] in "#;/":
        return ""
    return s.split()[0]


class ListCache:
    """Файлы списков читаются один раз: домены — фильтром, IPSet — слитыми отсортированными диапазонами."""

    def __init__(self):
        self._hosts: dict[str, HostFilter] = {}
        self._ips: dict[str, Optional[list]] = {}

    def hostlist(self, path: str) -> HostFilter:
        if path not in self._hosts:
            f = HostFilter()
            try:
                for ln in Path(path).read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                    e = parse_hostlist_line(ln)
                    if e:
                        f.add(e)
            except OSError:
                pass
            self._hosts[path] = f
        return self._hosts[path]

    def ipset(self, path: str) -> Optional[list]:
        """Слитые диапазоны IPv4 [(начало, конец)]; None — в файле нет ни одной записи (= любые адреса).
        Файл только с IPv6 — не пустой: адресам IPv4 он не подходит ([])."""
        if path not in self._ips:
            ranges, any_entry = [], False
            try:
                text = Path(path).read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                text = "203.0.113.113/32"        # нет файла — winws не запустится; считаем «никакие»
            for ln in text.splitlines():
                s = ln.strip()
                if not s or s[0] in "#;/":
                    continue
                try:
                    net = ipaddress.ip_network(s.split()[0], strict=False)
                except ValueError:
                    continue
                any_entry = True
                if net.version == 4:
                    ranges.append((int(net.network_address), int(net.broadcast_address)))
            ranges.sort()
            merged: list = []
            for a, b in ranges:                     # вложенные и пересекающиеся подсети — в один диапазон
                if merged and a <= merged[-1][1] + 1:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], b))
                else:
                    merged.append((a, b))
            self._ips[path] = merged if any_entry else None
        return self._ips[path]


def domain_match(host: str, f: HostFilter) -> bool:
    """Как SearchHostList: проверяем имя целиком и все его «хвосты» до домена верхнего уровня включительно;
    точная запись (^) подходит только к имени целиком, исключение (!) на любом шаге — «не подходит»."""
    if is_ip(host):
        return host in f.plain or host in f.exact
    parts = host.split(".")
    for i in range(len(parts)):
        suffix = ".".join(parts[i:])
        if suffix in f.ex_plain or (i == 0 and suffix in f.ex_exact):
            return False
        if suffix in f.plain or (i == 0 and suffix in f.exact):
            return True
    return False


def ip_match(ips: list[str], ranges: Optional[list]) -> Optional[bool]:
    """True/False; None — адрес неизвестен."""
    if ranges is None:
        return True                      # пустой IPSet — любые адреса
    if not ips:
        return None
    starts = [r[0] for r in ranges]
    for ip in ips:
        try:
            n = int(ipaddress.IPv4Address(ip))
        except ValueError:
            continue
        i = bisect.bisect_right(starts, n) - 1
        if i >= 0 and ranges[i][0] <= n <= ranges[i][1]:
            return True
    return False


# ---------------------------------------------------------------- секции стратегии
@dataclass
class Section:
    index: int
    tokens: list[str]            # как в шаблоне (с %LISTS% и т. п.)
    resolved: list[str]          # с подставленными путями — по ним идёт сопоставление
    role: str                    # к чему секция применяется: одинаково у похожих стратегий
    element: list[str]           # сам приём (переносимые параметры), включая взятые из шаблонов --import
    template_name: str = ""      # это шаблон (--template), а не профиль
    transferable: bool = True
    filter_tcp: str = ""         # порты TCP секции (с учётом шаблонов), "" — не задано

    @property
    def is_action(self) -> bool:
        return bool(self.element) and not self.template_name


def _role(resolved: list[str]) -> str:
    bits = []
    for t in resolved:
        name, _, v = t.partition("=")
        v = v.strip('"')
        if name == "--hostlist":
            bits.append("list:" + Path(v).name.lower())
        elif name == "--hostlist-domains":
            bits.append("domains:" + v.lower())
        elif name in ("--ipset", "--ipset-ip"):
            bits.append("ipset:" + (Path(v).name.lower() if name == "--ipset" else v))
    filt = [t.split("=", 1)[1] for t in resolved if t.startswith(("--filter-tcp=", "--filter-udp="))]
    return "|".join(sorted(set(bits))) or ("all:" + ",".join(filt) if filt else "all")


def _template_name(sec: list[str]) -> Optional[str]:
    """Имя шаблона zapret2 или None — это профиль. «--template» без значения берёт имя из --name."""
    if not any(t == "--template" or t.startswith("--template=") for t in sec):
        return None
    name = next((_val(t) for t in sec if t.startswith("--template=")), "")
    return next((_val(t) for t in sec if t.startswith("--name=")), "") or name or "_"


def parse_sections(template: str, ctx: ResolveContext) -> list[Section]:
    """Секции стратегии в порядке выбора winws. Профиль YouTube WS (zapret 2.x) подставляется отдельной
    секцией там, где стоит %YoutubeWSProfile% — она первой забирает googlevideo.com. Секции с --skip
    winws2 пропускает."""
    raw: list[list[str]] = []
    for sec in split_sections(tokenize(template)):
        if "%YoutubeWSProfile%" in sec:
            rest = [t for t in sec if t != "%YoutubeWSProfile%"]
            if ctx.yt_profile:
                for ws in split_sections(tokenize(ctx.yt_profile)):
                    raw.append(["__ws__"] + ws)
            sec = rest
        if "--skip" in sec:
            continue
        raw.append(sec)
    out: list[Section] = []
    for i, sec in enumerate(raw):
        ws = sec[:1] == ["__ws__"]
        sec = [t for t in sec if t != "__ws__"]
        resolved = tokenize(resolve(" ".join(sec), ctx))
        tname = _template_name(sec) or ""
        own = [t for t in sec if t.startswith(ELEMENT_PREFIXES)]
        out.append(Section(i, sec, resolved, WS_ROLE if ws else _role(resolved), own, tname,
                           transferable=not ws))
    # приём и порты — с учётом шаблонов (--import берёт только уже объявленные шаблоны)
    known: dict[str, Section] = {}
    for s in out:
        if not s.template_name:
            imported = []
            for t in s.resolved:
                if t.startswith("--import="):
                    tpl = known.get(_val(t))
                    if tpl:
                        imported += [x for x in tpl.tokens if x.startswith(ELEMENT_PREFIXES)]
            s.element = imported + s.element
        toks = _expanded(s, known)
        s.filter_tcp = ",".join(_val(t) for t in toks if t.startswith("--filter-tcp="))
        if s.template_name:
            known[s.template_name] = s
    return out


def _expanded(sec: Section, templates: dict[str, Section], depth: int = 0) -> list[str]:
    toks = list(sec.resolved)
    if depth > 5:
        return toks
    for t in sec.resolved:
        if t.startswith("--import="):
            tpl = templates.get(_val(t))
            if tpl and tpl is not sec:
                toks += _expanded(tpl, templates, depth + 1)
    return toks


def _hostfilter(toks: list[str], file_key: str, dom_key: str, cache: ListCache) -> Optional[HostFilter]:
    """Фильтр по доменам или None — фильтра нет (пустые списки = как будто списка нет)."""
    f = HostFilter()
    files = [_val(t) for t in toks if t.startswith(file_key + "=")]
    for t in toks:
        if t.startswith(dom_key + "="):
            for d in _val(t).split(","):
                if d.strip():
                    f.add(d)
    for p in files:
        f.merge(cache.hostlist(p))
    return None if f.empty() else f


def section_for(sections: list[Section], host: str, ips: list[str], cache: ListCache,
                port: int = 443) -> tuple[Optional[Section], bool]:
    """Какая секция (профиль winws) обслужит HTTPS-соединение с host: первая подходящая по порядку.

    Как в zapret/zapret2: шаблоны профилями не являются; секция без приёма — тоже профиль (пропускает трафик
    как есть) и, подойдя первой, побеждает; хостлисты сверяются с именем из SNI, а без имени (адрес-IP)
    секция с любым хостлистом, даже только с исключениями, не подходит; в одной секции IPSet и хостлист
    должны подойти оба; исключения проверяются первыми; пустой список равен отсутствию списка.
    Возвращает (секция или None, уверенность) — неуверенность, когда исход зависит от IP, а адрес не известен."""
    templates = {s.template_name: s for s in sections if s.template_name}
    sure = True
    no_name = is_ip(host)
    for s in sections:
        if s.template_name:
            continue
        toks = _expanded(s, templates)
        tcp = [_val(t) for t in toks if t.startswith("--filter-tcp=")]
        udp = [_val(t) for t in toks if t.startswith("--filter-udp=")]
        if tcp:
            if not any(_port_in(port, spec) for spec in tcp):
                continue
        elif udp:
            continue                                   # секция только для UDP
        l7 = [_val(t) for t in toks if t.startswith("--filter-l7=")]
        if l7 and not any(p in ("tls", "all", "known") for v in l7 for p in v.split(",")):
            continue
        sets = [_val(t) for t in toks if t.startswith("--ipset=")]
        ipset_ips = [_val(t) for t in toks if t.startswith("--ipset-ip=")]
        excl_sets = [_val(t) for t in toks if t.startswith("--ipset-exclude=")]
        if excl_sets and ips:
            if any(cache.ipset(p) is not None and ip_match(ips, cache.ipset(p)) for p in excl_sets):
                continue
        if sets or ipset_ips:
            # пустой IPSet ничего не добавляет; если пусты все — подходят любые адреса
            nonempty = [r for r in (cache.ipset(p) for p in sets) if r is not None]
            for v in ipset_ips:
                for item in v.split(","):
                    try:
                        net = ipaddress.ip_network(item.strip(), strict=False)
                        if net.version == 4:
                            nonempty.append([(int(net.network_address), int(net.broadcast_address))])
                        else:
                            nonempty.append([])
                    except ValueError:
                        pass
            if nonempty:
                marks = [ip_match(ips, r) for r in nonempty]
                if not any(marks):
                    if None in marks:
                        sure = False                    # адрес неизвестен — считаем, что подходит
                    else:
                        continue
        excl = _hostfilter(toks, "--hostlist-exclude", "--hostlist-exclude-domains", cache)
        incl = _hostfilter(toks, "--hostlist", "--hostlist-domains", cache)
        if no_name and (excl or incl):
            continue                                    # имени нет — хостлист сверить не с чем
        if excl and domain_match(host, excl):
            continue
        if incl and not domain_match(host, incl):
            continue
        return s, sure
    return None, sure


# ---------------------------------------------------------------- результаты автотеста
def host_verdicts(details: list[dict]) -> dict[str, Optional[bool]]:
    """{адрес: True — открылся, False — не открылся, None — неизвестно (DNS, прерванный тест, только н/д)}.

    Если одна и та же цель проверялась по нескольким ссылкам, открытой она считается, только если открылись
    все: известный провал не перекрывается."""
    out: dict[str, Optional[bool]] = {}
    for d in details or []:
        url = d.get("url", "")
        if not url or url.upper().startswith("PING:"):
            continue
        vals = [v for v in d.get("tests", {}).values() if v not in NEUTRAL]
        h = host_of(url)
        if not vals or any(v in UNKNOWN for v in vals):
            out.setdefault(h, None)
            continue
        v = all(v in OK_CODES for v in vals)
        out[h] = v if out.get(h) is None else (out[h] and v)
    return out


def context_fingerprint(zap) -> dict:
    """При каких настройках шёл автотест: от них зависит, какая секция какой адрес обслуживала."""
    fp = {"ipset": zap.ipset_mode() if zap.lists_dir.exists() else ""}
    if getattr(zap, "engine", 1) == 2:
        fp["ws"] = zap.youtube_ws()
    return fp


@dataclass
class Element:
    """Приём, перенесённый из стратегии: секция-источник и адреса, которые он у пользователя открыл."""
    strategy: str
    role: str
    tokens: list[str]               # параметры приёма
    filter_tcp: str                 # порты секции-источника
    blobs: list[str]                # --blob=... источника, нужные приёму
    hosts: list[str] = field(default_factory=list)

    def key(self) -> str:
        return " ".join(self.tokens)


@dataclass
class Plan:
    base: str = ""                                  # основа — стратегия, открывшая больше всего
    base_template: str = ""
    hosts: list[str] = field(default_factory=list)            # учтённые адреса
    base_ok: list[str] = field(default_factory=list)
    borrowed: list[Element] = field(default_factory=list)     # что берём из других стратегий
    gaps: dict[str, list[str]] = field(default_factory=dict)  # роль в основе -> адреса без решения
    ws_hosts: list[str] = field(default_factory=list)         # не открылись, но их ведёт YouTube WS — не трогаем
    ws_served: list[str] = field(default_factory=list)        # все адреса, которые в основе ведёт YouTube WS
    unbypassed: list[str] = field(default_factory=list)       # не попадают ни в одну секцию основы
    skipped: dict[str, str] = field(default_factory=dict)     # адрес -> почему не учитывается
    tested: list[str] = field(default_factory=list)           # стратегии, на которых основан план
    stale: list[str] = field(default_factory=list)            # проверены при других настройках — не учтены
    per_host: dict[str, dict[str, Optional[bool]]] = field(default_factory=dict)
    note: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.base)

    def gap_hosts(self) -> list[str]:
        return [h for hs in self.gaps.values() for h in hs]


_LUA_DEF = re.compile(r'^--lua-init="?\s*([A-Za-z_]\w*)\s*=(?!=)')


def blob_def_name(token: str) -> str:
    """Имя фейка, который объявляет параметр: --blob=ИМЯ:... или Lua-код --lua-init="ИМЯ=..." ("" — не объявляет)."""
    if token.startswith("--blob="):
        return token.replace('"', "").split("=", 1)[1].split(":", 1)[0]
    m = _LUA_DEF.match(token)
    return m.group(1) if m and "@" not in token.split("=", 1)[1][:2] else ""


def _blob_defs(template: str) -> dict[str, str]:
    """{имя: определение} фейков стратегии: --blob и Lua-код в --lua-init (например zero256=string.rep(...)).
    Общие параметры могут стоять в любой секции."""
    out = {}
    for t in tokenize(template):
        n = blob_def_name(t)
        if n:
            out.setdefault(n, t.replace('"', "") if t.startswith("--blob=") else t)
    return out


def _blob_names(element: list[str]) -> set:
    return {m for t in element for m in re.findall(_BLOB_REF.format(name=r"[A-Za-z_]\w*"), t)}


def _blobs_for(element: list[str], template: str) -> list[str]:
    defs = _blob_defs(template)
    return [defs[n] for n in sorted(_blob_names(element)) if n in defs]


def build_plan(strategies: list, results: dict, version: str, ctx: ResolveContext,
               ips: dict[str, list[str]], extra_hosts: Optional[list[str]] = None,
               context: Optional[dict] = None) -> Plan:
    """strategies — загруженные стратегии (Strategy без ошибок), results — данные автотеста
    {имя: {"details", "zapret_version", "score", "context"?}}; учитываются только проверенные на этой
    версии zapret и, если известно, при тех же настройках IPSet / YouTube WS (context)."""
    cache = ListCache()
    plan = Plan()
    by_name = {s.name: s for s in strategies if not s.error and s.template}
    tested = {}
    for n, r in results.items():
        if n not in by_name or r.get("zapret_version") != version or not r.get("details"):
            continue
        rc = r.get("context")
        if context and rc and any(rc.get(k) != v for k, v in context.items() if k in rc):
            plan.stale.append(n)
            continue
        tested[n] = r
    if not tested:
        plan.note = ("автотест шёл при других настройках IPSet / YouTube WS — запустите его заново"
                     if plan.stale else "нет результатов автотеста на этой версии zapret")
        return plan
    verdicts = {n: host_verdicts(r["details"]) for n, r in tested.items()}
    extra = [host_of(h) for h in (extra_hosts or [])]
    hosts = []
    for h in dict.fromkeys([h for v in verdicts.values() for h in v] + extra):
        if is_ip(h):
            plan.skipped[h] = "адрес-IP: секции по именам сайтов к нему не применить"
        elif h not in extra and all(verdicts[n].get(h) is None for n in tested):
            codes = {v for r in tested.values() for d in r["details"] if host_of(d.get("url", "")) == h
                     for v in d.get("tests", {}).values()}
            plan.skipped[h] = ("сертификат выдан не на это имя — сайта по этому адресу нет (или провайдер подменяет "
                               "DNS); стратегией обхода не исправить" if "CERT" in codes else
                               "адрес не определяется (DNS) — проверить нельзя")
        else:
            hosts.append(h)
    plan.hosts = hosts
    plan.tested = sorted(tested, key=lambda n: -(tested[n].get("score") or 0))
    plan.per_host = {h: {n: verdicts[n].get(h) for n in tested} for h in hosts}

    # основа: сравниваем на адресах, которые проверены у всех стратегий (если стратегии проверялись на разных
    # наборах целей, «больше открыла» иначе значит лишь «больше проверялась»), затем по доле открытых
    common = [h for h in hosts if all(verdicts[n].get(h) is not None for n in tested)]

    def rank(n: str):
        known = [h for h in hosts if verdicts[n].get(h) is not None]
        ok_all = sum(1 for h in known if verdicts[n][h])
        return (sum(1 for h in common if verdicts[n][h]), ok_all / len(known) if known else 0.0,
                ok_all, tested[n].get("score") or 0)
    base = max(tested, key=rank)
    plan.base = base
    plan.base_template = by_name[base].template
    sections = {n: parse_sections(by_name[n].template, ctx) for n in tested}

    def handler(n: str, h: str):
        return section_for(sections[n], h, ips.get(h, []), cache)

    elements: dict[str, Element] = {}
    for h in hosts:
        bsec, _sure = handler(base, h)
        if bsec is not None and bsec.role == WS_ROLE:
            plan.ws_served.append(h)
        if verdicts[base].get(h) is True:
            plan.base_ok.append(h)
            continue
        if bsec is not None and bsec.role == WS_ROLE:
            plan.ws_hosts.append(h)            # видеопоток в режиме YouTube WS — его не перекрываем
            continue
        if bsec is None:
            plan.unbypassed.append(h)
        donors = []
        for n in plan.tested:
            if n == base or verdicts[n].get(h) is not True:
                continue
            sec, _ = handler(n, h)
            if sec is None or not sec.transferable or not sec.element:
                continue                       # открылся без обхода или через YouTube WS — переносить нечего
            donors.append((n, sec))
        if not donors:
            role = bsec.role if bsec else NONE_ROLE
            plan.gaps.setdefault(role, []).append(h)
            continue
        for n, sec in donors:
            el = Element(n, sec.role, list(sec.element), sec.filter_tcp or "443",
                         _blobs_for(sec.element, by_name[n].template))
            k = el.key()
            if k not in elements:
                elements[k] = el
            if h not in elements[k].hosts:
                elements[k].hosts.append(h)
    # жадное покрытие: сначала приём, который открывает больше всего недостающих адресов
    need = {h for el in elements.values() for h in el.hosts}
    order = {n: i for i, n in enumerate(plan.tested)}
    while need:
        best = max(elements.values(), key=lambda e: (len(need & set(e.hosts)), -order.get(e.strategy, 99)))
        got = [h for h in best.hosts if h in need]
        if not got:
            break
        plan.borrowed.append(Element(best.strategy, best.role, best.tokens, best.filter_tcp, best.blobs, got))
        need -= set(got)
    return plan


# ---------------------------------------------------------------- подписи
_FRIENDLY = (("discord", "Discord"), ("youtu", "YouTube"), ("ytimg", "YouTube"), ("googlevideo", "YouTube"),
             ("ggpht", "YouTube"), ("cloudflare", "Cloudflare"), ("google", "Google"), ("gstatic", "Google"))


def role_title(role: str, hosts: list[str]) -> str:
    """Понятное название группы адресов: по самим адресам, иначе — по секции стратегии."""
    names = [next((t for k, t in _FRIENDLY if k in h), "") for h in hosts]
    if names and all(names) and len(set(names)) == 1:
        return names[0]
    if "list-google" in role:
        return "YouTube и Google"
    if "list-general" in role:
        return "Сайты из списка обхода"
    if role.startswith("ipset") or "|ipset" in role:
        return "Адреса из IPSet"
    if role.startswith("domains:"):
        return role.split(":", 1)[1].split(",")[0]
    if role == NONE_ROLE:
        return "Сайты вне списков"
    return "Другие адреса"


def override_domains(hosts: list[str], others: list[str]) -> list[str]:
    """Записи --hostlist-domains для секции-заплатки. Обычно — с поддоменами (сайт целиком), но если среди
    остальных адресов есть поддомен этого адреса, — точная запись «^адрес», чтобы не перехватить чужой."""
    out = []
    for h in hosts:
        h = h.lstrip("^")
        clash = any(o != h and o.endswith("." + h) and o not in hosts for o in others)
        out.append(("^" + h) if clash else h)
    return out


def order_overrides(overrides: list) -> list:
    """Секции «только для этих адресов» — от более конкретных к общим: --hostlist-domains=discord.com
    поймал бы и updates.discord.com, поэтому секция для поддомена должна стоять раньше."""
    return sorted(overrides, key=lambda o: -max((h.count(".") for h in o[0]), default=0))


# ---------------------------------------------------------------- сборка стратегии
def split_globals(sec: list[str]) -> tuple[list[str], list[str]]:
    g = [t for t in sec if t.startswith(GLOBAL_PREFIXES)]
    return g, [t for t in sec if t not in g]


def _rename_blob(tokens: list[str], old: str, new: str) -> list[str]:
    rx = re.compile(_BLOB_REF.format(name=re.escape(old)))
    return [rx.sub(lambda m: m.group(0).replace(old, new, 1), t) for t in tokens]


def patch_template(template: str, overrides: list[tuple[list[str], str, list[str], list[str]]],
                   engine: int, all_hosts: Optional[list[str]] = None) -> str:
    """Добавить в стратегию секции «только для этих адресов».

    overrides: [(адреса, порты TCP, параметры приёма, нужные --blob)]. Секции ставятся перед первым профилем
    (после шаблонов zapret2, объявленных до него), чтобы winws выбрал их первыми. Пустой приём —
    секция-«пропуск»: адрес идёт без обхода (если его ломает сама стратегия).
    Все --blob собираются в общие параметры; одноимённый фейк с другим содержимым переименовывается,
    чтобы каждый приём работал с тем фейком, с которым его проверили."""
    if not overrides:
        return template
    secs = split_sections(tokenize(template))
    blobs: dict[str, str] = {}
    hoisted = []
    for i, s in enumerate(secs):
        keep = []
        for t in s:
            if t.startswith("--blob="):
                d = t.replace('"', "")
                n = d.split("=", 1)[1].split(":", 1)[0]
                if n not in blobs:
                    blobs[n] = d
                    hoisted.append(t)
            else:
                if blob_def_name(t):
                    blobs.setdefault(blob_def_name(t), t)
                keep.append(t)
        secs[i] = keep
    globals0, first = split_globals(secs[0])
    secs[0] = first
    # перед первым профилем; шаблоны zapret2, объявленные раньше, на месте
    at = next((i for i, s in enumerate(secs) if s and _template_name(s) is None), len(secs))
    tpl_before = {_template_name(s) for s in secs[:at] if s and _template_name(s)}
    others = list(all_hosts or []) + [h for o in overrides for h in o[0]]
    new_secs, extra_blobs = [], []
    for hosts, ports, element, need in overrides:
        element = list(element)
        for d in need:
            n = blob_def_name(d)
            if not n:
                continue
            if not d.startswith("--blob="):          # фейк из Lua-кода (--lua-init="ИМЯ=...")
                if n not in blobs:
                    blobs[n] = d
                    extra_blobs.append(d)
                continue
            d = d.replace('"', "")
            if n not in blobs:
                blobs[n] = d
                extra_blobs.append(d)
            elif blobs[n] != d:
                k = 2
                while f"{n}_{k}" in blobs:
                    k += 1
                new = f"{n}_{k}"
                nd = d.replace(f"--blob={n}:", f"--blob={new}:", 1)
                blobs[new] = nd
                extra_blobs.append(nd)
                element = _rename_blob(element, n, new)
        doms = ",".join(override_domains(hosts, others))
        dom_tok = f'--hostlist-domains="{doms}"' if "^" in doms else f"--hostlist-domains={doms}"
        s = [f"--filter-tcp={ports or '443'}", dom_tok]
        if engine == 2 and "h" in tpl_before:
            s.append("--import=h")                       # исключения пользователя действуют и здесь
        new_secs.append(s + element)
    out = secs[:at] + new_secs + secs[at:]
    out = [s for s in out if s]
    out[0] = globals0 + hoisted + extra_blobs + out[0]
    return " --new ".join(" ".join(s) for s in out)
