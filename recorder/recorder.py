#!/usr/bin/env python3
"""
Автозапись стримов Twitch с записью чата.

Как работает:
  1. Каждые POLL_INTERVAL секунд проверяет через Twitch Helix API, в эфире ли канал.
  2. Как только стрим начался — запускает streamlink для записи видео
     и параллельно подключается к Twitch IRC (анонимно, без OAuth) и пишет
     чат в JSONL с метками времени от начала записи.
  3. Когда стрим заканчивается — финализирует meta.json (название, игра,
     длительность, файлы). Дальше эти файлы можно отдать на страницу архива.

Запуск:
  export TWITCH_CHANNEL=danonsha
  export TWITCH_CLIENT_ID=...        # dev.twitch.tv/console, app registration
  export TWITCH_CLIENT_SECRET=...
  export RECORD_DIR=/var/vods        # куда складывать записи
  python3 recorder.py

Ротация/постоянство: держите процесс под systemd/supervisor или в tmux.
Для чистоты сессии запускайте одну копию на канал.
"""

import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import websocket


def _log_tail(path: Path) -> str:
    with path.open("rb") as stream:
        stream.seek(max(0, stream.seek(0, 2) - 65536))
        return stream.read().decode("utf-8", errors="replace")


def _read_dotenv_lines(env_file: Path) -> list[str]:
    if not env_file.is_file():
        return []
    try:
        raw = env_file.read_bytes()
    except OSError:
        return []
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text_content = raw.decode("utf-16", errors="ignore")
    else:
        text_content = raw.decode("utf-8-sig", errors="ignore")
        if "\x00" in text_content:
            text_content = text_content.replace("\x00", "")
    return text_content.splitlines()


def _load_dotenv(env_file: Path) -> None:
    for raw_line in _read_dotenv_lines(env_file):
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {'"', "'"}:
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].strip()
        if k and k not in os.environ:
            os.environ[k] = v


ROOT_DIR = Path(__file__).resolve().parent.parent
_load_dotenv(ROOT_DIR / ".env")
_load_dotenv(Path(__file__).resolve().parent / ".env")

_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _recorder_needs_log_file() -> bool:
    if "--background" in sys.argv[1:]:
        return True
    if sys.stdout is None or sys.stderr is None:
        return True
    if Path(sys.executable).stem.lower().startswith(("pythonw", "pyw")):
        return True
    for s in (sys.stdout, sys.stderr):
        name = str(getattr(s, "name", "") or "").lower()
        if name in {"nul", "/dev/null"} or name.endswith(("\\nul", "/nul")):
            return True
    return False


if os.environ.get("VOD_ENABLED", "0").strip() == "1" and _recorder_needs_log_file():
    try:
        _log_dir = ROOT_DIR / "data"
        _log_dir.mkdir(parents=True, exist_ok=True)
        _rec_log = open(_log_dir / "recorder.log", "a", encoding="utf-8", buffering=1, errors="replace")
        sys.stdout = _rec_log
        sys.stderr = _rec_log
    except OSError:
        pass

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ----------------------------- конфиг (env) -----------------------------

CHANNEL = (os.environ.get("RECORDER_CHANNEL") or os.environ.get("TWITCH_CHANNEL") or "danonsha").strip()
CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "")
_raw_rec_dir = Path(os.environ.get("RECORD_DIR", ROOT_DIR / "vods"))
RECORD_DIR = _raw_rec_dir if _raw_rec_dir.is_absolute() else (ROOT_DIR / _raw_rec_dir).resolve()
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "60"))
STREAMLINK_BIN = os.environ.get("STREAMLINK_BIN", "streamlink")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")

# --- связь с VPS (heartbeat, push о готовности VOD, локальные субтитры Whisper) ---
RECORDER_VPS_URL = os.environ.get("RECORDER_VPS_URL", "").strip().rstrip("/")
RECORDER_TOKEN = os.environ.get("RECORDER_TOKEN", "").strip()
RECORDER_WHISPER = os.environ.get("RECORDER_WHISPER", "0").strip().lower() in {"1", "true", "yes", "on"}
RECORDER_WHISPER_MODEL = os.environ.get("RECORDER_WHISPER_MODEL", "small").strip() or "small"
RECORDER_WHISPER_LANG = os.environ.get("RECORDER_WHISPER_LANG", "ru").strip() or "ru"

# --- облако и ротация ---
# RCLONE_REMOTE="gdrive:" или "gdrive:vods" — после завершения записи папка
# улетает в облако (rclone move), локальная копия удаляется.
RCLONE_REMOTE = os.environ.get("RCLONE_REMOTE", "").strip()
RCLONE_BIN = os.environ.get("RCLONE_BIN", "rclone")
GDRIVE_FOLDER_ID = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
# Сколько ГБ должно остаться свободно на диске: перед стартом записи старые
# папки удаляются, пока места не станет достаточно (работает и без rclone).
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "10"))

# --- telegram ---
# Запись (видео + чат + meta) после стрима улетает в канал.
# Нужны: bot-токен (BotFather), api_id/api_hash (my.telegram.org),
# id канала вида -100xxxxxxxxxx или @имя_канала. Бот должен быть админом канала.
TG_API_ID = os.environ.get("TELEGRAM_API_ID", "")
TG_API_HASH = os.environ.get("TELEGRAM_API_HASH", "")
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
TG_SIZE_LIMIT = 1.9 * 1024 ** 3  # лимит одного файла в Telegram (с запасом)

# --hls-live-restart: при подключении к идущему стриму начать запись
# с начала стрима, а не с текущего момента (для полного VOD-архива).
EXTRA_STREAMLINK_ARGS = os.environ.get("STREAMLINK_ARGS", "--hls-live-restart").split()

IRC_URI = "wss://irc-ws.chat.twitch.tv:443"
CHAT_FLUSH_EVERY = 50  # сообщений до принудительного сброса буфера на диск

# ----------------------------- утилиты ---------------------------------


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"[\s_]+", "-", text.strip())
    return (text or "stream")[:60].strip("-") or "stream"


def _resolve_bin(configured: str, default_name: str) -> str | None:
    """Ищет исполняемый файл: явный путь, корень проекта, recorder/, .venv и PATH."""
    raw = (configured or default_name).strip().strip('"').strip("'")
    is_explicit_path = bool(raw and (Path(raw).parent != Path(".") or raw != default_name))
    if is_explicit_path:
        cand = Path(raw)
        if cand.is_file():
            return str(cand.resolve())
        rel = ROOT_DIR / raw
        if rel.is_file():
            return str(rel.resolve())
        found_cfg = shutil.which(raw)
        if found_cfg:
            return str(Path(found_cfg).resolve())

    stem = Path(default_name).stem
    local_dirs = [
        ROOT_DIR,
        ROOT_DIR / "recorder",
        ROOT_DIR / ".venv" / "Scripts",
        ROOT_DIR / ".venv" / "bin",
        ROOT_DIR / "venv" / "Scripts",
        ROOT_DIR / "venv" / "bin",
    ]
    for d in local_dirs:
        for ext in (".exe", ""):
            p = d / f"{stem}{ext}"
            if p.is_file():
                return str(p.resolve())
    found = shutil.which(raw or default_name)
    return str(Path(found).resolve()) if found else None


def _normalize_rclone_remote(remote: str) -> str:
    r = (remote or "").strip().strip('"').strip("'")
    if not r or r.lower() in {"0", "false", "off", "no", "none"}:
        return ""
    if ":" not in r:
        return f"{r}:"
    return r


_detected_remote_cache: str | None = None


def _list_rclone_remotes(rclone_exe: str) -> list[str]:
    cmd = [rclone_exe, "listremotes"]
    local_conf = ROOT_DIR / "rclone.conf"
    if local_conf.is_file():
        cmd.extend(["--config", str(local_conf)])
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_WIN_NO_WINDOW,
        )
        if res.returncode == 0:
            return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip().endswith(":")]
    except Exception:
        pass
    return []


def _effective_rclone_remote() -> str:
    global _detected_remote_cache
    raw = (RCLONE_REMOTE or "").strip()
    if raw.lower() in {"0", "false", "off", "no", "none"}:
        return ""
    norm = _normalize_rclone_remote(raw)
    if norm:
        return norm
    if _detected_remote_cache is not None:
        return _detected_remote_cache
    rclone_exe = _resolve_bin(RCLONE_BIN, "rclone")
    if not rclone_exe:
        _detected_remote_cache = ""
        return ""
    remotes = _list_rclone_remotes(rclone_exe)
    if "gdrive:" in remotes:
        _detected_remote_cache = "gdrive:"
    elif len(remotes) == 1:
        _detected_remote_cache = remotes[0]
    else:
        _detected_remote_cache = ""
    return _detected_remote_cache


def _rclone_extra_flags(remote: str) -> list[str]:
    flags: list[str] = []
    local_conf = ROOT_DIR / "rclone.conf"
    if local_conf.is_file():
        flags.extend(["--config", str(local_conf)])
    if remote.endswith(":") and re.fullmatch(r"[A-Za-z0-9_-]{10,80}", GDRIVE_FOLDER_ID):
        flags.extend(["--drive-root-folder-id", GDRIVE_FOLDER_ID])
    return flags


def _rclone_dest(remote: str, sub_name: str) -> str:
    base = _normalize_rclone_remote(remote)
    if base.endswith(":"):
        return f"{base}{sub_name}"
    return f"{base.rstrip('/')}/{sub_name}"


# ------------------------- Twitch Helix API -----------------------------

_token_cache: dict = {}


def app_access_token() -> str:
    if _token_cache.get("token") and _token_cache["expires"] > time.time() + 60:
        return _token_cache["token"]
    r = requests.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    _token_cache["token"] = data["access_token"]
    _token_cache["expires"] = time.time() + data["expires_in"]
    return _token_cache["token"]


def get_live_stream() -> dict | None:
    """Вернуть dict стрима из Helix или None если офлайн/ошибка."""
    try:
        headers = {
            "Client-ID": CLIENT_ID,
            "Authorization": f"Bearer {app_access_token()}",
        }
        r = requests.get(
            "https://api.twitch.tv/helix/streams",
            params={"user_login": CHANNEL},
            headers=headers,
            timeout=15,
        )
        if r.status_code == 401:
            _token_cache.clear()
            headers["Authorization"] = f"Bearer {app_access_token()}"
            r = requests.get(
                "https://api.twitch.tv/helix/streams",
                params={"user_login": CHANNEL},
                headers=headers,
                timeout=15,
            )
        r.raise_for_status()
        data = r.json().get("data", [])
        return data[0] if data else None
    except Exception as exc:  # noqa: BLE001 - сеть/токен не должны ронять демон
        log(f"Helix error: {exc}")
        return None


# ----------------------------- чат --------------------------------------

_IRC_PRIVMSG_RE = re.compile(
    r"^(?:@(\S+)\s+)?:([A-Za-z0-9_]+)!.*?\sPRIVMSG\s+#\S+\s+:(.*)$",
    flags=re.IGNORECASE,
)


def _unescape_irc_tag(val: str) -> str:
    return (
        val.replace(r"\s", " ")
        .replace(r"\:", ";")
        .replace(r"\r", "")
        .replace(r"\n", "")
        .replace(r"\\", "\\")
    )


class ChatRecorder(threading.Thread):
    """
    Анонимное подключение к Twitch IRC. Пишет PRIVMSG в JSONL:
      {"t": <секунды от старта записи, float>, "user": "...", "msg": "..."}
    """

    def __init__(self, channel: str, out_file: Path):
        super().__init__(daemon=True)
        self.channel = channel.lower()
        self.out_file = out_file
        self.start_ts = time.time()
        self._chat_stop = threading.Event()
        self._buffer: list[str] = []
        self.ws = None

    def stop(self) -> None:
        self._chat_stop.set()
        ws = self.ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _offset(self) -> float:
        return max(0.0, round(time.time() - self.start_ts, 3))

    def _flush(self) -> None:
        if not self._buffer:
            return
        with self.out_file.open("a", encoding="utf-8") as fh:
            fh.write("".join(self._buffer))
        self._buffer.clear()

    def _handle_line(self, line: str) -> None:
        if not line:
            return
        # PING/PONG — иначе Twitch отключит
        if line.startswith("PING"):
            _, _, payload = line.partition(" ")
            self.ws.send(f"PONG {payload or ':tmi.twitch.tv'}")
            return
        m = _IRC_PRIVMSG_RE.match(line)
        if not m:
            return
        raw_tags, login_user, msg = m.group(1) or "", m.group(2), m.group(3)
        user = login_user
        if raw_tags:
            for pair in raw_tags.split(";"):
                if pair.startswith("display-name="):
                    dn = _unescape_irc_tag(pair[13:]).strip()
                    if dn:
                        user = dn
                    break
        if msg.startswith("\x01ACTION ") and msg.endswith("\x01"):
            msg = msg[8:-1].strip()
        elif msg.startswith("\x01") and msg.endswith("\x01"):
            return
        if not msg:
            return
        self._buffer.append(
            json.dumps({"t": self._offset(), "user": user, "msg": msg},
                       ensure_ascii=False)
            + "\n"
        )
        if len(self._buffer) >= CHAT_FLUSH_EVERY:
            self._flush()

    def _handle(self, raw: str) -> None:
        for line in raw.splitlines():
            self._handle_line(line.rstrip("\r\n"))

    def run(self) -> None:
        backoff = 5
        while not self._chat_stop.is_set():
            try:
                log("chat: подключение к IRC...")
                self.ws = websocket.create_connection(
                    IRC_URI, timeout=10,
                    header=["Origin: https://www.twitch.tv"],
                )
                # анонимный вход: без регистрации приложения, только чтение
                self.ws.send("PASS SCHMOOPIIE")
                self.ws.send("NICK justinfan%05d" % (int(time.time()) % 100000))
                self.ws.send(f"JOIN #{self.channel}")
                backoff = 5
                log("chat: в канале, пишу сообщения")
                while not self._chat_stop.is_set():
                    try:
                        data = self.ws.recv()
                        if not data:
                            break
                        self._handle(data)
                    except websocket.WebSocketTimeoutException:
                        if not self._chat_stop.is_set():
                            self.ws.send("PING :tmi.twitch.tv")
            except Exception as exc:  # noqa: BLE001 - переподключаемся всегда
                if self._chat_stop.is_set():
                    break
                log(f"chat: {exc} — повтор через {backoff}с")
                self._chat_stop.wait(backoff)
                backoff = min(backoff * 2, 120)
            finally:
                try:
                    self._flush()
                except Exception:
                    pass
                ws = self.ws
                self.ws = None
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass


# ----------------------------- запись -----------------------------------

def disk_free_gb() -> float:
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(RECORD_DIR).free / (1024 ** 3)


def rotate_old_recordings() -> None:
    """Удалять самые старые завершённые записи, пока свободно < MIN_FREE_GB."""
    # Pending cloud jobs may be the only remaining copy.
    if _effective_rclone_remote() or tg_configured():
        if disk_free_gb() < MIN_FREE_GB:
            log("Недостаточно места. Не удаляю записи, ожидающие выгрузки.")
        return
    def eligible(folder: Path) -> bool:
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            return isinstance(meta, dict) and not meta.get("telegram_pending") and not meta.get("cloud_pending")
        except (ValueError, OSError):
            return False

    attempted: set[Path] = set()
    while disk_free_gb() < MIN_FREE_GB:
        candidates = sorted(
            (p for p in RECORD_DIR.iterdir()
             if p not in attempted and p.is_dir() and (p / "meta.json").exists()
             and not (p / ".processing.json").exists() and eligible(p)),
            key=lambda p: p.name,
        )
        if not candidates:
            log("rotate: удалять нечего, а места всё равно мало!")
            return
        victim = candidates[0]
        attempted.add(victim)
        log(f"rotate: удаляю {victim.name} (свободно {disk_free_gb():.1f} ГБ)")
        shutil.rmtree(victim, ignore_errors=True)


def _format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    gb = num_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    mb = num_bytes / (1024 ** 2)
    if mb >= 1.0:
        return f"{mb:.1f} MB"
    return f"{max(1, round(num_bytes / 1024))} KB"


def upload_to_cloud(folder: Path) -> bool:
    """Confirm delivery only. The queue owns local retention."""
    remote = _effective_rclone_remote()
    if not remote:
        return False
    rclone_exe = _resolve_bin(RCLONE_BIN, "rclone")
    if not rclone_exe:
        log("cloud: rclone не найден (положите rclone.exe в папку проекта или добавьте в PATH) — запись остаётся локально")
        return False
    dest = _rclone_dest(remote, folder.name)
    cmd = [
        rclone_exe, "copy", str(folder), dest,
        "--transfers", "4", "--checkers", "8", "--stats-one-line", "-v",
        *_rclone_extra_flags(remote),
    ]
    try:
        log(f"cloud: заливаю {folder.name} → {dest} ...")
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=24 * 3600,
            creationflags=_WIN_NO_WINDOW,
        )
        if res.returncode == 0:
            verify = subprocess.run(
                [rclone_exe, "check", str(folder), dest, "--one-way", *_rclone_extra_flags(remote)],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=3600, creationflags=_WIN_NO_WINDOW,
            )
            if verify.returncode:
                log(f"cloud: проверка не прошла, сохраняю {folder.name}")
                return False
            log(f"cloud: {folder.name} загружена и проверена")
            return True
        err_tail = (res.stderr or res.stdout or "").strip()[-400:]
        log(f"cloud: ошибка rclone (код {res.returncode}): {err_tail}")
    except Exception as exc:  # noqa: BLE001
        log(f"cloud: {exc}")
    return False


_jobs_ready = threading.Event()


def _write_job(path: Path, meta: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _finish_job(folder: Path) -> None:
    pending = folder / ".processing.json"
    ready = folder / "meta.json"
    video = folder / "video.mp4"
    if pending.exists():
        meta = json.loads(pending.read_text(encoding="utf-8"))
        remux_mpegts_to_mp4(video)
        meta["size_bytes"] = video.stat().st_size
        meta["size_label"] = _format_size(meta["size_bytes"])
        if extract_vod_thumbnail(video, folder / "thumb.jpg", meta["duration_s"]):
            meta["thumb_file"] = "thumb.jpg"
        if generate_whisper_transcript(video, folder / "transcript.vtt"):
            meta["transcript_file"] = "transcript.vtt"
        meta["telegram_pending"] = tg_configured()
        meta["cloud_pending"] = bool(_effective_rclone_remote())
        _write_job(ready, meta)
        pending.unlink()
    if not ready.is_file() or _stop_event.is_set():
        return
    meta = json.loads(ready.read_text(encoding="utf-8"))
    if not video.is_file() or not video.stat().st_size:
        log(f"Очередь: отсутствует видео {folder.name}, папка сохранена")
        return

    # Legacy jobs have no confirmation. Never infer delivery just from a missing pending flag.
    stat = video.stat()
    version = [stat.st_size, stat.st_mtime_ns]
    if _effective_rclone_remote() and meta.get("cloud_verified") != version:
        if not meta.get("cloud_pending"):
            meta["cloud_pending"] = True
            _write_job(ready, meta)
        if upload_to_cloud(folder):
            meta["cloud_pending"] = False
            meta["cloud_verified"] = version
            _write_job(ready, meta)
            notify_vps_vod_ready(folder.name, str(meta.get("title") or folder.name))

    if meta.get("telegram_pending") and tg_configured() and not _stop_event.is_set():
        if upload_to_telegram(folder, meta):
            meta["telegram_pending"] = False
            _write_job(ready, meta)

    if meta.get("cloud_verified") != version or meta.get("cloud_pending") or meta.get("telegram_pending"):
        return
    current = video.stat()
    if [current.st_size, current.st_mtime_ns] == version:
        shutil.rmtree(folder)
        log(f"Очередь: все выгрузки {folder.name} подтверждены, локальная копия удалена")


def sync_pending_uploads() -> None:
    if not RECORD_DIR.is_dir():
        return
    for folder in sorted(RECORD_DIR.iterdir()):
        if _stop_event.is_set():
            break
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            if (folder / ".processing.json").exists() or (
                (folder / "meta.json").exists() and (tg_configured() or _effective_rclone_remote())
            ):
                _finish_job(folder)
        except Exception as exc:
            log(f"Постобработка {folder.name}: {exc}")


def _job_worker() -> None:
    while not _stop_event.is_set():
        _jobs_ready.clear()
        try:
            sync_pending_uploads()
        except OSError as exc:
            log(f"Очередь записей: {exc}")
        _jobs_ready.wait(120)


def test_cloud_connection() -> int:
    """Проверяет найденный rclone и доступ к Google Drive без ожидания стрима."""
    rclone_exe = _resolve_bin(RCLONE_BIN, "rclone")
    if not rclone_exe:
        log("ОШИБКА: rclone не найден ни в папке проекта, ни в PATH.")
        return 1
    log(f"rclone найден: {rclone_exe}")
    remote = _effective_rclone_remote()
    if not remote:
        remotes = _list_rclone_remotes(rclone_exe)
        if remotes:
            log(f"Найдены remotes в rclone: {', '.join(remotes)} — укажите нужный в .env, например: RCLONE_REMOTE={remotes[0]}")
        else:
            log("ОШИБКА: в rclone ещё не сохранён ни один remote (запустите .\\rclone.exe config) и RCLONE_REMOTE не задан в .env")
        return 1
    if not _normalize_rclone_remote(RCLONE_REMOTE):
        log(f"RCLONE_REMOTE в .env не указан — автоматически выбран remote из rclone: {remote}")
    extra = _rclone_extra_flags(remote)
    cmd = [rclone_exe, "lsd", remote, "--max-depth", "1", *extra]
    folder_note = f" (папка Drive ID: {GDRIVE_FOLDER_ID})" if "--drive-root-folder-id" in extra else ""
    log(f"проверяю доступ к {remote}{folder_note} ...")
    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=_WIN_NO_WINDOW,
    )
    if res.returncode != 0:
        log(f"ОШИБКА rclone: {(res.stderr or res.stdout or '').strip()}")
        return 1
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    log(f"УСПЕХ! Доступ к Google Drive ({remote}) работает, найдено подпапок: {len(lines)}")
    return 0


def tg_configured() -> bool:
    return bool(TG_API_ID and TG_API_HASH and TG_BOT_TOKEN and TG_CHAT)


def _probe_video_duration_seconds(ffmpeg_exe: str, video: Path) -> float:
    ffprobe_cand = Path(ffmpeg_exe).with_name("ffprobe" + Path(ffmpeg_exe).suffix)
    ffprobe_exe = str(ffprobe_cand) if ffprobe_cand.is_file() else _resolve_bin("", "ffprobe")
    if ffprobe_exe:
        try:
            res = subprocess.run(
                [
                    ffprobe_exe, "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(video),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=_WIN_NO_WINDOW,
            )
            if res.returncode == 0 and res.stdout.strip():
                val = float(res.stdout.strip())
                if val > 0:
                    return val
        except Exception:
            pass
    try:
        res = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", str(video)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=_WIN_NO_WINDOW,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def split_video(video: Path, max_bytes: float) -> list[Path]:
    """Разбить видео на сегменты ориентировочно <= max_bytes (нужен ffmpeg)."""
    ffmpeg_exe = _resolve_bin(FFMPEG_BIN, "ffmpeg") or "ffmpeg"
    total_bytes = max(1, video.stat().st_size)
    n_parts = max(2, math.ceil(total_bytes / max(1.0, max_bytes)))
    dur_s = _probe_video_duration_seconds(ffmpeg_exe, video)
    seg_time = max(60, int((dur_s / n_parts) * 0.90)) if dur_s > 0 else 1800
    out_pattern = str(video.with_suffix(".part%03d.mp4"))
    subprocess.run(
        [
            ffmpeg_exe, "-y", "-i", str(video), "-c", "copy", "-map", "0",
            "-f", "segment", "-segment_format", "mp4",
            "-segment_time", str(seg_time), "-reset_timestamps", "1", out_pattern,
        ],
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
        creationflags=_WIN_NO_WINDOW,
    )
    return sorted(video.parent.glob(video.stem + ".part*.mp4"))


def upload_to_telegram(folder: Path, meta: dict) -> bool:
    """Видео + чат + meta в канал. True — успех."""
    if not tg_configured():
        return False
    try:
        import asyncio
        from telethon import TelegramClient
    except ImportError:
        log("telegram: telethon не установлен — пропускаю (pip install telethon)")
        return False

    video = folder / meta.get("video_file", "video.mp4")

    async def _run() -> None:
        session = Path(__file__).parent / ".tg_session"
        client = TelegramClient(str(session), int(TG_API_ID), TG_API_HASH)
        await client.start(bot_token=TG_BOT_TOKEN)
        try:
            chat = await client.get_input_entity(TG_CHAT)
            dur = meta.get("duration_s", 0)
            caption = (
                f"📼 {meta.get('title') or 'Запись'}\n"
                f"{meta.get('game') or '—'} · {dur // 3600}ч {(dur % 3600) // 60}мин"
            )
            await client.send_message(chat, caption)

            parts: list[Path] = [video]
            split_parts: list[Path] = []
            if video.exists() and video.stat().st_size > TG_SIZE_LIMIT:
                if _resolve_bin(FFMPEG_BIN, "ffmpeg"):
                    log(f"telegram: видео {video.stat().st_size / 2**30:.1f} ГБ — разбиваю на части")
                    split_parts = split_video(video, TG_SIZE_LIMIT)
                    parts = split_parts
                else:
                    raise RuntimeError("видео больше лимита, а ffmpeg не найден")

            try:
                if not parts or any(not part.stat().st_size for part in parts):
                    raise RuntimeError("нет готовых частей видео")
                total = len(parts)
                for i, part in enumerate(parts, 1):
                    cap = f"часть {i}/{total}" if total > 1 else None
                    await client.send_file(
                        chat, str(part),
                        caption=cap, supports_streaming=(total == 1),
                        force_document=(total > 1),
                    )
                    log(f"telegram: отправлено {part.name} ({part.stat().st_size / 2**20:.0f} МБ)")
            finally:
                # Удаляем временные .partNNN.mp4, чтобы rclone не выгружал их дублями в Google Drive
                for sp in split_parts:
                    sp.unlink(missing_ok=True)

            # чат и meta — маленькие документы
            for extra in ("chat.jsonl", "meta.json"):
                f = folder / extra
                if f.exists():
                    await client.send_file(chat, str(f), force_document=True)
        finally:
            await client.disconnect()

    try:
        log(f"telegram: загружаю {folder.name} в канал...")
        asyncio.run(_run())
        log("telegram: готово")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"telegram: ошибка: {exc}")
        return False


def remux_mpegts_to_mp4(video: Path) -> bool:
    """Перепаковывает сырой MPEG-TS поток от streamlink в настоящий MP4 (+faststart) без перекодирования."""
    if not video.is_file() or video.stat().st_size < 1024:
        return False
    try:
        with video.open("rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    # Если уже ISO BMFF MP4 (байты 4..8 == b'ftyp') — ничего делать не нужно
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return False
    ffmpeg_exe = _resolve_bin(FFMPEG_BIN, "ffmpeg")
    if not ffmpeg_exe:
        log("remux: ffmpeg не найден — video.mp4 остаётся в исходном MPEG-TS контейнере")
        return False

    orig_size = video.stat().st_size
    tmp = video.with_suffix(".remux.mp4")
    cmds = [
        [
            ffmpeg_exe, "-nostdin", "-y",
            "-protocol_whitelist", "file,crypto,data",
            "-i", str(video.resolve()),
            "-c", "copy",
            "-bsf:a", "aac_adtstoasc",
            "-movflags", "+faststart",
            str(tmp.resolve()),
        ],
        [
            ffmpeg_exe, "-nostdin", "-y",
            "-protocol_whitelist", "file,crypto,data",
            "-i", str(video.resolve()),
            "-c", "copy",
            "-movflags", "+faststart",
            str(tmp.resolve()),
        ],
    ]
    try:
        for cmd in cmds:
            tmp.unlink(missing_ok=True)
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=24 * 3600,
                check=False,
                creationflags=_WIN_NO_WINDOW,
            )
            if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > max(1024, int(orig_size * 0.5)):
                tmp.replace(video)
                log(f"remux: MPEG-TS → MP4 (+faststart) готово ({_format_size(video.stat().st_size)})")
                return True
    except Exception as exc:  # noqa: BLE001
        log(f"remux: ошибка ffmpeg: {exc}")
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return False


def extract_vod_thumbnail(video: Path, thumb: Path, duration_s: int) -> bool:
    """Извлекает кадр из записанного VOD с помощью ffmpeg."""
    ffmpeg_exe = _resolve_bin(FFMPEG_BIN, "ffmpeg")
    if not video.is_file() or not ffmpeg_exe:
        return False
    seek_candidates = [min(180, max(5, duration_s // 5)) if duration_s > 10 else 2, 1]
    tmp = thumb.with_suffix(".tmp.jpg")
    for ss in seek_candidates:
        try:
            subprocess.run(
                [
                    ffmpeg_exe, "-nostdin", "-y",
                    "-protocol_whitelist", "file,crypto,data",
                    "-ss", str(int(ss)),
                    "-i", str(video.resolve()),
                    "-frames:v", "1",
                    "-vf", "scale=960:-2",
                    "-q:v", "3",
                    str(tmp.resolve()),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=25,
                check=False,
                creationflags=_WIN_NO_WINDOW,
            )
            if tmp.is_file() and tmp.stat().st_size > 1024:
                tmp.replace(thumb)
                return True
        except Exception:
            pass
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return False


_active_proc: subprocess.Popen | None = None
_stop_event = threading.Event()
_state_lock = threading.Lock()
_rec_state = {"state": "idle", "detail": "Ожидание эфира", "active_vod_id": ""}


def _set_rec_state(state: str, detail: str = "", active_vod_id: str = "") -> None:
    with _state_lock:
        _rec_state["state"] = state
        _rec_state["detail"] = detail[:180]
        _rec_state["active_vod_id"] = active_vod_id[:160]


def _post_vps(path: str, payload: dict) -> bool:
    if not RECORDER_VPS_URL or not RECORDER_TOKEN:
        return False
    try:
        res = requests.post(
            f"{RECORDER_VPS_URL}{path}",
            json=payload,
            headers={"X-Recorder-Token": RECORDER_TOKEN, "Content-Type": "application/json"},
            timeout=10,
        )
        return res.ok
    except Exception:
        return False


def send_vps_heartbeat() -> None:
    if not RECORDER_VPS_URL or not RECORDER_TOKEN:
        return
    free_gb = 0.0
    try:
        RECORD_DIR.mkdir(parents=True, exist_ok=True)
        free_gb = round(shutil.disk_usage(RECORD_DIR).free / (1024.0 ** 3), 2)
    except OSError:
        pass
    with _state_lock:
        snap = dict(_rec_state)
    _post_vps(
        "/api/recorder/heartbeat",
        {
            "channel": CHANNEL,
            "hostname": socket.gethostname()[:80],
            "state": snap["state"],
            "detail": snap["detail"],
            "active_vod_id": snap["active_vod_id"],
            "free_gb": free_gb,
        },
    )


def _start_vps_heartbeat_thread() -> None:
    if not RECORDER_VPS_URL or not RECORDER_TOKEN:
        return

    def _hb_loop() -> None:
        while _running and not _stop_event.is_set():
            send_vps_heartbeat()
            _stop_event.wait(300)

    threading.Thread(target=_hb_loop, name="vps-heartbeat", daemon=True).start()


def notify_vps_vod_ready(vod_id: str, title: str) -> None:
    _post_vps(
        "/api/recorder/vod-ready",
        {"vod_id": vod_id, "channel": CHANNEL, "title": str(title or "")[:240]},
    )


def _fmt_vtt_ts(seconds: float) -> str:
    ms_total = max(0, int(round(float(seconds) * 1000)))
    h = ms_total // 3600000
    m = (ms_total % 3600000) // 60000
    s = (ms_total % 60000) // 1000
    ms = ms_total % 1000
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def generate_whisper_transcript(video: Path, vtt_path: Path) -> bool:
    """Опционально генерирует субтитры transcript.vtt локально (если установлен faster-whisper)."""
    if not RECORDER_WHISPER or not video.is_file():
        return False
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        log("whisper: RECORDER_WHISPER=1, но пакет faster-whisper не установлен")
        return False

    tmp = vtt_path.with_suffix(".tmp.vtt")
    try:
        log(f"whisper: распознаю речь ({RECORDER_WHISPER_MODEL})…")
        model = WhisperModel(RECORDER_WHISPER_MODEL, device="auto", compute_type="int8")
        segments, _info = model.transcribe(str(video.resolve()), language=RECORDER_WHISPER_LANG, vad_filter=True)
        lines = ["WEBVTT", ""]
        count = 0
        for seg in segments:
            txt = re.sub(r"\s+", " ", str(getattr(seg, "text", "") or "")).strip()
            if not txt:
                continue
            lines.append(f"{_fmt_vtt_ts(seg.start)} --> {_fmt_vtt_ts(seg.end)}")
            lines.append(txt)
            lines.append("")
            count += 1
        if count == 0:
            return False
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(vtt_path)
        log(f"whisper: готово {vtt_path.name} ({count} реплик)")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"whisper: ошибка распознавания: {exc}")
        return False
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def record_session(stream: dict) -> None:
    global _active_proc
    streamlink_exe = _resolve_bin(STREAMLINK_BIN, "streamlink")
    if not streamlink_exe:
        log(f"streamlink ({STREAMLINK_BIN}) не найден в PATH — установите: pip install streamlink")
        _stop_event.wait(POLL_INTERVAL)
        return

    started_at = stream.get("started_at") or datetime.now(timezone.utc).isoformat()
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    base_name = f"{stamp}_{slugify(stream.get('title') or 'stream')}"
    folder = RECORD_DIR / base_name
    suffix = 2
    while folder.exists():
        folder = RECORD_DIR / f"{base_name}_{suffix}"
        suffix += 1
    folder.mkdir(parents=True, exist_ok=True)

    video = folder / "video.mp4"
    chat_file = folder / "chat.jsonl"
    sl_log = folder / "streamlink.log"
    meta = {
        "channel": CHANNEL,
        "title": stream.get("title"),
        "game": stream.get("game_name"),
        "started_at": started_at,
        "record_started_at": datetime.now(timezone.utc).isoformat(),
        "video_file": "video.mp4",
        "chat_file": "chat.jsonl",
    }
    log(f"стрим живой: «{meta['title']}» ({meta['game']}) → {folder}")
    _set_rec_state("recording", str(meta.get("title") or "Запись эфира"), folder.name)
    send_vps_heartbeat()

    chat = ChatRecorder(CHANNEL, chat_file)
    chat.start()

    cmd = [
        streamlink_exe,
        f"https://www.twitch.tv/{CHANNEL}",
        "best",
        "-o", str(video),
        "--force",
        "--twitch-disable-ads",
        *EXTRA_STREAMLINK_ARGS,
    ]
    log_fh = sl_log.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        creationflags=_WIN_NO_WINDOW,
    )
    _active_proc = proc

    try:
        proc.wait()
    finally:
        _active_proc = None
        log_fh.close()
        chat.stop()
        chat.join(timeout=10)
        started = datetime.fromisoformat(meta["record_started_at"].replace("Z", "+00:00"))
        duration_s = round((datetime.now(timezone.utc) - started).total_seconds())
        has_video = video.is_file() and video.stat().st_size > 1024

        if not has_video:
            tail = ""
            if sl_log.is_file():
                try:
                    tail = _log_tail(sl_log).strip()[-400:]
                except OSError:
                    tail = ""
            log(f"streamlink завершился без видео (код {proc.returncode})" + (f": {tail}" if tail else ""))
            shutil.rmtree(folder, ignore_errors=True)
            if not _stop_event.is_set():
                _stop_event.wait(min(POLL_INTERVAL, 30))
        else:
            sl_log.unlink(missing_ok=True)
            meta["ended_at"] = datetime.now(timezone.utc).isoformat()
            meta["duration_s"] = duration_s
            _write_job(folder / ".processing.json", meta)
            _jobs_ready.set()
        _set_rec_state("idle", "Ожидание эфира", "")


# ----------------------------- главный цикл ----------------------------

_running = True


def _sigterm(_sig, _frm):
    global _running
    _running = False
    _stop_event.set()
    proc = _active_proc
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass


_REC_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_REC_REG_NAME = "KrafenRecorder"
RECORDER_PID_PATH = ROOT_DIR / "data" / "recorder.pid"
RECORDER_LOG_PATH = ROOT_DIR / "data" / "recorder.log"


def _read_rec_pid() -> int | None:
    try:
        if RECORDER_PID_PATH.is_file():
            val = int(RECORDER_PID_PATH.read_text(encoding="utf-8").strip())
            return val if val > 0 else None
    except Exception:
        pass
    return None


def _is_rec_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=_WIN_NO_WINDOW,
            check=False,
        )
        out = (res.stdout or b"").decode("ascii", errors="ignore").lower()
        return "python" in out or "py.exe" in out or "pyw.exe" in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stop_background_recorder() -> bool:
    pid = _read_rec_pid()
    if not pid or pid == os.getpid() or not _is_rec_pid_alive(pid):
        try:
            RECORDER_PID_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    stopped = False
    if os.name == "nt":
        res = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=_WIN_NO_WINDOW,
            check=False,
        )
        stopped = res.returncode == 0
    else:
        try:
            os.kill(pid, 15)
            stopped = True
        except OSError:
            pass
    try:
        RECORDER_PID_PATH.unlink(missing_ok=True)
    except OSError:
        pass
    return stopped


def _spawn_background_recorder() -> int | None:
    exe_dir = Path(sys.executable).resolve().parent
    pythonw = exe_dir / "pythonw.exe"
    launcher = pythonw if pythonw.is_file() else Path(sys.executable).resolve()
    script_path = Path(__file__).resolve()
    (ROOT_DIR / "data").mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    flags = _WIN_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0)
    proc = subprocess.Popen(
        [str(launcher), str(script_path), "--background"],
        cwd=str(ROOT_DIR),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    time.sleep(1.2)
    return proc.pid if _is_rec_pid_alive(proc.pid) else None


def _manage_recorder_autostart_cli(action: str) -> int:
    if action == "stop":
        if _stop_background_recorder():
            print("Фоновый рекордер остановлен.")
        else:
            print("Фоновый рекордер не запущен.")
        return 0

    if action == "status":
        pid = _read_rec_pid()
        alive = _is_rec_pid_alive(pid)
        reg_val = None
        if os.name == "nt":
            import winreg

            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REC_REG_PATH, 0, winreg.KEY_READ) as key:
                    reg_val, _ = winreg.QueryValueEx(key, _REC_REG_NAME)
            except OSError:
                reg_val = None
        print(f"Автозапуск Windows: {'ВКЛЮЧЁН (' + str(reg_val) + ')' if reg_val else 'выключен'}")
        print(f"Рекордер (@{CHANNEL}): {'РАБОТАЕТ (PID ' + str(pid) + ')' if alive else 'не запущен'}")
        if RECORDER_LOG_PATH.is_file():
            tail = _log_tail(RECORDER_LOG_PATH).splitlines()[-10:]
            if tail:
                print(f"\nПоследние строки {RECORDER_LOG_PATH}:")
                for ln in tail:
                    print(f"  {ln}")
        return 0

    if os.name != "nt":
        print("Автозапуск Windows поддерживается только на Windows.")
        return 0

    import winreg

    if action == "uninstall":
        _stop_background_recorder()
        removed = False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REC_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _REC_REG_NAME)
                removed = True
        except OSError:
            pass
        startup_vbs = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "KrafenStreamRecorder.vbs"
        if startup_vbs.is_file():
            try:
                startup_vbs.unlink()
            except OSError:
                pass
        subprocess.run(["schtasks", "/Delete", "/TN", "KrafenStreamRecorder", "/F"], stdin=subprocess.DEVNULL, capture_output=True, check=False)
        print("Автозапуск рекордера удалён." if removed else "Запись автозапуска не найдена (очищено).")
        return 0

    # install
    if not CLIENT_ID or not CLIENT_SECRET:
        print("ОШИБКА: сначала задайте TWITCH_CLIENT_ID и TWITCH_CLIENT_SECRET в .env")
        return 1

    exe_dir = Path(sys.executable).resolve().parent
    pythonw = exe_dir / "pythonw.exe"
    launcher = pythonw if pythonw.is_file() else Path(sys.executable).resolve()
    cmd_str = f'"{launcher}" "{Path(__file__).resolve()}" --background'

    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _REC_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, _REC_REG_NAME, 0, winreg.REG_SZ, cmd_str)
    except OSError as exc:
        print(f"Не удалось записать автозапуск в реестр Windows: {exc}")
        return 1

    # Очистка старых нерабочих вариантов из прошлых версий
    subprocess.run(["schtasks", "/Delete", "/TN", "KrafenStreamRecorder", "/F"], stdin=subprocess.DEVNULL, capture_output=True, check=False)
    startup_vbs = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "KrafenStreamRecorder.vbs"
    if startup_vbs.is_file():
        try:
            startup_vbs.unlink()
        except OSError:
            pass

    _stop_background_recorder()
    bg_pid = _spawn_background_recorder()
    print(f"[OK] Автозапуск добавлен в HKCU\\...\\Run ({_REC_REG_NAME})")
    print(f"     Команда: {cmd_str}")
    if bg_pid:
        print(f"[OK] Фоновый рекордер запущен (PID {bg_pid}, лог: {RECORDER_LOG_PATH})")
    else:
        print(f"[ВНИМАНИЕ] Не удалось подтвердить запуск — проверьте лог {RECORDER_LOG_PATH}")
    return 0


def main() -> None:
    if os.environ.get("VOD_ENABLED", "0").strip() != "1" and not any(
        flag in sys.argv[1:] for flag in ("--stop", "--uninstall-autostart", "--status")
    ):
        print("VOD_ENABLED=0: recorder disabled")
        return
    if "--test-cloud" in sys.argv[1:]:
        sys.exit(test_cloud_connection())
    for flag, act in (
        ("--install-autostart", "install"),
        ("--uninstall-autostart", "uninstall"),
        ("--status", "status"),
        ("--stop", "stop"),
    ):
        if flag in sys.argv[1:]:
            sys.exit(_manage_recorder_autostart_cli(act))

    if not CLIENT_ID or not CLIENT_SECRET:
        print(
            "Задайте TWITCH_CLIENT_ID и TWITCH_CLIENT_SECRET "
            "(dev.twitch.tv/console → Register Your Application)",
            file=sys.stderr,
        )
        sys.exit(2)
    old_pid = _read_rec_pid()
    if old_pid and old_pid != os.getpid() and _is_rec_pid_alive(old_pid):
        log(f"рекордер уже запущен (PID {old_pid}) — выход")
        return
    (ROOT_DIR / "data").mkdir(parents=True, exist_ok=True)
    try:
        RECORDER_PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGINT, _sigterm)
    signal.signal(signal.SIGTERM, _sigterm)

    eff_remote = _effective_rclone_remote()
    if eff_remote:
        rc_path = _resolve_bin(RCLONE_BIN, "rclone")
        log(f"облако: {eff_remote} "
            f"({'rclone: ' + rc_path if rc_path else 'ВНИМАНИЕ: rclone не найден!'})")

    log(f"слежу за twitch.tv/{CHANNEL}...")
    _set_rec_state("idle", "Ожидание эфира", "")
    _start_vps_heartbeat_thread()
    threading.Thread(target=_job_worker, name="vod-jobs", daemon=True).start()
    try:
        while _running and not _stop_event.is_set():
            stream = get_live_stream()
            if stream:
                rotate_old_recordings()
                if disk_free_gb() < MIN_FREE_GB:
                    _stop_event.wait(POLL_INTERVAL)
                    continue
                try:
                    record_session(stream)
                except Exception as exc:  # noqa: BLE001
                    log(f"ошибка сессии: {exc}")
                    _stop_event.wait(30)
            else:
                _stop_event.wait(POLL_INTERVAL)
    finally:
        try:
            if _read_rec_pid() == os.getpid():
                RECORDER_PID_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    log("остановлено")


if __name__ == "__main__":
    main()
