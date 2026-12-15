"""SQL persistence for invite-only member accounts and their sessions."""
from __future__ import annotations

from krafen_app.repositories.collections_repository import ensure_columns

MEMBER_FIELDS = "id, friends_only, badges, username, display_name, bio, public, layout, public_sections, section_order, social_links, spotify_public, statsfm_user_id, statsfm_public"


def init_schema(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS members (
            id INTEGER PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            bio TEXT NOT NULL DEFAULT '',
            public INTEGER NOT NULL DEFAULT 0,
            salt BLOB NOT NULL,
            password_hash BLOB NOT NULL,
            suspended INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS member_edges (
            src INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            dst INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN ('pending','friend','blocked')),
            duo INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(src,dst), CHECK(src!=dst)
        );
        CREATE INDEX IF NOT EXISTS member_edges_dst ON member_edges(dst);
        CREATE TABLE IF NOT EXISTS profile_views (
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            day INTEGER NOT NULL, views INTEGER NOT NULL, PRIMARY KEY(member_id,day)
        );
        CREATE INDEX IF NOT EXISTS profile_views_day ON profile_views(day);
        CREATE TABLE IF NOT EXISTS member_invites (
            digest BLOB PRIMARY KEY, expires INTEGER NOT NULL,
            created_at INTEGER NOT NULL DEFAULT 0, used_at INTEGER, revoked_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS member_sessions (
            digest BLOB PRIMARY KEY, member_id INTEGER NOT NULL REFERENCES members(id),
            expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS member_connections (
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            provider TEXT NOT NULL, account_name TEXT NOT NULL DEFAULT '',
            encrypted_refresh_token BLOB NOT NULL, scopes TEXT NOT NULL,
            linked_at INTEGER NOT NULL, PRIMARY KEY(member_id, provider)
        );
        CREATE TABLE IF NOT EXISTS member_oauth_states (
            state_digest BLOB PRIMARY KEY, member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            provider TEXT NOT NULL, verifier TEXT NOT NULL, expires INTEGER NOT NULL
        );
    """)
    ensure_columns(conn, "members", (("friends_only", "INTEGER NOT NULL DEFAULT 0"), ("badges", "TEXT NOT NULL DEFAULT '[]'")))
    ensure_columns(conn, "members", (("layout", "TEXT NOT NULL DEFAULT '{}'"),))
    ensure_columns(conn, "members", (("appearance", "TEXT NOT NULL DEFAULT '{}'"),))
    ensure_columns(conn, "members", (("collection_key", "TEXT"), ("suspended", "INTEGER NOT NULL DEFAULT 0"), ("public_sections", "TEXT NOT NULL DEFAULT '[\"watchlist\",\"gamelist\",\"wishlist\",\"setup\"]'"), ("section_order", "TEXT NOT NULL DEFAULT '[\"watchlist\",\"gamelist\",\"wishlist\",\"setup\"]'"), ("social_links", "TEXT NOT NULL DEFAULT '[]'"), ("spotify_public", "INTEGER NOT NULL DEFAULT 0"), ("statsfm_user_id", "TEXT NOT NULL DEFAULT ''"), ("statsfm_public", "INTEGER NOT NULL DEFAULT 0")))
    ensure_columns(conn, "member_invites", (
        ("created_at", "INTEGER NOT NULL DEFAULT 0"), ("used_at", "INTEGER"), ("revoked_at", "INTEGER")
    ))
    conn.execute("UPDATE members SET collection_key=lower(hex(randomblob(16))) WHERE collection_key IS NULL")
    conn.execute("UPDATE member_invites SET created_at=expires-172800 WHERE created_at=0")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS member_collection_key ON members(collection_key)")


def begin_immediate(conn) -> None:
    conn.execute("BEGIN IMMEDIATE")


def save_oauth_state(conn, state_digest: bytes, member_id: int, provider: str, verifier: str, expires: int, now: int) -> None:
    conn.execute("DELETE FROM member_oauth_states WHERE expires<=?", (now,))
    conn.execute("INSERT INTO member_oauth_states VALUES (?,?,?,?,?)", (state_digest, member_id, provider, verifier, expires))


def consume_oauth_state(conn, state_digest: bytes, provider: str, now: int):
    row = conn.execute("SELECT member_id, verifier FROM member_oauth_states WHERE state_digest=? AND provider=? AND expires>?",
                       (state_digest, provider, now)).fetchone()
    if row:
        conn.execute("DELETE FROM member_oauth_states WHERE state_digest=?", (state_digest,))
    return row


def list_member_connections(conn, member_id: int):
    return conn.execute("SELECT provider, account_name, scopes, linked_at FROM member_connections WHERE member_id=?", (member_id,)).fetchall()


def save_member_connection(conn, member_id: int, provider: str, account_name: str, encrypted_token: bytes, scopes: str, linked_at: int) -> None:
    conn.execute("INSERT INTO member_connections(member_id,provider,account_name,encrypted_refresh_token,scopes,linked_at) VALUES(?,?,?,?,?,?) "
                 "ON CONFLICT(member_id,provider) DO UPDATE SET account_name=excluded.account_name, encrypted_refresh_token=excluded.encrypted_refresh_token, scopes=excluded.scopes, linked_at=excluded.linked_at",
                 (member_id, provider, account_name, encrypted_token, scopes, linked_at))


def get_member_id_by_username(conn, username: str):
    return conn.execute("SELECT id FROM members WHERE username=? AND suspended=0", (username.lower(),)).fetchone()


def get_member_connection(conn, member_id: int, provider: str):
    return conn.execute("SELECT account_name, encrypted_refresh_token, scopes FROM member_connections WHERE member_id=? AND provider=?",
                        (member_id, provider)).fetchone()


def update_member_connection_token(conn, member_id: int, provider: str, encrypted_token: bytes) -> None:
    conn.execute("UPDATE member_connections SET encrypted_refresh_token=? WHERE member_id=? AND provider=?",
                 (encrypted_token, member_id, provider))


def delete_member_connection(conn, member_id: int, provider: str) -> None:
    conn.execute("DELETE FROM member_connections WHERE member_id=? AND provider=?", (member_id, provider))


def current_member(conn, session_digest: bytes, now: int):
    return conn.execute(
        f"SELECT {MEMBER_FIELDS} FROM members WHERE suspended=0 AND id = "
        "(SELECT member_id FROM member_sessions WHERE digest=? AND expires>?)",
        (session_digest, now),
    ).fetchone()


def relationship(conn, actor, target):
    rows = conn.execute(
        "SELECT src,kind,duo FROM member_edges WHERE (src=? AND dst=?) OR (src=? AND dst=?)",
        (actor, target, target, actor),
    ).fetchall()
    own = next((r for r in rows if r["src"] == actor), None)
    other = next((r for r in rows if r["src"] == target), None)
    if own and own["kind"] == "blocked":
        return "blocked"
    if other and other["kind"] == "blocked":
        return "unavailable"
    if own and own["kind"] == "friend":
        return "friend"
    return "outgoing" if own else "incoming" if other else "none"


def contacts(conn, actor):
    return [dict(row) for row in conn.execute("""
        SELECT m.username, (m.public=1 AND (m.friends_only=0 OR e.kind='friend') AND e.kind!='blocked') AS accessible,
            CASE WHEN e.src!=? THEN 'incoming'
            WHEN e.kind='pending' THEN 'outgoing' ELSE e.kind END AS state,
            e.duo, COALESCE(r.duo,0) AS partner
        FROM member_edges e JOIN members m ON m.id=CASE WHEN e.src=? THEN e.dst ELSE e.src END
        LEFT JOIN member_edges r ON r.src=e.dst AND r.dst=e.src
        WHERE (e.src=? OR (e.dst=? AND e.kind='pending')) AND m.suspended=0
        ORDER BY m.username
    """, (actor, actor, actor, actor))]


def friendship_summary(conn, actor):
    return conn.execute("""
        SELECT EXISTS(SELECT 1 FROM member_edges e JOIN members m ON m.id=e.dst
                      WHERE e.src=? AND e.kind='friend' AND m.suspended=0) AS has_friend,
               (SELECT m.username FROM member_edges e
                JOIN member_edges r ON r.src=e.dst AND r.dst=e.src
                JOIN members m ON m.id=e.dst
                WHERE e.src=? AND e.kind='friend' AND e.duo=1 AND r.duo=1 AND m.suspended=0
                LIMIT 1) AS partner
    """, (actor, actor)).fetchone()


def change_contact(conn, actor, username, action):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return _change_contact(conn, actor, username, action)


def _change_contact(conn, actor, username, action):
    target = conn.execute("SELECT id,public FROM members WHERE username=? AND suspended=0", (username,)).fetchone()
    if not target or target["id"] == actor:
        return False
    other = target["id"]
    state = relationship(conn, actor, other)
    if action == "request" and state == "none" and target["public"]:
        conn.execute("INSERT INTO member_edges(src,dst,kind) VALUES (?,?,'pending')", (actor, other))
    elif action == "accept" and state == "incoming":
        conn.execute("UPDATE member_edges SET kind='friend' WHERE src=? AND dst=?", (other, actor))
        conn.execute("INSERT INTO member_edges(src,dst,kind) VALUES (?,?,'friend')", (actor, other))
    elif action in ("pair", "unpair") and state == "friend":
        if action == "pair":
            conn.execute("UPDATE member_edges SET duo=0 WHERE src=? AND duo=1", (actor,))
            conn.execute("UPDATE member_edges SET duo=1 WHERE src=? AND dst=?", (actor, other))
        else:
            conn.execute("UPDATE member_edges SET duo=0 WHERE (src=? AND dst=?) OR (src=? AND dst=?)",
                         (actor, other, other, actor))
    elif action == "unblock" and state == "blocked":
        conn.execute("DELETE FROM member_edges WHERE src=? AND dst=?", (actor, other))
    elif ((action == "block" and state not in ("blocked", "unavailable") and (state != "none" or target["public"]))
          or (action, state) in {("cancel", "outgoing"), ("decline", "incoming"), ("remove", "friend")}):
        conn.execute("DELETE FROM member_edges WHERE (src=? AND dst=?) OR (src=? AND dst=?)",
                     (actor, other, other, actor))
        if action == "block":
            conn.execute("INSERT INTO member_edges(src,dst,kind) VALUES (?,?,'blocked')", (actor, other))
    else:
        return False
    return True


def set_badges(conn, actor, badges):
    conn.execute("UPDATE members SET badges=? WHERE id=?", (badges, actor))


def record_view(conn, target, day):
    conn.execute("""INSERT INTO profile_views(member_id,day,views) VALUES (?,?,1)
        ON CONFLICT(member_id,day) DO UPDATE SET views=views+1""", (target, day))
    conn.execute("DELETE FROM profile_views WHERE day<?", (day-29,))


def daily_views(conn, actor, day):
    counts = dict(conn.execute("SELECT day,views FROM profile_views WHERE member_id=? AND day BETWEEN ? AND ?",
                               (actor, day-29, day)))
    return [counts.get(d, 0) for d in range(day-29, day+1)]


def visible_profile(conn, viewer_id: int | None, username: str):
    return conn.execute(
        "SELECT id, badges, username, display_name, bio, layout, public_sections, section_order, social_links, spotify_public, statsfm_user_id, statsfm_public, collection_key, id IS ? AS editable "
        "FROM members WHERE username=? AND suspended=0 AND (id=? OR (public=1 "
        "AND (friends_only=0 OR EXISTS (SELECT 1 FROM member_edges WHERE src=members.id AND dst=? AND kind='friend')) "
        "AND NOT EXISTS (SELECT 1 FROM member_edges WHERE kind='blocked' AND "
        "((src=members.id AND dst=?) OR (dst=members.id AND src=?)))))",
        (viewer_id, username.lower(), viewer_id, viewer_id, viewer_id, viewer_id),
    ).fetchone()


def add_invite(conn, code_digest: bytes, expires: int, now: int) -> None:
    conn.execute("DELETE FROM member_invites WHERE created_at<?", (now - 90 * 86400,))
    conn.execute(
        "INSERT INTO member_invites(digest, expires, created_at) VALUES (?,?,?)",
        (code_digest, expires, now),
    )


def list_invites(conn, now: int) -> list[dict]:
    rows = conn.execute(
        "SELECT lower(hex(digest)) AS id, created_at, expires, used_at, revoked_at "
        "FROM member_invites ORDER BY created_at DESC"
    ).fetchall()
    result = []
    for row in rows:
        if row["used_at"] is not None:
            status = "used"
        elif row["revoked_at"] is not None:
            status = "revoked"
        elif row["expires"] <= now:
            status = "expired"
        else:
            status = "active"
        result.append({"id": row["id"], "created_at": row["created_at"],
                       "expires": row["expires"], "status": status})
    return result


def consume_invite(conn, code_digest: bytes, now: int) -> bool:
    return bool(conn.execute(
        "UPDATE member_invites SET used_at=? WHERE digest=? AND expires>? AND used_at IS NULL AND revoked_at IS NULL",
        (now, code_digest, now),
    ).rowcount)


def revoke_invite(conn, code_digest: bytes, now: int) -> bool:
    return bool(conn.execute(
        "UPDATE member_invites SET revoked_at=? WHERE digest=? AND expires>? AND used_at IS NULL AND revoked_at IS NULL",
        (now, code_digest, now),
    ).rowcount)


def insert_member(conn, username: str, salt: bytes, password_hash: bytes):
    return conn.execute(
        "INSERT INTO members(username, display_name, salt, password_hash, collection_key) "
        "VALUES (?,?,?,?,lower(hex(randomblob(16)))) ON CONFLICT(username) DO NOTHING",
        (username, username, salt, password_hash),
    )


def get_credentials(conn, username: str):
    return conn.execute(
        "SELECT id, salt, password_hash, suspended FROM members WHERE username=?", (username,)
    ).fetchone()


def collection_key_for_member(conn, member_id: int) -> str | None:
    row = conn.execute("SELECT collection_key FROM members WHERE id=? AND suspended=0", (member_id,)).fetchone()
    return str(row["collection_key"]) if row else None


def delete_member(conn, member_id: int) -> None:
    conn.execute("DELETE FROM member_sessions WHERE member_id=?", (member_id,))
    conn.execute("DELETE FROM member_connections WHERE member_id=?", (member_id,))
    conn.execute("DELETE FROM member_oauth_states WHERE member_id=?", (member_id,))
    conn.execute("DELETE FROM member_edges WHERE src=? OR dst=?", (member_id, member_id))
    conn.execute("DELETE FROM profile_views WHERE member_id=?", (member_id,))
    conn.execute("DELETE FROM members WHERE id=?", (member_id,))


def get_credentials_by_id(conn, member_id: int):
    return conn.execute(
        "SELECT salt, password_hash FROM members WHERE id=? AND suspended=0", (member_id,)
    ).fetchone()


def change_password(conn, member_id: int, salt: bytes, password_hash: bytes) -> None:
    conn.execute("UPDATE members SET salt=?, password_hash=? WHERE id=?", (salt, password_hash, member_id))


def revoke_other_sessions(conn, member_id: int, keep_digest: bytes) -> int:
    return conn.execute(
        "DELETE FROM member_sessions WHERE member_id=? AND digest<>?", (member_id, keep_digest)
    ).rowcount


def member_counts(conn) -> dict[str, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(CASE WHEN suspended=0 THEN 1 ELSE 0 END),0) AS active, "
        "COALESCE(SUM(CASE WHEN suspended=1 THEN 1 ELSE 0 END),0) AS suspended FROM members"
    ).fetchone()
    return {"total": int(row["total"]), "active": int(row["active"]), "suspended": int(row["suspended"])}


def list_members(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT username, display_name, public, suspended FROM members ORDER BY username"
    ).fetchall()
    return [dict(row) for row in rows]


def set_suspended(conn, username: str, suspended: bool) -> bool:
    cur = conn.execute("UPDATE members SET suspended=? WHERE username=?", (int(suspended), username.lower()))
    if cur.rowcount and suspended:
        conn.execute("DELETE FROM member_sessions WHERE member_id=(SELECT id FROM members WHERE username=?)", (username.lower(),))
    return cur.rowcount > 0


def reset_password(conn, username: str, salt: bytes, password_hash: bytes) -> int | None:
    row = conn.execute("SELECT id FROM members WHERE username=?", (username.lower(),)).fetchone()
    if not row:
        return None
    conn.execute("UPDATE members SET salt=?, password_hash=? WHERE id=?", (salt, password_hash, row["id"]))
    conn.execute("DELETE FROM member_sessions WHERE member_id=?", (row["id"],))
    return row["id"]


def replace_session(conn, now: int, old_digest: bytes, new_digest: bytes, member_id: int, expires: int) -> None:
    conn.execute("DELETE FROM member_sessions WHERE expires<=? OR digest=?", (now, old_digest))
    conn.execute("INSERT INTO member_sessions VALUES (?,?,?)", (new_digest, member_id, expires))


def delete_session(conn, session_digest: bytes) -> None:
    conn.execute("DELETE FROM member_sessions WHERE digest=?", (session_digest,))


def appearance(conn, username):
    return conn.execute("SELECT appearance FROM members WHERE username=?", (username,)).fetchone()[0]


def save_appearance(conn, member_id, value):
    conn.execute("UPDATE members SET appearance=json_patch(appearance, ?) WHERE id=?", (value, member_id))


def edit_member(conn, member_id: int, display_name: str, bio: str, is_public: bool, social_links: str = "[]", spotify_public: bool = False, statsfm_user_id: str = "", statsfm_public: bool = False, public_sections: str = "[]", section_order: str = "[]", layout: str | None = None, friends_only: bool | None = None) -> None:
    conn.execute(
        "UPDATE members SET display_name=?, bio=?, public=?, public_sections=?, section_order=?, social_links=?, spotify_public=?, statsfm_user_id=?, statsfm_public=?, layout=COALESCE(?, layout), friends_only=COALESCE(?, friends_only) WHERE id=?",
        (display_name, bio, is_public, public_sections, section_order, social_links, spotify_public, statsfm_user_id, statsfm_public, layout, friends_only, member_id),
    )
