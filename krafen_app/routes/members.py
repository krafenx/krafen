"""Invite-only member accounts, independent of site administration."""
import base64
import hashlib
from io import BytesIO
from datetime import date
import hmac
import json
import re
from urllib.parse import urlparse
import secrets
import shutil
import time
from threading import Lock
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from krafen_app.config import DEFAULT_PROFILE, LIST_SPECS
from krafen_app.core.member_metrics import member_metrics
from krafen_app.repositories import member_repository
from krafen_app.services import statsfm_service

COOKIE = "kf_member"
SESSION_TTL = 14 * 86400
INVITE_TTL = 48 * 3600
HANDLE = re.compile(r"[a-z0-9_]{3,24}")
SECTION_ORDER_DEFAULT = ("watchlist", "gamelist", "wishlist", "setup")
def digest(value):
    return hashlib.sha256(value.encode()).digest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=67108864)


def reply(**data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def session_id(request):
    return digest(request.cookies.get(COOKIE, ""))


def current(conn, request):
    return member_repository.current_member(conn, session_id(request), int(time.time()))


def field(body, name, limit):
    value = body.get(name, "")
    if not isinstance(value, str) or len(value) > limit:
        raise HTTPException(422, "invalid_fields")
    return value


def _normalize_statsfm_user(value):
    if not isinstance(value, str) or len(value) > 300:
        raise HTTPException(422, "invalid_fields")
    value = value.strip()
    if not value:
        return ""
    if value.startswith(("https://", "http://")):
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.hostname not in {"stats.fm", "www.stats.fm"}:
            raise HTTPException(422, "invalid_fields")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 2 or parts[0] != "user":
            raise HTTPException(422, "invalid_fields")
        value = parts[1]
    value = value.removeprefix("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", value):
        raise HTTPException(422, "invalid_fields")
    return value


def _member_spotify_track(item, playing):
    if not isinstance(item, dict):
        return None
    artists = item.get("artists") if isinstance(item.get("artists"), list) else []
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    images = album.get("images") if isinstance(album.get("images"), list) else []
    external = item.get("external_urls") if isinstance(item.get("external_urls"), dict) else {}
    return {
        "name": str(item.get("name") or "")[:200],
        "artist": ", ".join(str(a.get("name") or "") for a in artists if isinstance(a, dict))[:240],
        "album": str(album.get("name") or "")[:200],
        "image": str(images[0].get("url") or "")[:1000] if images and isinstance(images[0], dict) else "",
        "url": str(external.get("spotify") or "")[:1000],
        "is_playing": bool(playing),
    }


IMAGE_SIZES = {"avatar": (320, 320), "banner": (1200, 400), "background": (1440, 900)}


STYLE_OPTIONS = {
    "align": ("left", "center"),
    "shape": ("circle", "rounded", "square"),
    "density": ("normal", "compact", "airy"),
    "font": ("default", "serif", "mono"),
    "intro": ("hero", "flow"),
    "shade": ("normal", "dark", "light"),
}


def appearance_patch(body):
    from PIL import Image

    if not body or set(body) - {*IMAGE_SIZES, *STYLE_OPTIONS, "accent"}:
        raise HTTPException(422, "invalid_appearance")
    result = {}
    for key, value in body.items():
        if value is None:
            result[key] = None
        elif key in STYLE_OPTIONS:
            if value not in STYLE_OPTIONS[key]:
                raise HTTPException(422, "invalid_appearance")
            result[key] = value
        elif key == "accent":
            if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                raise HTTPException(422, "invalid_appearance")
            result[key] = value
        else:
            prefix = "data:image/jpeg;base64,"
            if not isinstance(value, str) or not value.startswith(prefix) or len(value) > 320000:
                raise HTTPException(422, "invalid_appearance")
            try:
                raw = base64.b64decode(value[len(prefix):], validate=True)
                with Image.open(BytesIO(raw), formats=["JPEG"]) as image:
                    if image.size != IMAGE_SIZES[key]:
                        raise ValueError()
                    output = BytesIO()
                    clean = image.convert("RGB")
                    clean.info.clear()
                    clean.save(output, "JPEG", quality=83, optimize=True)
                    if output.tell() > 350000:
                        raise ValueError()
                    result[key] = prefix + base64.b64encode(output.getvalue()).decode("ascii")
            except (ValueError, OSError, Image.DecompressionBombError) as exc:
                raise HTTPException(422, "invalid_appearance") from exc
    return result


def visible_profile(conn, request, username):
    preview = request.method in ("GET", "HEAD") and request.query_params.get("view") == "guest"
    viewer = current(conn, request)
    viewer_id = viewer["id"] if viewer else None
    profile = member_repository.visible_profile(conn, viewer_id, username)
    if preview and profile:
        return member_repository.visible_profile(conn, None, username)
    return profile


def achievements(row, appearance, views, has_friend):
    conditions = {
        "author": bool(row["bio"].strip()),
        "artist": all(key in appearance for key in ("avatar", "banner", "background")),
        "designer": len(saved_layout(row).get("widgets", {})) >= 3,
        "friend": has_friend,
        "audience": sum(views) >= 10,
    }
    return [key for key, earned in conditions.items() if earned]


def profile_details(conn, request, row, appearance):
    """Use the same earned badges and visible partner in the editor and on the profile."""
    summary = member_repository.friendship_summary(conn, row["id"])
    selected = json.loads(row["badges"])
    views = member_repository.daily_views(conn, row["id"], int(time.time()) // 86400) if "audience" in selected else []
    earned = achievements(row, appearance, views, summary["has_friend"])
    partner = summary["partner"]
    if partner and not visible_profile(conn, request, partner):
        partner = None
    return {"partner": partner, "badges": [key for key in selected if key in earned]}


def community_data(conn, actor):
    contacts = member_repository.contacts(conn, actor["id"])
    views = member_repository.daily_views(conn, actor["id"], int(time.time()) // 86400)
    appearance = json.loads(member_repository.appearance(conn, actor["username"]))
    return {"contacts": contacts, "views": views, "badges": json.loads(actor["badges"]),
            "earned": achievements(actor, appearance, views, any(item["state"] == "friend" for item in contacts))}


def _normalize_public_sections(value):
    if not isinstance(value, list) or any(not isinstance(name, str) or name not in LIST_SPECS for name in value):
        raise HTTPException(422, "invalid_fields")
    if len(set(value)) != len(value):
        raise HTTPException(422, "invalid_fields")
    return [name for name in LIST_SPECS if name in value]


def _normalize_section_order(value):
    if not isinstance(value, list) or len(value) != len(SECTION_ORDER_DEFAULT):
        raise HTTPException(422, "invalid_fields")
    if any(not isinstance(name, str) or name not in SECTION_ORDER_DEFAULT for name in value) or set(value) != set(SECTION_ORDER_DEFAULT):
        raise HTTPException(422, "invalid_fields")
    return value


def profile_section_order(profile):
    try:
        order = json.loads(profile["section_order"] or "[]")
    except (TypeError, ValueError, KeyError):
        order = []
    if not isinstance(order, list) or len(order) != len(SECTION_ORDER_DEFAULT) or set(order) != set(SECTION_ORDER_DEFAULT):
        return list(SECTION_ORDER_DEFAULT)
    return order


def profile_saved_sections(profile):
    order = profile_section_order(profile)
    try:
        stored = json.loads(profile["public_sections"] or "[]")
    except (TypeError, ValueError, KeyError):
        stored = []
    return [name for name in order if name in stored]


BLOCKS = ("collections", "bio", "links", "statsfm", "spotify")


WIDGETS = {"status", "quote", "clock", "countdown", "tags"}


def valid_widget(key, value):
    def text(item, limit):
        return isinstance(item, str) and bool(item.strip()) and len(item) <= limit

    if key == "tags":
        return (isinstance(value, list) and 1 <= len(value) <= 12
                and all(text(tag, 24) for tag in value)
                and len({tag.strip().casefold() for tag in value}) == len(value))
    if key == "clock":
        return type(value) is int and -720 <= value <= 840 and value % 15 == 0
    if key == "countdown":
        if not isinstance(value, dict) or set(value) != {"title", "date"} or not text(value["title"], 64):
            return False
        try:
            return date.fromisoformat(value["date"]).isoformat() == value["date"]
        except (ValueError, TypeError):
            return False
    return text(value, 100 if key == "status" else 280)


HOME_FIELDS = {
    "twitch": 40, "discord": 40, "birthday": 5, "friend": 32, "description": 100,
    "wrapped": 500, "liveText": 180, "transfer": 240, "bot": 500,
    **{coin: 128 for coin in ("TON", "BTC", "ETH", "TRX")},
    **{f"label{i}": 32 for i in range(5)}, **{f"url{i}": 500 for i in range(5)},
}


def valid_home(home):
    if not isinstance(home, dict) or type(home.get("enabled")) is not bool:
        return False
    for key, value in home.items():
        if key == "enabled":
            continue
        if key not in HOME_FIELDS or not isinstance(value, str) or not 0 < len(value) <= HOME_FIELDS[key]:
            return False
        if key in {"twitch", "discord", "friend"}:
            if not re.fullmatch(r"[a-zA-Z0-9_]+" if key == "twitch" else r"[a-zA-Z0-9_-]+", value):
                return False
        if key == "birthday":
            try:
                date.fromisoformat("2000-" + value)
            except ValueError:
                return False
        if key.startswith("url") or key in {"wrapped", "bot"}:
            try:
                parsed = urlparse(value)
                if (not value.startswith("https://") or not parsed.hostname or parsed.username is not None
                        or parsed.port == 0 or re.search(r"[\s\\]", value)):
                    return False
            except ValueError:
                return False
    return all((f"label{i}" in home) == (f"url{i}" in home) for i in range(5))


def normalize_layout(value):
    if (not isinstance(value, dict) or not {"order", "hidden"} <= set(value)
            or set(value) - {"order", "hidden", "widgets", "home"}
            or ("home" in value and not valid_home(value["home"]))):
        raise HTTPException(422, "invalid_fields")
    widgets = value.get("widgets", {})
    if not isinstance(widgets, dict) or not set(widgets) <= WIDGETS or not all(
            valid_widget(key, item) for key, item in widgets.items()):
        raise HTTPException(422, "invalid_fields")
    order, hidden = value["order"], value["hidden"]
    if (not isinstance(order, list) or not isinstance(hidden, list)
            or any(not isinstance(key, str) for key in order + hidden)
            or len(order) != len(BLOCKS) + len(widgets) or set(order) != set(BLOCKS) | set(widgets)
            or len(set(hidden)) != len(hidden) or not set(hidden) <= {"collections", "bio", "links", *widgets}):
        raise HTTPException(422, "invalid_fields")
    return value


def saved_layout(row):
    return json.loads(row["layout"]) or {"order": list(BLOCKS), "hidden": []}


def profile_visible_sections(profile):
    if not profile["editable"] and "collections" in saved_layout(profile)["hidden"]:
        return []
    return profile_section_order(profile) if profile["editable"] else profile_saved_sections(profile)


def profile_can_view_section(profile, name):
    return bool(profile and name in LIST_SPECS and name in profile_visible_sections(profile))


def create_router(connect, same_origin, require_admin, rate_limit, cookie_header, reserved, collections, data_dir_provider=None, spotify_client_id="", spotify_client_secret="", spotify_auth_url="", spotify_token_url="", spotify_api_base="", public_origin="", member_token_key="", request_origin_provider=None):
    router = APIRouter(prefix="/api/members")
    spotify_cache = {}
    spotify_access_tokens = {}
    spotify_lock = Lock()

    def spotify_callback_url(request):
        origin = public_origin or (request_origin_provider(request) if request_origin_provider else str(request.base_url).rstrip('/'))
        return origin.rstrip('/') + "/api/members/oauth/spotify/callback"

    def spotify_cipher():
        if len(member_token_key) < 32:
            raise HTTPException(503, "oauth_encryption_key_missing")
        return AESGCM(hashlib.sha256(member_token_key.encode()).digest())

    @router.get("/me/connections")
    def member_connections(request: Request):
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            rows = member_repository.list_member_connections(conn, member["id"])
        return reply(connections=[dict(row) for row in rows])

    @router.get("/oauth/spotify")
    def spotify_connect(request: Request):
        rate_limit(request, "member_spotify_oauth", 10, 60)
        if not spotify_client_id or not spotify_client_secret:
            raise HTTPException(503, "spotify_credentials_missing")
        spotify_cipher()
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            state = secrets.token_urlsafe(32)
            verifier = secrets.token_urlsafe(64)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            member_repository.save_oauth_state(conn, digest(state), member["id"], "spotify", verifier, int(time.time()) + 600, int(time.time()))
        from urllib.parse import urlencode
        query = urlencode({"response_type": "code", "client_id": spotify_client_id,
                           "redirect_uri": spotify_callback_url(request),
                           "scope": "user-read-playback-state user-read-recently-played",
                           "state": state, "code_challenge_method": "S256", "code_challenge": challenge})
        return RedirectResponse(spotify_auth_url + "?" + query, status_code=302)

    @router.get("/oauth/spotify/callback")
    def spotify_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        with connect() as conn:
            member = current(conn, request)
            row = member_repository.consume_oauth_state(conn, digest(state), "spotify", int(time.time())) if state else None
            if not member or not row or row["member_id"] != member["id"]:
                raise HTTPException(400, "oauth_state_invalid")
        if error or not code:
            return RedirectResponse("/dashboard?spotify=cancelled", status_code=303)
        try:
            token_res = requests.post(spotify_token_url, data={"grant_type": "authorization_code", "code": code,
                "redirect_uri": spotify_callback_url(request), "client_id": spotify_client_id,
                "code_verifier": row["verifier"]}, timeout=15)
            token_data = token_res.json()
            if not token_res.ok or not token_data.get("refresh_token"):
                return RedirectResponse("/dashboard?spotify=error", status_code=303)
            access_token = token_data["access_token"]
            profile_res = requests.get(spotify_api_base + "/me", headers={"Authorization": "Bearer " + access_token}, timeout=15)
            profile_data = profile_res.json() if profile_res.ok else {}
            refresh_token = token_data["refresh_token"].encode()
            nonce = secrets.token_bytes(12)
            encrypted = nonce + spotify_cipher().encrypt(nonce, refresh_token, f"member:{member['id']}:spotify".encode())
            granted = token_data.get("scope", "user-read-playback-state user-read-recently-played")
            with connect() as conn:
                member_repository.save_member_connection(conn, member["id"], "spotify",
                    str(profile_data.get("display_name") or profile_data.get("id") or "Spotify")[:120], encrypted, granted, int(time.time()))
            return RedirectResponse("/dashboard?spotify=connected", status_code=303)
        except Exception:
            return RedirectResponse("/dashboard?spotify=error", status_code=303)

    @router.delete("/me/connections/{provider}")
    def disconnect_member_provider(provider: str, request: Request):
        same_origin(request)
        if provider not in {"spotify"}:
            raise HTTPException(404, "missing")
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            member_repository.delete_member_connection(conn, member["id"], provider)
        with spotify_lock:
            spotify_access_tokens.pop(member["id"], None)
            spotify_cache.pop(member["id"], None)
        return reply(ok=True)

    @router.get("/{username}/statsfm")
    def member_statsfm_widget(username: str, request: Request):
        rate_limit(request, "member_statsfm_widget", 30, 60)
        with connect() as conn:
            profile = visible_profile(conn, request, username)
        if not profile or (not profile["editable"] and not profile["statsfm_public"]):
            raise HTTPException(404, "missing")
        if not profile["statsfm_user_id"]:
            return reply(connected=False)
        try:
            data = statsfm_service.fetch_widget(profile["statsfm_user_id"])
        except statsfm_service.StatsFmError as exc:
            if str(exc) == "profile_private_or_missing":
                raise HTTPException(404, "missing") from exc
            raise HTTPException(502, "statsfm_unavailable") from exc
        return reply(connected=True, **data)

    @router.get("/{username}/spotify")
    def member_spotify_widget(username: str, request: Request):
        rate_limit(request, "member_spotify_widget", 30, 60)
        with connect() as conn:
            profile = visible_profile(conn, request, username)
            if not profile or (not profile["editable"] and not profile["spotify_public"]):
                raise HTTPException(404, "missing")
            member_row = member_repository.get_member_id_by_username(conn, username)
            if not member_row:
                raise HTTPException(404, "missing")
            member_id = member_row["id"]
            connection = member_repository.get_member_connection(conn, member_id, "spotify")
        if not connection or not spotify_client_id or not spotify_client_secret:
            return reply(connected=False, track=None, recent=[])
        now = time.time()
        with spotify_lock:
            cached = spotify_cache.get(member_id)
            if cached and cached[0] > now:
                return reply(connected=True, **cached[1])
            token_info = spotify_access_tokens.get(member_id)
        try:
            if token_info and token_info[1] > now + 60:
                access_token = token_info[0]
            else:
                encrypted = connection["encrypted_refresh_token"]
                refresh = spotify_cipher().decrypt(encrypted[:12], encrypted[12:], f"member:{member_id}:spotify".encode()).decode()
                token_res = requests.post(spotify_token_url, data={"grant_type": "refresh_token", "refresh_token": refresh},
                    headers={"Authorization": "Basic " + base64.b64encode(f"{spotify_client_id}:{spotify_client_secret}".encode()).decode(),
                             "Content-Type": "application/x-www-form-urlencoded"}, timeout=12)
                token_data = token_res.json() if token_res.content else {}
                if not token_res.ok or not token_data.get("access_token"):
                    return reply(connected=True, track=None, recent=[], error="spotify_reauthorization_required")
                access_token = token_data["access_token"]
                with spotify_lock:
                    spotify_access_tokens[member_id] = (access_token, now + int(token_data.get("expires_in") or 3600))
                if token_data.get("refresh_token"):
                    nonce = secrets.token_bytes(12)
                    encrypted_new = nonce + spotify_cipher().encrypt(nonce, token_data["refresh_token"].encode(), f"member:{member_id}:spotify".encode())
                    with connect() as conn:
                        member_repository.update_member_connection_token(conn, member_id, "spotify", encrypted_new)
            headers = {"Authorization": "Bearer " + access_token, "Accept": "application/json"}
            playback = requests.get(spotify_api_base + "/me/player", headers=headers, timeout=12)
            track = None
            if playback.status_code == 200:
                payload = playback.json()
                item = payload.get("item") if isinstance(payload.get("item"), dict) else None
                if item:
                    track = _member_spotify_track(item, bool(payload.get("is_playing")))
            recent_res = requests.get(spotify_api_base + "/me/player/recently-played?limit=6", headers=headers, timeout=12)
            recent_payload = recent_res.json() if recent_res.ok else {}
            recent = [_member_spotify_track(row.get("track"), False) for row in recent_payload.get("items", [])
                      if isinstance(row, dict) and isinstance(row.get("track"), dict)]
            if not track and recent:
                track = recent.pop(0)
            result = {"track": track, "recent": recent[:5]}
            with spotify_lock:
                spotify_cache[member_id] = (time.time() + 15, result)
            return reply(connected=True, **result)
        except Exception:
            return reply(connected=True, track=None, recent=[], error="spotify_unavailable")

    @router.get("/invites")
    def list_invites_endpoint(request: Request):
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_invites_list", 60, 60)
        with connect() as conn:
            invites = member_repository.list_invites(conn, int(time.time()))
        return reply(invites=invites)

    @router.post("/invites")
    def invite(request: Request):
        same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_invite", 10, 60)
        code = secrets.token_urlsafe(24)
        now = int(time.time())
        with connect() as conn:
            member_repository.add_invite(conn, digest(code), now + INVITE_TTL, now)
        return reply(code=code)

    @router.post("/invites/{invite_id}/revoke")
    def revoke_invite(request: Request, invite_id: str):
        same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_invite_revoke", 30, 60)
        if not re.fullmatch(r"[a-f0-9]{64}", invite_id):
            raise HTTPException(404, "missing_invite")
        with connect() as conn:
            revoked = member_repository.revoke_invite(conn, bytes.fromhex(invite_id), int(time.time()))
        if not revoked:
            raise HTTPException(409, "invite_not_active")
        return reply(ok=True)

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
                member_repository.begin_immediate(conn)
                if not member_repository.consume_invite(conn, code, now):
                    raise HTTPException(400, "invalid_invite")
                created = member_repository.insert_member(conn, username, salt, hashed)
                if not created.rowcount:
                    raise HTTPException(409, "name_taken")
                member_id = created.lastrowid
            else:
                row = member_repository.get_credentials(conn, username)
                hashed = password_hash(password, row["salt"] if row else bytes(16))
                if not row or not hmac.compare_digest(hashed, row["password_hash"]):
                    raise HTTPException(401, "bad_login")
                if row["suspended"]:
                    raise HTTPException(403, "account_suspended")
                member_id = row["id"]
                member_repository.begin_immediate(conn)
            token = secrets.token_urlsafe(32)
            member_repository.replace_session(
                conn, now, session_id(request), digest(token), member_id, now + SESSION_TTL
            )
            conn.commit()
        response = reply(username=username)
        response.headers["Set-Cookie"] = cookie_header(request, COOKIE, token, SESSION_TTL)
        return response

    @router.post("/logout")
    def logout(request: Request):
        same_origin(request)
        with connect() as conn:
            member_repository.delete_session(conn, session_id(request))
        response = reply(ok=True)
        response.headers["Set-Cookie"] = cookie_header(request, COOKIE, "", 0)
        return response

    @router.get("/me")
    def me(request: Request):
        with connect() as conn:
            row = current(conn, request)
            if row:
                appearance = json.loads(member_repository.appearance(conn, row["username"]))
                details = profile_details(conn, request, row, appearance)
        if not row:
            return reply(member=None)
        member = dict(row)
        member["preview"] = details
        member["social_links"] = json.loads(member.get("social_links") or "[]")
        member["public_sections"] = profile_saved_sections({"public_sections": member.get("public_sections"), "section_order": member.get("section_order")})
        member["section_order"] = profile_section_order(member)
        member["layout"] = saved_layout(row)
        member["appearance"] = appearance
        return reply(member=member)

    @router.put("/me/appearance")
    def update_appearance(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_appearance", 12, 60)
        with connect() as conn:
            if not current(conn, request):
                raise HTTPException(401, "signed_out")
        patch = appearance_patch(body)
        with connect() as conn:
            row = current(conn, request)
            if not row:
                raise HTTPException(401, "signed_out")
            member_repository.save_appearance(conn, row["id"], json.dumps(patch))
            appearance = json.loads(member_repository.appearance(conn, row["username"]))
        return reply(appearance=appearance)

    @router.put("/me")
    def edit(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_edit", 30, 60)
        name = field(body, "display_name", 60).strip()
        bio = field(body, "bio", 500).strip()
        friends_only = body.get("friends_only")
        if "friends_only" in body and not isinstance(friends_only, bool):
            raise HTTPException(422, "invalid_fields")
        raw_links = body.get("social_links", [])
        spotify_public = body.get("spotify_public", False)
        statsfm_public = body.get("statsfm_public", False)
        layout = json.dumps(normalize_layout(body["layout"])) if "layout" in body else None
        raw_sections = body.get("public_sections", list(SECTION_ORDER_DEFAULT))
        public_sections = _normalize_public_sections(raw_sections)
        section_order = _normalize_section_order(body.get("section_order", list(SECTION_ORDER_DEFAULT)))
        statsfm_user_id = _normalize_statsfm_user(body.get("statsfm_user_id", ""))
        if not name or not isinstance(body.get("public"), bool) or not isinstance(spotify_public, bool) or not isinstance(statsfm_public, bool) or (statsfm_public and not statsfm_user_id) or not isinstance(raw_links, list) or len(raw_links) > 9:
            raise HTTPException(422, "invalid_fields")
        links = []
        for link in raw_links:
            if not isinstance(link, dict) or set(link) - {"service", "url", "label", "mode", "hidden"}:
                raise HTTPException(422, "invalid_fields")
            service = link.get("service")
            url = link.get("url")
            if not isinstance(service, str) or service not in {"Website", "Discord", "YouTube", "GitHub", "X", "TikTok", "Instagram", "Steam", "Pinterest", "Telegram", "Bluesky", "Kick", "Spotify", "Apple Music", "SoundCloud", "stats.fm", "Last.fm"}:
                raise HTTPException(422, "invalid_fields")
            label = link.get("label", "")
            if (not isinstance(label, str) or len(label) > 48 or link.get("mode", "compact") not in ("compact", "card")
                    or not isinstance(link.get("hidden", False), bool) or not isinstance(url, str)
                    or len(url) > 500 or re.search(r"[\s\\]", url)):
                raise HTTPException(422, "invalid_fields")
            try:
                parsed = urlparse(url)
                if parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc or parsed.port == 0:
                    raise ValueError()
            except ValueError as exc:
                raise HTTPException(422, "invalid_fields") from exc
            links.append(link)
        links_json = json.dumps(links, ensure_ascii=False, separators=(",", ":"))
        with connect() as conn:
            row = current(conn, request)
            if not row:
                raise HTTPException(401, "signed_out")
            member_repository.edit_member(conn, row["id"], name, bio, body["public"], links_json, spotify_public, statsfm_user_id, statsfm_public, json.dumps(public_sections, separators=(",", ":")), json.dumps(section_order, separators=(",", ":")), layout, friends_only)
        return reply(ok=True)

    @router.post("/me/password")
    def change_password(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_password_change", 5, 60)
        current_password = field(body, "current_password", 256)
        new_password = field(body, "new_password", 256)
        if len(new_password) < 12:
            raise HTTPException(422, "invalid_fields")
        now = int(time.time())
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            member_repository.begin_immediate(conn)
            credentials = member_repository.get_credentials_by_id(conn, member["id"])
            if not credentials or not hmac.compare_digest(
                password_hash(current_password, credentials["salt"]), credentials["password_hash"]
            ):
                raise HTTPException(401, "bad_login")
            salt = secrets.token_bytes(16)
            hashed = password_hash(new_password, salt)
            token = secrets.token_urlsafe(32)
            member_repository.change_password(conn, member["id"], salt, hashed)
            member_repository.replace_session(
                conn, now, session_id(request), digest(token), member["id"], now + SESSION_TTL
            )
            conn.commit()
        response = reply(ok=True)
        response.headers["Set-Cookie"] = cookie_header(request, COOKIE, token, SESSION_TTL)
        return response

    @router.post("/me/sessions/revoke-others")
    def revoke_other_sessions(request: Request):
        same_origin(request)
        rate_limit(request, "member_sessions_revoke", 10, 60)
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            count = member_repository.revoke_other_sessions(conn, member["id"], session_id(request))
        return reply(ok=True, revoked=count)

    @router.get("/me/community")
    def community(request: Request):
        with connect() as conn:
            actor = current(conn, request)
            if not actor:
                raise HTTPException(401, "signed_out")
            return reply(**community_data(conn, actor))

    @router.put("/me/badges")
    def select_badges(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_badges", 30, 60)
        badges = body.get("badges")
        if not isinstance(badges, list) or len(badges) > 3 or not all(isinstance(x, str) for x in badges):
            raise HTTPException(422, "invalid_fields")
        with connect() as conn:
            actor = current(conn, request)
            if not actor:
                raise HTTPException(401, "signed_out")
            available = community_data(conn, actor)["earned"]
            if len(set(badges)) != len(badges) or not set(badges) <= set(available):
                raise HTTPException(422, "invalid_fields")
            member_repository.set_badges(conn, actor["id"], json.dumps(badges))
        return reply(ok=True)

    @router.post("/me/contacts/{username}")
    def update_contact(username: str, request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_contacts", 40, 60)
        with connect() as conn:
            actor = current(conn, request)
            if not actor:
                raise HTTPException(401, "signed_out")
            action = body.get("action")
            if not isinstance(action, str) or not member_repository.change_contact(conn, actor["id"], username.lower(), action):
                raise HTTPException(409, "contact_unavailable")
            return reply(**community_data(conn, actor))

    @router.post("/profile/{username}/view")
    def count_view(username: str, request: Request):
        same_origin(request)
        rate_limit(request, "member_profile_view", 60, 60)
        with connect() as conn:
            target = visible_profile(conn, request, username)
            if not target:
                raise HTTPException(404, "missing")
            if not target["editable"] and request.query_params.get("view") != "guest":
                member_repository.record_view(conn, target["id"], int(time.time()) // 86400)
        return reply(ok=True)

    @router.get("/me/export")
    def export_member_data(request: Request):
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            social = community_data(conn, member)
            collection_key = member_repository.collection_key_for_member(conn, member["id"])
            appearance = json.loads(member_repository.appearance(conn, member["username"]))
        if not collection_key:
            raise HTTPException(404, "missing")
        owner = "member:" + collection_key
        export = {
            "schema_version": 1,
            "community": social,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "profile": {
                "layout": saved_layout(member),
                "appearance": appearance,
                "username": member["username"],
                "display_name": member["display_name"],
                "bio": member["bio"],
                "public": bool(member["public"]),
                "friends_only": bool(member["friends_only"]),
                "public_sections": profile_saved_sections({"public_sections": member["public_sections"], "section_order": member["section_order"]}),
                "section_order": profile_section_order(member),
                "social_links": json.loads(member["social_links"] or "[]"),
                "spotify_public": bool(member["spotify_public"]),
                "statsfm_user_id": member["statsfm_user_id"],
                "statsfm_public": bool(member["statsfm_public"]),
            },
            "collections": {
                name: collections.read_list(name, use_cache=False, owner=owner)
                for name in LIST_SPECS
            },
        }
        response = reply(export=export)
        response.headers["Content-Disposition"] = f'attachment; filename="krafen-{member["username"]}-export.json"'
        return response

    @router.delete("/me")
    def delete_member_account(request: Request, body: dict):
        same_origin(request)
        rate_limit(request, "member_delete", 3, 60)
        password = field(body, "password", 256)
        with connect() as conn:
            member = current(conn, request)
            if not member:
                raise HTTPException(401, "signed_out")
            member_repository.begin_immediate(conn)
            credentials = member_repository.get_credentials_by_id(conn, member["id"])
            if not credentials or not hmac.compare_digest(
                password_hash(password, credentials["salt"]), credentials["password_hash"]
            ):
                raise HTTPException(401, "bad_login")
            collection_key = member_repository.collection_key_for_member(conn, member["id"])
            if not collection_key:
                raise HTTPException(404, "missing")
            member_repository.set_suspended(conn, member["username"], True)
            conn.commit()
        collections.delete_owner("member:" + collection_key)
        with connect() as conn:
            member_repository.begin_immediate(conn)
            member_repository.delete_member(conn, member["id"])
            conn.commit()
        with spotify_lock:
            spotify_access_tokens.pop(member["id"], None)
            spotify_cache.pop(member["id"], None)
        response = reply(ok=True, deleted=True)
        response.headers["Set-Cookie"] = cookie_header(request, COOKIE, "", 0)
        return response

    @router.get("/admin/metrics")
    def admin_metrics(request: Request):
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_admin_metrics", 30, 60)
        with connect() as conn:
            counts = member_repository.member_counts(conn)
        data_dir = data_dir_provider() if callable(data_dir_provider) else data_dir_provider
        databases = {}
        disk_free = None
        if data_dir is not None:
            data_dir = Path(data_dir)
            for name in ("auth.db", "krafen.db"):
                databases[name] = sum(
                    path.stat().st_size for path in (data_dir / name, data_dir / (name + "-wal"), data_dir / (name + "-shm"))
                    if path.is_file()
                )
            try:
                disk_free = shutil.disk_usage(data_dir).free
            except OSError:
                pass
        return reply(metrics=member_metrics.snapshot(), members=counts,
                     databases_bytes=databases, disk_free_bytes=disk_free)

    @router.get("/admin/members")
    def admin_members(request: Request):
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_admin_list", 30, 60)
        with connect() as conn:
            rows = member_repository.list_members(conn)
        return reply(members=rows)

    @router.post("/admin/{username}/reset-password")
    def admin_reset_password(username: str, request: Request):
        same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_admin_reset", 10, 60)
        if not HANDLE.fullmatch(username.lower()):
            raise HTTPException(404, "missing")
        temporary_password = secrets.token_urlsafe(18)
        salt = secrets.token_bytes(16)
        hashed = password_hash(temporary_password, salt)
        with connect() as conn:
            member_repository.begin_immediate(conn)
            member_id = member_repository.reset_password(conn, username, salt, hashed)
            if member_id is None:
                raise HTTPException(404, "missing")
            conn.commit()
        return reply(ok=True, username=username.lower(), temporary_password=temporary_password)

    @router.post("/admin/{username}/suspend")
    def admin_suspend(username: str, request: Request):
        return set_member_suspended(username, request, True)

    @router.post("/admin/{username}/resume")
    def admin_resume(username: str, request: Request):
        return set_member_suspended(username, request, False)

    def set_member_suspended(username: str, request: Request, suspended: bool):
        same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "member_admin_status", 30, 60)
        if not HANDLE.fullmatch(username.lower()):
            raise HTTPException(404, "missing")
        with connect() as conn:
            member_repository.begin_immediate(conn)
            changed = member_repository.set_suspended(conn, username, suspended)
            if changed:
                conn.commit()
        if not changed:
            raise HTTPException(404, "missing")
        return reply(ok=True, suspended=suspended)

    @router.get("/profile/{username}")
    def profile(username: str, request: Request):
        with connect() as conn:
            row = visible_profile(conn, request, username)
            if row:
                appearance = json.loads(member_repository.appearance(conn, row["username"]))
                viewer = current(conn, request) if request.query_params.get("view") != "guest" else None
                relation = None
                if viewer and not row["editable"]:
                    relation = member_repository.relationship(conn, viewer["id"], row["id"])
                details = profile_details(conn, request, row, appearance)
        if not row:
            raise HTTPException(404, "missing")
        layout = saved_layout(row)
        hidden = set(layout["hidden"])
        for provider in ("statsfm", "spotify"):
            if not row[provider + "_public"]:
                hidden.add(provider)
        return reply(member={
            "appearance": appearance, "username": row["username"], "display_name": row["display_name"],
            **({"home": layout["home"]} if layout.get("home", {}).get("enabled") else {}),
            "widgets": {key: item for key, item in layout.get("widgets", {}).items() if key not in hidden},
            "relationship": relation, **details,
            "block_order": [key for key in layout["order"] if key not in hidden],
            "bio": "" if "bio" in hidden else row["bio"],
            "social_links": [] if "links" in hidden else [link for link in json.loads(row["social_links"] or "[]") if not link.get("hidden")],
            "spotify_public": bool(row["spotify_public"]), "statsfm_public": bool(row["statsfm_public"]),
            "visible_sections": profile_visible_sections(row),
        })

    @router.get("/{username}/collections/{name}")
    def read_collection(username: str, name: str, request: Request):
        if name not in LIST_SPECS:
            raise HTTPException(404, "missing")
        with connect() as conn:
            profile = visible_profile(conn, request, username)
            if not profile or not profile_can_view_section(profile, name):
                raise HTTPException(404, "missing")
        started = time.perf_counter()
        try:
            state = collections.read_list(name, owner="member:" + profile["collection_key"])
        except Exception as exc:
            member_metrics.record("read", (time.perf_counter() - started) * 1000, outcome="error", error=exc)
            raise
        member_metrics.record("read", (time.perf_counter() - started) * 1000)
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
        started = time.perf_counter()
        try:
            ok, state = collections.update_list_atomic(name, revision, cleaned, owner="member:" + key)
        except Exception as exc:
            member_metrics.record("write", (time.perf_counter() - started) * 1000, outcome="error", error=exc)
            raise
        member_metrics.record("write", (time.perf_counter() - started) * 1000,
                              outcome="ok" if ok else "conflict")
        if not ok:
            return JSONResponse({"error": "revision_conflict", **state}, status_code=409,
                                headers={"Cache-Control": "no-store"})
        return reply(ok=True, **state)

    return router
