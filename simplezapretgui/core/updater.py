"""Проверка обновлений zapret, загрузка релиза и установка с переносом настроек.

Что переносится при обновлении:
  * пользовательские списки lists/*-user.txt и любые нестандартные файлы в lists/;
  * правки встроенных списков (overrides) — применяются заново;
  * Game Filter (utils/game_filter.enabled);
  * режим IPSet (none / any / loaded) и загруженный список IP;
  * выбранные активные фейки (ACTIVE_DISCORD_UDP.bin / ACTIVE_GAME_UDP.bin);
  * режим YouTube WS (utils/youtube_ws.enabled, zapret 2.x);
  * пользовательские стратегии из редактора;
  * состояние обхода: если работала служба — она переустанавливается с той же стратегией,
    если работал сеанс — перезапускается.
Старая версия сохраняется в backups/ и восстанавливается при любой ошибке.

Поддерживаются обе линейки: 1.x (bin/winws.exe) и 2.x на ядре zapret2 (bin/winws2.exe, папка lua).
При переходе 1.x → 2.x свои стратегии из редактора остаются, но помечаются как несовместимые:
их параметры --dpi-desync новый winws2 не понимает.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

from . import log
from .lists import ListManager
from .paths import (API_LATEST, API_TAG, APP_NAME, APP_VERSION, BACKUP_DIR, RELEASE_ZIP, RELEASES_PAGE,
                    REPO, TEMP_DIR, USER_STRATEGIES_DIR, VERSION_URL, ZAPRET_DIR)
from .zapret import Zapret, ZapretError, read_version, version_tuple

UA = f"{APP_NAME}/{APP_VERSION}"
Progress = Callable[[int, int], None]


def http_get(url: str, timeout: float = 10, accept: str = "*/*") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept,
                                               "Cache-Control": "no-cache"})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read()


def _download_once(url: str, tmp: Path, progress: Optional[Progress], timeout: float,
                   accept: str = "*/*") -> None:
    """Одна попытка; если .part уже есть — докачка с места обрыва (Range)."""
    have = tmp.stat().st_size if tmp.exists() else 0
    headers = {"User-Agent": UA, "Accept": accept}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
        if have and r.status != 206:               # сервер не умеет докачку — начинаем заново
            have = 0
        length = int(r.headers.get("Content-Length") or 0)
        total = have + length if length else 0
        done = have
        with open(tmp, "ab" if have else "wb") as f:
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    if total and done < total:
        raise ZapretError(f"загрузка оборвалась ({done} из {total} байт)")


def download(url: str, dest: Path, progress: Optional[Progress] = None, timeout: float = 30,
             tries: int = 3, accept: str = "*/*") -> None:
    """Скачать файл: несколько попыток с паузой и докачкой оборванного, затем атомарная замена."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.unlink(missing_ok=True)
    last: Optional[Exception] = None
    for attempt in range(tries):
        try:
            _download_once(url, tmp, progress, timeout, accept)
            tmp.replace(dest)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            if isinstance(e, urllib.error.HTTPError) and e.code in (403, 404, 410, 416):
                break                                   # повторять бессмысленно
            log.detail(f"загрузка {url}: попытка {attempt + 1} не удалась — {e}")
            time.sleep(1.5 * (attempt + 1))
    tmp.unlink(missing_ok=True)
    raise last if last else ZapretError("загрузка не удалась")


def latest_version() -> str:
    """Последняя версия zapret. Источники по очереди: .service/version.txt (raw.githubusercontent.com —
    у части провайдеров недоступен), GitHub API (лимит 60 запросов в час на IP), переадресация страницы
    releases/latest на тег (работает без API)."""
    errors = []
    try:
        v = http_get(f"{VERSION_URL}?t={int(time.time())}", timeout=6).decode().strip()
        if v and len(v) < 32:
            return v
    except Exception as e:  # noqa: BLE001
        errors.append(f"version.txt: {e}")
    try:
        data = json.loads(http_get(API_LATEST, timeout=8, accept="application/vnd.github+json"))
        tag = str(data.get("tag_name", "")).strip()
        if tag:
            return tag
    except Exception as e:  # noqa: BLE001
        errors.append(f"API: {e}")
    try:
        req = urllib.request.Request(f"{RELEASES_PAGE}/latest", method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10, context=ssl.create_default_context()) as r:
            m = re.search(r"/releases/tag/([^/?#]+)$", r.geturl())
        if m:
            return urllib.parse.unquote(m.group(1))
    except Exception as e:  # noqa: BLE001
        errors.append(f"releases/latest: {e}")
    raise ZapretError("не удалось получить версию с GitHub: " + "; ".join(errors))


# Версии, которые предлагаются в выборе: последняя 1.x (ядро winws) и 2.x (ядро winws2).
# Всё в приложении проверено и настроено под эти две; список уточняется по GitHub, это — запасной.
KNOWN_VERSIONS = ("2.0.0", "1.10.4")
API_RELEASES = f"https://api.github.com/repos/{REPO}/releases?per_page=60"


def _major(v: str) -> int:
    try:
        return int(version_tuple(v)[0])
    except Exception:  # noqa: BLE001
        return -1


def offered_versions(timeout: float = 8, strict: bool = False) -> list[str]:
    """Версии zapret для выбора: последняя стабильная 2.x и последняя 1.x (из GitHub, иначе KNOWN_VERSIONS).
    strict — при недоступном GitHub бросить ошибку вместо запасного списка."""
    best: dict[int, str] = {}
    try:
        data = json.loads(http_get(API_RELEASES, timeout=timeout, accept="application/vnd.github+json"))
        for r in data:
            tag = str(r.get("tag_name", "")).strip()
            if not tag or r.get("draft") or r.get("prerelease"):
                continue
            m = _major(tag)
            if m in (1, 2) and (m not in best or is_newer(tag, best[m])):
                best[m] = tag
    except Exception as e:  # noqa: BLE001
        log.detail(f"список релизов zapret недоступен: {e}")
        if strict:
            raise ZapretError(f"список релизов недоступен: {e}") from e
    return [best.get(m) or k for m, k in ((2, KNOWN_VERSIONS[0]), (1, KNOWN_VERSIONS[1]))]


def latest_in_line(local: str) -> str:
    """Последняя версия той же линейки, что установлена (1.x остаётся на 1.x — переход на 2.x только
    по выбору пользователя). Без установленной — самая новая."""
    try:
        offered = offered_versions(strict=True)
    except ZapretError:
        if _major(local) not in (-1, 2):
            raise
        return latest_version()
    same = [v for v in offered if _major(v) == _major(local)]
    return same[0] if same else offered[0]


def backups() -> dict[str, Path]:
    """Сохранённые прошлые версии: {версия: папка} (самая свежая копия каждой версии)."""
    out: dict[str, Path] = {}
    if not BACKUP_DIR.exists():
        return out
    for p in sorted((p for p in BACKUP_DIR.glob("zapret-*") if p.is_dir()), key=lambda p: p.stat().st_mtime):
        try:
            _find_root(p)
        except ZapretError:
            continue
        v = read_version(p)
        if v:
            out[v] = p
    return out


def release_sources(tag: str) -> list[tuple[str, str, str]]:
    """Откуда можно скачать zapret: [(название, ссылка, sha256 или "")], от лучшего к запасному.

    1. zip из релиза (github.com → objects.githubusercontent.com); контрольная сумма — из API;
    2. тот же файл через API (другой адрес загрузки, помогает, когда первый режется);
    3. исходники репозитория по тегу (codeload.github.com) — в них тот же набор файлов: bin, lists,
       lua, стратегии, service.bat. Выручает, когда к файлам релизов нет доступа.
    """
    out: list[tuple[str, str, str]] = []
    try:
        data = json.loads(http_get(API_TAG.format(tag=tag), timeout=8, accept="application/vnd.github+json"))
        for a in data.get("assets", []):
            if a.get("name", "").lower().endswith(".zip"):
                digest = str(a.get("digest") or "")
                sha = digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else ""
                out.append(("релиз GitHub", a["browser_download_url"], sha))
                if a.get("url"):
                    out.append(("релиз через API", a["url"], sha))
                break
    except Exception as e:  # noqa: BLE001
        log.detail(f"API релиза {tag} недоступен: {e}")
    if not out:
        out.append(("релиз GitHub", RELEASE_ZIP.format(tag=tag), ""))
    out.append(("исходники по тегу", f"https://codeload.github.com/{REPO}/zip/refs/tags/{urllib.parse.quote(tag)}", ""))
    return out


def release_zip_url(tag: str) -> str:
    return release_sources(tag)[0][1]


def _check_zip(path: Path, sha256: str) -> None:
    if sha256:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest().lower() != sha256:
            raise ZapretError("архив повреждён: контрольная сумма не совпала")
    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
    except zipfile.BadZipFile as e:
        raise ZapretError(f"скачан не zip-архив ({e}) — вероятно, ответ подменил провайдер или антивирус") from e
    if bad:
        raise ZapretError(f"архив повреждён: {bad}")


def download_release(tag: str, dest: Path, progress: Optional[Progress] = None,
                     progress_text: Callable[[str], None] = lambda s: None) -> None:
    """Скачать zapret, перебирая источники; каждый скачанный архив проверяется до распаковки."""
    errors = []
    for name, url, sha in release_sources(tag):
        progress_text(f"Загрузка zapret {tag} ({name})...")
        try:
            accept = "application/octet-stream" if "api.github.com" in url else "*/*"
            download(url, dest, progress, timeout=25, tries=2, accept=accept)
            _check_zip(dest, sha)
            log.info(f"zapret {tag} скачан: {name}")
            return
        except Exception as e:  # noqa: BLE001
            dest.unlink(missing_ok=True)
            errors.append(f"{name}: {e}")
            log.warn(f"Не удалось скачать zapret ({name}): {e}")
    raise ZapretError("не удалось скачать zapret ни из одного источника — " + "; ".join(errors)
                      + ". Скачайте архив вручную и установите его «Из архива».")


def is_newer(remote: str, local: str) -> bool:
    if not local:
        return True
    try:
        return version_tuple(remote) > version_tuple(local)
    except Exception:
        return remote.strip() != local.strip()


# ---------------------------------------------------------------- установка
def _find_root(extracted: Path) -> Path:
    for p in [extracted, *extracted.rglob("*")]:
        if p.is_dir() and (p / "service.bat").exists() and \
                any((p / "bin" / exe).exists() for exe in ("winws2.exe", "winws.exe")):
            return p
    raise ZapretError("в архиве не найден zapret (нет service.bat или bin/winws.exe / bin/winws2.exe)")


def extract_zip(zip_path: Path) -> Path:
    dest = TEMP_DIR / f"extract-{int(time.time())}"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(dest)
    return _find_root(dest)


class Snapshot:
    """Пользовательское состояние старой установки."""

    def __init__(self, zap: Zapret):
        self.version = zap.version()
        self.game_filter = zap.game_filter() if zap.root.exists() else None
        self.ipset_mode = zap.ipset_mode() if zap.lists_dir.exists() else "none"
        self.fakes = zap.fakes()["active"] if zap.bin_dir.exists() else {}
        self.engine = zap.engine
        self.youtube_ws = zap.youtube_ws() if zap.engine == 2 and             (zap.utils_dir / "youtube_ws.enabled").exists() else None
        st = zap.status()
        self.service_installed = st.service_exists and not st.service_foreign_path
        self.service_strategy = st.service_strategy
        self.service_running = st.service_state == "RUNNING"
        self.session_strategy = st.strategy if st.source in ("app", "external") else ""
        self.user_files: dict[str, bytes] = {}
        self.ipset_list: Optional[bytes] = None
        if zap.lists_dir.exists():
            for f in zap.lists_dir.iterdir():
                if f.is_file() and f.name.endswith("-user.txt"):
                    self.user_files[f.name] = f.read_bytes()
            for name in ("ipset-all.txt.backup", "ipset-all.txt"):
                f = zap.lists_dir / name
                if f.exists() and f.stat().st_size > 1000:
                    self.ipset_list = f.read_bytes()
                    break


def install_release(src_root: Path, zap: Zapret, lists_overrides: Optional[Path] = None,
                    progress_text: Callable[[str], None] = lambda s: None, keep_old: bool = True) -> dict:
    """Ставит zapret из распакованной папки src_root в zap.root c переносом настроек.

    keep_old=False — после успешной установки прошлая версия удаляется (иначе остаётся в backups/
    и её можно вернуть из списка версий без загрузки)."""
    target = zap.root
    had_old = zap.installed()
    snap = Snapshot(zap) if had_old else None
    extra_lists: dict[str, bytes] = {}
    if had_old:
        new_names = {p.name for p in (src_root / "lists").glob("*")}
        for f in zap.lists_dir.iterdir():
            if f.is_file() and f.name not in new_names and not f.name.endswith("-user.txt") \
                    and not f.name.startswith("ipset-all"):
                extra_lists[f.name] = f.read_bytes()

    progress_text("Остановка обхода...")
    zap.stop_all()

    backup = None
    if target.exists():
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        backup = BACKUP_DIR / f"zapret-{(snap.version if snap else 'old') or 'old'}-{time.strftime('%Y%m%d-%H%M%S')}"
        progress_text("Резервная копия текущей версии...")
        for attempt in range(5):
            try:
                shutil.move(str(target), str(backup))
                break
            except OSError:
                time.sleep(1)
                zap.stop_process()
        else:
            raise ZapretError("не удалось переместить старую папку zapret (файлы заняты?)")
    try:
        progress_text("Копирование файлов...")
        shutil.copytree(src_root, target)
        zap.root = target
        if snap and snap.engine != zap.engine:
            log.info(f"zapret {snap.version or '?'} → {zap.version()}: смена ядра "
                     f"(winws{'2' if snap.engine == 2 else ''}.exe → {zap.winws.name})")
        zap.disable_bat_update_check()
        zap.ensure_user_lists()
        _copy_user_strategies(target)
        if snap:
            progress_text("Перенос пользовательских настроек...")
            _migrate(snap, zap, extra_lists)
        if lists_overrides is not None:
            ListManager(zap.lists_dir, lists_overrides).reapply_overrides()
        else:
            ListManager(zap.lists_dir).reapply_overrides()
        restored = _restore_state(snap, zap) if snap else ""
    except Exception as e:
        log.error(f"Ошибка установки, откат: {e}")
        shutil.rmtree(target, ignore_errors=True)
        if backup and backup.exists():
            shutil.move(str(backup), str(target))
            zap.root = target
            if snap:
                try:
                    _restore_state(snap, zap)
                except Exception:
                    pass
        raise
    if backup and not keep_old:
        shutil.rmtree(backup, ignore_errors=True)
    _cleanup_backups()
    shutil.rmtree(src_root.parent if src_root.parent.name.startswith("extract-") else src_root,
                  ignore_errors=True)
    return {"version": zap.version(), "restored": restored}


def _copy_user_strategies(target: Path) -> None:
    USER_STRATEGIES_DIR.mkdir(parents=True, exist_ok=True)
    for f in USER_STRATEGIES_DIR.glob("*.bat"):
        shutil.copyfile(f, target / f.name)


def _migrate(snap: Snapshot, zap: Zapret, extra_lists: dict[str, bytes]) -> None:
    for name, data in snap.user_files.items():
        (zap.lists_dir / name).write_bytes(data)
    for name, data in extra_lists.items():
        (zap.lists_dir / name).write_bytes(data)
    if snap.game_filter and snap.game_filter["mode"] != "disabled":
        gf = snap.game_filter
        zap.set_game_filter(gf["mode"], gf["tcp"], gf["udp"])
    # IPSet: в новой версии список может быть другим — сохраняем режим пользователя
    try:
        cur = zap.ipset_mode()
        if snap.ipset_list and cur != "loaded" and not (zap.lists_dir / "ipset-all.txt.backup").exists():
            (zap.lists_dir / "ipset-all.txt.backup").write_bytes(snap.ipset_list)
        if cur != snap.ipset_mode:
            zap.set_ipset_mode(snap.ipset_mode)
    except ZapretError as e:
        log.warn(f"IPSet: {e}")
    for kind, name in snap.fakes.items():
        if name and (zap.bin_dir / f"{name}.bin").exists():
            try:
                zap.set_fake(kind, name)
            except ZapretError:
                pass
    if snap.youtube_ws and zap.engine == 2:
        try:
            zap.set_youtube_ws(snap.youtube_ws)
        except ZapretError as e:
            log.warn(f"YouTube WS: {e}")


def _restore_state(snap: Snapshot, zap: Zapret) -> str:
    def pick(name: str):
        # своя стратегия могла стать несовместимой (1.x → 2.x) — тогда general, а не откат обновления
        for n in (name, "general"):
            s = zap.strategy(n)
            if s and not s.error:
                if n != name:
                    log.warn(f"Стратегия «{name}» не подходит к новой версии zapret — включаю «{n}»")
                return s
        return None

    if snap.service_installed and snap.service_strategy:
        s = pick(snap.service_strategy)
        if s:
            zap.service_install(s)
            return f"служба ({s.name})"
    if snap.session_strategy:
        s = pick(snap.session_strategy)
        if s:
            zap.start(s)
            return f"сеанс ({s.name})"
    return ""


def _cleanup_backups(keep: int = 2) -> None:
    items = sorted((p for p in BACKUP_DIR.glob("zapret-*") if p.is_dir()), key=lambda p: p.stat().st_mtime)
    for p in items[:-keep]:
        shutil.rmtree(p, ignore_errors=True)


def download_and_install(tag: str, zap: Zapret, progress: Optional[Progress] = None,
                         progress_text: Callable[[str], None] = lambda s: None, keep_old: bool = True) -> dict:
    saved = backups().get(tag)
    if saved is not None and tag != zap.version():
        progress_text(f"Возврат сохранённой версии {tag}...")
        return install_from_backup(saved, zap, progress_text, keep_old)
    zpath = TEMP_DIR / f"zapret-{tag}.zip"
    download_release(tag, zpath, progress, progress_text)
    progress_text("Распаковка...")
    root = extract_zip(zpath)
    try:
        return install_release(root, zap, progress_text=progress_text, keep_old=keep_old)
    finally:
        zpath.unlink(missing_ok=True)


def install_from_zip(zip_path: Path, zap: Zapret, progress_text=lambda s: None) -> dict:
    root = extract_zip(zip_path)
    return install_release(root, zap, progress_text=progress_text)


def install_from_folder(folder: Path, zap: Zapret, progress_text=lambda s: None) -> dict:
    src = _find_root(folder)
    tmp = TEMP_DIR / f"extract-{int(time.time())}" / "zapret"
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns(".git"))
    # пользовательские файлы из импортируемой папки тоже сохраняем
    return install_release(tmp, zap, progress_text=progress_text)


def install_from_backup(folder: Path, zap: Zapret, progress_text=lambda s: None,
                        keep_old: bool = True) -> dict:
    """Вернуть версию из backups/. Пользовательские данные берутся из текущей установки, как при обновлении."""
    src = _find_root(folder)
    tmp = TEMP_DIR / f"extract-{int(time.time())}" / "zapret"
    shutil.copytree(src, tmp)
    r = install_release(tmp, zap, progress_text=progress_text, keep_old=keep_old)
    shutil.rmtree(folder, ignore_errors=True)       # эта версия снова стоит — копия больше не нужна
    return r


def current_version(root: Path = ZAPRET_DIR) -> str:
    return read_version(root)
