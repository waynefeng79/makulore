"""Tests for FastAPI REST endpoints, auth modes, dedup, re-ingestion, and raw file serving."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from makulore.config import ServerConfig
from makulore.server.app import create_app


def _make_app(tmp_path: Path, auth_mode: str = "token", allow_anon_read: bool = False):
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode=auth_mode,  # type: ignore[arg-type]
        allow_anon_read=allow_anon_read,
        admin_user="admin",
        admin_password="secret-password",
        admin_token="mk_admin_test_token",
    )
    return create_app(cfg)


def test_token_auth_roles_reader_author_and_admin(tmp_path: Path) -> None:
    app = _make_app(tmp_path, auth_mode="token")
    client = TestClient(app)

    # Unauthenticated access blocked
    assert client.get("/api/v1/titles").status_code == 401

    admin_hdr = {"Authorization": "Bearer mk_admin_test_token"}
    me = client.get("/api/v1/me", headers=admin_hdr)
    assert me.status_code == 200
    assert me.json()["role"] == "admin"

    # Admin creates an author (default role) and a reader + tokens
    u_resp = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "alice", "display_name": "Alice"},
    )
    assert u_resp.status_code == 201
    alice_id = u_resp.json()["id"]
    assert u_resp.json()["role"] == "author"

    t_resp = client.post(
        f"/api/v1/users/{alice_id}/tokens",
        headers=admin_hdr,
        json={"name": "laptop"},
    )
    assert t_resp.status_code == 201
    alice_hdr = {"Authorization": f"Bearer {t_resp.json()['token']}"}

    reader_resp = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "erin", "display_name": "Erin", "role": "reader"},
    )
    assert reader_resp.status_code == 201
    reader_tok = client.post(
        f"/api/v1/users/{reader_resp.json()['id']}/tokens",
        headers=admin_hdr,
        json={"name": "reader-laptop"},
    ).json()["token"]
    reader_hdr = {"Authorization": f"Bearer {reader_tok}"}

    # Reader cannot create Titles; author cannot create a Title at root or in a nonexistent folder
    assert (
        client.post(
            "/api/v1/titles",
            headers=reader_hdr,
            json={"name": "Reader Forbidden Title"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/titles",
            headers=alice_hdr,
            json={"folder_path": "", "name": "Root Forbidden Title"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/titles",
            headers=alice_hdr,
            json={"folder_path": "nonexistent-folder", "name": "Forbidden Folder Title"},
        ).status_code
        == 422
    )

    # Admin creates Title (which establishes the 'infra' folder)
    title_resp = client.post(
        "/api/v1/titles",
        headers=admin_hdr,
        json={
            "folder_path": "infra",
            "name": "Kubernetes",
            "description": "Cluster setup and ops",
            "system_prompt": "Extract cluster configs.",
        },
    )
    assert title_resp.status_code == 201
    title_id = title_resp.json()["id"]

    # Author can create a Title inside an existing folder (and root),
    # and can read titles and ingest/curate records, but cannot edit/delete Titles
    author_title_resp = client.post(
        "/api/v1/titles",
        headers=alice_hdr,
        json={
            "folder_path": "infra",
            "name": "Networking",
            "description": "Cluster networking notes",
        },
    )
    assert author_title_resp.status_code == 201
    assert author_title_resp.json()["full_path"] == "infra/networking"
    assert client.get("/api/v1/titles", headers=alice_hdr).status_code == 200
    assert (
        client.patch(
            f"/api/v1/titles/{title_id}",
            headers=alice_hdr,
            json={"description": "nope"},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/titles/{author_title_resp.json()['id']}",
            headers=alice_hdr,
        ).status_code
        == 403
    )

    # Reader can read/search/manage own account, but gets 403 on ingestion & curation writes
    assert client.get("/api/v1/titles", headers=reader_hdr).status_code == 200
    assert client.get("/api/v1/sources", headers=reader_hdr).status_code == 200
    assert client.get("/api/v1/me", headers=reader_hdr).status_code == 200
    assert (
        client.post(
            "/api/v1/sources/upload",
            headers=reader_hdr,
            files={"file": ("r.txt", b"read-only", "text/plain")},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/sources/url",
            headers=reader_hdr,
            json={"canonical_url": "https://example.com/readonly"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/ingest/validate",
            headers=reader_hdr,
            json={
                "source": {"source_type": "url", "canonical_url": "https://example.com/readonly"},
                "entries": [],
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/ingest/commit",
            headers=reader_hdr,
            json={
                "primary_source_uuid": "missing",
                "entries": [
                    {
                        "title_ref": title_id,
                        "heading_path": ["Nope"],
                        "content_md": "Forbidden.",
                        "source_uuid": "missing",
                    }
                ],
            },
        ).status_code
        == 403
    )
    assert (
        client.patch(
            "/api/v1/records/missing",
            headers=reader_hdr,
            json={"content_md": "nope"},
        ).status_code
        == 403
    )
    assert client.delete("/api/v1/records/missing", headers=reader_hdr).status_code == 403
    assert (
        client.put(
            f"/api/v1/titles/{title_id}/headings/reorder",
            headers=reader_hdr,
            json={"parent_heading_id": None, "heading_ids": ["h1"]},
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/v1/titles/{title_id}/headings/move",
            headers=reader_hdr,
            json={"heading_id": "h1", "new_parent_heading_id": None},
        ).status_code
        == 403
    )

    # Folder shared prompt/description: author cannot modify, admin can upsert/delete
    assert (
        client.put(
            "/api/v1/folders",
            headers=alice_hdr,
            json={"path": "infra", "description": "Forbidden", "system_prompt": "Nope"},
        ).status_code
        == 403
    )
    f_put = client.put(
        "/api/v1/folders",
        headers=admin_hdr,
        json={
            "path": "infra",
            "description": "Cloud & cluster infrastructure",
            "system_prompt": "Always record region and cluster name.",
        },
    )
    assert f_put.status_code == 200
    assert f_put.json()["title_count"] == 2

    t_detail = client.get("/api/v1/titles/infra/kubernetes", headers=alice_hdr).json()
    assert "Always record region and cluster name." in t_detail["effective_system_prompt"]
    assert "Extract cluster configs." in t_detail["effective_system_prompt"]

    assert client.get("/api/v1/folders/root", headers=alice_hdr).status_code == 200
    assert client.delete("/api/v1/folders/infra", headers=admin_hdr).status_code == 200


def test_source_upload_dedup_child_attachments_and_reingest(tmp_path: Path) -> None:
    app = _make_app(tmp_path, auth_mode="trusted")
    client = TestClient(app)
    hdr = {"X-Makulore-User": "bob"}

    title_resp = client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "backend", "name": "Payments", "description": "Billing API"},
    )
    assert title_resp.status_code == 201

    # Upload primary email + attachment
    up1 = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("notice.eml", b"From: a@b.com\nSubject: Fee update\n\nFee is 2.9%.", "message/rfc822")},
        data={"title": "Fee update", "parsed_markdown": "Fee is 2.9%.", "metadata_json": json.dumps({"from": "a@b.com"})},
    )
    assert up1.status_code == 201
    primary_uuid = up1.json()["uuid"]

    # Duplicate upload without force returns 409
    dup = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("notice.eml", b"From: a@b.com\nSubject: Fee update\n\nFee is 2.9%.", "message/rfc822")},
    )
    assert dup.status_code == 409
    assert dup.json()["detail"]["existing_source_uuid"] == primary_uuid

    # Child attachment linked to primary source
    att_bytes = b"Attachment spec v1"
    up_att = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("spec.txt", att_bytes, "text/plain")},
        data={"title": "spec.txt", "parent_source_uuid": primary_uuid, "parsed_markdown": "Attachment spec v1"},
    )
    assert up_att.status_code == 201
    att_uuid = up_att.json()["uuid"]

    # Commit records from both primary and child attachment
    commit1 = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": primary_uuid,
            "reingest_mode": "append",
            "entries": [
                {
                    "title_ref": "backend/payments",
                    "heading_path": ["Fees"],
                    "content_md": "Standard card fee is 2.9%.",
                    "source_uuid": primary_uuid,
                },
                {
                    "title_ref": "backend/payments",
                    "heading_path": ["Specs", "Settlement"],
                    "content_md": "Settlement runs daily at 00:00 UTC.",
                    "locator": "Attachment: spec.txt",
                    "source_uuid": att_uuid,
                },
            ],
        },
    )
    assert commit1.status_code == 201
    assert len(commit1.json()["created_records"]) == 2

    # Raw download returns exact attachment bytes
    raw_resp = client.get(f"/api/v1/sources/{att_uuid}/raw?download=1")
    assert raw_resp.status_code == 200
    assert raw_resp.content == att_bytes

    # Parent source detail lists child attachment and records
    src_detail = client.get(f"/api/v1/sources/{primary_uuid}").json()
    assert len(src_detail["children"]) == 1
    assert src_detail["children"][0]["uuid"] == att_uuid
    assert len(src_detail["records"]) == 1

    # Re-ingest with supersede_previous marks old primary record superseded
    up_force = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("notice.eml", b"From: a@b.com\nSubject: Fee update\n\nFee is 2.9%.", "message/rfc822")},
        data={"force": "true"},
    )
    assert up_force.status_code == 201
    assert up_force.json()["uuid"] == primary_uuid

    commit2 = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": primary_uuid,
            "reingest_mode": "supersede_previous",
            "entries": [
                {
                    "title_ref": "backend/payments",
                    "heading_path": ["Fees"],
                    "content_md": "Updated card fee is 2.5%.",
                    "source_uuid": primary_uuid,
                }
            ],
        },
    )
    assert commit2.status_code == 201
    assert len(commit2.json()["superseded_record_uuids"]) == 2

    # Re-ingest URL source with replace_previous
    url_src = client.post(
        "/api/v1/sources/url",
        headers=hdr,
        json={
            "canonical_url": "https://confluence.example.com/wiki/spaces/ENG/pages/101",
            "title": "Billing Guide",
            "parsed_markdown": "Initial content",
        },
    )
    assert url_src.status_code == 201
    url_uuid = url_src.json()["uuid"]

    # Duplicate URL without force -> 409
    assert (
        client.post(
            "/api/v1/sources/url",
            headers=hdr,
            json={"canonical_url": "https://confluence.example.com/wiki/spaces/ENG/pages/101"},
        ).status_code
        == 409
    )

    c_url1 = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": url_uuid,
            "reingest_mode": "append",
            "entries": [
                {
                    "title_ref": "backend/payments",
                    "heading_path": ["Retries"],
                    "content_md": "Old retry policy: 3 times.",
                    "source_uuid": url_uuid,
                }
            ],
        },
    )
    assert c_url1.status_code == 201
    old_url_rec_id = c_url1.json()["created_records"][0]["uuid"]

    c_url2 = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": url_uuid,
            "reingest_mode": "replace_previous",
            "entries": [
                {
                    "title_ref": "backend/payments",
                    "heading_path": ["Retries"],
                    "content_md": "New retry policy: 5 times with backoff.",
                    "source_uuid": url_uuid,
                }
            ],
        },
    )
    assert c_url2.status_code == 201
    assert old_url_rec_id in c_url2.json()["replaced_record_uuids"]


def test_native_telemetry_disabled_avoids_otel_logger_crash(tmp_path: Path) -> None:
    app = _make_app(tmp_path, auth_mode="trusted")
    native_tel = getattr(app, "_native_telemetry", None)
    if native_tel is not None:
        assert native_tel.enabled() is False
    client = TestClient(app)
    assert client.get("/").status_code == 200


def test_user_management_admin_and_self_service_permissions(tmp_path: Path) -> None:
    app = _make_app(tmp_path, auth_mode="token")
    client = TestClient(app)
    admin_hdr = {"Authorization": "Bearer mk_admin_test_token"}

    admin_me = client.get("/api/v1/me", headers=admin_hdr).json()
    admin_id = admin_me["id"]

    # Create two authors: alice (with initial password) and bob
    alice = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={
            "username": "alice",
            "display_name": "Alice",
            "email": "alice@old.example",
            "role": "author",
            "password": "alice-pw-1",
        },
    ).json()
    bob = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "bob", "display_name": "Bob", "role": "author"},
    ).json()

    alice_tok = client.post(
        f"/api/v1/users/{alice['id']}/tokens",
        headers=admin_hdr,
        json={"name": "alice-init"},
    ).json()
    bob_tok = client.post(
        f"/api/v1/users/{bob['id']}/tokens",
        headers=admin_hdr,
        json={"name": "bob-init"},
    ).json()
    alice_hdr = {"Authorization": f"Bearer {alice_tok['token']}"}

    # Member can update own profile, change own password (with current password), and manage own tokens
    upd_me = client.patch(
        "/api/v1/me",
        headers=alice_hdr,
        json={"display_name": "Alice Chen", "email": "alice@new.example"},
    )
    assert upd_me.status_code == 200
    assert upd_me.json()["display_name"] == "Alice Chen"

    # Member cannot escalate own role
    assert (
        client.patch("/api/v1/me", headers=alice_hdr, json={"role": "admin"}).status_code == 403
    )
    assert (
        client.patch(
            f"/api/v1/users/{alice['id']}", headers=alice_hdr, json={"role": "admin"}
        ).status_code
        == 403
    )

    # Wrong current password rejected
    assert (
        client.put(
            "/api/v1/me/password",
            headers=alice_hdr,
            json={"current_password": "wrong", "new_password": "alice-pw-2"},
        ).status_code
        == 422
    )
    # Correct current password succeeds and login works with new password
    assert (
        client.put(
            "/api/v1/me/password",
            headers=alice_hdr,
            json={"current_password": "alice-pw-1", "new_password": "alice-pw-2"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/login",
            data={"username": "alice", "password": "alice-pw-2", "next": "/"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # Member creates and revokes own token via /me/tokens
    my_tok = client.post("/api/v1/me/tokens", headers=alice_hdr, json={"name": "work"}).json()
    assert len(client.get("/api/v1/me/tokens", headers=alice_hdr).json()) == 2
    assert client.delete(f"/api/v1/me/tokens/{my_tok['id']}", headers=alice_hdr).status_code == 200

    # Member CANNOT view/modify/delete other users or their tokens
    assert client.get(f"/api/v1/users/{bob['id']}", headers=alice_hdr).status_code == 403
    assert (
        client.patch(
            f"/api/v1/users/{bob['id']}", headers=alice_hdr, json={"display_name": "Hacked"}
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/v1/users/{bob['id']}/password",
            headers=alice_hdr,
            json={"new_password": "hacked"},
        ).status_code
        == 403
    )
    assert client.get(f"/api/v1/users/{bob['id']}/tokens", headers=alice_hdr).status_code == 403
    assert (
        client.post(
            f"/api/v1/users/{bob['id']}/tokens", headers=alice_hdr, json={"name": "hacked"}
        ).status_code
        == 403
    )
    assert client.delete(f"/api/v1/tokens/{bob_tok['id']}", headers=alice_hdr).status_code == 403
    assert client.delete(f"/api/v1/users/{bob['id']}", headers=alice_hdr).status_code == 403

    # Admin CAN update any user's profile/role, reset password without current_password, and revoke any token
    bob_upd = client.patch(
        f"/api/v1/users/{bob['id']}",
        headers=admin_hdr,
        json={"display_name": "Bob Ross", "email": "bob@example.com", "role": "admin"},
    )
    assert bob_upd.status_code == 200
    assert bob_upd.json()["role"] == "admin"

    assert (
        client.put(
            f"/api/v1/users/{bob['id']}/password",
            headers=admin_hdr,
            json={"new_password": "bob-reset-pw"},
        ).status_code
        == 200
    )
    assert client.delete(f"/api/v1/tokens/{bob_tok['id']}", headers=admin_hdr).status_code == 200

    # Demote bob back and delete bob; last admin cannot be demoted or deleted
    assert (
        client.patch(
            f"/api/v1/users/{bob['id']}", headers=admin_hdr, json={"role": "author"}
        ).status_code
        == 200
    )
    assert client.delete(f"/api/v1/users/{bob['id']}", headers=admin_hdr).status_code == 200
    assert (
        client.patch(
            f"/api/v1/users/{admin_id}", headers=admin_hdr, json={"role": "author"}
        ).status_code
        == 422
    )
    assert client.delete(f"/api/v1/users/{admin_id}", headers=admin_hdr).status_code == 422

    # Raw download forces attachment + nosniff for HTML/SVG uploads, and invalid Bearer does not fall back
    html_up = client.post(
        "/api/v1/sources/upload",
        headers=admin_hdr,
        files={"file": ("evil.html", b"<script>alert(1)</script>", "text/html")},
    )
    assert html_up.status_code == 201
    raw_html = client.get(f"/api/v1/sources/{html_up.json()['uuid']}/raw", headers=admin_hdr)
    assert raw_html.status_code == 200
    assert raw_html.headers["content-disposition"].startswith("attachment;")
    assert raw_html.headers.get("x-content-type-options") == "nosniff"

    # File upload deduplicates on canonical_url (e.g. Outlook Message-ID mid:...) even when bytes differ
    up1 = client.post(
        "/api/v1/sources/upload",
        headers=admin_hdr,
        files={"file": ("export1.msg", b"ole-export-v1", "application/octet-stream")},
        data={
            "title": "Design Review Mail",
            "canonical_url": "mid:design-review-99@example.com",
        },
    )
    assert up1.status_code == 201
    assert up1.json()["canonical_url"] == "mid:design-review-99@example.com"

    chk = client.get(
        "/api/v1/sources/check",
        headers=admin_hdr,
        params={"sha256": "0" * 64, "url": "mid:design-review-99@example.com"},
    )
    assert chk.status_code == 200
    assert chk.json()["exists"] is True
    assert chk.json()["source"]["uuid"] == up1.json()["uuid"]

    up_dup = client.post(
        "/api/v1/sources/upload",
        headers=admin_hdr,
        files={"file": ("export2.msg", b"ole-export-v2-different-timestamps", "application/octet-stream")},
        data={
            "title": "Design Review Mail",
            "canonical_url": "mid:design-review-99@example.com",
        },
    )
    assert up_dup.status_code == 409
    assert up_dup.json()["detail"]["existing_source_uuid"] == up1.json()["uuid"]

    up_force = client.post(
        "/api/v1/sources/upload",
        headers=admin_hdr,
        files={"file": ("export2.msg", b"ole-export-v2-different-timestamps", "application/octet-stream")},
        data={
            "title": "Design Review Mail Updated",
            "canonical_url": "mid:design-review-99@example.com",
            "force": "true",
        },
    )
    assert up_force.status_code == 201
    forced_data = up_force.json()
    assert forced_data["uuid"] == up1.json()["uuid"]
    assert forced_data["title"] == "Design Review Mail Updated"
    assert forced_data["original_filename"] == "export2.msg"

    # Old uploaded file is replaced cleanly on disk and raw endpoint serves the new bytes
    uploads_dir = app.state.config.uploads_dir
    assert not (uploads_dir / forced_data["uuid"] / "export1.msg").exists()
    assert (uploads_dir / forced_data["uuid"] / "export2.msg").exists()
    raw_new = client.get(f"/api/v1/sources/{forced_data['uuid']}/raw", headers=admin_hdr)
    assert raw_new.status_code == 200
    assert raw_new.content == b"ole-export-v2-different-timestamps"


def test_nested_title_ref_patch_delete_and_include_inactive_rbac(tmp_path: Path) -> None:
    """Nested folder/slug refs work on PATCH/DELETE /titles and include_inactive requires author/admin."""
    app = _make_app(tmp_path, auth_mode="token", allow_anon_read=True)
    client = TestClient(app)
    admin_hdr = {"Authorization": "Bearer mk_admin_test_token"}

    t = client.post(
        "/api/v1/titles",
        headers=admin_hdr,
        json={"folder_path": "eng/backend", "name": "Deploy Guide", "description": "v1"},
    ).json()
    assert t["full_path"] == "eng/backend/deploy-guide"

    # Create reader and author users + tokens
    reader = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "r1", "display_name": "Reader One", "role": "reader"},
    ).json()
    reader_tok = client.post(
        f"/api/v1/users/{reader['id']}/tokens", headers=admin_hdr, json={"name": "r1"}
    ).json()["token"]
    author = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "a1", "display_name": "Author One", "role": "author"},
    ).json()
    author_tok = client.post(
        f"/api/v1/users/{author['id']}/tokens", headers=admin_hdr, json={"name": "a1"}
    ).json()["token"]

    # include_inactive gating
    assert client.get(f"/api/v1/titles/{t['full_path']}?include_inactive=true").status_code == 403
    assert client.get(
        f"/api/v1/titles/{t['full_path']}?include_inactive=true",
        headers={"Authorization": f"Bearer {reader_tok}"},
    ).status_code == 403
    assert client.get(
        f"/api/v1/titles/batch?refs={t['full_path']}&include_inactive=true",
        headers={"Authorization": f"Bearer {reader_tok}"},
    ).status_code == 403
    assert client.get(
        f"/api/v1/titles/{t['full_path']}?include_inactive=true",
        headers={"Authorization": f"Bearer {author_tok}"},
    ).status_code == 200

    # PATCH and DELETE using nested folder/slug path
    r_patch = client.patch(
        "/api/v1/titles/eng/backend/deploy-guide",
        headers=admin_hdr,
        json={"description": "v2"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["description"] == "v2"

    r_del = client.delete(
        "/api/v1/titles/eng/backend/deploy-guide",
        headers=admin_hdr,
    )
    assert r_del.status_code == 200
    assert client.get("/api/v1/titles/eng/backend/deploy-guide").status_code == 404


def test_folder_partial_update_preserves_unspecified_fields(tmp_path: Path) -> None:
    app = _make_app(tmp_path, auth_mode="token")
    client = TestClient(app)
    hdr = {"Authorization": "Bearer mk_admin_test_token"}

    first = client.put(
        "/api/v1/folders",
        headers=hdr,
        json={"path": "ops", "description": "Initial desc", "system_prompt": "Keep this prompt"},
    )
    assert first.status_code == 200

    partial = client.put(
        "/api/v1/folders",
        headers=hdr,
        json={"path": "ops", "description": "Updated desc"},
    )
    assert partial.status_code == 200
    assert partial.json()["description"] == "Updated desc"
    assert partial.json()["system_prompt"] == "Keep this prompt"


def test_source_rbac_upload_safety_and_csrf_guard(tmp_path: Path, monkeypatch) -> None:
    """Verify source RBAC filtering, safe force-upload rollback + URL->file conversion, and CSRF guard."""
    app = _make_app(tmp_path, auth_mode="token", allow_anon_read=True)
    client = TestClient(app)
    admin_hdr = {"Authorization": "Bearer mk_admin_test_token"}

    t1 = client.post(
        "/api/v1/titles",
        headers=admin_hdr,
        json={"folder_path": "eng", "name": "Service"},
    ).json()
    reader = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "rd", "display_name": "Reader", "role": "reader"},
    ).json()
    rd_tok = client.post(
        f"/api/v1/users/{reader['id']}/tokens", headers=admin_hdr, json={"name": "rd"}
    ).json()["token"]
    rd_hdr = {"Authorization": f"Bearer {rd_tok}"}

    # 1. URL source converted safely to file source via force=True upload
    url_src = client.post(
        "/api/v1/sources/url",
        headers=admin_hdr,
        json={"canonical_url": "https://example.com/spec", "title": "Spec"},
    ).json()
    up_conv = client.post(
        "/api/v1/sources/upload",
        headers=admin_hdr,
        files={"file": ("spec.txt", b"file-body", "text/plain")},
        data={"canonical_url": "https://example.com/spec", "force": "true"},
    )
    assert up_conv.status_code == 201
    assert up_conv.json()["source_type"] == "file"
    assert client.get(f"/api/v1/sources/{url_src['uuid']}/raw", headers=admin_hdr).content == b"file-body"

    # 2. Failed DB update on force=True upload leaves original file intact
    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated db error")

    monkeypatch.setattr(app.state.repo, "update_source_content", boom)
    try:
        try:
            client.post(
                "/api/v1/sources/upload",
                headers=admin_hdr,
                files={"file": ("spec.txt", b"CORRUPTED", "text/plain")},
                data={"canonical_url": "https://example.com/spec", "force": "true"},
            )
        except RuntimeError:
            pass
    finally:
        monkeypatch.undo()
    assert client.get(f"/api/v1/sources/{url_src['uuid']}/raw", headers=admin_hdr).content == b"file-body"

    # 3. Source RBAC hides superseded/archived records from readers
    commit = client.post(
        "/api/v1/ingest/commit",
        headers=admin_hdr,
        json={
            "primary_source_uuid": url_src["uuid"],
            "entries": [
                {
                    "title_ref": t1["id"],
                    "heading_path": ["Facts"],
                    "content_md": "Fact v1",
                    "source_uuid": url_src["uuid"],
                },
                {
                    "title_ref": t1["id"],
                    "heading_path": ["Facts"],
                    "content_md": "Fact v2",
                    "source_uuid": url_src["uuid"],
                },
            ],
        },
    ).json()
    rec1 = commit["created_records"][0]["uuid"]
    client.patch(
        f"/api/v1/records/{rec1}",
        headers=admin_hdr,
        json={"status": "superseded"},
    )
    assert len(client.get(f"/api/v1/sources/{url_src['uuid']}").json()["records"]) == 1
    assert (
        client.get(
            f"/api/v1/sources/{url_src['uuid']}?include_inactive=true", headers=rd_hdr
        ).status_code
        == 403
    )
    assert (
        len(
            client.get(
                f"/api/v1/sources/{url_src['uuid']}?include_inactive=true", headers=admin_hdr
            ).json()["records"]
        )
        == 2
    )

    # 4. CSRF middleware blocks cross-origin cookie/session POSTs while allowing Bearer
    client.post("/login", data={"username": "admin", "password": "secret-password"})
    csrf_resp = client.post(
        "/api/v1/titles",
        headers={"Origin": "https://evil.example"},
        json={"name": "Bad"},
    )
    assert csrf_resp.status_code == 403
    sec_fetch_resp = client.post(
        "/logout",
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert sec_fetch_resp.status_code == 403
    bearer_ok = client.post(
        "/api/v1/titles",
        headers={**admin_hdr, "Origin": "https://evil.example"},
        json={"name": "API OK"},
    )
    assert bearer_ok.status_code == 201


def test_makulore_ask_api_auth_rbac_quotas_and_traces(tmp_path: Path) -> None:
    """Ask endpoints require authenticated user, enforce trace ownership, and expose admin trace CRUD."""
    app = _make_app(tmp_path, auth_mode="token", allow_anon_read=True)
    client = TestClient(app)
    admin_hdr = {"Authorization": "Bearer mk_admin_test_token"}

    t1 = client.post(
        "/api/v1/titles",
        headers=admin_hdr,
        json={"folder_path": "eng", "name": "Deployments"},
    ).json()
    src = client.post(
        "/api/v1/sources/url",
        headers=admin_hdr,
        json={"canonical_url": "https://example.com/deploy", "title": "Deploy Docs"},
    ).json()
    commit = client.post(
        "/api/v1/ingest/commit",
        headers=admin_hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": t1["id"],
                    "heading_path": ["Rollback"],
                    "content_md": "Run rollback script within 10 minutes.",
                    "source_uuid": src["uuid"],
                },
                {
                    "title_ref": t1["id"],
                    "heading_path": ["Healthcheck"],
                    "content_md": "Verify /health returns 200 OK.",
                    "source_uuid": src["uuid"],
                },
            ],
        },
    ).json()
    rec_rb = commit["created_records"][0]["uuid"]

    r1 = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "reader1", "display_name": "Reader One", "role": "reader"},
    ).json()
    r1_tok = client.post(
        f"/api/v1/users/{r1['id']}/tokens", headers=admin_hdr, json={"name": "r1"}
    ).json()["token"]
    r1_hdr = {"Authorization": f"Bearer {r1_tok}"}

    r2 = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "reader2", "display_name": "Reader Two", "role": "reader"},
    ).json()
    r2_tok = client.post(
        f"/api/v1/users/{r2['id']}/tokens", headers=admin_hdr, json={"name": "r2"}
    ).json()["token"]
    r2_hdr = {"Authorization": f"Bearer {r2_tok}"}

    # 1. Anonymous user rejected (401) even with allow_anon_read=True
    assert client.post("/api/v1/ask/prepare", json={"question": "rollback?"}).status_code == 401
    assert (
        client.post(
            "/api/v1/ask/retrieve", json={"ask_id": "any", "heading_ids": ["x"]}
        ).status_code
        == 401
    )

    # 2. Reader1 runs prepare -> retrieve (missing ask_id returns 422) -> save answer & feedback
    default_prep = client.post(
        "/api/v1/ask/prepare",
        headers=r1_hdr,
        json={"question": "How do rollbacks work?"},
    )
    assert default_prep.status_code == 200
    assert default_prep.json()["total_active_headings"] == 2
    assert "heading_quota" not in default_prep.json()

    assert client.post("/api/v1/ask/retrieve", headers=r1_hdr, json={"heading_ids": ["x"]}).status_code == 422
    prep = client.post(
        "/api/v1/ask/prepare",
        headers=r1_hdr,
        json={"question": "How do rollbacks work?", "record_hit_quota": 5},
    )
    assert prep.status_code == 200
    prep_data = prep.json()
    ask_id = prep_data["ask_id"]
    rb_hid = [h["id"] for t in prep_data["titles"] for h in t["headings"] if h["name"] == "Rollback"]
    assert len(rb_hid) == 1

    ret = client.post(
        "/api/v1/ask/retrieve",
        headers=r1_hdr,
        json={"ask_id": ask_id, "heading_ids": rb_hid, "record_quota": 5},
    )
    assert ret.status_code == 200
    assert ret.json()["records"][0]["uuid"] == rec_rb

    # Other non-admin user (reader2) cannot tamper with reader1's trace
    assert (
        client.post(
            "/api/v1/ask/retrieve",
            headers=r2_hdr,
            json={"ask_id": ask_id, "heading_ids": rb_hid},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/ask/{ask_id}",
            headers=r2_hdr,
            json={"feedback": "bad"},
        ).status_code
        == 403
    )

    # Reader1 saves answer and feedback
    upd = client.patch(
        f"/api/v1/ask/{ask_id}",
        headers=r1_hdr,
        json={
            "answer_md": "Run rollback within 10 minutes.",
            "cited_record_uuids": [rec_rb],
            "feedback": "bad",
            "feedback_note": "Missing command flag",
        },
    )
    assert upd.status_code == 200
    assert upd.json()["feedback"] == "bad"

    # 3. Admin diagnostic trace endpoints (reader rejected 403)
    assert client.get("/api/v1/asks", headers=r1_hdr).status_code == 403
    assert client.get(f"/api/v1/asks/{ask_id}", headers=r1_hdr).status_code == 403
    assert client.delete(f"/api/v1/asks/{ask_id}", headers=r1_hdr).status_code == 403

    listed = client.get("/api/v1/asks?feedback=bad", headers=admin_hdr)
    assert listed.status_code == 200
    assert [x["id"] for x in listed.json()] == [ask_id]

    detail = client.get(f"/api/v1/asks/{ask_id}", headers=admin_hdr)
    assert detail.status_code == 200
    assert detail.json()["asked_by"] == "reader1"
    assert detail.json()["step2_records"][0]["uuid"] == rec_rb

    assert client.delete(f"/api/v1/asks/{ask_id}", headers=admin_hdr).status_code == 200
    assert client.get(f"/api/v1/asks/{ask_id}", headers=admin_hdr).status_code == 404

    # 4. Request payload bounds (422), CSRF default-port normalization, and browser missing-origin rejection
    assert (
        client.post(
            "/api/v1/ask/prepare",
            headers=r1_hdr,
            json={"question": "x" * 4001},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/ask/retrieve",
            headers=r1_hdr,
            json={"ask_id": "any", "queries": ["q"] * 21},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            "/api/v1/ask/any",
            headers=r1_hdr,
            json={"cited_record_uuids": ["id"] * 501},
        ).status_code
        == 422
    )

    # Browser-like unsafe POST with no Origin/Referer/Sec-Fetch-Site is rejected 403
    browser_no_origin = client.post(
        "/login",
        data={"username": "admin", "password": "secret-password"},
        headers={"User-Agent": "Mozilla/5.0"},
        follow_redirects=False,
    )
    assert browser_no_origin.status_code == 403

    # Explicit :80 on Host still matches Origin without :80
    same_origin_default_port = client.post(
        "/login",
        data={"username": "admin", "password": "secret-password"},
        headers={"Host": "testserver:80", "Origin": "http://testserver", "User-Agent": "Mozilla/5.0"},
        follow_redirects=False,
    )
    assert same_origin_default_port.status_code == 303

    # Proxy headers ignored unless trust_proxy_headers=True
    assert (
        client.post(
            "/login",
            data={"username": "admin", "password": "secret-password"},
            headers={
                "Host": "testserver",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "evil.example",
                "Origin": "http://testserver",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )

    proxy_app = create_app(
        ServerConfig(
            data_dir=tmp_path / "proxy_data",
            auth_mode="token",
            admin_user="admin",
            admin_password="pw",
            trust_proxy_headers=True,
        )
    )
    proxy_client = TestClient(proxy_app)
    proxy_login = proxy_client.post(
        "/login",
        data={"username": "admin", "password": "pw"},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "kb.example.com:443",
            "Origin": "https://kb.example.com",
        },
        follow_redirects=False,
    )
    assert proxy_login.status_code == 303
    assert "Secure" in proxy_login.headers.get("set-cookie", "")

    # 5. Unified Stage 1 /catalog/headings and Stage 2 /headings/context endpoints + auth
    cat_resp = client.get("/api/v1/catalog/headings", headers=r1_hdr)
    assert cat_resp.status_code == 200
    cat_data = cat_resp.json()
    assert cat_data["total_active_headings"] == 2
    rb_id = [h["id"] for t in cat_data["titles"] for h in t["headings"] if h["name"] == "Rollback"][0]

    ctx_resp = client.post(
        "/api/v1/headings/context",
        headers=r1_hdr,
        json={"heading_ids": [rb_id]},
    )
    assert ctx_resp.status_code == 200
    ctx_data = ctx_resp.json()
    assert len(ctx_data) == 1
    assert [sh["id"] for sh in ctx_data[0]["selected_headings"]] == [rb_id]
    assert [r["uuid"] for r in ctx_data[0]["selected_headings"][0]["records"]] == [rec_rb]

    # Reader cannot request include_inactive=True
    assert (
        client.post(
            "/api/v1/headings/context",
            headers=r1_hdr,
            json={"heading_ids": [rb_id], "include_inactive": True},
        ).status_code
        == 403
    )


def test_lint_api_rbac_and_config_env_overrides(tmp_path: Path, monkeypatch) -> None:
    """Verify GET /api/v1/lint RBAC, ServerConfig lint env overrides, and query overrides."""
    monkeypatch.setenv("MAKULORE_DATA_DIR", str(tmp_path / "env_data"))
    monkeypatch.setenv("MAKULORE_LINT_BLOATED_HEADING", "2")
    monkeypatch.setenv("MAKULORE_LINT_BLOATED_TITLE", "3")
    monkeypatch.setenv("MAKULORE_LINT_STALE_DAYS", "30")
    monkeypatch.setenv("MAKULORE_LINT_DUPLICATE_SIMILARITY", "0.8")
    cfg = ServerConfig.from_env(
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_lint_admin",
    )
    assert cfg.lint_bloated_heading == 2
    assert cfg.lint_bloated_title == 3
    assert cfg.lint_stale_days == 30
    assert cfg.lint_duplicate_similarity == 0.8

    app = create_app(cfg)
    client = TestClient(app)
    admin_hdr = {"Authorization": "Bearer mk_lint_admin"}

    u_author = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "alice", "display_name": "Alice", "role": "author"},
    ).json()
    author_tok = client.post(
        f"/api/v1/users/{u_author['id']}/tokens", headers=admin_hdr, json={"name": "a"}
    ).json()["token"]
    author_hdr = {"Authorization": f"Bearer {author_tok}"}

    u_reader = client.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "bob", "display_name": "Bob", "role": "reader"},
    ).json()
    reader_tok = client.post(
        f"/api/v1/users/{u_reader['id']}/tokens", headers=admin_hdr, json={"name": "r"}
    ).json()["token"]
    reader_hdr = {"Authorization": f"Bearer {reader_tok}"}

    # Reader blocked from /api/v1/lint
    assert client.get("/api/v1/lint", headers=reader_hdr).status_code == 403

    # Seed missing-description Title + 3 records under one heading + 1 zero-hit ask trace
    t1 = client.post("/api/v1/titles", headers=admin_hdr, json={"folder_path": "eng", "name": "Service"}).json()
    src = client.post(
        "/api/v1/sources/url",
        headers=admin_hdr,
        json={"canonical_url": "https://example.com/svc", "title": "Svc"},
    ).json()
    client.post(
        "/api/v1/ingest/commit",
        headers=admin_hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": t1["id"],
                    "heading_path": ["Ops"],
                    "content_md": f"**Item {i}**\n\nFact {i} for ops.",
                    "source_uuid": src["uuid"],
                }
                for i in range(1, 4)
            ],
        },
    )
    prep = client.post(
        "/api/v1/ask/prepare",
        headers=reader_hdr,
        json={"question": "Unanswered question?"},
    ).json()
    client.post(
        "/api/v1/ask/retrieve",
        headers=reader_hdr,
        json={"ask_id": prep["ask_id"], "queries": ["nonexistentxyz"]},
    )

    # Author sees structural issues (using env threshold bloated_heading=2) but NOT ask_knowledge_gap
    author_lint = client.get("/api/v1/lint", headers=author_hdr)
    assert author_lint.status_code == 200
    a_data = author_lint.json()
    assert a_data["thresholds"]["bloated_heading"] == 2
    a_codes = {i["code"] for i in a_data["issues"]}
    assert "bloated_heading" in a_codes
    assert "missing_title_description" in a_codes
    assert "ask_knowledge_gap" not in a_codes

    # Admin sees ask_knowledge_gap, and query param ?bloated_heading=10 overrides server config
    admin_lint = client.get("/api/v1/lint?bloated_heading=10", headers=admin_hdr)
    assert admin_lint.status_code == 200
    adm_data = admin_lint.json()
    assert adm_data["thresholds"]["bloated_heading"] == 10
    adm_codes = {i["code"] for i in adm_data["issues"]}
    assert "bloated_heading" not in adm_codes
    assert "ask_knowledge_gap" in adm_codes

    # Severity filter happens before limit truncation, and folder+title together returns 400
    info_only = client.get("/api/v1/lint?bloated_title=2&severity=info&limit=1", headers=admin_hdr)
    assert info_only.status_code == 200
    info_data = info_only.json()
    assert info_data["counts_by_severity"]["warning"] >= 1
    assert info_data["counts_by_severity"]["info"] >= 1
    assert len(info_data["issues"]) == 1
    assert info_data["issues"][0]["severity"] == "info"

    conflict_scope = client.get("/api/v1/lint?folder=eng&title=eng/service", headers=admin_hdr)
    assert conflict_scope.status_code == 422


def test_security_health_gate_pbkdf2_token_revocation_and_control_chars(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify unauthenticated health gate, 4-part/legacy PBKDF2, token-session revocation, ASGI upload limit, and control char blocks."""
    import hashlib
    import hmac

    import pytest
    from pydantic import ValidationError as PydanticValidationError

    from makulore.db.repository import hash_password, verify_password
    from makulore.models import SourceUrlCreate, TitleCreate
    from makulore.server import app as app_mod

    # 1. PBKDF2 4-part hash + legacy 3-part hash compatibility
    new_hash = hash_password("s3cret")
    assert new_hash.startswith("pbkdf2_sha256$310000$")
    assert verify_password("s3cret", new_hash) is True
    assert verify_password("wrong", new_hash) is False

    legacy_salt = "0123456789abcdef0123456789abcdef"
    legacy_dk = hashlib.pbkdf2_hmac("sha256", b"legacy-pw", legacy_salt.encode("utf-8"), 120_000)
    legacy_hash = f"pbkdf2_sha256${legacy_salt}${legacy_dk.hex()}"
    assert verify_password("legacy-pw", legacy_hash) is True
    assert hmac.compare_digest(legacy_hash.split("$")[0], "pbkdf2_sha256")

    # 2. Control characters / newlines rejected on single-line models
    with pytest.raises(PydanticValidationError, match="control characters"):
        SourceUrlCreate(canonical_url="https://example.com/a\n## H")
    with pytest.raises(PydanticValidationError, match="control characters"):
        TitleCreate(name="Bad\nTitle")

    # 3. Unauthenticated /api/v1/health hides stats; token-login session revoked on token deletion
    monkeypatch.setattr(app_mod, "MAX_UPLOAD_BODY_BYTES", 512)
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        allow_anon_read=False,
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_sec_admin",
    )
    app = create_app(cfg)
    anon = TestClient(app)
    h_anon = anon.get("/api/v1/health")
    assert h_anon.status_code == 200
    assert h_anon.json() == {"status": "ok"}

    admin_hdr = {"Authorization": "Bearer mk_sec_admin"}
    h_auth = anon.get("/api/v1/health", headers=admin_hdr)
    assert h_auth.status_code == 200
    assert "stats" in h_auth.json()

    # Create author + API token, log in via Web POST /login with token, verify cookie works then dies on delete_token
    u_author = anon.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "eve", "display_name": "Eve", "role": "author", "password": "epw"},
    ).json()
    tok_info = anon.post(
        f"/api/v1/users/{u_author['id']}/tokens",
        headers=admin_hdr,
        json={"name": "web-tok"},
    ).json()

    browser = TestClient(app)
    login_resp = browser.post(
        "/login",
        data={"token": tok_info["token"], "next": "/manage/titles"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    assert browser.get("/manage/titles").status_code == 200

    # Oversized upload aborted with 413 at ASGI limit layer
    big_upload = browser.post(
        "/api/v1/sources/upload",
        files={"file": ("big.txt", b"x" * 1024, "text/plain")},
    )
    assert big_upload.status_code == 413

    del_tok = anon.delete(f"/api/v1/tokens/{tok_info['id']}", headers=admin_hdr)
    assert del_tok.status_code == 200
    assert browser.get("/manage/titles", follow_redirects=False).status_code == 303
