"""Репозиторий коллекций, метаданных ревизий и миграций krafen.db."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

from krafen_app.config import DEFAULT_PROFILE, LIST_SPECS, MAX_TAGS, PROFILES
from krafen_app.repositories.db import db_lock, resolve_db_path, sqlite_connect

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS collection_meta (
    owner TEXT NOT NULL DEFAULT 'krafen',
    name TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (owner, name)
);

CREATE TABLE IF NOT EXISTS watchlist_items (
    owner TEXT NOT NULL DEFAULT 'krafen',
    pos INTEGER NOT NULL,
    id TEXT NOT NULL,
    title TEXT NOT NULL,
    title_ru TEXT,
    year TEXT NOT NULL,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    poster TEXT,
    rating INTEGER NOT NULL DEFAULT 0,
    review TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    favorite INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
,
    PRIMARY KEY (owner, id)
);

CREATE TABLE IF NOT EXISTS gamelist_items (
    owner TEXT NOT NULL DEFAULT 'krafen',
    pos INTEGER NOT NULL,
    id TEXT NOT NULL,
    igdb_id INTEGER,
    title TEXT NOT NULL,
    year TEXT NOT NULL,
    status TEXT NOT NULL,
    rating REAL NOT NULL DEFAULT 0,
    review TEXT NOT NULL DEFAULT '',
    cover TEXT,
    genres_json TEXT NOT NULL DEFAULT '[]',
    platforms_json TEXT NOT NULL DEFAULT '[]',
    category INTEGER NOT NULL DEFAULT 0,
    tags_json TEXT NOT NULL DEFAULT '[]',
    favorite INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
,
    PRIMARY KEY (owner, id)
);

CREATE TABLE IF NOT EXISTS setup_items (
    owner TEXT NOT NULL DEFAULT 'krafen',
    pos INTEGER NOT NULL,
    id TEXT NOT NULL,
    item_group TEXT NOT NULL,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    icon TEXT NOT NULL DEFAULT 'other',
    note TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
,
    PRIMARY KEY (owner, id)
);

CREATE TABLE IF NOT EXISTS wishlist_items (
    owner TEXT NOT NULL DEFAULT 'krafen',
    pos INTEGER NOT NULL,
    id TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 2,
    price REAL NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'RUB',
    note TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    favorite INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
,
    PRIMARY KEY (owner, id)
);

CREATE TABLE IF NOT EXISTS drive_vods (
    id TEXT PRIMARY KEY,
    drive_id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    size_label TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    sort_key TEXT NOT NULL,
    folder_drive_id TEXT NOT NULL DEFAULT '',
    chat_drive_id TEXT NOT NULL DEFAULT '',
    thumb_drive_id TEXT NOT NULL DEFAULT '',
    meta_drive_id TEXT NOT NULL DEFAULT '',
    transcript_drive_id TEXT NOT NULL DEFAULT '',
    game TEXT NOT NULL DEFAULT '',
    duration_s INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ext_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    title_ru TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '-',
    media_type TEXT NOT NULL,
    image TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL
);
"""

COLLECTION_EXTRA_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "watchlist_items": (
        ("rating", "INTEGER NOT NULL DEFAULT 0"),
        ("review", "TEXT NOT NULL DEFAULT ''"),
        ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("favorite", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "gamelist_items": (
        ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("favorite", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "wishlist_items": (
        ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("favorite", "INTEGER NOT NULL DEFAULT 0"),
    ),
}

COLLECTION_TABLES = ("watchlist_items", "gamelist_items", "setup_items", "wishlist_items")

DEFAULT_DRIVE_VODS = [
    ("2026-09-03_17-56", "1_SRlYEQ9E0hF1dWmoS3segy5qSAV7rG3", "мама в 16 (я) ｜ !конкурс ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "7.21 ГБ", "", "2026-09-03_17-56"),
    ("2026-09-02_12-15", "1td-vOnVhyvsT6VjzROhhdIV7asxvJImR", "ну допустим мяу ｜ !конкурс ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "12.32 ГБ", "", "2026-09-02_12-15"),
    ("2026-08-31_13-44", "1u8ZrnJPIASjUEI5EeYS1v_X7C63YnDeJ", "ну допустим мяу ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "7.48 ГБ", "", "2026-08-31_13-44"),
    ("2026-08-30_13-04", "1igadvmUfhI_XOjcmGsE_2rMaxYB7_4Be", "мяу ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "1.84 ГБ", "", "2026-08-30_13-04"),
    ("2026-08-30_01-01", "1mLVCiVyC6yBVkX-E3YJafLY7EJhGeu-k", "мяу ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "3.65 ГБ", "", "2026-08-30_01-01"),
    ("2026-08-27_17-23", "1KyokELlAV_-f703pnSjEtRpaKyWDH2mk", "щавелевый персик ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "7.5 ГБ", "", "2026-08-27_17-23"),
    ("2026-08-25_14-52", "13maPLTBIWghOtGDDhdtG5iY9MUFdeXeE", "щавелевый персик ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "13.25 ГБ", "эта запись лагающая — не исправить", "2026-08-25_14-52"),
    ("2026-08-23_11-50", "1QPUp9NYaHEdvS8P-cndGpks1LivR-YkP", "щавелевый персик ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "17.27 ГБ", "", "2026-08-23_11-50"),
]


class CollectionState(TypedDict):
    revision: int
    items: list[dict[str, Any]]


def normalize_legacy_list(value: Any) -> CollectionState:
    if isinstance(value, list):
        return {"revision": 0, "items": value}
    if isinstance(value, dict) and isinstance(value.get("items"), list):
        rev = value.get("revision")
        if not isinstance(rev, int) or rev < 0:
            rev = 0
        return {"revision": rev, "items": value["items"]}
    return {"revision": 0, "items": []}


def load_tags(raw: Any) -> list[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    if not isinstance(value, list):
        return []
    return [str(t) for t in value if isinstance(t, str) and t.strip()][:MAX_TAGS]


def ensure_columns(conn: sqlite3.Connection, table: str, columns: tuple[tuple[str, str], ...]) -> None:
    """Мягкая миграция: добавляет недостающие колонки в существующую таблицу."""
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, col_ddl in columns:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_ddl}")


def migrate_collections_to_owners(conn: sqlite3.Connection) -> bool:
    """Переводит коллекции на владельца (owner) с составным первичным ключом."""
    changed = False

    meta_cols = {r["name"] for r in conn.execute("PRAGMA table_info(collection_meta)").fetchall()}
    if "owner" not in meta_cols:
        conn.execute("ALTER TABLE collection_meta RENAME TO collection_meta_old")
        conn.execute(
            """
            CREATE TABLE collection_meta (
                owner TEXT NOT NULL DEFAULT 'krafen',
                name TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (owner, name)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO collection_meta (owner, name, revision, updated_at)
            SELECT 'krafen', name, revision, updated_at FROM collection_meta_old
            """
        )
        conn.execute("DROP TABLE collection_meta_old")
        changed = True

    for table in COLLECTION_TABLES:
        cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
        names = [r["name"] for r in cols]
        if not names or "owner" in names:
            continue

        start = SCHEMA_SQL.index(f"CREATE TABLE IF NOT EXISTS {table} (")
        end = SCHEMA_SQL.index(");", start) + 2
        new_ddl = (
            SCHEMA_SQL[start:end]
            .replace("IF NOT EXISTS ", "", 1)
            .replace(f"CREATE TABLE {table}", f"CREATE TABLE {table}_new", 1)
        )

        conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
        conn.execute(new_ddl)
        col_list = ", ".join(f'"{c}"' for c in names)
        conn.execute(
            f"INSERT INTO {table}_new (owner, {col_list}) SELECT 'krafen', {col_list} FROM {table}_old"
        )
        conn.execute(f"DROP TABLE {table}_old")
        conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        changed = True

    return changed


def select_collection_items(conn: sqlite3.Connection, name: str, owner: str = DEFAULT_PROFILE) -> list[dict[str, Any]]:
    if name == "watchlist":
        rows = conn.execute("SELECT * FROM watchlist_items WHERE owner = ? ORDER BY pos ASC", (owner,)).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "titleRu": r["title_ru"] or None,
                "year": r["year"],
                "type": r["type"],
                "status": r["status"],
                "poster": r["poster"] or None,
                "rating": int(r["rating"] or 0),
                "review": r["review"] or "",
                "tags": load_tags(r["tags_json"]),
                "favorite": bool(r["favorite"]),
                "addedAt": int(r["added_at"]),
                "updatedAt": int(r["updated_at"]),
            }
            for r in rows
        ]
    if name == "gamelist":
        rows = conn.execute("SELECT * FROM gamelist_items WHERE owner = ? ORDER BY pos ASC", (owner,)).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            try:
                genres = json.loads(r["genres_json"])
            except Exception:
                genres = []
            try:
                platforms = json.loads(r["platforms_json"])
            except Exception:
                platforms = []
            items.append(
                {
                    "id": r["id"],
                    "igdbId": r["igdb_id"],
                    "title": r["title"],
                    "year": r["year"],
                    "status": r["status"],
                    "rating": float(r["rating"]),
                    "review": r["review"] or "",
                    "cover": r["cover"] or None,
                    "genres": genres if isinstance(genres, list) else [],
                    "platforms": platforms if isinstance(platforms, list) else [],
                    "category": int(r["category"] or 0),
                    "tags": load_tags(r["tags_json"]),
                    "favorite": bool(r["favorite"]),
                    "addedAt": int(r["added_at"]),
                    "updatedAt": int(r["updated_at"]),
                }
            )
        return items
    if name == "setup":
        rows = conn.execute("SELECT * FROM setup_items WHERE owner = ? ORDER BY pos ASC", (owner,)).fetchall()
        return [
            {
                "id": r["id"],
                "group": r["item_group"],
                "category": r["category"],
                "name": r["name"],
                "icon": r["icon"],
                "note": r["note"] or "",
                "link": r["link"] or "",
                "sort": int(r["sort_order"]),
                "addedAt": int(r["added_at"]),
                "updatedAt": int(r["updated_at"]),
            }
            for r in rows
        ]
    if name == "wishlist":
        rows = conn.execute("SELECT * FROM wishlist_items WHERE owner = ? ORDER BY pos ASC", (owner,)).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "category": r["category"],
                "status": r["status"],
                "priority": int(r["priority"]),
                "price": float(r["price"]) if float(r["price"] or 0) > 0 else 0,
                "currency": r["currency"],
                "note": r["note"] or "",
                "link": r["link"] or "",
                "image": r["image"] or "",
                "tags": load_tags(r["tags_json"]),
                "favorite": bool(r["favorite"]),
                "addedAt": int(r["added_at"]),
                "updatedAt": int(r["updated_at"]),
            }
            for r in rows
        ]
    return []


def write_collection_items(
    conn: sqlite3.Connection, name: str, items: list[dict[str, Any]], owner: str = DEFAULT_PROFILE
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for it in items:
        iid = str(it.get("id") or "")
        if not iid or iid in seen_ids:
            continue
        seen_ids.add(iid)
        deduped.append(it)

    if name == "watchlist":
        conn.execute("DELETE FROM watchlist_items WHERE owner = ?", (owner,))
        conn.executemany(
            """
            INSERT INTO watchlist_items (
                owner, pos, id, title, title_ru, year, type, status, poster,
                rating, review, tags_json, favorite, added_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    owner,
                    pos,
                    it["id"],
                    it["title"],
                    it.get("titleRu"),
                    it.get("year") or "-",
                    it["type"],
                    it["status"],
                    it.get("poster"),
                    max(0, min(10, int(it.get("rating") or 0))),
                    it.get("review") or "",
                    json.dumps(it.get("tags") or [], ensure_ascii=False, separators=(",", ":")),
                    1 if it.get("favorite") else 0,
                    int(it.get("addedAt") or 0),
                    int(it.get("updatedAt") or 0),
                )
                for pos, it in enumerate(deduped)
            ],
        )
    elif name == "gamelist":
        conn.execute("DELETE FROM gamelist_items WHERE owner = ?", (owner,))
        conn.executemany(
            """
            INSERT INTO gamelist_items (
                owner, pos, id, igdb_id, title, year, status, rating, review, cover,
                genres_json, platforms_json, category, tags_json, favorite, added_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    owner,
                    pos,
                    it["id"],
                    it.get("igdbId"),
                    it["title"],
                    it.get("year") or "-",
                    it["status"],
                    float(it.get("rating") or 0),
                    it.get("review") or "",
                    it.get("cover"),
                    json.dumps(it.get("genres") or [], ensure_ascii=False, separators=(",", ":")),
                    json.dumps(it.get("platforms") or [], ensure_ascii=False, separators=(",", ":")),
                    int(it.get("category") or 0),
                    json.dumps(it.get("tags") or [], ensure_ascii=False, separators=(",", ":")),
                    1 if it.get("favorite") else 0,
                    int(it.get("addedAt") or 0),
                    int(it.get("updatedAt") or 0),
                )
                for pos, it in enumerate(deduped)
            ],
        )
    elif name == "setup":
        conn.execute("DELETE FROM setup_items WHERE owner = ?", (owner,))
        conn.executemany(
            """
            INSERT INTO setup_items (owner, pos, id, item_group, category, name, icon, note, link, sort_order, added_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    owner,
                    pos,
                    it["id"],
                    it.get("group") or "pc",
                    it["category"],
                    it["name"],
                    it.get("icon") or "other",
                    it.get("note") or "",
                    it.get("link") or "",
                    int(it.get("sort") or 0),
                    int(it.get("addedAt") or 0),
                    int(it.get("updatedAt") or 0),
                )
                for pos, it in enumerate(deduped)
            ],
        )
    elif name == "wishlist":
        conn.execute("DELETE FROM wishlist_items WHERE owner = ?", (owner,))
        conn.executemany(
            """
            INSERT INTO wishlist_items (
                owner, pos, id, title, category, status, priority, price, currency, note, link, image,
                tags_json, favorite, added_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    owner,
                    pos,
                    it["id"],
                    it["title"],
                    it["category"],
                    it["status"],
                    int(it.get("priority") or 2),
                    float(it.get("price") or 0),
                    it.get("currency") or "RUB",
                    it.get("note") or "",
                    it.get("link") or "",
                    it.get("image") or "",
                    json.dumps(it.get("tags") or [], ensure_ascii=False, separators=(",", ":")),
                    1 if it.get("favorite") else 0,
                    int(it.get("addedAt") or 0),
                    int(it.get("updatedAt") or 0),
                )
                for pos, it in enumerate(deduped)
            ],
        )
    return deduped


class CollectionsRepository:
    """Инкапсулирует SQL-операции над коллекциями и их метаданными в `krafen.db`."""

    def __init__(
        self,
        db_path: Path | Callable[[], Path],
        *,
        lock: threading.Lock = db_lock,
    ) -> None:
        self._db_path = db_path
        self._lock = lock

    def _connect(self):
        return sqlite_connect(resolve_db_path(self._db_path))

    def get_state(self, name: str, owner: str = DEFAULT_PROFILE) -> CollectionState:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT revision FROM collection_meta WHERE owner = ? AND name = ?",
                (owner, name),
            ).fetchone()
            rev = max(0, int(row["revision"] or 0)) if row else 0
            items = select_collection_items(conn, name, owner)
            return {"revision": rev, "items": items}

    def update_atomic(
        self,
        name: str,
        expected_revision: int,
        items: list[dict[str, Any]],
        owner: str = DEFAULT_PROFILE,
    ) -> tuple[bool, CollectionState]:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT revision FROM collection_meta WHERE owner = ? AND name = ?",
                    (owner, name),
                ).fetchone()
                current_rev = max(0, int(row["revision"] or 0)) if row else 0
                if expected_revision != current_rev:
                    current_items = select_collection_items(conn, name, owner)
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    return False, {"revision": current_rev, "items": current_items}

                next_rev = current_rev + 1
                stored_items = write_collection_items(conn, name, items, owner)
                conn.execute(
                    """
                    INSERT INTO collection_meta (owner, name, revision, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(owner, name) DO UPDATE SET
                        revision = excluded.revision,
                        updated_at = excluded.updated_at
                    """,
                    (owner, name, next_rev, now),
                )
                conn.execute("COMMIT")
                return True, {"revision": next_rev, "items": stored_items}
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def init_schema_and_seed(
        self,
        *,
        data_dir: Path,
        seed_sql_path: Path,
        gdrive_folder_id: str,
        normalizers: dict[str, Callable[[Any], dict[str, Any] | None]],
    ) -> None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            migrate_collections_to_owners(conn)
            for table, columns in COLLECTION_EXTRA_COLUMNS.items():
                ensure_columns(conn, table, columns)
            ensure_columns(conn, "suggestions", [("link", "TEXT NOT NULL DEFAULT ''")])

            existing_vod_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(drive_vods)").fetchall()
            }
            for col_name, col_ddl in (
                ("folder_drive_id", "TEXT NOT NULL DEFAULT ''"),
                ("chat_drive_id", "TEXT NOT NULL DEFAULT ''"),
                ("thumb_drive_id", "TEXT NOT NULL DEFAULT ''"),
                ("meta_drive_id", "TEXT NOT NULL DEFAULT ''"),
                ("transcript_drive_id", "TEXT NOT NULL DEFAULT ''"),
                ("game", "TEXT NOT NULL DEFAULT ''"),
                ("duration_s", "INTEGER NOT NULL DEFAULT 0"),
                ("started_at", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in existing_vod_cols:
                    conn.execute(f"ALTER TABLE drive_vods ADD COLUMN {col_name} {col_ddl}")

            meta_count = conn.execute("SELECT COUNT(*) AS cnt FROM collection_meta").fetchone()["cnt"]
            has_legacy_json = any((data_dir / spec["legacy_file"]).is_file() for spec in LIST_SPECS.values())

            if meta_count == 0 and not has_legacy_json and seed_sql_path.is_file():
                conn.executescript(seed_sql_path.read_text(encoding="utf-8"))

            drive_count = conn.execute("SELECT COUNT(*) AS cnt FROM drive_vods").fetchone()["cnt"]
            if drive_count == 0 and gdrive_folder_id == "1e417_q9s6SjcZHyqMYzbVs8OHqfY5Ifk":
                conn.executemany(
                    "INSERT OR IGNORE INTO drive_vods (id, drive_id, title, size_label, note, sort_key) VALUES (?, ?, ?, ?, ?, ?)",
                    DEFAULT_DRIVE_VODS,
                )

            for name, spec in LIST_SPECS.items():
                row = conn.execute(
                    "SELECT 1 FROM collection_meta WHERE owner = ? AND name = ?", (DEFAULT_PROFILE, name)
                ).fetchone()
                if row:
                    continue
                legacy_path = data_dir / spec["legacy_file"]
                initial_rev = 0
                normalized_items: list[dict[str, Any]] = []
                if legacy_path.is_file():
                    try:
                        raw = normalize_legacy_list(json.loads(legacy_path.read_text(encoding="utf-8")))
                        initial_rev = raw["revision"]
                        norm_fn = normalizers[spec["normalizer"]]
                        for raw_item in raw["items"]:
                            clean = norm_fn(raw_item)
                            if clean is not None:
                                normalized_items.append(clean)
                    except Exception:
                        initial_rev = 0
                        normalized_items = []
                conn.execute("BEGIN IMMEDIATE")
                try:
                    write_collection_items(conn, name, normalized_items[: spec["max_items"]], DEFAULT_PROFILE)
                    conn.execute(
                        "INSERT INTO collection_meta (owner, name, revision, updated_at) VALUES (?, ?, ?, ?)",
                        (DEFAULT_PROFILE, name, initial_rev, now),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise

            # У каждого профиля свой набор коллекций, начиная с пустых.
            for owner in PROFILES:
                for name in LIST_SPECS:
                    exists = conn.execute(
                        "SELECT 1 FROM collection_meta WHERE owner = ? AND name = ?", (owner, name)
                    ).fetchone()
                    if exists:
                        continue
                    conn.execute(
                        "INSERT INTO collection_meta (owner, name, revision, updated_at) VALUES (?, ?, 0, ?)",
                        (owner, name, now),
                    )

    def get_meta_map(self, owner: str = DEFAULT_PROFILE) -> dict[str, dict[str, int]]:
        """Возвращает ревизии и время обновления коллекций указанного профиля."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT name, revision, updated_at FROM collection_meta WHERE owner = ?",
                (owner,),
            ).fetchall()
            return {
                str(r["name"]): {"revision": int(r["revision"] or 0), "updated_at": int(r["updated_at"] or 0)}
                for r in rows
            }

    def get_wrapped_rows(self, owner: str = DEFAULT_PROFILE) -> dict[str, list[dict[str, Any]]]:
        """Считывает исходные строки watchlist, gamelist и drive_vods для расчёта Wrapped."""
        with self._lock, self._connect() as conn:
            w_rows = conn.execute(
                "SELECT title, title_ru, year, type, status, poster, rating, review, tags_json, favorite, added_at "
                "FROM watchlist_items WHERE owner = ?",
                (owner,),
            ).fetchall()
            g_rows = conn.execute(
                "SELECT title, year, status, rating, review, cover, genres_json, platforms_json, favorite, added_at "
                "FROM gamelist_items WHERE owner = ?",
                (owner,),
            ).fetchall()
            vod_rows = conn.execute(
                "SELECT id, title, game, duration_s, started_at FROM drive_vods"
            ).fetchall()
            return {
                "watchlist": [dict(r) for r in w_rows],
                "gamelist": [dict(r) for r in g_rows],
                "vods": [dict(r) for r in vod_rows],
            }

    def restore_collections_atomic(
        self,
        collections_items: dict[str, list[dict[str, Any]]],
        owner: str = DEFAULT_PROFILE,
        *,
        now: int | None = None,
    ) -> dict[str, tuple[int, list[dict[str, Any]]]]:
        """Атомарно перезаписывает коллекции из резервной копии и инкрементирует ревизии."""
        ts = int(time.time()) if now is None else int(now)
        restored: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for name, cleaned in collections_items.items():
                    row = conn.execute(
                        "SELECT revision FROM collection_meta WHERE owner = ? AND name = ?",
                        (owner, name),
                    ).fetchone()
                    next_rev = (max(0, int(row["revision"] or 0)) if row else 0) + 1
                    stored = write_collection_items(conn, name, cleaned, owner)
                    conn.execute(
                        """
                        INSERT INTO collection_meta (owner, name, revision, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(owner, name) DO UPDATE SET
                            revision = excluded.revision,
                            updated_at = excluded.updated_at
                        """,
                        (owner, name, next_rev, ts),
                    )
                    restored[name] = (next_rev, list(stored))
                conn.execute("COMMIT")
                return restored
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
