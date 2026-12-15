"""End-to-end coverage for invite signup and isolated member collections (roadmap stage 1)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.backup_member_pair import create_snapshot
from tools.restore_member_pair import restore_snapshot

ROOT = Path(__file__).resolve().parent.parent


class MemberEndToEndTests(unittest.TestCase):
    def test_two_members_keep_independent_private_collections(self) -> None:
        """The same title may have different member-owned state in every collection."""
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.update({
                "DATA_DIR": str(Path(tmp) / "data"),
                "RECORD_DIR": str(Path(tmp) / "vods"),
                "ENV_SYNC": "0",
                "AUTO_UPDATE": "0",
                "KRAFEN_AUTO_UPDATE": "0",
                "TWITCH_PUSH_POLL": "0",
                "GDRIVE_FOLDER_ID": "",
                "IPINFO_TOKEN": "",
                "TELEGRAM_BOT_TOKEN": "",
                "OG_FETCH_REMOTE": "0",
                "ADMIN_PASSWORD": "stage-one-admin-pass",
                "SPOTIFY_CLIENT_ID": "",
                "SPOTIFY_CLIENT_SECRET": "",
                "MEMBER_TOKEN_ENCRYPTION_KEY": "",
            })
            script = r'''import json
from fastapi.testclient import TestClient
import server

server.init_storage(force=True)
origin = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}
owner = TestClient(server.app, base_url="https://krafen.me")
a = TestClient(server.app, base_url="https://krafen.me")
b = TestClient(server.app, base_url="https://krafen.me")
a_other = TestClient(server.app, base_url="https://krafen.me")
gamma = TestClient(server.app, base_url="https://krafen.me")
try:
    dashboard = a.get("/dashboard")
    assert dashboard.status_code == 200 and "id=\"auth\"" in dashboard.text
    for route in ("krafen", "danonsha", "api", "dashboard", "account", "kino", "admin", "watchlist",
                  "gamelist", "wishlist", "setup", "telegram", "donate", "recap", "wrapped"):
        assert route in server._MEMBER_RESERVED, route
    for route in server._STATIC_PAGE_REDIRECTS:
        assert route.strip("/").lower() in server._MEMBER_RESERVED
    legacy_account = b.get("/account", follow_redirects=False)
    assert legacy_account.status_code == 301 and legacy_account.headers["location"] == "/dashboard"
    assert owner.post("/api/admin", headers=origin,
        json={"login": "krafen", "password": "stage-one-admin-pass"}).status_code == 200
    codes = [owner.post("/api/members/invites", headers=origin).json()["code"] for _ in range(5)]
    assert a.get("/api/members/invites").status_code == 401
    for client, username, code in ((a, "alpha_friend", codes[0]), (b, "beta_friend", codes[1])):
        response = client.post("/api/members/register", headers=origin,
            json={"username": username, "password": "member-password-123", "code": code})
        assert response.status_code == 200, response.text
    assert a.get("/api/members/me/connections").json()["connections"] == []
    assert a.get("/api/members/oauth/spotify").status_code == 503  # no provider secrets / encryption key in test env
    assert a.get("/api/members/oauth/spotify/callback?state=bogus&code=bogus").status_code == 400
    # A consumed invitation cannot be used again, and accounts default to private.
    reuse = owner.post("/api/members/register", headers=origin,
        json={"username": "third_friend", "password": "member-password-123", "code": codes[0]})
    assert reuse.status_code == 400, reuse.text
    # A username collision must not burn an otherwise valid invite.
    collision = owner.post("/api/members/register", headers=origin,
        json={"username": "alpha_friend", "password": "member-password-123", "code": codes[2]})
    assert collision.status_code == 409, collision.text
    retry = owner.post("/api/members/register", headers=origin,
        json={"username": "gamma_friend", "password": "member-password-123", "code": codes[2]})
    assert retry.status_code == 200, retry.text
    reserved = owner.post("/api/members/register", headers=origin,
        json={"username": "api", "password": "member-password-123", "code": codes[3]})
    assert reserved.status_code == 409, reserved.text
    # Simulate expiration without waiting 48 hours.
    import hashlib
    with server.auth_db_connect() as conn:
        conn.execute("UPDATE member_invites SET expires=0 WHERE digest=?",
                     (hashlib.sha256(codes[3].encode()).digest(),))
    expired = owner.post("/api/members/register", headers=origin,
        json={"username": "expired_friend", "password": "member-password-123", "code": codes[3]})
    assert expired.status_code == 400, expired.text
    # Owner can inspect statuses and revoke an unused invitation; plaintext is never listed.
    invite_list = owner.get("/api/members/invites")
    assert invite_list.status_code == 200
    listed = invite_list.json()["invites"]
    assert {item["status"] for item in listed} >= {"used", "expired", "active"}
    assert all("code" not in item for item in listed)
    active = next(item for item in listed if item["status"] == "active")
    revoked = owner.post(f"/api/members/invites/{active['id']}/revoke", headers=origin)
    assert revoked.status_code == 200, revoked.text
    refreshed = owner.get("/api/members/invites").json()["invites"]
    assert next(item for item in refreshed if item["id"] == active["id"])["status"] == "revoked"
    revoked_signup = owner.post("/api/members/register", headers=origin,
        json={"username": "revoked_friend", "password": "member-password-123", "code": codes[4]})
    assert revoked_signup.status_code == 400
    assert a.get("/api/members/profile/beta_friend").status_code == 404
    assert owner.get("/api/members/profile/alpha_friend").status_code == 404
    assert a.post("/api/members/logout", headers=origin).status_code == 200
    assert a.get("/api/members/me").json()["member"] is None
    assert a.post("/api/members/login", headers=origin,
        json={"username": "alpha_friend", "password": "member-password-123"}).status_code == 200

    style_url = "/api/members/me/appearance"
    assert a_other.put(style_url, headers=origin, json={"accent": "#ffffff"}).status_code == 401
    for invalid in ({"accent": "blue"}, {"avatar": "data:image/jpeg;base64,AAAA"}, {"unknown": 1}):
        assert a.put(style_url, headers=origin, json=invalid).status_code == 422
    assert a.put(style_url, headers=origin, json={"accent": "#ffbb33"}).status_code == 200
    assert a.get("/api/members/me/export").json()["export"]["profile"]["appearance"]["accent"] == "#ffbb33"
    assert b.get("/api/members/me").json()["member"]["appearance"] == {}
    assert b.get("/api/members/profile/alpha_friend").status_code == 404
    assert a.put(style_url, headers=origin, json={"accent": None}).json()["appearance"] == {}

    collections = ("watchlist", "gamelist", "wishlist", "setup")
    for name in collections:
        # Deliberately identical IDs but different user-specific status and rating.
        if name == "setup":
            first = {"id": "shared-title", "group": "pc", "category": "CPU", "name": "Shared title"}
            second = {"id": "shared-title", "group": "pc", "category": "CPU", "name": "Other title"}
        elif name == "gamelist":
            first = {"id": "shared-title", "title": "Shared title", "status": "completed", "rating": 9}
            second = {"id": "shared-title", "title": "Shared title", "status": "playing", "rating": 3}
        elif name == "wishlist":
            first = {"id": "shared-title", "title": "Shared title", "category": "hardware", "status": "bought"}
            second = {"id": "shared-title", "title": "Shared title", "category": "hardware", "status": "want"}
        else:
            first = {"id": "shared-title", "title": "Shared title", "type": "movie", "status": "watched", "rating": 9}
            second = {"id": "shared-title", "title": "Shared title", "type": "movie", "status": "planned", "rating": 3}
        for client, username, item in ((a, "alpha_friend", first), (b, "beta_friend", second)):
            response = client.put(f"/api/members/{username}/collections/{name}", headers=origin,
                                  json={"revision": 0, "items": [item]})
            assert response.status_code == 200, (name, response.text)
        assert a.put(f"/api/members/beta_friend/collections/{name}", headers=origin,
                     json={"revision": 1, "items": []}).status_code == 401

    # Check guest, other member and owner for each state, including re-closing.
    for published in (False, True, False):
        updated = a.put("/api/members/me", headers=origin,
                        json={"display_name": "Alpha", "public": published})
        assert updated.status_code == 200
        for name in collections:
            url = f"/api/members/alpha_friend/collections/{name}"
            assert a.get(url).status_code == 200
            assert a.get(url + "?view=guest").status_code == (200 if published else 404)
            for visitor in (b, a_other):
                expected = 200 if published else 404
                assert visitor.get(url).status_code == expected
                assert visitor.get(f"/alpha_friend/{name}").status_code == expected
                assert visitor.put(url, headers=origin, json={"revision": 1, "items": []}).status_code == 401

    # Public profiles are read-only to other sessions, and become inaccessible again when closed.
    a.put("/api/members/me", headers=origin,
          json={"display_name": "Alpha Friend", "bio": "", "public": True,
                "social_links": [{"service": "YouTube", "url": "https://youtube.com/@alpha"}],
                "statsfm_user_id": "https://stats.fm/user/alpha_stats", "statsfm_public": True,
                "public_sections": ["watchlist", "gamelist", "wishlist", "setup"],
                "section_order": ["setup", "wishlist", "gamelist", "watchlist"]})
    public_profile = b.get("/api/members/profile/alpha_friend")
    assert public_profile.status_code == 200
    assert public_profile.json()["member"]["social_links"] == [{"service": "YouTube", "url": "https://youtube.com/@alpha"}]
    assert public_profile.json()["member"]["statsfm_public"] is True
    for suffix in ("", "/watchlist"):
        redirect = a.get("/Alpha_Friend" + suffix + "/?view=guest", follow_redirects=False)
        assert redirect.status_code == 302 and redirect.headers["location"] == "/alpha_friend" + suffix + "?view=guest"
        assert "no-store" in redirect.headers["cache-control"]
    assert 'data-edit="false"' in a.get("/Alpha_Friend/watchlist/?view=guest").text
    assert public_profile.json()["member"]["visible_sections"] == ["setup", "wishlist", "gamelist", "watchlist"]
    assert a.put("/api/members/me", headers=origin,
                 json={"display_name": "Alpha Friend", "bio": "", "public": True,
                       "statsfm_user_id": "https://evil.example/user/alpha", "statsfm_public": True}).status_code == 422
    assert a.put("/api/members/me", headers=origin,
                 json={"display_name": "Alpha Friend", "bio": "", "public": True,
                       "section_order": ["setup", "setup", "gamelist", "watchlist"]}).status_code == 422
    assert a.put("/api/members/me", headers=origin,
                 json={"display_name": "Alpha Friend", "bio": "", "public": True,
                       "social_links": [{"service": "YouTube", "url": "javascript:alert(1)"}]}).status_code == 422
    nine_links = [{"service": "YouTube", "url": f"https://youtube.com/@alpha{i}"} for i in range(9)]
    assert a.put("/api/members/me", headers=origin,
                 json={"display_name": "Alpha Friend", "bio": "", "public": True,
                       "social_links": nine_links, "public_sections": ["watchlist"]}).status_code == 200
    assert a.put("/api/members/me", headers=origin,
                 json={"display_name": "Alpha Friend", "bio": "", "public": True,
                       "social_links": nine_links + [nine_links[0]], "public_sections": ["watchlist"]}).status_code == 422
    order = ["links", "bio", "collections", "spotify", "statsfm"]
    layout = {"order": order, "hidden": ["collections", "links", "bio"]}
    settings = {"display_name": "Alpha", "public": True, "bio": "private bio",
                "social_links": nine_links, "public_sections": ["watchlist"], "layout": layout}
    for invalid_home in [{"enabled": 1}, {"enabled": True, "birthday": "02-30"},
                         {"enabled": True, "unknown": "x"}, {"enabled": True, "friend": "../x"},
                         {"enabled": True, "discord": "bad code"}, {"enabled": True, "url0": "https://example.org"},
                         {"enabled": True, "wrapped": "javascript:alert(1)"}, {"enabled": True, "twitch": "x?y"}]:
        payload = dict(settings, layout=dict(layout, home=invalid_home))
        assert a.put("/api/members/me", headers=origin, json=payload).status_code == 422
    for invalid in ({"order": ["bio"] * 5, "hidden": []}, {"order": order, "hidden": ["spotify"]}):
        assert a.put("/api/members/me", headers=origin, json=dict(settings, layout=invalid)).status_code == 422
    assert a.put("/api/members/me", headers=origin, json=settings).status_code == 200
    assert a.get("/api/members/me/export").json()["export"]["profile"]["layout"] == layout
    assert a.get("/alpha_friend/watchlist").status_code == 200
    for visitor in (b, a_other):
        data = visitor.get("/api/members/profile/alpha_friend").json()["member"]
        assert not any(data[k] for k in ("block_order", "bio", "social_links", "visible_sections"))
        for path in ("/alpha_friend/watchlist", "/api/members/alpha_friend/collections/watchlist",
                     "/api/members/alpha_friend/spotify", "/api/members/alpha_friend/statsfm"):
            assert visitor.get(path).status_code == 404
    layout["hidden"] = []
    assert a.put("/api/members/me", headers=origin, json=settings).status_code == 200
    data = b.get("/api/members/profile/alpha_friend").json()["member"]
    assert data["block_order"] == order[:3] and data["bio"] == "private bio"
    widgets = {"tags": ["Cinema", "Music"], "status": "private text", "clock": 0}
    custom = {"order": order + list(widgets), "hidden": ["status"], "widgets": widgets}
    card = {"service": "Website", "label": "Portfolio", "mode": "card", "url": "https://example.org"}
    private = dict(card, hidden=True, url="https://example.org/secret")
    for invalid in ({"tags": ["x", "X"]}, {"clock": True}, {"countdown": {"title": "a", "date": "invalid"}}):
        bad = {"order": order + list(invalid), "hidden": [], "widgets": invalid}
        assert a.put("/api/members/me", headers=origin, json=dict(settings, layout=bad)).status_code == 422
    assert a.put("/api/members/me", headers=origin, json=dict(settings, layout=custom, social_links=[card, private])).status_code == 200
    public = b.get("/api/members/profile/alpha_friend").json()["member"]
    assert public["widgets"] == {"tags": ["Cinema", "Music"], "clock": 0}
    assert "status" not in public["block_order"] and public["social_links"] == [card]
    assert a.get("/api/members/me").json()["member"]["layout"] == custom
    def contact(client, user, action, expected=200):
        result = client.post("/api/members/me/contacts/" + user, headers=origin, json={"action": action})
        assert result.status_code == expected, result.text
        return result.json()

    root = "/api/members/profile/alpha_friend"
    for visitor in (a, a_other, b):
        assert visitor.post(root + "/view", headers=origin).status_code == 200
    assert sum(a.get("/api/members/me/community").json()["views"]) == 2
    assert a_other.get("/api/members/me/community").status_code == 401
    assert a.put("/api/members/me/badges", headers=origin, json={"badges":["friend"]}).status_code == 422
    contact(b, "beta_friend", "request", 409)
    contact(b, "alpha_friend", "request")
    contact(b, "alpha_friend", "accept", 409)
    contact(a, "beta_friend", "accept")
    assert a.put("/api/members/me/badges", headers=origin, json={"badges":["friend"]}).status_code == 200
    assert a_other.get(root).json()["member"]["badges"] == ["friend"]
    assert b.put("/api/members/me", headers=origin, json={"display_name":"Beta","public":True}).status_code == 200
    contact(a, "beta_friend", "pair")
    assert not a_other.get(root).json()["member"]["partner"]
    contact(b, "alpha_friend", "pair")
    assert a_other.get(root).json()["member"]["partner"] == "beta_friend"
    contact(a, "beta_friend", "unpair")
    assert not a_other.get(root).json()["member"]["partner"]
    assert a.put("/api/members/me", headers=origin, json=dict(settings, friends_only=True)).status_code == 200
    for url in (root, "/alpha_friend", "/alpha_friend/watchlist", "/api/members/alpha_friend/collections/watchlist"):
        assert a_other.get(url).status_code == 404
        assert b.get(url).status_code == 200
    contact(a, "beta_friend", "remove")
    assert b.get(root).status_code == 404
    assert a.put("/api/members/me", headers=origin, json=dict(settings, friends_only=False)).status_code == 200
    contact(a, "beta_friend", "block")
    assert b.get(root + "?view=guest").status_code == 404
    contact(b, "alpha_friend", "request", 409)
    contact(a, "beta_friend", "unblock")
    assert b.get(root).json()["member"]["badges"] == []
    assert b.put("/api/members/me", headers=origin, json={"display_name":"Beta","public":False}).status_code == 200
    public_page = b.get("/alpha_friend/watchlist")
    assert public_page.status_code == 200, public_page.text[:200]
    assert 'data-member="alpha_friend"' in public_page.text
    assert 'data-edit="false"' in public_page.text
    assert b.get("/alpha_friend/gamelist").status_code == 404
    assert b.get("/api/members/alpha_friend/collections/gamelist").status_code == 404
    assert b.put("/api/members/alpha_friend/collections/watchlist", headers=origin,
                json={"revision": 1, "items": []}).status_code == 401
    a.put("/api/members/me", headers=origin,
          json={"display_name": "Alpha Friend", "bio": "", "public": False})
    assert b.get("/api/members/profile/alpha_friend").status_code == 404
    assert b.get("/alpha_friend/watchlist").status_code == 404
    # A third session cannot view either private profile; owners can read their own state.
    assert a.get("/api/members/beta_friend/collections/watchlist").status_code == 404
    assert b.get("/api/members/alpha_friend/collections/watchlist").status_code == 404
    for client, username, expected_first in ((a, "alpha_friend", True), (b, "beta_friend", False)):
        for name in collections:
            state = client.get(f"/api/members/{username}/collections/{name}")
            assert state.status_code == 200, (name, state.text)
            item = state.json()["items"][0]
            if name == "setup":
                assert item["name"] == ("Shared title" if expected_first else "Other title"), item
            elif name == "gamelist":
                assert item["status"] == ("completed" if expected_first else "playing"), item
            elif name == "wishlist":
                assert item["status"] == ("bought" if expected_first else "want"), item
            else:
                assert item["status"] == ("watched" if expected_first else "planned"), item

    metrics_response = owner.get("/api/members/admin/metrics")
    assert metrics_response.status_code == 200, metrics_response.text
    metrics = metrics_response.json()
    assert metrics["members"]["active"] >= 3
    assert metrics["databases_bytes"]["auth.db"] > 0
    assert metrics["disk_free_bytes"] is not None
    assert metrics["metrics"]["write"]["total"] >= 8
    assert a.get("/api/members/admin/metrics").status_code == 401

    # Members can rotate their password and revoke other active sessions.
    server._rate_limiter.clear()
    assert a_other.post("/api/members/login", headers=origin,
        json={"username": "alpha_friend", "password": "member-password-123"}).status_code == 200
    revoke_others = a.post("/api/members/me/sessions/revoke-others", headers=origin)
    assert revoke_others.status_code == 200 and revoke_others.json()["revoked"] >= 1
    assert a_other.get("/api/members/me").json()["member"] is None
    bad_change = a.post("/api/members/me/password", headers=origin,
        json={"current_password": "wrong-password", "new_password": "member-new-password-123"})
    assert bad_change.status_code == 401
    changed_password = a.post("/api/members/me/password", headers=origin,
        json={"current_password": "member-password-123", "new_password": "member-new-password-123"})
    assert changed_password.status_code == 200, changed_password.text
    assert a.get("/api/members/me").json()["member"]["username"] == "alpha_friend"
    # Owner recovery resets beta's password and revokes sessions; suspension blocks login and reads.
    server._rate_limiter.clear()
    reset = owner.post("/api/members/admin/beta_friend/reset-password", headers=origin)
    assert reset.status_code == 200, reset.text
    beta_password = reset.json()["temporary_password"]
    after_reset_me = b.get("/api/members/me")
    assert after_reset_me.json()["member"] is None, after_reset_me.json()
    old_beta_login = b.post("/api/members/login", headers=origin,
        json={"username": "beta_friend", "password": "member-password-123"})
    assert old_beta_login.status_code == 401, old_beta_login.text
    assert b.post("/api/members/login", headers=origin,
        json={"username": "beta_friend", "password": beta_password}).status_code == 200
    suspended = owner.post("/api/members/admin/beta_friend/suspend", headers=origin)
    assert suspended.status_code == 200
    assert b.get("/api/members/me").json()["member"] is None
    assert b.post("/api/members/login", headers=origin,
        json={"username": "beta_friend", "password": beta_password}).status_code == 403
    assert owner.post("/api/members/admin/beta_friend/resume", headers=origin).status_code == 200
    assert b.post("/api/members/login", headers=origin,
        json={"username": "beta_friend", "password": beta_password}).status_code == 200

    # Export is self-only and account deletion removes all owned rows and sessions.
    server._rate_limiter.clear()
    assert gamma.post("/api/members/login", headers=origin,
        json={"username": "gamma_friend", "password": "member-password-123"}).status_code == 200
    gamma_list = gamma.put("/api/members/gamma_friend/collections/wishlist", headers=origin,
        json={"revision": 0, "items": [{"id": "gamma-only", "title": "Gamma item", "category": "other", "status": "want"}]})
    assert gamma_list.status_code == 200, gamma_list.text
    export = gamma.get("/api/members/me/export")
    assert export.status_code == 200 and "attachment" in export.headers.get("content-disposition", "")
    exported = export.json()["export"]
    assert set(exported["collections"]) == set(collections)
    assert exported["collections"]["wishlist"]["items"][0]["id"] == "gamma-only"
    assert a.get("/api/members/me/export").status_code == 200
    bad_delete = gamma.request("DELETE", "/api/members/me", headers=origin, json={"password": "wrong-password"})
    assert bad_delete.status_code == 401
    delete = gamma.request("DELETE", "/api/members/me", headers=origin, json={"password": "member-password-123"})
    assert delete.status_code == 200 and delete.json()["deleted"]
    assert gamma.get("/api/members/me").json()["member"] is None
    assert gamma.get("/api/members/gamma_friend/collections/wishlist").status_code == 404
    assert a.get("/api/members/alpha_friend/collections/watchlist").json()["items"][0]["status"] == "watched"
    assert b.get("/api/members/beta_friend/collections/watchlist").json()["items"][0]["status"] == "planned"

    # One owner can edit and remove the shared ID without changing the other account.
    alpha_watch = "/api/members/alpha_friend/collections/watchlist"
    changed = a.put(alpha_watch, headers=origin, json={"revision": 1, "items": [
        {"id": "shared-title", "title": "Shared title", "type": "movie", "status": "dropped", "rating": 2}
    ]})
    assert changed.status_code == 200, changed.text
    assert b.get("/api/members/beta_friend/collections/watchlist").json()["items"][0]["status"] == "planned"
    removed = a.put(alpha_watch, headers=origin, json={"revision": 2, "items": []})
    assert removed.status_code == 200, removed.text
    assert b.get("/api/members/beta_friend/collections/watchlist").json()["items"][0]["status"] == "planned"

    # Exercise optimistic revision conflict and verify rejected writes leave state untouched.
    conflict = a.put(alpha_watch, headers=origin,
                     json={"revision": 0, "items": []})
    assert conflict.status_code == 409
    # Seed both original profiles with distinct rows before taking the paired snapshot.
    baseline = {}
    for original in ("krafen", "danonsha"):
        service = server._collections_service
        state = service.read_list("watchlist", owner=original)
        ok, saved = service.save_raw_list("watchlist", state["revision"], [
            {"id": "original", "title": original, "type": "movie", "status": "watching", "rating": 6}
        ], owner=original)
        assert ok and saved["items"][0]["title"] == original
        baseline[original] = saved
    for participant, username in ((a, "alpha_friend"), (b, "beta_friend")):
        export = participant.get("/api/members/me/export").json()["export"]
        baseline[username] = [export["profile"], export["collections"]]
    print(json.dumps({"members": 2, "baseline": baseline, "collections": len(collections), "conflict": conflict.status_code,
                      "beta_password": beta_password}))
finally:
    owner.close(); a.close(); b.close(); a_other.close(); gamma.close()
'''
            result = subprocess.run(
                [sys.executable, "-c", script], cwd=str(ROOT), env=env,
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result_data = json.loads(result.stdout.strip().splitlines()[-1])
            self.assertEqual(result_data["collections"], 4)

            # Back up and restore both SQLite files, then test the restored pair
            # from a fresh process (not just a second read of the source databases).
            backup_root = Path(tmp) / "encrypted-backups"
            backup_root.mkdir()
            restore_root = Path(tmp) / "restore-area"
            restore_root.mkdir()
            snapshot = create_snapshot(Path(env["DATA_DIR"]), backup_root, ROOT)
            restored_data = restore_snapshot(snapshot, restore_root / "data", ROOT)
            restart_env = env.copy()
            restart_env["DATA_DIR"] = str(restored_data)
            restart_env["BASELINE"] = json.dumps(result_data["baseline"])
            restart_env["BETA_TEST_PASSWORD"] = result_data["beta_password"]
            restart_env["ALPHA_TEST_PASSWORD"] = "member-new-password-123"
            restart_env["ALPHA_OLD_PASSWORD"] = "member-password-123"

            restart_script = r'''from fastapi.testclient import TestClient
import server

server.init_storage(force=True)
client = TestClient(server.app, base_url="https://krafen.me")
origin = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}
try:
    import json, os
    baseline = json.loads(os.environ["BASELINE"])
    for original in ("krafen", "danonsha"):
        restored = server._collections_service.read_list("watchlist", use_cache=False, owner=original)
        assert restored == baseline[original], original
    old_alpha = client.post("/api/members/login", headers=origin,
        json={"username": "alpha_friend", "password": __import__("os").environ["ALPHA_OLD_PASSWORD"]})
    assert old_alpha.status_code == 401
    expected = {
        "alpha_friend": {"watchlist": None, "gamelist": "completed", "wishlist": "bought"},
        "beta_friend": {"watchlist": "planned", "gamelist": "playing", "wishlist": "want"},
    }
    for username, collections in expected.items():
        password = __import__("os").environ["ALPHA_TEST_PASSWORD" if username == "alpha_friend" else "BETA_TEST_PASSWORD"]
        login = client.post("/api/members/login", headers=origin,
            json={"username": username, "password": password})
        assert login.status_code == 200, login.text
        export = client.get("/api/members/me/export").json()["export"]
        assert [export["profile"], export["collections"]] == baseline[username], username
        for name, status in collections.items():
            response = client.get(f"/api/members/{username}/collections/{name}")
            assert response.status_code == 200, response.text
            items = response.json()["items"]
            if status is None:
                assert items == [], response.json()
            else:
                assert items[0]["status"] == status, response.json()
    # Setup has a different shape and is also independently persisted.
    client.post("/api/members/login", headers=origin,
        json={"username": "alpha_friend", "password": __import__("os").environ["ALPHA_TEST_PASSWORD"]})
    setup = client.get("/api/members/alpha_friend/collections/setup")
    assert setup.status_code == 200 and setup.json()["items"][0]["name"] == "Shared title"
finally:
    client.close()
'''
            restart = subprocess.run(
                [sys.executable, "-c", restart_script], cwd=str(ROOT), env=restart_env,
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(restart.returncode, 0, restart.stdout + restart.stderr)


if __name__ == "__main__":
    unittest.main()
