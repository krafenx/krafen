"""Invite-only member accounts, independent of site administration."""
import hashlib
import hmac
import re
import secrets
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from krafen_app.config import DEFAULT_PROFILE, LIST_SPECS
from krafen_app.repositories.collections_repository import ensure_columns

COOKIE = "kf_member"
SESSION_TTL = 14 * 86400
INVITE_TTL = 48 * 3600
HANDLE = re.compile(r"[a-z0-9_]{3,24}")
FIELDS = "id, username, display_name, bio, public"


def init_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS members (
            id INTEGER PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            bio TEXT NOT NULL DEFAULT '',
            public INTEGER NOT NULL DEFAULT 0,
            salt BLOB NOT NULL,
            password_hash BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS member_invites (
            digest BLOB PRIMARY KEY, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS member_sessions (
            digest BLOB PRIMARY KEY, member_id INTEGER NOT NULL REFERENCES members(id),
            expires INTEGER NOT NULL
        );
    """)
    ensure_columns(conn, "members", (("collection_key", "TEXT"),))
    conn.execute("UPDATE members SET collection_key=lower(hex(randomblob(16))) WHERE collection_key IS NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS member_collection_key ON members(collection_key)")


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=67108864)


def reply(**data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def session_id(request):
    return digest(request.cookies.get(COOKIE, ""))


def current(conn, request):
    return conn.execute(
        f"SELECT {FIELDS} FROM members WHERE id = "
        "(SELECT member_id FROM member_sessions WHERE digest=? AND expires>?)",
        (session_id(request), int(time.time())),
    ).fetchone()


def field(body, name, limit):
    value = body.get(name, "")
    if not isinstance(value, str) or len(value) > limit:
        raise HTTPException(422, "invalid_fields")
    return value


def visible_profile(conn, request, username):
    viewer = current(conn, request)
    viewer_id = viewer["id"] if viewer else None
    return conn.execute(
        "SELECT username, display_name, bio, collection_key, id IS ? AS editable "
        "FROM members WHERE username=? AND (public=1 OR id=?)",
        (viewer_id, username.lower(), viewer_id),
    ).fetchone()


def create_router(connect, same_origin, require_admin, rate_limit, cookie_header, reserved, collections):
    router = APIRouter(prefix="/api/members")

    @router.post("/invites")
    def invite(request: Request):
        same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_invite", 10, 60)
        code = secrets.token_urlsafe(24)
        now = int(time.time())
        with connect() as conn:
            conn.execute("DELETE FROM member_invites WHERE expires<=?", (now,))
            conn.execute("INSERT INTO member_invites VALUES (?,?)", (digest(code), now + INVITE_TTL))
        return reply(code=code)

    @router.post("/register")
    @router.post("/login")
    def authenticate(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_auth", 10, 60)
        signup = request.url.path.endswith("/register")
        username = field(body, "username", 24).strip().lower()
        password = field(body, "password", 256)
        if not HANDLE.fullmatch(username) or len(password) < 12:
            raise HTTPException(422, "invalid_fields")
        if signup and username in reserved:
            raise HTTPException(409, "name_taken")
        now = int(time.time())
        with connect() as conn:
            if signup:
                code = digest(field(body, "code", 128).strip())
                salt = secrets.token_bytes(16)
                hashed = password_hash(password, salt)
                conn.execute("BEGIN IMMEDIATE")
                consumed = conn.execute(
                    "DELETE FROM member_invites WHERE digest=? AND expires>?", (code, now)
                )
                if not consumed.rowcount:
                    raise HTTPException(400, "invalid_invite")
                created = conn.execute(
                    "INSERT INTO members(username, display_name, salt, password_hash, collection_key) "
                    "VALUES (?,?,?,?,lower(hex(randomblob(16)))) ON CONFLICT(username) DO NOTHING",
                    (username, username, salt, hashed),
                )
                if not created.rowcount:
                    raise HTTPException(409, "name_taken")
                member_id = created.lastrowid
            else:
                row = conn.execute(
                    "SELECT id, salt, password_hash FROM members WHERE username=?", (username,)
                ).fetchone()
                hashed = password_hash(password, row["salt"] if row else bytes(16))
                if not row or not hmac.compare_digest(hashed, row["password_hash"]):
                    raise HTTPException(401, "bad_login")
                member_id = row["id"]
                conn.execute("BEGIN IMMEDIATE")
            token = secrets.token_urlsafe(32)
            conn.execute("DELETE FROM member_sessions WHERE expires<=? OR digest=?", (now, session_id(request)))
            conn.execute("INSERT INTO member_sessions VALUES (?,?,?)",
                         (digest(token), member_id, now + SESSION_TTL))
            conn.commit()
        response = reply(username=username)
        response.headers["Set-Cookie"] = cookie_header(request, COOKIE, token, SESSION_TTL)
        return response

    @router.post("/logout")
    def logout(request: Request):
        same_origin(request)
        with connect() as conn:
            conn.execute("DELETE FROM member_sessions WHERE digest=?", (session_id(request),))
        response = reply(ok=True)
        response.headers["Set-Cookie"] = cookie_header(request, COOKIE, "", 0)
        return response

    @router.get("/me")
    def me(request: Request):
        with connect() as conn:
            row = current(conn, request)
        return reply(member=dict(row) if row else None)

    @router.put("/me")
    def edit(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_edit", 30, 60)
        name = field(body, "display_name", 60).strip()
        bio = field(body, "bio", 500).strip()
        if not name or not isinstance(body.get("public"), bool):
            raise HTTPException(422, "invalid_fields")
        with connect() as conn:
            row = current(conn, request)
            if not row:
                raise HTTPException(401, "signed_out")
            conn.execute("UPDATE members SET display_name=?, bio=?, public=? WHERE id=?",
                         (name, bio, body["public"], row["id"]))
        return reply(ok=True)

    @router.get("/profile/{username}")
    def profile(username: str, request: Request):
        with connect() as conn:
            row = visible_profile(conn, request, username)
        if not row:
            raise HTTPException(404, "missing")
        return reply(member={key: row[key] for key in ("username", "display_name", "bio")})

    @router.get("/{username}/collections/{name}")
    def read_collection(username: str, name: str, request: Request):
        if name not in LIST_SPECS:
            raise HTTPException(404, "missing")
        with connect() as conn:
            profile = visible_profile(conn, request, username)
            if not profile:
                raise HTTPException(404, "missing")
        state = collections.read_list(name, owner="member:" + profile["collection_key"])
        return reply(profile=profile["username"], **state)

    @router.put("/{username}/collections/{name}")
    def save_collection(username: str, name: str, request: Request, body: dict):
        same_origin(request)
        if name not in LIST_SPECS:
            raise HTTPException(404, "missing")
        rate_limit(request, "member_write", 60, 60)
        with connect() as conn:
            profile = visible_profile(conn, request, username)
            if not profile or not profile["editable"]:
                raise HTTPException(401, "signed_out")
            key = profile["collection_key"]
        revision = body.get("revision")
        items = body.get("items")
        if type(revision) is not int or revision < 0 or not isinstance(items, list):
            raise HTTPException(422, "invalid_collection")
        if len(items) > LIST_SPECS[name]["max_items"]:
            raise HTTPException(422, "collection_full")
        cleaned = collections.normalize_items(name, items)
        if len({item["id"] for item in cleaned}) != len(items):
            raise HTTPException(422, "invalid_items")
        ok, state = collections.update_list_atomic(name, revision, cleaned, owner="member:" + key)
        if not ok:
            return JSONResponse({"error": "revision_conflict", **state}, status_code=409,
                                headers={"Cache-Control": "no-store"})
        return reply(ok=True, **state)

    return router
