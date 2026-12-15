"""Конфигурация сервера Krafen без побочных эффектов инициализации инфраструктуры.

Модуль отвечает только за чтение конфигурации из `.env` и переменных окружения,
вычисление путей и хранение статических справочников. Создание директорий,
изменение `.env` на диске, инициализация SQLite и запуск фоновых задач выполняются
отдельно и явно при старте приложения.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE_PATH = ROOT / ".env"

MSK_TZ = timezone(timedelta(hours=3))

TMDB_BASE = "https://api.themoviedb.org"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w342"
SHIKIMORI_BASE = "https://shikimori.io"
IGDB_BASE = "https://api.igdb.com/v4"
TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
LASTFM_API_BASE = "https://ws.audioscrobbler.com/2.0/"
LISTENBRAINZ_API_BASE = "https://api.listenbrainz.org"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
DISCORD_INVITE_BASE = "https://discord.com/api/invites"

WEAK_PLACEHOLDER_PASSWORDS = {"change-me", "changeme"}

DEFAULT_PROFILE = "krafen"
PROFILES: dict[str, dict[str, Any]] = {
    "krafen": {
        "display_name": "krafen",
        "base_path": "",
        "password_env": "ADMIN_PASSWORD",
        "cookie": "kf_admin_session",
        "store_scope": True,
    },
    "danonsha": {
        "display_name": "danonsha",
        "base_path": "/danonsha",
        "password_env": "ADMIN_PASSWORD_DANONSHA",
        "cookie": "kf_danonsha_session",
        "store_scope": False,
    },
}

VALID_TYPES = {"anime", "movie", "series"}
VALID_STATUSES = {"watched", "watching", "planned", "dropped"}
VALID_GAME_STATUSES = {"completed", "playing", "dropped", "wishlist", "paused"}
VALID_SETUP_SECTIONS = {"pc", "gear"}
VALID_SETUP_ICONS = {
    "cpu", "gpu", "ram", "board", "ssd", "hdd", "cooler", "psu", "case",
    "audio", "headphones", "monitor", "keyboard", "mouse", "mic", "chair", "other",
}
VALID_WISH_CATEGORIES = {"hardware", "peripheral", "other"}
VALID_WISH_STATUSES = {"want", "saving", "bought"}
VALID_CURRENCIES = {"RUB", "USD", "EUR"}
VALID_WISH_PRIORITIES = {1, 2, 3}
ITEM_ID_PATTERN = re.compile(r"^[A-Za-z0-9:_-]{1,120}$")

MAX_TAGS = 12
MAX_TAG_LEN = 28
MAX_WATCHLIST_RATING = 10

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".woff2": "font/woff2",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".jsonl": "application/x-ndjson; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".json": "application/json; charset=utf-8",
}

LIST_SPECS = {
    "watchlist": {
        "legacy_file": "watchlist.json",
        "normalizer": "watchlist",
        "max_items": 500,
        "cache_ttl": 300,
    },
    "gamelist": {
        "legacy_file": "gamelist.json",
        "normalizer": "gamelist",
        "max_items": 500,
        "cache_ttl": 300,
    },
    "setup": {
        "legacy_file": "setup.json",
        "normalizer": "setup",
        "max_items": 120,
        "cache_ttl": 300,
    },
    "wishlist": {
        "legacy_file": "wishlist.json",
        "normalizer": "wishlist",
        "max_items": 500,
        "cache_ttl": 300,
    },
}

IPINFO_URL_TEMPLATE = "https://ipinfo.io/data/ipinfo_lite.mmdb?token={token}"
IPINFO_MAX_AGE_SEC = 24 * 3600
IPINFO_CHECK_SEC = 3600


def resolve_root_path(raw_value: str | Path, root: Path = ROOT) -> Path:
    p = Path(raw_value)
    return p if p.is_absolute() else (root / p).resolve()


def load_dotenv(env_file: Path, *, dotenv_values: dict[str, str] | None = None) -> dict[str, str]:
    """Читает локальный .env (без записи на диск), не перезаписывая уже заданные переменные."""
    parsed: dict[str, str] = {} if dotenv_values is None else dotenv_values
    if not env_file.is_file():
        return parsed
    try:
        raw = env_file.read_bytes()
    except OSError:
        return parsed
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text_content = raw.decode("utf-16", errors="ignore")
    else:
        text_content = raw.decode("utf-8-sig", errors="ignore")
        if "\x00" in text_content:
            text_content = text_content.replace("\x00", "")
    for raw_line in text_content.splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        parsed[key] = val
        os.environ.setdefault(key, val)
    return parsed


def _load_profile_password(spec: dict[str, Any]) -> str:
    raw = os.environ.get(spec["password_env"], "")
    if not raw:
        return ""
    if raw.strip().lower() in WEAK_PLACEHOLDER_PASSWORDS:
        return ""
    return raw


def _parse_bool_env(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _parse_int_env(name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        val = int(os.environ.get(name, str(default)) or str(default))
    except ValueError:
        val = default
    if minimum is not None:
        val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


def _parse_float_env(name: str, default: float, *, minimum: float | None = None) -> float:
    try:
        val = float(os.environ.get(name, str(default)) or str(default))
    except ValueError:
        val = default
    if minimum is not None:
        val = max(minimum, val)
    return val


@dataclass(frozen=True)
class Settings:
    root: Path
    env_file_path: Path
    dotenv_values: dict[str, str]
    data_dir: Path
    db_path: Path
    auth_db_path: Path
    analytics_db_path: Path
    headless_log_path: Path
    seed_sql_path: Path
    thumb_cache_dir: Path
    chat_cache_dir: Path
    img_cache_dir: Path
    record_dir: Path
    update_sha_path: Path
    pid_file_path: Path
    ipinfo_db_path: Path
    port: int
    host: str
    public_origin: str
    admin_password: str
    admin_password_is_placeholder: bool
    secure_cookies_mode: str
    trust_proxy_mode: str
    twitch_channel: str
    recorder_channel: str
    vapid_subject: str
    twitch_client_id: str
    twitch_client_secret: str
    igdb_client_id: str
    igdb_client_secret: str
    igdb_access_token: str
    lastfm_api_key: str
    lastfm_user: str
    listenbrainz_user: str
    tmdb_access_token: str
    tmdb_api_key: str
    spotify_client_id: str
    spotify_client_secret: str
    discord_invite_code: str
    gdrive_folder_id: str
    gdrive_api_key: str
    telegram_bot_token: str
    telegram_admin_chat_id: str
    alert_min_free_gb: float
    recorder_enabled: bool
    recorder_token: str
    tg_backup_daily: bool
    allow_e2b_preview: bool
    auto_update_mode: str
    auto_update_repo: str
    auto_update_branch: str
    auto_update_interval: int
    session_cookie: str
    spotify_state_cookie: str
    session_ttl_days: int
    session_ttl_seconds: int
    session_renew_after_seconds: int
    profile_passwords: dict[str, str]
    ipinfo_token: str
    ssl_certfile: str | None
    ssl_keyfile: str | None
    vod_enabled: bool = False


def validate_alpha(root: Path) -> tuple[Path, Path]:
    """Validate the isolated alpha instance before opening databases or updating code."""
    env = os.environ
    if env.get("KRAFEN_STAGE") != "alpha" or env.get("AUTO_UPDATE_BRANCH") != "feature/multiuser":
        raise ValueError("Alpha requires KRAFEN_STAGE=alpha and AUTO_UPDATE_BRANCH=feature/multiuser")
    for key in ("KRAFEN_AUTO_UPDATE", "AUTO_UPDATE", "ENV_SYNC", "VOD_ENABLED", "RECORDER",
                "TWITCH_PUSH_POLL", "TG_BACKUP_DAILY"):
        if env.get(key) != "0":
            raise ValueError(f"Alpha requires {key}=0")
    paths = [root.resolve()]
    for key in ("PRODUCTION_DATA_DIR", "DATA_DIR", "BACKUP_DIR"):
        path = Path(env.get(key, ""))
        if not path.is_absolute():
            raise ValueError(f"Alpha requires absolute {key}")
        path = path.resolve()
        if any(path == other or path in other.parents or other in path.parents for other in paths):
            raise ValueError(f"Overlapping alpha paths: {key}")
        if key != "PRODUCTION_DATA_DIR" and not path.is_dir():
            raise ValueError(f"Missing alpha directory: {key}")
        paths.append(path)
    data, backup = paths[-2:]
    if not (data / ".krafen-alpha").is_file():
        raise ValueError("Missing .krafen-alpha marker in DATA_DIR")
    for name in ("auth.db", "krafen.db", "analytics.db"):
        if (data / name).is_symlink():
            raise ValueError(f"Unexpected alpha database link: {name}")
    if (data / "auth.db").exists() != (data / "krafen.db").exists():
        raise ValueError("Incomplete alpha database pair")
    return data, backup


def load_settings(root: Path = ROOT, env_file_path: Path | None = None) -> Settings:
    """Читает `.env` и `os.environ` и возвращает конфигурацию приложения без I/O-мутаций."""
    resolved_root = root.resolve()
    env_path = env_file_path or (resolved_root / ".env")
    if os.environ.get("KRAFEN_STAGE") == "alpha":
        validate_alpha(resolved_root)
        dotenv_values = {}
    else:
        dotenv_values = load_dotenv(env_path)

    data_dir = resolve_root_path(os.environ.get("DATA_DIR", resolved_root / "data"), resolved_root)
    record_dir = resolve_root_path(os.environ.get("RECORD_DIR", resolved_root / "vods"), resolved_root)

    raw_admin_password = os.environ.get("ADMIN_PASSWORD", "")
    admin_password = (
        "" if raw_admin_password.strip().lower() in WEAK_PLACEHOLDER_PASSWORDS else raw_admin_password
    )
    admin_password_is_placeholder = bool(raw_admin_password and not admin_password)

    twitch_client_id = os.environ.get("TWITCH_CLIENT_ID", "")
    twitch_client_secret = os.environ.get("TWITCH_CLIENT_SECRET", "")
    session_ttl_days = _parse_int_env("SESSION_TTL_DAYS", 30, minimum=1, maximum=365)

    return Settings(
        root=resolved_root,
        env_file_path=env_path,
        dotenv_values=dotenv_values,
        data_dir=data_dir,
        db_path=data_dir / "krafen.db",
        auth_db_path=data_dir / "auth.db",
        analytics_db_path=data_dir / "analytics.db",
        headless_log_path=data_dir / "server.log",
        seed_sql_path=data_dir / "seed.sql",
        thumb_cache_dir=data_dir / "vod_thumbs",
        chat_cache_dir=data_dir / "vod_chats",
        img_cache_dir=data_dir / "img_cache",
        record_dir=record_dir,
        update_sha_path=data_dir / ".update_sha",
        pid_file_path=data_dir / "server.pid",
        ipinfo_db_path=data_dir / "ipinfo_lite.mmdb",
        port=_parse_int_env("PORT", 8080),
        host=os.environ.get("HOST", "0.0.0.0"),
        public_origin=os.environ.get("PUBLIC_ORIGIN", "").strip().rstrip("/"),
        admin_password=admin_password,
        admin_password_is_placeholder=admin_password_is_placeholder,
        secure_cookies_mode=os.environ.get("SECURE_COOKIES", "auto").strip().lower(),
        trust_proxy_mode=os.environ.get("TRUST_PROXY_HEADERS", "auto").strip().lower(),
        twitch_channel=os.environ.get("TWITCH_CHANNEL", "krafen"),
        recorder_channel=(os.environ.get("RECORDER_CHANNEL") or "danonsha").strip() or "danonsha",
        vapid_subject=os.environ.get("VAPID_SUBJECT", "mailto:admin@krafen.me").strip() or "mailto:admin@krafen.me",
        twitch_client_id=twitch_client_id,
        twitch_client_secret=twitch_client_secret,
        igdb_client_id=os.environ.get("IGDB_CLIENT_ID", "") or twitch_client_id,
        igdb_client_secret=os.environ.get("IGDB_CLIENT_SECRET", "") or twitch_client_secret,
        igdb_access_token=os.environ.get("IGDB_ACCESS_TOKEN", ""),
        lastfm_api_key=os.environ.get("LASTFM_API_KEY", ""),
        lastfm_user=os.environ.get("LASTFM_USER", "krafen"),
        listenbrainz_user=os.environ.get("LISTENBRAINZ_USER", "krafen").strip(),
        tmdb_access_token=os.environ.get("TMDB_ACCESS_TOKEN", ""),
        tmdb_api_key=os.environ.get("TMDB_API_KEY", ""),
        spotify_client_id=os.environ.get("SPOTIFY_CLIENT_ID", ""),
        spotify_client_secret=os.environ.get("SPOTIFY_CLIENT_SECRET", ""),
        discord_invite_code=os.environ.get("DISCORD_INVITE_CODE", "kGdxDzxtmK"),
        gdrive_folder_id=os.environ.get("GDRIVE_FOLDER_ID", "1e417_q9s6SjcZHyqMYzbVs8OHqfY5Ifk").strip(),
        gdrive_api_key=os.environ.get("GDRIVE_API_KEY", "").strip(),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_admin_chat_id=os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip(),
        alert_min_free_gb=_parse_float_env("ALERT_MIN_FREE_GB", 2.0, minimum=0.2),
        vod_enabled=os.environ.get("VOD_ENABLED", "0").strip() == "1",
        recorder_enabled=(os.environ.get("VOD_ENABLED", "0").strip() == "1"
                          and os.environ.get("RECORDER", "").strip() == "1"),
        recorder_token=os.environ.get("RECORDER_TOKEN", "").strip(),
        tg_backup_daily=_parse_bool_env("TG_BACKUP_DAILY", "0"),
        allow_e2b_preview=_parse_bool_env("ALLOW_E2B_PREVIEW", "0"),
        auto_update_mode=os.environ.get("AUTO_UPDATE", "auto").strip().lower(),
        auto_update_repo=os.environ.get("AUTO_UPDATE_REPO", "krafenx/krafen").strip().strip("/"),
        auto_update_branch=os.environ.get("AUTO_UPDATE_BRANCH", "main").strip() or "main",
        auto_update_interval=_parse_int_env("AUTO_UPDATE_INTERVAL", 0, minimum=0),
        session_cookie="kf_admin_session",
        spotify_state_cookie="kf_spotify_oauth",
        session_ttl_days=session_ttl_days,
        session_ttl_seconds=session_ttl_days * 24 * 60 * 60,
        session_renew_after_seconds=24 * 60 * 60,
        profile_passwords={name: _load_profile_password(spec) for name, spec in PROFILES.items()},
        ipinfo_token=(os.environ.get("IPINFO_TOKEN") or "").strip(),
        ssl_certfile=(os.environ.get("SSL_CERTFILE") or "").strip() or None,
        ssl_keyfile=(os.environ.get("SSL_KEYFILE") or "").strip() or None,
    )


def profile_spec(profile: str | None) -> dict[str, Any]:
    return PROFILES.get(profile or DEFAULT_PROFILE, PROFILES[DEFAULT_PROFILE])


def profile_scope(profile: str) -> str:
    """Пространство имён для кэша; основной профиль сохраняет прежние ключи."""
    spec = profile_spec(profile)
    return profile if (not spec["store_scope"] or profile != DEFAULT_PROFILE) else ""


def collection_key(profile: str, name: str) -> str:
    scope = profile_scope(profile)
    return f"{scope}:{name}" if scope else name


def is_pterodactyl_env(root: Path = ROOT) -> bool:
    return bool(
        os.environ.get("P_SERVER_UUID")
        or os.environ.get("P_SERVER_LOCATION")
        or str(root).startswith("/home/container")
    )


def is_auto_update_enabled(
    *,
    dotenv_values: dict[str, str],
    auto_update_mode: str,
    root: Path = ROOT,
) -> bool:
    # 1. Приоритет у собственной переменной KRAFEN_AUTO_UPDATE (из .env или окружения),
    #    которая не конфликтует с системной AUTO_UPDATE=0 панели Pterodactyl.
    explicit_kf = (dotenv_values.get("KRAFEN_AUTO_UPDATE") or os.environ.get("KRAFEN_AUTO_UPDATE") or "").strip().lower()
    if explicit_kf in {"0", "false", "no", "off"}:
        return False
    if explicit_kf in {"1", "true", "yes", "on"}:
        return True

    # 2. Если пользователь явно прописал AUTO_UPDATE именно в своём локальном .env — учитываем его.
    dotenv_au = (dotenv_values.get("AUTO_UPDATE") or "").strip().lower()
    if dotenv_au in {"0", "false", "no", "off"}:
        return False
    if dotenv_au in {"1", "true", "yes", "on"}:
        return True

    # 3. В контейнере Pterodactyl (H1Cloud и др.) сама панель выставляет системный AUTO_UPDATE=0 —
    #    игнорируем его и включаем встроенное автообновление по умолчанию (даже если остался .git).
    if is_pterodactyl_env(root):
        return True

    # 4. Вне Pterodactyl: уважаем системную AUTO_UPDATE, а в режиме auto включаем, если нет .git.
    if auto_update_mode in {"0", "false", "no", "off"}:
        return False
    if auto_update_mode in {"1", "true", "yes", "on"}:
        return True
    return not (root / ".git").exists()


def resolve_github_token(dotenv_values: dict[str, str]) -> str:
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "ACCESS_TOKEN", "GIT_ACCESS_TOKEN"):
        val = (dotenv_values.get(key) or os.environ.get(key) or "").strip()
        if val:
            return val
    return ""
