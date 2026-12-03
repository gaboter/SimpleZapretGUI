"""Работа с установленной копией zapret-discord-youtube.

Повторяет логику service.bat (установка/удаление службы, Game Filter, IPSet, фейки,
пользовательские списки), но без консольных окон и без открытия браузера.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import log, winutil
from .paths import (IS_WINDOWS, SERVICE_NAME, SERVICE_REG_KEY, SERVICE_REG_VALUE,
                    USER_STRATEGIES_DIR, ZAPRET_DIR)
from .strategy import (EXE_OF, ResolveContext, Strategy, load_strategy, natural_key, normalize_cmd,
                       read_text, resolve)

IPSET_NONE_MARK = "203.0.113.113/32"
CONFLICT_SERVICES = ("GoodbyeDPI", "discordfix_zapret", "winws1", "winws2")


class ZapretError(Exception):
    pass


@dataclass
class Status:
    installed: bool = False
    version: str = ""
    winws_pids: list = field(default_factory=list)
    running: bool = False
    source: str = ""                  # app | service | external
    strategy: str = ""
    started_at: float = 0.0
    service_exists: bool = False
    service_state: str = ""
    service_strategy: str = ""
    service_foreign_path: str = ""    # служба zapret установлена из другой папки
    windivert_state: str = ""
    conflicts: list = field(default_factory=list)
    issues: list = field(default_factory=list)     # [(код, текст)] — предупреждения для главной


class Zapret:
    def __init__(self, root: Path = ZAPRET_DIR):
        self.root = root
        self._proc: Optional[subprocess.Popen] = None
        self._proc_strategy = ""
        self._proc_output: list[str] = []
        self._lock = threading.RLock()
        self.auto_tcp_ts = True        # включать TCP timestamps перед запуском (как service.bat)

    # ------------------------------------------------------------ базовое
    @property
    def bin_dir(self) -> Path:
        return self.root / "bin"

    @property
    def lists_dir(self) -> Path:
        return self.root / "lists"

    @property
    def utils_dir(self) -> Path:
        return self.root / "utils"

    @property
    def lua_dir(self) -> Path:
        return self.root / "lua"

    @property
    def engine(self) -> int:
        """Поколение установленного zapret: 2 — winws2.exe (ядро zapret2, 2.x), иначе 1 — winws.exe."""
        return engine_of(self.root)

    @property
    def winws(self) -> Path:
        return self.bin_dir / EXE_OF[self.engine]

    def installed(self) -> bool:
        return (self.root / "service.bat").exists() and self.winws.exists()

    def version(self) -> str:
        return read_version(self.root)

    # ------------------------------------------------------------ стратегии
    def _check_engine(self, s: Strategy) -> Strategy:
        """Стратегия для другого поколения zapret не запустится — помечаем её ошибкой."""
        eng = self.engine
        if not s.error and s.engine != eng:
            s.error = (f"стратегия написана для zapret {s.engine}.x ({EXE_OF[s.engine]}), а установлен "
                       f"zapret {eng}.x ({EXE_OF[eng]}) — параметры несовместимы")
        return s

    def strategies(self) -> list[Strategy]:
        if not self.root.exists():
            return []
        user_names = {p.stem.lower() for p in USER_STRATEGIES_DIR.glob("*.bat")}
        res = []
        for p in self.root.glob("*.bat"):
            if p.name.lower().startswith("service"):
                continue
            res.append(self._check_engine(load_strategy(p, user=p.stem.lower() in user_names)))
        res.sort(key=lambda s: natural_key(s.name))
        return res

    def strategy(self, name: str) -> Optional[Strategy]:
        p = self.root / f"{name}.bat"
        if not p.exists():
            return None
        user = (USER_STRATEGIES_DIR / p.name).exists()
        return self._check_engine(load_strategy(p, user))

    def context(self) -> ResolveContext:
        gf = self.game_filter()
        ctx = ResolveContext(self.root, gf["tcp_value"], gf["udp_value"])
        if self.engine == 2:
            ctx.yt_options, ctx.yt_profile = self.youtube_ws_args()
        return ctx

    def command_args(self, s: Strategy) -> str:
        if s.error:
            raise ZapretError(f"стратегия «{s.name}» повреждена: {s.error}")
        return resolve(s.template, self.context())

    # ------------------------------------------------------------ подготовка
    def ensure_user_lists(self) -> None:
        """Аналог :load_user_lists — пользовательские списки не должны быть пустыми."""
        L = self.lists_dir
        L.mkdir(parents=True, exist_ok=True)
        defaults = {
            "ipset-exclude-user.txt": "203.0.113.113/32\r\n",
            "list-general-user.txt": "# Never leave this file empty\r\ndomain.example.abc\r\n",
            "list-exclude-user.txt": "domain.example.abc\r\n",
        }
        for name, content in defaults.items():
            f = L / name
            if not f.exists() or not f.read_text(encoding="utf-8", errors="ignore").strip():
                f.write_text(content, encoding="utf-8", newline="")
        # как :youtube_ws_status — файл настройки создаётся при первом запуске (режим по умолчанию)
        if self.engine == 2 and not (self.utils_dir / "youtube_ws.enabled").exists():
            try:
                self.set_youtube_ws(self.youtube_ws())
            except (OSError, ZapretError):
                pass

    def disable_bat_update_check(self) -> None:
        """Убирает флаг check_updates.enabled: батники больше не откроют браузер."""
        f = self.utils_dir / "check_updates.enabled"
        if f.exists():
            try:
                f.unlink()
                log.info("Проверка обновлений в батниках отключена — её выполняет приложение")
            except OSError:
                pass

    def bat_update_check_enabled(self) -> bool:
        return (self.utils_dir / "check_updates.enabled").exists()

    def tcp_enable(self) -> None:
        """Как service.bat: перед запуском включить TCP timestamps (нужны стратегиям с fooling=ts).

        Отключается настройкой «Включать TCP timestamps при запуске обхода».
        """
        if not IS_WINDOWS or not self.auto_tcp_ts:
            return
        if winutil.tcp_timestamps() is not True:
            state = winutil.set_tcp_timestamps(True)
            if state is True:
                log.info("TCP timestamps включены")
            else:
                log.warn("Не удалось включить TCP timestamps — Windows не применила изменение")

    # ------------------------------------------------------------ запуск / остановка
    def start(self, s: Strategy, wait: float = 2.0) -> None:
        if not self.installed():
            raise ZapretError("zapret не установлен")
        args = self.command_args(s)
        with self._lock:
            svc = winutil.service_query(SERVICE_NAME)
            if svc.running:
                raise ZapretError("служба zapret уже работает — остановите её или используйте режим «Служба»")
            self.stop_process()
            self.ensure_user_lists()
            self.tcp_enable()
            if not IS_WINDOWS:
                raise ZapretError("запуск winws возможен только в Windows")
            cmdline = f'"{self.winws}" {args}'
            self._proc_output = []
            try:
                self._proc = subprocess.Popen(
                    cmdline, cwd=str(self.bin_dir),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    creationflags=winutil.CREATE_NO_WINDOW, startupinfo=winutil.startupinfo())
            except OSError as e:
                raise ZapretError(f"не удалось запустить {self.winws.name}: {e}") from e
            self._proc_strategy = s.name
            threading.Thread(target=self._reader, args=(self._proc,), daemon=True).start()
        t0 = time.time()
        while time.time() - t0 < wait:
            if self._proc.poll() is not None:
                out = "\n".join(self._proc_output[-15:]).strip()
                self._proc = None
                raise ZapretError(f"{self.winws.name} завершился сразу после запуска"
                                  + (f":\n{out}" if out else " (возможен конфликт с другим обходом или антивирусом)"))
            time.sleep(0.1)

    def start_raw(self, args: list[str], wait: float = 0.6, name: str = "подбор") -> None:
        """Запустить winws с готовым списком параметров (для подбора стратегии)."""
        if not IS_WINDOWS:
            raise ZapretError("запуск winws возможен только в Windows")
        with self._lock:
            self.stop_process()
            self._proc_output = []
            try:
                self._proc = subprocess.Popen(
                    [str(self.winws), *args], cwd=str(self.bin_dir),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    creationflags=winutil.CREATE_NO_WINDOW, startupinfo=winutil.startupinfo())
            except OSError as e:
                raise ZapretError(f"не удалось запустить {self.winws.name}: {e}") from e
            self._proc_strategy = name
            threading.Thread(target=self._reader, args=(self._proc,), kwargs={"quiet": True},
                             daemon=True).start()
        t0 = time.time()
        while time.time() - t0 < wait:
            if self._proc is None or self._proc.poll() is not None:
                out = " ".join(self._proc_output[-3:]).strip()
                self._proc = None
                raise ZapretError(out or "winws не принял параметры")
            time.sleep(0.05)

    def wait_ready(self, timeout: float = 4.0) -> bool:
        """Дождаться, пока winws начнёт перехват («windivert initialized. capture is started.»).

        Старые сборки могут не писать эту строку — тогда просто ждём timeout, пока процесс жив.
        """
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self._proc is None or self._proc.poll() is not None:
                return False
            if any("capture is started" in ln or "windivert initialized" in ln for ln in self._proc_output):
                return True
            time.sleep(0.05)
        return self._proc is not None and self._proc.poll() is None

    def _reader(self, proc: subprocess.Popen, quiet: bool = False) -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = winutil._decode(raw).rstrip()
                if line:
                    self._proc_output.append(line)
                    del self._proc_output[:-300]
                    low = line.lower()
                    if not quiet and ("error" in low or "could not" in low or "failed" in low):
                        log.error(f"winws: {line}")
        except Exception:
            pass
        code = proc.poll()
        if proc is self._proc and code is not None and not quiet:
            log.error(f"{self.winws.name} неожиданно завершился (код {code})")

    def process_output(self) -> list[str]:
        return list(self._proc_output)

    def own_process_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop_process(self, unload_driver: bool = False) -> None:
        """Остановить winws (winws.exe / winws2.exe). unload_driver — ещё и выгрузить WinDivert, как это делает service.bat."""
        with self._lock:
            if self._proc is not None:
                p, self._proc = self._proc, None
                try:
                    p.kill()
                    p.wait(3)
                except Exception:
                    pass
            winutil.kill_winws()
            if unload_driver:
                self.unload_driver()

    def unload_driver(self) -> bool:
        """Выгрузить драйвер WinDivert, если им больше никто не пользуется."""
        if winutil.winws_running():
            return False
        done = False
        for drv in ("WinDivert", "WinDivert14"):
            if winutil.service_query(drv).exists:
                winutil.service_stop(drv)
                winutil.service_delete(drv)
                done = True
        return done

    def stop_all(self, unload_driver: bool = True) -> None:
        """Полная остановка: процесс, служба zapret (остаётся установленной), WinDivert."""
        svc = winutil.service_query(SERVICE_NAME)
        if svc.running:
            winutil.service_stop(SERVICE_NAME)
        self.stop_process(unload_driver)

    def shutdown_everything(self) -> str:
        """«Выключить всё»: любая служба zapret, все winws.exe / winws2.exe, конфликтующие обходы, драйвер WinDivert.

        Службы не удаляются (кроме драйвера WinDivert, который winws создаёт заново при запуске),
        только останавливаются.
        """
        done = []
        svc = winutil.service_query(SERVICE_NAME)
        if svc.running or svc.state == "STOP_PENDING":
            winutil.service_stop(SERVICE_NAME)
            done.append("служба zapret остановлена")
        if winutil.winws_running():
            done.append("winws завершён")
        with self._lock:
            self._proc = None
        winutil.kill_winws()
        existing = {n.lower(): n for n, _ in winutil.list_services()}
        for c in CONFLICT_SERVICES:
            if c.lower() in existing:
                winutil.service_stop(existing[c.lower()])
                done.append(f"служба {existing[c.lower()]} остановлена")
        if self.unload_driver():
            done.append("драйвер WinDivert выгружен")
        return ", ".join(done) or "нечего выключать"

    # ------------------------------------------------------------ служба
    def service_install(self, s: Strategy) -> None:
        args = self.command_args(s)
        self.ensure_user_lists()
        self.tcp_enable()
        self.stop_process()
        winutil.service_stop(SERVICE_NAME)
        winutil.service_delete(SERVICE_NAME)
        time.sleep(0.5)
        # zapret 2.x: службу Windows запускает из System32, а blobs.lua ищет фейки относительно текущей
        # папки — поэтому, как service.bat, просим winws2 перейти в свою папку (--chdir)
        chdir = "--chdir " if self.engine == 2 else ""
        bin_path = f'"{self.winws}" {chdir}{args}'
        rc, out = winutil.run(["sc", "create", SERVICE_NAME, "binPath=", bin_path,
                               "DisplayName=", "zapret", "start=", "auto"], timeout=20)
        if rc != 0:
            raise ZapretError(f"не удалось создать службу: {out.strip()}")
        winutil.run(["sc", "description", SERVICE_NAME, "Zapret DPI bypass software"], timeout=10)
        winutil.reg_write("HKLM", SERVICE_REG_KEY, SERVICE_REG_VALUE, s.name)
        rc, out = winutil.run(["sc", "start", SERVICE_NAME], timeout=20)
        if rc != 0:
            raise ZapretError(f"служба создана, но не запустилась: {out.strip()}")

    def service_start(self) -> None:
        self.stop_process()
        rc, out = winutil.run(["sc", "start", SERVICE_NAME], timeout=20)
        if rc != 0 and "1056" not in out:
            raise ZapretError(f"служба не запустилась: {out.strip()}")

    def service_remove(self) -> None:
        """Аналог «Remove Services»: служба zapret, процесс winws, драйвер WinDivert."""
        svc = winutil.service_query(SERVICE_NAME)
        if svc.exists:
            winutil.service_stop(SERVICE_NAME)
            winutil.service_delete(SERVICE_NAME)
        self.stop_process()
        for drv in ("WinDivert", "WinDivert14"):
            if winutil.service_query(drv).exists:
                winutil.service_stop(drv)
                winutil.service_delete(drv)

    def service_strategy(self) -> str:
        return winutil.reg_read("HKLM", SERVICE_REG_KEY, SERVICE_REG_VALUE) or ""

    # ------------------------------------------------------------ Game Filter
    def game_filter(self) -> dict:
        f = self.utils_dir / "game_filter.enabled"
        mode, tcp_r, udp_r = "disabled", "1024-65535", "1024-65535"
        if f.exists():
            for ln in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                k, _, v = ln.strip().partition("=")
                k = k.strip().lower()
                v = v.strip()
                if k == "mode" and v:
                    mode = v.lower()
                elif k == "all":
                    mode = "all"
                elif k == "tcp":
                    if not v:
                        mode = "tcp"
                    elif valid_ports(v):
                        tcp_r = v
                elif k == "udp":
                    if not v:
                        mode = "udp"
                    elif valid_ports(v):
                        udp_r = v
        if mode not in ("all", "tcp", "udp"):
            mode = "disabled"
        tcp_v = tcp_r if mode in ("all", "tcp") else "12"
        udp_v = udp_r if mode in ("all", "udp") else "12"
        return {"mode": mode, "tcp": tcp_r, "udp": udp_r, "tcp_value": tcp_v, "udp_value": udp_v}

    def set_game_filter(self, mode: str, tcp: str, udp: str) -> None:
        tcp = tcp.replace(" ", "") or "1024-65535"
        udp = udp.replace(" ", "") or "1024-65535"
        if not valid_ports(tcp) or not valid_ports(udp):
            raise ZapretError("неверный формат портов (пример: 1024-1934,1936-65535)")
        self.utils_dir.mkdir(parents=True, exist_ok=True)
        (self.utils_dir / "game_filter.enabled").write_text(
            f"mode={mode}\r\ntcp={tcp}\r\nudp={udp}\r\n", encoding="utf-8", newline="")

    # ------------------------------------------------------------ YouTube WS (только zapret 2.x)
    def youtube_ws_modes(self) -> list[str]:
        return list(_youtube_ws_spec(self.root)["modes"])

    def youtube_ws(self) -> str:
        """Режим YouTube WS из utils/youtube_ws.enabled, как в :youtube_ws_status.

        Файла нет — режим по умолчанию (ws-disorder); неизвестный режим — disabled.
        """
        spec = _youtube_ws_spec(self.root)
        f = self.utils_dir / "youtube_ws.enabled"
        if not f.exists():
            return spec["default"]
        m = re.search(r"(?im)^\s*mode=([a-z][a-z0-9-]*)\s*$", f.read_text(encoding="utf-8", errors="ignore"))
        mode = m.group(1).lower() if m else ""
        return mode if mode in spec["modes"] else "disabled"

    def set_youtube_ws(self, mode: str) -> None:
        if mode not in _youtube_ws_spec(self.root)["modes"]:
            raise ZapretError(f"неизвестный режим YouTube WS: {mode}")
        self.utils_dir.mkdir(parents=True, exist_ok=True)
        (self.utils_dir / "youtube_ws.enabled").write_text(f"mode={mode}\r\n", encoding="utf-8", newline="")

    def youtube_ws_args(self) -> tuple[str, str]:
        """Значения %YoutubeWSOptions% и %YoutubeWSProfile% для текущего режима ("" — выключен).

        В service.bat Lua-файлы указаны относительно bin (..\\lua\\) — подставляем полный путь, чтобы
        одинаково работали и сеанс, и служба."""
        spec = _youtube_ws_spec(self.root)
        mode = self.youtube_ws()
        if mode == "disabled" or mode not in spec["modes"]:
            return "", ""
        actions, extra = spec["modes"][mode]
        lua = str(self.lua_dir) + "\\"
        opts = re.sub(r"\.\.[\\/]lua[\\/]", lambda _m: lua, spec["options"])
        if extra:
            opts += " " + extra
        profile = spec["profile"].replace("%YoutubeWSActions%", actions)
        return re.sub(r"  +", " ", opts).strip(), re.sub(r"  +", " ", profile).strip()

    # ------------------------------------------------------------ IPSet
    def ipset_mode(self) -> str:
        f = self.lists_dir / "ipset-all.txt"
        if not f.exists():
            return "none"
        raw = f.read_text(encoding="utf-8", errors="ignore")
        if not raw.strip():
            return "any"
        if IPSET_NONE_MARK in raw:
            return "none"
        return "loaded"

    def set_ipset_mode(self, target: str) -> None:
        f = self.lists_dir / "ipset-all.txt"
        backup = self.lists_dir / "ipset-all.txt.backup"
        cur = self.ipset_mode()
        if cur == target:
            return
        if cur == "loaded":
            shutil.copyfile(f, backup)
        if target == "none":
            f.write_text(IPSET_NONE_MARK + "\r\n", encoding="utf-8", newline="")
        elif target == "any":
            f.write_text("", encoding="utf-8")
        elif target == "loaded":
            if not backup.exists():
                raise ZapretError("нет сохранённого списка IP — сначала обновите IPSet")
            shutil.copyfile(backup, f)

    def write_ipset_list(self, content: str) -> None:
        """Новый список IP: в файл, если режим loaded, иначе в резервную копию."""
        target = "ipset-all.txt" if self.ipset_mode() == "loaded" else "ipset-all.txt.backup"
        (self.lists_dir / target).write_text(content, encoding="utf-8")

    # ------------------------------------------------------------ фейки
    def fakes(self) -> dict:
        files = {}
        active = {"discord": "", "game": ""}
        if not self.bin_dir.exists():
            return {"files": files, "active": active}
        hashes = {}
        for p in sorted(self.bin_dir.glob("*.bin")):
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            if p.stem.upper().startswith("ACTIVE_"):
                hashes[p.stem.upper()] = h
            else:
                files[p.stem] = h
        for key, fname in (("discord", "ACTIVE_DISCORD_UDP"), ("game", "ACTIVE_GAME_UDP")):
            for n, h in files.items():
                if h == hashes.get(fname):
                    active[key] = n
                    break
        return {"files": files, "active": active}

    def set_fake(self, kind: str, source: str) -> None:
        dst = self.bin_dir / ("ACTIVE_DISCORD_UDP.bin" if kind == "discord" else "ACTIVE_GAME_UDP.bin")
        src = self.bin_dir / f"{source}.bin"
        if not src.exists():
            raise ZapretError(f"файл {src.name} не найден")
        shutil.copyfile(src, dst)

    # ------------------------------------------------------------ статус
    def status(self) -> Status:
        st = Status(installed=self.installed(), version=self.version() if self.root.exists() else "")
        procs = winutil.find_winws()
        st.winws_pids = [p.pid for p in procs]
        st.running = bool(procs)
        svc = winutil.service_query(SERVICE_NAME)
        st.service_exists, st.service_state = svc.exists, svc.state
        if svc.exists:
            st.service_strategy = self.service_strategy()
            if svc.bin_path and str(self.root).lower() not in svc.bin_path.lower():
                st.service_foreign_path = svc.bin_path
        wd = winutil.service_query("WinDivert")
        st.windivert_state = wd.state if wd.exists else ""
        if procs:
            p = procs[0]
            st.started_at = p.create_time
            if self.own_process_alive():
                st.source, st.strategy = "app", self._proc_strategy
            elif svc.running:
                st.source, st.strategy = "service", st.service_strategy
            else:
                st.source = "external"
                st.strategy = self.match_cmdline(p.cmdline)
        existing = {n.lower() for n, _ in winutil.list_services()}
        st.conflicts = [c for c in CONFLICT_SERVICES if c.lower() in existing]
        if st.source == "external":
            st.issues.append(("external", "zapret запущен вне приложения"
                              + (f" (стратегия «{st.strategy}»)" if st.strategy else " (вручную через .bat)")
                              + ". Его можно выключить отсюда."))
        if st.service_foreign_path:
            st.issues.append(("foreign", "Служба zapret установлена из другой папки:\n"
                              + st.service_foreign_path[:160]))
        if svc.state == "STOP_PENDING":
            st.issues.append(("stop_pending", "Служба zapret зависла при остановке — вероятен конфликт "
                                              "с другим обходом."))
        if not procs and wd.exists and wd.state in ("RUNNING", "STOP_PENDING"):
            st.issues.append(("windivert", "Драйвер WinDivert активен без winws — возможно, работает "
                                           "другой обход или драйвер остался после прошлого запуска."))
        if st.conflicts:
            st.issues.append(("conflicts", "Найдены конфликтующие обходы: " + ", ".join(st.conflicts)))
        if st.installed and not (self.bin_dir / "WinDivert64.sys").exists():
            st.issues.append(("no_sys", "Файл WinDivert64.sys не найден — вероятно, его удалил антивирус."))
        return st

    def match_cmdline(self, cmdline: str) -> str:
        """Угадывает стратегию по командной строке уже работающего winws.exe / winws2.exe."""
        target = normalize_cmd(cmdline)
        if not target:
            return ""
        best, best_score = "", 0.0
        ctx = self.context()
        for s in self.strategies():
            if s.error:
                continue
            cand = normalize_cmd(resolve(s.template, ctx))
            if cand == target:
                return s.name
            a, b = set(cand), set(target)
            score = len(a & b) / max(1, len(a | b))
            if score > best_score:
                best, best_score = s.name, score
        return best if best_score > 0.9 else ""


def valid_ports(spec: str) -> bool:
    spec = spec.replace(" ", "")
    if not spec:
        return False
    for item in spec.split(","):
        m = re.fullmatch(r"([1-9]\d{0,4})(?:-([1-9]\d{0,4}))?", item)
        if not m:
            return False
        a = int(m.group(1))
        b = int(m.group(2) or a)
        if a > 65535 or b > 65535 or a > b:
            return False
    return True


def engine_of(root: Path) -> int:
    """2 — в папке zapret 2.x (bin/winws2.exe), 1 — zapret 1.x (bin/winws.exe) или ничего нет."""
    return 2 if (root / "bin" / "winws2.exe").exists() else 1


# Режимы YouTube WS — как в service.bat 2.0.0. Если в service.bat они другие (новая версия zapret),
# берём их оттуда: так приложение не отстаёт от изменений в режимах.
_YT_DEFAULT = {
    "default": "ws-disorder",
    "options": '--wf-tcp-empty=1 --ipcache-hostname=1 --lua-init=@"..\\lua\\wssize-compensate.lua" '
               '--lua-init=@"..\\lua\\wssize-retry.lua"',
    "profile": "--name=GooglevideoWS --filter-tcp=443 --hostlist-domains=googlevideo.com --payload=all "
               "--in-range=-s1 --lua-desync=wssize_first_retry --lua-desync=wssize_compensate --in-range=x "
               "--lua-desync=wssize:wsize=1:scale=1 --payload=tls_client_hello %YoutubeWSActions% --new",
    "modes": {
        "disabled": ("", ""),
        "ws-fake": ("--lua-desync=fake:blob=gz:tcp_seq=-10000:tcp_ack=-66000:ip_id=zero:repeats=5 "
                    "--lua-desync=multidisorder:pos=1,midsld:ip_id=zero", "--blob=gz:0x00000000"),
        "ws-disorder": ("--lua-desync=multidisorder:pos=1,midsld-1:ip_id=zero", ""),
        "ws-disorder2": ("--lua-desync=multidisorder:pos=1,sld+2,midsld+2,endhost-3:ip_id=zero", ""),
    },
}
_yt_cache: dict = {}


def _youtube_ws_spec(root: Path) -> dict:
    sb = root / "service.bat"
    try:
        key = (str(sb), sb.stat().st_mtime)
    except OSError:
        return _YT_DEFAULT
    if key in _yt_cache:
        return _yt_cache[key]
    spec = _YT_DEFAULT
    try:
        text = read_text(sb)
        modes = {}
        for m in re.finditer(r'(?im)^\s*call\s+:youtube_ws_mode\s+([a-z][a-z0-9-]*)'
                             r'(?:\s+"([^"]*)")?(?:\s+"([^"]*)")?\s*$', text):
            modes[m.group(1).lower()] = ((m.group(2) or "").strip(), (m.group(3) or "").strip())
        # первое присваивание — обнуление (set "YoutubeWSOptions="), нужно первое непустое без самоссылки
        def assigned(var: str) -> Optional[re.Match]:
            return next((m for m in re.finditer(rf'(?im)^\s*set\s+"{var}=(.*)"\s*$', text)
                         if m.group(1).strip() and f"%{var}%" not in m.group(1)), None)

        opts, prof = assigned("YoutubeWSOptions"), assigned("YoutubeWSProfile")
        dflt = re.search(r'(?im)^\s*if\s+not\s+exist\s+"%YoutubeWSFile%"\s+set\s+"YoutubeWSRequestedMode='
                         r'([a-z0-9-]+)"', text)
        if modes and opts and prof and "disabled" in modes:
            spec = {"default": dflt.group(1).lower() if dflt else _YT_DEFAULT["default"],
                    "options": opts.group(1).strip(), "profile": prof.group(1).strip(), "modes": modes}
    except Exception:  # noqa: BLE001
        spec = _YT_DEFAULT
    _yt_cache.clear()
    _yt_cache[key] = spec
    return spec


def read_version(root: Path) -> str:
    """Версия берётся из service.bat (LOCAL_VERSION) — релизные архивы не содержат .service."""
    sb = root / "service.bat"
    if sb.exists():
        m = re.search(r'set\s+"LOCAL_VERSION=([^"]+)"', sb.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1).strip()
    v = root / ".service" / "version.txt"
    if v.exists():
        return v.read_text(encoding="utf-8", errors="ignore").strip()
    return ""


def version_tuple(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v.strip().lstrip("vV")) if x)
