"""Tests for the Jinja2 Web UI (wiki rendering, source viewer, search, title & user management)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from makulore.config import ServerConfig
from makulore.server.app import create_app


def test_web_ui_wiki_rendering_source_viewer_and_search(tmp_path: Path) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        allow_anon_read=False,
        admin_user="admin",
        admin_password="pw123",
        admin_token="mk_web_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)

    # Unauthenticated GET / redirects to /login
    r_unauth = client.get("/", follow_redirects=False)
    assert r_unauth.status_code == 303
    assert "/login" in r_unauth.headers["location"]

    # Login via form
    r_login = client.post(
        "/login",
        data={"username": "admin", "password": "pw123", "next": "/"},
        follow_redirects=False,
    )
    assert r_login.status_code == 303
    assert "makulore_session" in r_login.cookies

    # Create Title via Web UI form
    r_create = client.post(
        "/manage/titles/new",
        data={
            "name": "Deploy Guide",
            "folder_path": "ops",
            "slug": "deploy-guide",
            "description": "How to deploy services",
            "system_prompt": "Extract deploy commands.",
        },
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    assert r_create.headers["location"] == "/kb/ops/deploy-guide"

    # Upload a source and commit a record via API
    hdr = {"Authorization": "Bearer mk_web_admin"}
    up = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("runbook.txt", b"Run `kubectl apply -f k8s/`", "text/plain")},
        data={"title": "Runbook Notes", "parsed_markdown": "Run `kubectl apply -f k8s/`"},
    )
    src_uuid = up.json()["uuid"]

    commit = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src_uuid,
            "entries": [
                {
                    "title_ref": "ops/deploy-guide",
                    "heading_path": ["Kubernetes"],
                    "content_md": "Deploy with `kubectl apply -f k8s/`.",
                    "locator": "Line 1",
                    "source_uuid": src_uuid,
                }
            ],
        },
    )
    rec_uuid = commit.json()["created_records"][0]["uuid"]

    # Wiki page auto-converts .md to HTML and embeds source link + record anchor + working TOC
    wiki_page = client.get("/kb/ops/deploy-guide")
    assert wiki_page.status_code == 200
    assert '<h2 id="kubernetes">Kubernetes</h2>' in wiki_page.text
    assert 'href="#kubernetes"' in wiki_page.text
    assert f'id="rec-{rec_uuid}"' in wiki_page.text
    assert f'/sources/{src_uuid}' in wiki_page.text

    # Manage mode shows edit controls; Raw mode shows raw markdown
    manage_page = client.get("/kb/ops/deploy-guide?mode=manage")
    assert manage_page.status_code == 200
    assert f"/records/{rec_uuid}/edit" in manage_page.text

    raw_page = client.get("/kb/ops/deploy-guide?mode=raw")
    assert raw_page.status_code == 200
    assert "title_id:" in raw_page.text

    # Source viewer shows preview, linked record, and download button
    src_page = client.get(f"/sources/{src_uuid}")
    assert src_page.status_code == 200
    assert "Runbook Notes" in src_page.text
    assert f"/sources/{src_uuid}/raw?download=1" in src_page.text
    assert "/kb/ops/deploy-guide" in src_page.text

    # Web UI raw view & download routes
    raw_inline = client.get(f"/sources/{src_uuid}/raw")
    assert raw_inline.status_code == 200
    assert raw_inline.content == b"Run `kubectl apply -f k8s/`"
    assert "inline" in raw_inline.headers.get("content-disposition", "")
    assert raw_inline.headers.get("x-content-type-options") == "nosniff"

    raw_dl = client.get(f"/sources/{src_uuid}/raw?download=1")
    assert raw_dl.status_code == 200
    assert raw_dl.content == b"Run `kubectl apply -f k8s/`"
    assert "attachment" in raw_dl.headers.get("content-disposition", "")

    pdf_up = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("spec.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
        data={"title": "Spec PDF", "parsed_markdown": "## Page 1\nSpec"},
    )
    pdf_uuid = pdf_up.json()["uuid"]
    pdf_viewer = client.get(f"/sources/{pdf_uuid}")
    assert pdf_viewer.status_code == 200
    assert f'<iframe src="/sources/{pdf_uuid}/raw"' in pdf_viewer.text

    pdf_raw = client.get(f"/sources/{pdf_uuid}/raw")
    assert pdf_raw.status_code == 200
    assert pdf_raw.headers.get("content-type", "").startswith("application/pdf")
    assert "inline" in pdf_raw.headers.get("content-disposition", "")

    anon_client = TestClient(app)
    anon_raw = anon_client.get(f"/sources/{pdf_uuid}/raw", follow_redirects=False)
    assert anon_raw.status_code == 303
    assert "/login" in anon_raw.headers["location"]

    # Search page
    search_page = client.get("/search?q=kubectl")
    assert search_page.status_code == 200
    assert "ops/deploy-guide" in search_page.text

    # Folder shared prompt & description management via Web UI
    f_save = client.post(
        "/manage/folders/save",
        data={
            "path": "ops",
            "description": "Operations and deployment runbooks",
            "system_prompt": "Include rollback steps when present.",
        },
        follow_redirects=False,
    )
    assert f_save.status_code == 303

    folders_page = client.get("/manage/folders")
    assert folders_page.status_code == 200
    assert "Operations and deployment runbooks" in folders_page.text
    assert "Shared Prompt" not in folders_page.text
    assert "/manage/folders/new" in folders_page.text
    assert "/manage/folders/edit?path=ops" in folders_page.text
    assert "/manage/folders/quick" in folders_page.text
    assert 'oninput="filterManageTable(this)"' in folders_page.text
    assert ">Filter<" not in folders_page.text
    assert "Configure Folder" not in folders_page.text
    assert "Manage Titles" not in folders_page.text

    # Quick-add subfolder directly under ops
    f_quick = client.post(
        "/manage/folders/quick",
        data={"parent_path": "ops", "name": "k8s"},
        follow_redirects=False,
    )
    assert f_quick.status_code == 303
    folders_after_quick = client.get("/manage/folders")
    assert "ops/k8s" in folders_after_quick.text
    # Empty folder ops/k8s also renders in Knowledge Tree sidebar with quick-add & delete icons
    assert "tree-qf-ops_k8s" in folders_after_quick.text
    assert "tree-qt-ops_k8s" in folders_after_quick.text
    assert 'aria-label="Add subfolder"' in folders_after_quick.text
    assert 'aria-label="Add title in this folder"' in folders_after_quick.text
    assert 'aria-label="Add title in same folder"' in folders_after_quick.text
    assert "tree-type-folder" in folders_after_quick.text
    assert "tree-type-title" in folders_after_quick.text
    # Delete icon appears only for empty non-root folder ops/k8s, not for ops or root
    assert '<input type="hidden" name="path" value="ops/k8s">' in folders_after_quick.text
    assert '<input type="hidden" name="path" value="ops">' not in folders_after_quick.text
    assert '<input type="hidden" name="path" value="">' not in folders_after_quick.text

    # Sidebar live search is under Knowledge Tree; root folder is shown with actions and never deletable
    dash = client.get("/")
    assert dash.status_code == 200
    assert 'id="sidebar-search-input"' in dash.text
    assert 'id="layout-splitter"' in dash.text
    assert 'role="separator"' in dash.text
    assert "/static/style.css?v=19" in dash.text
    assert "/static/app.js?v=19" in dash.text
    assert client.get("/static/app.js").status_code == 200
    assert 'class="search-form"' not in dash.text
    assert 'href="/manage/folders/edit?path="' in dash.text
    assert 'title="Add subfolder in (root)"' in dash.text
    assert 'title="Add title in (root)"' in dash.text
    assert '<input type="hidden" name="path" value="">' not in dash.text
    assert ">+ Title<" not in dash.text

    # Quick-add from sidebar preserves return_to redirect
    f_quick_sidebar = client.post(
        "/manage/folders/quick",
        data={"parent_path": "ops", "name": "helm", "return_to": "/"},
        follow_redirects=False,
    )
    assert f_quick_sidebar.status_code == 303
    assert f_quick_sidebar.headers["location"] == "/"
    assert (
        client.post(
            "/manage/folders/delete",
            data={"path": "ops/helm", "return_to": "/"},
            follow_redirects=False,
        ).headers["location"]
        == "/"
    )

    # Deleting non-empty folder ops fails cleanly; deleting empty ops/k8s succeeds
    f_del_nonempty = client.post(
        "/manage/folders/delete", data={"path": "ops"}, follow_redirects=False
    )
    assert f_del_nonempty.status_code == 303
    assert "error=" in f_del_nonempty.headers["location"]

    f_del_empty = client.post(
        "/manage/folders/delete", data={"path": "ops/k8s"}, follow_redirects=False
    )
    assert f_del_empty.status_code == 303
    assert "msg=" in f_del_empty.headers["location"]
    assert "ops/k8s" not in client.get("/manage/folders").text

    folders_filtered = client.get("/manage/folders?q=ops")
    assert folders_filtered.status_code == 200
    assert "Operations and deployment runbooks" in folders_filtered.text
    assert "<code>(root)</code>" not in folders_filtered.text

    titles_page = client.get("/manage/titles")
    assert titles_page.status_code == 200
    assert "/manage/titles/quick" in titles_page.text
    assert 'oninput="filterManageTable(this)"' in titles_page.text
    assert ">Filter<" not in titles_page.text
    assert "Folder Prompts" not in titles_page.text
    assert "Re-sync All .md Files" not in titles_page.text

    # Quick-add title directly inside row's folder_path
    t_quick = client.post(
        "/manage/titles/quick",
        data={"folder_path": "ops", "name": "Rollback Checklist"},
        follow_redirects=False,
    )
    assert t_quick.status_code == 303
    assert (tmp_path / "data" / "kb" / "ops" / "rollback-checklist.md").exists()

    titles_filtered = client.get("/manage/titles?q=deploy")
    assert titles_filtered.status_code == 200
    assert "ops/deploy-guide" in titles_filtered.text

    titles_empty = client.get("/manage/titles?q=nonexistent-xyz")
    assert titles_empty.status_code == 200
    assert 'No titles match "nonexistent-xyz".' in titles_empty.text
    assert "How to deploy services" not in titles_empty.text

    assert client.get("/manage/folders/new").status_code == 200
    f_edit_page = client.get("/manage/folders/edit?path=ops")
    assert f_edit_page.status_code == 200
    assert "Include rollback steps when present." in f_edit_page.text

    wiki_with_inherited = client.get("/kb/ops/deploy-guide")
    assert wiki_with_inherited.status_code == 200
    assert "Include rollback steps when present." in wiki_with_inherited.text
    assert "inherited folder rule" in wiki_with_inherited.text

    # Admin creates an author user via /manage/users/new, edits via /manage/users/{id}/edit
    assert client.get("/manage/users/new").status_code == 200
    r_new_user = client.post(
        "/manage/users/new",
        data={
            "username": "carol",
            "display_name": "Carol",
            "email": "carol@example.com",
            "role": "author",
            "password": "carol-pw-1",
        },
        follow_redirects=False,
    )
    assert r_new_user.status_code == 303

    users_list = client.get("/api/v1/users", headers=hdr).json()
    carol = next(u for u in users_list if u["username"] == "carol")

    users_page = client.get("/manage/users")
    assert users_page.status_code == 200
    assert "/manage/users/new" in users_page.text
    assert 'oninput="filterManageTable(this)"' in users_page.text
    assert 'onclick="toggleQuickAdd' not in users_page.text
    assert f"/manage/users/{carol['id']}/edit" in users_page.text
    assert f"/manage/users/{carol['id']}/delete" in users_page.text
    assert "Active API Tokens" not in users_page.text

    u_edit_page = client.get(f"/manage/users/{carol['id']}/edit")
    assert u_edit_page.status_code == 200
    assert "Set / Reset Password" in u_edit_page.text
    assert "API Tokens" in u_edit_page.text
    assert 'aria-label="Generate Token"' in u_edit_page.text
    assert "Set / Reset Password" in u_edit_page.text
    assert "API Tokens" in u_edit_page.text

    r_edit_user = client.post(
        f"/manage/users/{carol['id']}/edit",
        data={"display_name": "Carol Danvers", "email": "carol@team.com", "role": "author"},
        follow_redirects=False,
    )
    assert r_edit_user.status_code == 303

    r_reset_pw = client.post(
        f"/manage/users/{carol['id']}/password",
        data={"new_password": "carol-pw-2"},
        follow_redirects=False,
    )
    assert r_reset_pw.status_code == 303

    # Admin token created for admin so we can verify member cannot revoke admin's token
    admin_me = client.get("/api/v1/me", headers=hdr).json()
    admin_tok = client.post(
        f"/api/v1/users/{admin_me['id']}/tokens",
        headers=hdr,
        json={"name": "admin-extra"},
    ).json()

    # Log in as Carol using reset password and manage self-service /account
    carol_client = TestClient(app)
    r_carol_login = carol_client.post(
        "/login",
        data={"username": "carol", "password": "carol-pw-2", "next": "/account"},
        follow_redirects=False,
    )
    assert r_carol_login.status_code == 303

    acct_page = carol_client.get("/account")
    assert acct_page.status_code == 200
    assert "Carol Danvers" in acct_page.text

    # Carol cannot access admin /manage/users or revoke admin's token
    assert carol_client.get("/manage/users").status_code == 403
    assert carol_client.post(f"/account/tokens/{admin_tok['id']}/revoke").status_code == 403

    # Carol updates own profile, changes own password, creates & revokes own token
    assert (
        carol_client.post(
            "/account/profile",
            data={"display_name": "Carol D.", "email": "carol.d@team.com"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        carol_client.post(
            "/account/password",
            data={
                "current_password": "carol-pw-2",
                "new_password": "carol-pw-3",
                "confirm_password": "carol-pw-3",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    r_carol_tok = carol_client.post(
        "/account/tokens", data={"name": "carol-cli"}, follow_redirects=False
    )
    assert r_carol_tok.status_code == 303
    assert "new_token=" not in r_carol_tok.headers["location"]
    assert "new_token_id=" in r_carol_tok.headers["location"]
    assert "makulore_flash_token" in r_carol_tok.cookies

    # Following the redirect displays the full token once from the signed flash cookie
    acct_after_tok = carol_client.get(r_carol_tok.headers["location"])
    assert acct_after_tok.status_code == 200
    assert 'class="token-full"' in acct_after_tok.text
    assert 'aria-label="Copy token"' in acct_after_tok.text
    assert 'aria-label="Revoke token"' in acct_after_tok.text
    assert 'data-copy-text="mk_' in acct_after_tok.text

    # Revisiting /account later masks the token prefix and hides the one-time copy button
    acct_revisit = carol_client.get("/account")
    assert acct_revisit.status_code == 200
    assert 'aria-label="Copy token"' not in acct_revisit.text
    assert 'aria-label="Revoke token"' in acct_revisit.text

    # Changing password keeps the active session refreshed while invalidating an older session cookie
    old_cookie = carol_client.cookies.get("makulore_session")
    assert old_cookie
    r_pw = carol_client.post(
        "/account/password",
        data={
            "current_password": "carol-pw-3",
            "new_password": "carol-pw-4",
            "confirm_password": "carol-pw-4",
        },
        follow_redirects=False,
    )
    assert r_pw.status_code == 303
    assert carol_client.get("/account").status_code == 200

    stale_client = TestClient(app)
    stale_client.cookies.set("makulore_session", old_cookie)
    assert stale_client.get("/account", follow_redirects=False).status_code == 303

    # Admin deletes Carol via /manage/users
    assert (
        client.post(f"/manage/users/{carol['id']}/delete", follow_redirects=False).status_code
        == 303
    )


def test_delete_title_and_folder_redirects_safely(tmp_path: Path) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        allow_anon_read=False,
        admin_user="admin",
        admin_password="pw123",
        admin_token="mk_web_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)

    client.post(
        "/login",
        data={"username": "admin", "password": "pw123", "next": "/"},
        follow_redirects=False,
    )
    hdr = {"Authorization": "Bearer mk_web_admin"}

    # Create two empty titles under a folder and an empty folder
    t1 = client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"name": "Empty Note One", "folder_path": "npi/abc"},
    ).json()
    t2 = client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"name": "Empty Note Two", "folder_path": "npi/abc"},
    ).json()
    client.put(
        "/api/v1/folders",
        headers=hdr,
        json={"path": "npi/empty", "description": "Temp"},
    )

    # 1. Deleting a Title while on /manage/titles/{id}/edit redirects safely to /manage/titles
    r_del_from_edit = client.post(
        f"/manage/titles/{t1['id']}/delete",
        data={"return_to": f"/manage/titles/{t1['id']}/edit"},
        follow_redirects=False,
    )
    assert r_del_from_edit.status_code == 303
    assert r_del_from_edit.headers["location"].startswith("/manage/titles?msg=")
    assert client.get(r_del_from_edit.headers["location"]).status_code == 200

    # 2. Deleting a Title while on /kb/{full_path} redirects safely to /
    r_del_from_kb = client.post(
        f"/manage/titles/{t2['id']}/delete",
        data={"return_to": f"/kb/{t2['full_path']}"},
        follow_redirects=False,
    )
    assert r_del_from_kb.status_code == 303
    assert r_del_from_kb.headers["location"] == "/"
    assert client.get("/").status_code == 200

    # 3. Deleting an already-deleted Title does not 500
    r_del_again = client.post(
        f"/manage/titles/{t1['id']}/delete",
        data={"return_to": "/manage/titles"},
        follow_redirects=False,
    )
    assert r_del_again.status_code == 303
    assert r_del_again.headers["location"] == "/manage/titles"

    # 4. Visiting edit page of a nonexistent/deleted Title returns 404 cleanly instead of 500
    assert client.get(f"/manage/titles/{t1['id']}/edit").status_code == 404
    assert (
        client.post(
            f"/manage/titles/{t1['id']}/edit",
            data={"name": "Ghost", "folder_path": "npi/abc"},
        ).status_code
        == 404
    )

    # Open redirect protection on login_page / login_submit
    r_login_redir = client.post(
        "/login",
        data={"username": "admin", "password": "pw123", "next": "//evil.example"},
        follow_redirects=False,
    )
    assert r_login_redir.status_code == 303
    assert r_login_redir.headers["location"] == "/"

    # Titles with apostrophes render safely via data-confirm (no broken inline JS), and folder IDs don't collide
    client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"name": "User's Guide", "folder_path": "team/v1"},
    )
    client.put("/api/v1/folders", headers=hdr, json={"path": "team.v1", "description": "dot"})
    client.put("/api/v1/folders", headers=hdr, json={"path": "team_v1", "description": "underscore"})
    titles_mgmt = client.get("/manage/titles")
    assert titles_mgmt.status_code == 200
    assert "onsubmit=\"return confirm(" not in titles_mgmt.text
    assert "data-confirm=\"Delete title User&#39;s Guide" in titles_mgmt.text

    # Distinct folders team/v1, team.v1, and team_v1 get unique DOM quick-add panel IDs
    import re as _re

    qf_ids = _re.findall(r'id="(tree-qf-[^"]+)"', titles_mgmt.text)
    assert len(qf_ids) == len(set(qf_ids))

    # 5. Deleting an empty folder while on /manage/folders/edit redirects to /manage/folders
    r_del_folder = client.post(
        "/manage/folders/delete",
        data={"path": "npi/empty", "return_to": "/manage/folders/edit"},
        follow_redirects=False,
    )
    assert r_del_folder.status_code == 303
    assert r_del_folder.headers["location"].startswith("/manage/folders?msg=")
    assert client.get(r_del_folder.headers["location"]).status_code == 200


def test_manage_sources_ui_rename_and_delete(tmp_path: Path) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_src_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)

    hdr = {"Authorization": "Bearer mk_src_admin"}
    client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "docs", "name": "Guide"},
    )
    up = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("notes.txt", b"Original note bytes", "text/plain")},
        data={"title": "Initial Notes", "parsed_markdown": "Original note bytes"},
    )
    assert up.status_code == 201
    src_uuid = up.json()["uuid"]
    stored_relpath = up.json()["stored_relpath"]
    assert stored_relpath
    assert (cfg.uploads_dir / stored_relpath).exists()

    commit = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src_uuid,
            "entries": [
                {
                    "title_ref": "docs/guide",
                    "heading_path": ["Overview", "Details"],
                    "content_md": "Key operational detail.",
                    "source_uuid": src_uuid,
                }
            ],
        },
    )
    assert commit.status_code == 201

    # /manage/sources page lists the uploaded source and links from topbar
    mgmt = client.get("/manage/sources")
    assert mgmt.status_code == 200
    assert 'href="/manage/sources"' in mgmt.text
    assert "Initial Notes" in mgmt.text
    assert f"/sources/{src_uuid}/raw?download=1" in mgmt.text

    # REST API list_sources & PATCH rename
    api_list = client.get("/api/v1/sources", headers=hdr)
    assert api_list.status_code == 200
    assert any(item["uuid"] == src_uuid for item in api_list.json())

    api_ren = client.patch(
        f"/api/v1/sources/{src_uuid}",
        headers=hdr,
        json={"title": "API Renamed Notes"},
    )
    assert api_ren.status_code == 200
    assert api_ren.json()["title"] == "API Renamed Notes"

    # Rename source via Web UI -> updates source viewer and synced Wiki .md
    ren = client.post(
        f"/manage/sources/{src_uuid}/edit",
        data={"title": "Renamed Notes"},
        follow_redirects=False,
    )
    assert ren.status_code == 303
    assert "Renamed%20source" in ren.headers["location"]

    wiki_after_rename = client.get("/kb/docs/guide")
    assert "Renamed Notes" in wiki_after_rename.text

    # Delete source via Web UI -> unlinks file on disk, cascades record, prunes empty headings
    src_detail = client.get(f"/sources/{src_uuid}")
    assert f'/manage/sources/{src_uuid}/delete' in src_detail.text

    dele = client.post(
        f"/manage/sources/{src_uuid}/delete",
        follow_redirects=False,
    )
    assert dele.status_code == 303
    assert not (cfg.uploads_dir / stored_relpath).exists()
    assert client.get(f"/sources/{src_uuid}").status_code == 404

    wiki_after_delete = client.get("/kb/docs/guide")
    assert "Overview" not in wiki_after_delete.text
    assert "Details" not in wiki_after_delete.text
    assert "Key operational detail." not in wiki_after_delete.text


def test_wiki_heading_font_hierarchy_and_toc_reorder(tmp_path: Path) -> None:
    import re as _re

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        allow_anon_read=True,
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_toc_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)

    css_text = client.get("/static/style.css").text
    wiki_sizes: list[float] = []
    for lvl in range(1, 7):
        m = _re.search(rf"\.wiki-body\s+h{lvl}\s*\{{[^}}]*font-size:\s*([0-9.]+)rem", css_text)
        assert m is not None, f"Missing .wiki-body h{lvl} font-size rule"
        wiki_sizes.append(float(m.group(1)))
    assert wiki_sizes == sorted(wiki_sizes, reverse=True)
    assert len(set(wiki_sizes)) == 6

    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_toc_admin"}
    t = client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "eng", "name": "Architecture"},
    ).json()
    src = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("arch.txt", b"Architecture notes", "text/plain")},
        data={"title": "Arch Notes", "parsed_markdown": "Architecture notes"},
    ).json()

    commit = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": "eng/architecture",
                    "heading_path": ["First", "Child A"],
                    "content_md": "Fact A.",
                    "source_uuid": src["uuid"],
                },
                {
                    "title_ref": "eng/architecture",
                    "heading_path": ["First", "Child B"],
                    "content_md": "Fact B.",
                    "source_uuid": src["uuid"],
                },
                {
                    "title_ref": "eng/architecture",
                    "heading_path": ["Second"],
                    "content_md": "Fact Second.",
                    "source_uuid": src["uuid"],
                },
            ],
        },
    )
    assert commit.status_code == 201

    detail_before = client.get("/api/v1/titles/eng/architecture", headers=hdr).json()
    h_first = detail_before["headings"][0]
    h_second = detail_before["headings"][1]
    assert [h["name"] for h in detail_before["headings"]] == ["First", "Second"]
    child_a, child_b = h_first["children"]

    # Reorder top-level headings: Second before First
    re_top = client.put(
        f"/api/v1/titles/{t['id']}/headings/reorder",
        json={"parent_heading_id": None, "heading_ids": [h_second["id"], h_first["id"]]},
    )
    assert re_top.status_code == 200

    # Reorder nested child headings under First: Child B before Child A
    re_sub = client.put(
        f"/api/v1/titles/{t['id']}/headings/reorder",
        json={"parent_heading_id": h_first["id"], "heading_ids": [child_b["id"], child_a["id"]]},
    )
    assert re_sub.status_code == 200

    # Verify DB & synced Markdown reflect the new order
    detail_after = client.get("/api/v1/titles/eng/architecture", headers=hdr).json()
    assert [h["name"] for h in detail_after["headings"]] == ["Second", "First"]
    assert [c["name"] for c in detail_after["headings"][1]["children"]] == ["Child B", "Child A"]

    md_text = (cfg.kb_dir / "eng" / "architecture.md").read_text(encoding="utf-8")
    assert md_text.index("## Second") < md_text.index("## First")
    assert md_text.index("### Child B") < md_text.index("### Child A")

    # Authenticated wiki page renders new order & draggable TOC items; anonymous omits draggable
    wiki_auth = client.get("/kb/eng/architecture")
    assert wiki_auth.status_code == 200
    assert 'draggable="true"' in wiki_auth.text
    assert wiki_auth.text.index('href="#second"') < wiki_auth.text.index('href="#first"')

    anon_client = TestClient(app)
    wiki_anon = anon_client.get("/kb/eng/architecture")
    assert wiki_anon.status_code == 200
    assert 'draggable="true"' not in wiki_anon.text

    # Invalid/mismatched heading ID is rejected with 422
    bad_reorder = client.put(
        f"/api/v1/titles/{t['id']}/headings/reorder",
        json={"parent_heading_id": None, "heading_ids": [child_a["id"]]},
    )
    assert bad_reorder.status_code == 422

    # Cross-parent & cross-level heading moves via /headings/move:
    # 1. Nest top-level Second under First
    mv_nest = client.put(
        f"/api/v1/titles/{t['id']}/headings/move",
        json={"heading_id": h_second["id"], "new_parent_heading_id": h_first["id"]},
    )
    assert mv_nest.status_code == 200
    md_nested = (cfg.kb_dir / "eng" / "architecture.md").read_text(encoding="utf-8")
    assert "### Second" in md_nested

    # 2. Move Child A from First under Second (becomes #### Child A)
    mv_cross = client.put(
        f"/api/v1/titles/{t['id']}/headings/move",
        json={"heading_id": child_a["id"], "new_parent_heading_id": h_second["id"], "position": 0},
    )
    assert mv_cross.status_code == 200
    md_cross = (cfg.kb_dir / "eng" / "architecture.md").read_text(encoding="utf-8")
    assert "#### Child A" in md_cross
    hits_a = client.get("/api/v1/search?q=Fact%20A", headers=hdr).json()
    assert any(h["heading_path"] == "First > Second > Child A" for h in hits_a)

    # 3. Promote Child A back to root level at position 0 (becomes ## Child A)
    mv_root = client.put(
        f"/api/v1/titles/{t['id']}/headings/move",
        json={"heading_id": child_a["id"], "new_parent_heading_id": None, "position": 0},
    )
    assert mv_root.status_code == 200
    detail_promo = client.get("/api/v1/titles/eng/architecture", headers=hdr).json()
    assert [h["name"] for h in detail_promo["headings"]] == ["Child A", "First"]
    md_promo = (cfg.kb_dir / "eng" / "architecture.md").read_text(encoding="utf-8")
    assert "## Child A" in md_promo

    # 4. Cannot move First inside its descendant Second (422)
    bad_cycle = client.put(
        f"/api/v1/titles/{t['id']}/headings/move",
        json={"heading_id": h_first["id"], "new_parent_heading_id": h_second["id"]},
    )
    assert bad_cycle.status_code == 422

    # 5. Moving a same-named heading under a parent that already has that name returns 409
    commit_dup_name = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": "eng/architecture",
                    "heading_path": ["Parent X", "Child B"],
                    "content_md": "Fact X-B.",
                    "source_uuid": src["uuid"],
                }
            ],
        },
    )
    assert commit_dup_name.status_code == 201
    detail_dup = client.get("/api/v1/titles/eng/architecture", headers=hdr).json()
    parent_x = next(h for h in detail_dup["headings"] if h["name"] == "Parent X")
    dup_child_b = parent_x["children"][0]
    bad_dup = client.put(
        f"/api/v1/titles/{t['id']}/headings/move",
        json={"heading_id": dup_child_b["id"], "new_parent_heading_id": h_first["id"]},
    )
    assert bad_dup.status_code == 409


def test_curate_records_superseded_by_and_cancel(tmp_path: Path) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_curate_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)

    hdr = {"Authorization": "Bearer mk_curate_admin"}
    client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "ops", "name": "Tokens"},
    )
    src = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("tokens.txt", b"Token expiry rules", "text/plain")},
        data={"title": "Token Policy", "parsed_markdown": "Token expiry rules"},
    ).json()
    commit = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": "ops/tokens",
                    "heading_path": ["Expiry"],
                    "content_md": "Access tokens expire in 15m.",
                    "source_uuid": src["uuid"],
                },
                {
                    "title_ref": "ops/tokens",
                    "heading_path": ["Expiry"],
                    "content_md": "Access tokens expire in 5m.",
                    "source_uuid": src["uuid"],
                },
            ],
        },
    )
    assert commit.status_code == 201
    rec1, rec2 = commit.json()["created_records"]

    wiki_default = client.get("/kb/ops/tokens")
    assert wiki_default.status_code == 200
    assert "data-active-only-toggle" not in wiki_default.text

    manage = client.get("/kb/ops/tokens?mode=manage")
    assert manage.status_code == 200
    assert "data-active-only-toggle" in manage.text
    assert "Show active only" in manage.text
    assert 'data-url-off="/kb/ops/tokens?mode=manage&active_only=0"' in manage.text
    assert 'name="superseded_by_uuid"' in manage.text
    assert "data-superseded-combobox" in manage.text
    assert "data-superseded-input" in manage.text
    assert 'placeholder="— None —"' in manage.text
    assert 'type="reset" data-cancel-edit' in manage.text
    assert rec2["uuid"][:8] in manage.text

    # Manually mark rec1 as superseded by rec2 via Curate Records form
    resp_sup = client.post(
        f"/records/{rec1['uuid']}/edit",
        data={
            "content_md": rec1["content_md"],
            "locator": "",
            "title_id": rec1["title_id"],
            "heading_path_str": "Expiry",
            "status_val": "superseded",
            "superseded_by_uuid": rec2["uuid"],
            "active_only": "0",
        },
        follow_redirects=False,
    )
    assert resp_sup.status_code == 303
    assert "active_only=0" in resp_sup.headers["location"]

    # Active-only mode (default) hides superseded rec1 while keeping active rec2
    active_manage = client.get("/kb/ops/tokens?mode=manage")
    assert active_manage.status_code == 200
    assert f'id="rec-{rec1["uuid"]}"' not in active_manage.text
    assert f'id="rec-{rec2["uuid"]}"' in active_manage.text
    assert "data-active-only-toggle" in active_manage.text
    toggle_tag = active_manage.text.split("data-active-only-toggle", 1)[1].split(">", 1)[0]
    assert "checked" in toggle_tag

    # Switching active-only OFF shows both rec1 and rec2, with pre-populated combobox value
    all_manage = client.get("/kb/ops/tokens?mode=manage&active_only=0")
    assert all_manage.status_code == 200
    assert f'id="rec-{rec1["uuid"]}"' in all_manage.text
    assert f'id="rec-{rec2["uuid"]}"' in all_manage.text
    assert f'Superseded by <a href="#rec-{rec2["uuid"]}">{rec2["uuid"][:8]}</a>' in all_manage.text
    assert f'data-initial-value="{rec2["uuid"]}"' in all_manage.text
    assert f'value="{rec2["uuid"][:8]}' in all_manage.text
    toggle_off_tag = all_manage.text.split("data-active-only-toggle", 1)[1].split(">", 1)[0]
    assert "checked" not in toggle_off_tag

    # Backwards-compatible ?history=1 alias still shows inactive records
    hist_page = client.get("/kb/ops/tokens?mode=manage&history=1")
    assert hist_page.status_code == 200
    assert f'id="rec-{rec1["uuid"]}"' in hist_page.text
    assert f'Superseded by <a href="#rec-{rec2["uuid"]}">{rec2["uuid"][:8]}</a>' in hist_page.text

    # Switching back to active clears superseded_by_uuid
    resp_act = client.post(
        f"/records/{rec1['uuid']}/edit",
        data={
            "content_md": rec1["content_md"],
            "locator": "",
            "title_id": rec1["title_id"],
            "heading_path_str": "Expiry",
            "status_val": "active",
            "superseded_by_uuid": rec2["uuid"],
        },
        follow_redirects=False,
    )
    assert resp_act.status_code == 303
    detail = client.get("/api/v1/titles/ops/tokens", headers=hdr).json()
    reloaded_rec1 = next(
        r for r in detail["headings"][0]["records"] if r["uuid"] == rec1["uuid"]
    )
    assert reloaded_rec1["status"] == "active"
    assert reloaded_rec1["superseded_by_uuid"] is None

    # Reader role cannot view Curate Records tab/mode, reorder TOC, or edit/delete records
    client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "ro", "display_name": "Read Only", "role": "reader", "password": "ropw"},
    )
    reader_client = TestClient(app)
    reader_client.post("/login", data={"username": "ro", "password": "ropw"}, follow_redirects=False)

    reader_wiki = reader_client.get("/kb/ops/tokens")
    assert reader_wiki.status_code == 200
    assert "Curate Records" not in reader_wiki.text
    assert 'draggable="true"' not in reader_wiki.text

    reader_manage = reader_client.get("/kb/ops/tokens?mode=manage", follow_redirects=False)
    assert reader_manage.status_code == 303
    assert reader_manage.headers["location"] == "/kb/ops/tokens"

    assert (
        reader_client.post(
            f"/records/{rec1['uuid']}/edit",
            data={
                "content_md": "hack",
                "locator": "",
                "title_id": rec1["title_id"],
                "heading_path_str": "Expiry",
                "status_val": "active",
            },
        ).status_code
        == 403
    )
    assert reader_client.post(f"/records/{rec1['uuid']}/delete").status_code == 403


def test_curation_history_tracks_when_who_and_what_changed(tmp_path: Path) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_hist_admin",
    )
    app = create_app(cfg)
    admin_client = TestClient(app)
    admin_client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr_admin = {"Authorization": "Bearer mk_hist_admin"}

    t1 = admin_client.post(
        "/api/v1/titles",
        headers=hdr_admin,
        json={"folder_path": "eng", "name": "Runbook", "description": "Initial desc"},
    ).json()
    t2 = admin_client.post(
        "/api/v1/titles",
        headers=hdr_admin,
        json={"folder_path": "ops", "name": "Archive"},
    ).json()

    # Create an author and a reader user
    admin_client.post(
        "/api/v1/users",
        headers=hdr_admin,
        json={"username": "alice", "display_name": "Alice Author", "role": "author", "password": "apw"},
    )
    admin_client.post(
        "/api/v1/users",
        headers=hdr_admin,
        json={"username": "bob", "display_name": "Bob Reader", "role": "reader", "password": "bpw"},
    )
    author_client = TestClient(app)
    author_client.post("/login", data={"username": "alice", "password": "apw"}, follow_redirects=False)
    reader_client = TestClient(app)
    reader_client.post("/login", data={"username": "bob", "password": "bpw"}, follow_redirects=False)

    # 1. Ingestion logs 'ingested' event with actor='admin', heading, source_title, content_md
    src = admin_client.post(
        "/api/v1/sources/upload",
        headers=hdr_admin,
        files={"file": ("deploy.txt", b"Deploy step", "text/plain")},
        data={"title": "Deploy Doc", "parsed_markdown": "Deploy step"},
    ).json()
    initial_lines = [f"Line {i}" for i in range(1, 13)]
    initial_lines[5] = "Line 6: Run `make init`."
    initial_content = "\n".join(initial_lines)
    edited_lines = list(initial_lines)
    edited_lines[5] = "Line 6: Run `make bootstrap`."
    edited_content = "\n".join(edited_lines)

    commit = admin_client.post(
        "/api/v1/ingest/commit",
        headers=hdr_admin,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": "eng/runbook",
                    "heading_path": ["Setup"],
                    "content_md": initial_content,
                    "source_uuid": src["uuid"],
                },
                {
                    "title_ref": "eng/runbook",
                    "heading_path": ["Verify"],
                    "content_md": "Run `make check`.",
                    "source_uuid": src["uuid"],
                },
            ],
        },
    ).json()
    rec1, rec2 = commit["created_records"]

    # Heading creations from ingestion are logged as heading 'created' events
    t1_after_ingest = admin_client.get(
        f"/api/v1/history/titles/{t1['id']}", headers=hdr_admin
    ).json()
    created_heading_names = {
        e["changes"].get("heading")
        for e in t1_after_ingest
        if e["entity_type"] == "heading" and e["action"] == "created"
    }
    assert created_heading_names == {"Setup", "Verify"}

    # 2. Author alice edits rec1 (single middle line + heading + status + superseded_by) -> logs compact diff as alice
    r_edit = author_client.post(
        f"/records/{rec1['uuid']}/edit",
        data={
            "content_md": edited_content,
            "locator": "Section 1",
            "title_id": t1["id"],
            "heading_path_str": "Setup / CLI",
            "status_val": "superseded",
            "superseded_by_uuid": rec2["uuid"],
            "active_only": "0",
        },
        follow_redirects=False,
    )
    assert r_edit.status_code == 303

    rec1_hist = admin_client.get(f"/api/v1/records/{rec1['uuid']}/history", headers=hdr_admin)
    assert rec1_hist.status_code == 200
    ev_list = rec1_hist.json()
    assert [e["action"] for e in ev_list] == ["edited", "ingested"]
    latest_edit = ev_list[0]
    assert latest_edit["actor"] == "alice"
    assert latest_edit["created_at"]
    assert "diff" in latest_edit["changes"]["content_md"]
    assert "old" not in latest_edit["changes"]["content_md"]
    patch = latest_edit["changes"]["content_md"]["diff"]
    assert "-Line 6: Run `make init`." in patch
    assert "+Line 6: Run `make bootstrap`." in patch
    assert "Line 1\n" not in patch and "Line 12" not in patch
    assert "preview" in ev_list[1]["changes"]
    assert "content_md" not in ev_list[1]["changes"]
    assert latest_edit["changes"]["heading"] == {"old": "Setup", "new": "Setup / CLI"}
    assert latest_edit["changes"]["status"] == {"old": "active", "new": "superseded"}
    assert latest_edit["changes"]["superseded_by_uuid"] == {
        "old": None,
        "new": rec2["uuid"],
    }

    # 3. No-op edit does NOT create an extra curation event
    r_noop = author_client.post(
        f"/records/{rec1['uuid']}/edit",
        data={
            "content_md": edited_content,
            "locator": "Section 1",
            "title_id": t1["id"],
            "heading_path_str": "Setup / CLI",
            "status_val": "superseded",
            "superseded_by_uuid": rec2["uuid"],
            "active_only": "0",
        },
        follow_redirects=False,
    )
    assert r_noop.status_code == 303
    assert len(admin_client.get(f"/api/v1/records/{rec1['uuid']}/history", headers=hdr_admin).json()) == 2

    # 4. Author alice reorders headings and moves heading -> logs 'reordered' & 'moved'
    detail_t1 = admin_client.get(
        "/api/v1/titles/eng/runbook?include_inactive=true", headers=hdr_admin
    ).json()
    h_setup, h_verify = detail_t1["headings"]
    assert author_client.put(
        f"/api/v1/titles/{t1['id']}/headings/reorder",
        json={"parent_heading_id": None, "heading_ids": [h_verify["id"], h_setup["id"]]},
    ).status_code == 200
    assert author_client.put(
        f"/api/v1/titles/{t1['id']}/headings/move",
        json={"heading_id": h_verify["id"], "new_parent_heading_id": h_setup["id"]},
    ).status_code == 200

    # 5. Admin updates title metadata and renames source -> logs 'updated' & 'renamed'
    assert admin_client.patch(
        f"/api/v1/titles/{t1['id']}",
        headers=hdr_admin,
        json={"description": "Updated desc"},
    ).status_code == 200
    assert admin_client.patch(
        f"/api/v1/sources/{src['uuid']}",
        headers=hdr_admin,
        json={"title": "Deploy Doc v2"},
    ).status_code == 200

    # 6. Author moves rec2 to t2 (ops/archive) -> logs 'moved_out' on t1 and 'edited' on t2
    assert author_client.post(
        f"/records/{rec2['uuid']}/edit",
        data={
            "content_md": rec2["content_md"],
            "locator": "",
            "title_id": t2["id"],
            "heading_path_str": "Migrated",
            "status_val": "active",
            "active_only": "1",
        },
        follow_redirects=False,
    ).status_code == 303

    t1_history = admin_client.get(f"/api/v1/history/titles/{t1['id']}", headers=hdr_admin).json()
    t1_actions = {e["action"] for e in t1_history}
    assert {
        "created",
        "ingested",
        "edited",
        "reordered",
        "moved",
        "updated",
        "renamed",
        "moved_out",
    }.issubset(t1_actions)
    assert any(
        e["entity_type"] == "heading"
        and e["action"] == "created"
        and e["changes"].get("heading") == "Setup / CLI"
        and e["actor"] == "alice"
        for e in t1_history
    )
    t2_history = admin_client.get(f"/api/v1/history/titles/{t2['id']}", headers=hdr_admin).json()
    assert any(e["action"] == "edited" and e["actor"] == "alice" for e in t2_history)

    # Curate Records page shows inline History (N) for records (check t1 before rec1 deletion, and t2)
    manage_t1 = author_client.get("/kb/eng/runbook?mode=manage&active_only=0")
    assert manage_t1.status_code == 200
    assert "History (2)" in manage_t1.text

    manage_t2 = author_client.get("/kb/ops/archive?mode=manage")
    assert manage_t2.status_code == 200
    assert "History (2)" in manage_t2.text
    assert "alice" in manage_t2.text

    # 7. Author deletes rec1 -> logs 'deleted' diff patch + auto-removed empty heading events
    assert author_client.post(
        f"/records/{rec1['uuid']}/delete",
        data={"return_to": "/kb/eng/runbook?mode=manage&active_only=0"},
        follow_redirects=False,
    ).status_code == 303
    rec1_hist_after_del = admin_client.get(
        f"/api/v1/records/{rec1['uuid']}/history", headers=hdr_admin
    ).json()
    assert rec1_hist_after_del[0]["action"] == "deleted"
    assert rec1_hist_after_del[0]["actor"] == "alice"
    assert "-Line 6: Run `make bootstrap`." in rec1_hist_after_del[0]["changes"]["content_md"]["diff"]

    t1_hist_after_del = admin_client.get(f"/api/v1/history/titles/{t1['id']}", headers=hdr_admin).json()
    assert any(
        e["entity_type"] == "heading" and e["action"] == "deleted" for e in t1_hist_after_del
    )

    # 8. Web UI History tab works for authors/admins, while readers are blocked from history
    hist_page = author_client.get("/kb/eng/runbook?mode=history")
    assert hist_page.status_code == 200
    assert "Curation History" in hist_page.text
    assert "diff-patch" in hist_page.text
    assert "diff-line-del" in hist_page.text
    assert "diff-line-add" in hist_page.text
    assert "alice" in hist_page.text
    assert "admin" in hist_page.text
    assert "-Line 6: Run `make init`." in hist_page.text
    assert "+Line 6: Run `make bootstrap`." in hist_page.text
    assert "Deploy Doc v2" in hist_page.text
    assert "-Initial desc" in hist_page.text
    assert "+Updated desc" in hist_page.text

    reader_hist_page = reader_client.get("/kb/eng/runbook?mode=history", follow_redirects=False)
    assert reader_hist_page.status_code == 303
    assert reader_hist_page.headers["location"] == "/kb/eng/runbook"

    assert (
        reader_client.get(f"/api/v1/history/titles/{t1['id']}").status_code == 403
    )
    assert (
        reader_client.get(f"/api/v1/records/{rec1['uuid']}/history").status_code == 403
    )


def test_folder_rename_via_web_ui_and_api(tmp_path: Path) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_fren_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_fren_admin"}

    client.put(
        "/api/v1/folders",
        headers=hdr,
        json={"path": "ops", "description": "Operations", "system_prompt": "Ops prompt"},
    )
    client.put(
        "/api/v1/folders",
        headers=hdr,
        json={"path": "ops/k8s", "description": "Clusters"},
    )
    client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "ops/k8s", "name": "Deployments"},
    )

    # Root folder edit keeps Path disabled; non-root folder edit shows editable path + original_path
    root_form = client.get("/manage/folders/edit?path=")
    assert root_form.status_code == 200
    assert "disabled" in root_form.text

    ops_form = client.get("/manage/folders/edit?path=ops")
    assert ops_form.status_code == 200
    assert '<input type="hidden" name="original_path" value="ops">' in ops_form.text
    assert '<input type="text" name="path" value="ops" required>' in ops_form.text

    # Rename ops -> infra via Web UI
    res_move = client.post(
        "/manage/folders/save",
        data={
            "original_path": "ops",
            "path": "infra",
            "description": "Infrastructure",
            "system_prompt": "Infra prompt",
        },
        follow_redirects=False,
    )
    assert res_move.status_code == 303
    assert "Moved%20folder%20ops%20to%20infra" in res_move.headers["location"]

    assert (cfg.kb_dir / "infra" / "k8s" / "deployments.md").exists()
    assert not (cfg.kb_dir / "ops").exists()
    assert client.get("/kb/infra/k8s/deployments").status_code == 200

    # Rename infra -> platform via REST API and reject collision with existing folder
    api_ren = client.post(
        "/api/v1/folders/rename",
        headers=hdr,
        json={"old_path": "infra", "new_path": "platform"},
    )
    assert api_ren.status_code == 200
    assert api_ren.json()["path"] == "platform"
    assert (cfg.kb_dir / "platform" / "k8s" / "deployments.md").exists()

    client.put("/api/v1/folders", headers=hdr, json={"path": "taken"})
    api_conflict = client.post(
        "/api/v1/folders/rename",
        headers=hdr,
        json={"old_path": "platform", "new_path": "taken"},
    )
    assert api_conflict.status_code == 409

    # Sidebar delete confirm on empty folder 'taken' has data-confirm and no stopPropagation blocking it
    dash_confirm = client.get("/")
    assert dash_confirm.status_code == 200
    assert 'data-confirm="Delete empty folder taken?"' in dash_confirm.text
    assert 'onsubmit="event.stopPropagation();"' not in dash_confirm.text


def test_archive_and_restore_title_web_ui_and_api(tmp_path: Path) -> None:
    """Archiving a Title removes it from sidebar/search/.md and shows banner/restore in Manage Titles & Wiki."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_arch_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_arch_admin"}

    title = client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "eng", "name": "Legacy Auth", "description": "Old OAuth notes"},
    ).json()
    src = client.post(
        "/api/v1/sources/url",
        headers=hdr,
        json={
            "canonical_url": "https://example.com/oauth",
            "title": "OAuth Notes",
            "parsed_markdown": "Deprecated endpoint details",
        },
    ).json()
    client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": "eng/legacy-auth",
                    "heading_path": ["Endpoints"],
                    "content_md": "Deprecated OAuth2 token exchange rule.",
                    "source_uuid": src["uuid"],
                }
            ],
        },
    )
    md_path = cfg.kb_dir / "eng" / "legacy-auth.md"
    assert md_path.exists()

    # Archive via Web UI
    arch_resp = client.post(
        f"/manage/titles/{title['id']}/archive",
        data={"return_to": "/manage/titles"},
        follow_redirects=False,
    )
    assert arch_resp.status_code == 303
    assert not md_path.exists()

    # Hidden from default Manage Titles, sidebar tree, and FTS search
    mgmt_default = client.get("/manage/titles")
    assert mgmt_default.status_code == 200
    assert "eng/legacy-auth" not in mgmt_default.text
    assert "Show archived (1)" in mgmt_default.text

    # Visible with Restore action when include_archived=1
    mgmt_all = client.get("/manage/titles?include_archived=1")
    assert mgmt_all.status_code == 200
    assert "eng/legacy-auth" in mgmt_all.text
    assert f"/manage/titles/{title['id']}/restore" in mgmt_all.text

    # Direct Wiki URL still renders with Archived banner and does NOT recreate .md on disk
    wiki_arch = client.get("/kb/eng/legacy-auth")
    assert wiki_arch.status_code == 200
    assert "This Title is archived." in wiki_arch.text
    assert "Deprecated OAuth2 token exchange rule." in wiki_arch.text
    assert not md_path.exists()

    # Search returns no active title/heading/record hits while archived
    assert client.get("/api/v1/search?q=Deprecated&type=record", headers=hdr).json() == []
    assert client.get("/api/v1/search?q=Legacy&type=title", headers=hdr).json() == []
    assert client.get("/api/v1/search?q=Endpoints&type=heading", headers=hdr).json() == []

    # Restore via Web UI regenerates .md, restores sidebar/search visibility & lossless record
    res_restore = client.post(
        f"/manage/titles/{title['id']}/restore",
        data={"return_to": "/kb/eng/legacy-auth"},
        follow_redirects=False,
    )
    assert res_restore.status_code == 303
    assert md_path.exists()

    wiki_restored = client.get("/kb/eng/legacy-auth")
    assert wiki_restored.status_code == 200
    assert "This Title is archived." not in wiki_restored.text
    assert "Deprecated OAuth2 token exchange rule." in wiki_restored.text
    hits = client.get("/api/v1/search?q=Deprecated&type=record", headers=hdr).json()
    assert len(hits) == 1


def test_audit_batch_web_ui_curate_flash_and_slug_fixes(tmp_path: Path) -> None:
    """Verify curate heading '/' safety, archived select catalog, scoped flash tokens, slug reset, folder guard."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_webui_audit_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_webui_audit_admin"}

    t_resp = client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "eng", "name": "Pipeline"},
    ).json()
    src = client.post(
        "/api/v1/sources/url",
        headers=hdr,
        json={"canonical_url": "https://example.com/ci", "title": "CI Docs"},
    ).json()
    rec = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": t_resp["id"],
                    "heading_path": ["CI/CD"],
                    "content_md": "Pipeline rule 1.",
                    "source_uuid": src["uuid"],
                }
            ],
        },
    ).json()["created_records"][0]

    # 1. Single-segment heading containing '/' is preserved on web edit, '>' splits hierarchy
    r_edit_slash = client.post(
        f"/records/{rec['uuid']}/edit",
        data={
            "content_md": "Pipeline rule 1 updated.",
            "title_id": t_resp["id"],
            "heading_path_str": "CI/CD",
            "status_val": "active",
        },
        follow_redirects=False,
    )
    assert r_edit_slash.status_code == 303
    detail = client.get(f"/api/v1/titles/{t_resp['id']}", headers=hdr).json()
    assert [h["name"] for h in detail["headings"]] == ["CI/CD"]

    r_edit_gt = client.post(
        f"/records/{rec['uuid']}/edit",
        data={
            "content_md": "Pipeline rule 1 nested.",
            "title_id": t_resp["id"],
            "heading_path_str": "Deploy > CI/CD",
            "status_val": "active",
        },
        follow_redirects=False,
    )
    assert r_edit_gt.status_code == 303
    detail2 = client.get(f"/api/v1/titles/{t_resp['id']}", headers=hdr).json()
    assert detail2["headings"][0]["name"] == "Deploy"
    assert detail2["headings"][0]["children"][0]["name"] == "CI/CD"

    # 2. Archived title curate page includes its own ID in #curate-catalog-data & disables TOC drag
    client.patch(f"/api/v1/titles/{t_resp['id']}", headers=hdr, json={"status": "archived"})
    curate_arch = client.get("/kb/eng/pipeline?mode=manage")
    assert curate_arch.status_code == 200
    assert f"{t_resp['full_path']} (archived)" in curate_arch.text
    assert 'draggable="true"' not in curate_arch.text

    # 3. Scoped flash token cookie does not leak or consume on wrong user's page
    alice = client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "alice", "display_name": "Alice", "role": "author", "password": "pw"},
    ).json()
    tok_resp = client.post(f"/manage/users/{alice['id']}/tokens", data={"name": "alice-cli"}, follow_redirects=False)
    assert tok_resp.status_code == 303
    acct = client.get("/account")
    assert acct.status_code == 200
    assert "New API Token" not in acct.text
    client.get(f"/manage/users/{alice['id']}/edit?new_token_id=anything")
    # Wait: mismatched token_id keeps cookie; matching query string from redirect renders it
    redirect_loc = tok_resp.headers["location"].split("#", 1)[0]
    alice_redirected = client.get(redirect_loc)
    assert "New API Token" in alice_redirected.text

    # 4. Edit Title with blank slug re-derives slug from name & new-folder guard rejects overwrite
    r_title_edit = client.post(
        f"/manage/titles/{t_resp['id']}/edit",
        data={"name": "Renamed Pipeline", "folder_path": "eng", "slug": "", "status_val": "active"},
        follow_redirects=False,
    )
    assert r_title_edit.status_code == 303
    assert r_title_edit.headers["location"] == "/kb/eng/renamed-pipeline"

    client.post(
        "/manage/folders/save",
        data={"is_create": "1", "path": "ops", "description": "Original Ops"},
        follow_redirects=False,
    )
    dup_folder = client.post(
        "/manage/folders/save",
        data={"is_create": "1", "path": "ops", "description": "Clobbered Ops"},
        follow_redirects=False,
    )
    assert dup_folder.status_code == 303
    assert "/manage/folders/new?error=" in dup_folder.headers["location"]
    assert client.get("/api/v1/folders/ops", headers=hdr).json()["description"] == "Original Ops"

    # 5. Global flash banner renders ?error= on Title pages
    flash_page = client.get("/kb/eng/renamed-pipeline?error=Bad+action")
    assert "Bad action" in flash_page.text


def test_admin_ask_traces_web_ui(tmp_path: Path) -> None:
    """Verify /manage/asks list, filter, hydrated detail, feedback update, and delete are admin-only."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_ask_web_admin",
    )
    app = create_app(cfg)
    admin_client = TestClient(app)
    admin_client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_ask_web_admin"}

    admin_client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "bob", "display_name": "Bob", "role": "reader", "password": "bpw"},
    )
    bob_client = TestClient(app)
    bob_client.post("/login", data={"username": "bob", "password": "bpw"}, follow_redirects=False)

    t1 = admin_client.post(
        "/api/v1/titles",
        headers=hdr,
        json={"folder_path": "ops", "name": "Alerts"},
    ).json()
    src = admin_client.post(
        "/api/v1/sources/url",
        headers=hdr,
        json={"canonical_url": "https://example.com/alerts", "title": "Alert Runbook"},
    ).json()
    rec = admin_client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": t1["id"],
                    "heading_path": ["PagerDuty"],
                    "content_md": "Escalation goes to primary on-call after 5m.",
                    "source_uuid": src["uuid"],
                }
            ],
        },
    ).json()["created_records"][0]

    prep = bob_client.post(
        "/api/v1/ask/prepare",
        json={"question": "Who gets paged after 5m?"},
    ).json()
    ask_id = prep["ask_id"]
    hid = prep["titles"][0]["headings"][0]["id"]
    bob_client.post(
        "/api/v1/ask/retrieve",
        json={"ask_id": ask_id, "heading_ids": [hid], "title_refs": [t1["id"]]},
    )
    bob_client.patch(
        f"/api/v1/ask/{ask_id}",
        json={
            "answer_md": "---\nSummary: Yes\n---\nPrimary on-call is paged after 5 minutes.",
            "cited_record_uuids": [rec["uuid"]],
            "feedback": "good",
        },
    )

    # Non-admin blocked from /manage/asks
    assert bob_client.get("/manage/asks", follow_redirects=False).status_code == 403
    assert bob_client.get(f"/manage/asks/{ask_id}", follow_redirects=False).status_code == 403

    # Admin sees Ask Logs link in topbar & trace in list + detail
    list_page = admin_client.get("/manage/asks")
    assert list_page.status_code == 200
    assert "/manage/asks" in list_page.text
    assert "Who gets paged after 5m?" in list_page.text
    assert "badge-feedback-good" in list_page.text
    assert 'method="get" action="/manage/asks"' in list_page.text

    bad_filtered = admin_client.get("/manage/asks?feedback=bad").text
    assert "Who gets paged after 5m?" not in bad_filtered
    assert "No ask traces match the current filter." in bad_filtered

    # Pagination works via limit/offset
    assert "Next &rarr;" not in admin_client.get("/manage/asks?limit=50").text

    detail_page = admin_client.get(f"/manage/asks/{ask_id}")
    assert detail_page.status_code == 200
    assert "full catalog" in detail_page.text
    assert "record quota: 40" in detail_page.text
    assert "PagerDuty" in detail_page.text
    assert "Selected Titles (1):" in detail_page.text
    assert f"?mode=manage&amp;active_only=0#h-{hid}" in detail_page.text
    assert "Summary: Yes" in detail_page.text
    assert "Primary on-call is paged after 5 minutes." in detail_page.text
    assert rec["uuid"][:8] in detail_page.text

    # Admin updates feedback note and deletes trace (even when return_to includes a #fragment)
    fb_resp = admin_client.post(
        f"/manage/asks/{ask_id}/feedback",
        data={"feedback": "bad", "feedback_note": "Checked by admin"},
        follow_redirects=False,
    )
    assert fb_resp.status_code == 303
    assert "Checked by admin" in admin_client.get(f"/manage/asks/{ask_id}").text

    del_resp = admin_client.post(
        f"/manage/asks/{ask_id}/delete",
        data={"return_to": f"/manage/asks/{ask_id}#top"},
        follow_redirects=False,
    )
    assert del_resp.status_code == 303
    assert del_resp.headers["location"].startswith("/manage/asks?msg=")
    assert admin_client.get(f"/manage/asks/{ask_id}").status_code == 404


def test_audit_regression_flash_error_rendering(tmp_path: Path) -> None:
    """Verify folder_form renders ?error= once and trusted /account renders flash errors."""
    cfg = ServerConfig(
        data_dir=tmp_path / "trusted_data",
        auth_mode="trusted",
        default_trusted_user="alice",
        default_trusted_role="admin",
    )
    app = create_app(cfg)
    client = TestClient(app)

    folder_err_resp = client.get("/manage/folders/new?error=Folder+already+exists")
    assert folder_err_resp.status_code == 200
    assert folder_err_resp.text.count("Folder already exists") == 1

    account_err_resp = client.get("/account?error=Tokens+disabled")
    assert account_err_resp.status_code == 200
    assert "Tokens disabled" in account_err_resp.text


def test_author_web_ui_create_title_in_existing_folder_only(tmp_path: Path) -> None:
    """Authors can create Titles via Web UI inside existing folders, but cannot edit/delete Titles or create Folders."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_web_author_admin",
    )
    app = create_app(cfg)
    admin_client = TestClient(app)
    hdr = {"Authorization": "Bearer mk_web_author_admin"}

    # Admin creates an author, a reader, and an explicit folder 'eng'
    admin_client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "alice", "display_name": "Alice", "role": "author", "password": "apw"},
    )
    admin_client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "bob", "display_name": "Bob", "role": "reader", "password": "bpw"},
    )
    f_resp = admin_client.put(
        "/api/v1/folders",
        headers=hdr,
        json={"path": "eng", "description": "Engineering docs", "system_prompt": ""},
    )
    assert f_resp.status_code == 200

    author_client = TestClient(app)
    author_client.post("/login", data={"username": "alice", "password": "apw"}, follow_redirects=False)

    reader_client = TestClient(app)
    reader_client.post("/login", data={"username": "bob", "password": "bpw"}, follow_redirects=False)

    # Reader blocked from /manage/titles/new and /manage/titles/quick
    assert reader_client.get("/manage/titles/new").status_code == 403
    assert (
        reader_client.post(
            "/manage/titles/quick",
            data={"name": "Nope", "folder_path": "eng"},
            follow_redirects=False,
        ).status_code
        == 403
    )

    # Author sees New Title button & quick-add title controls for non-root 'eng', NOT root or folder creation
    manage_page = author_client.get("/manage/titles")
    assert manage_page.status_code == 200
    assert "/manage/titles/new" in manage_page.text
    assert "/manage/titles/quick" in manage_page.text
    assert 'title="Add title in (root)"' not in manage_page.text
    assert 'title="Add title in eng"' in manage_page.text
    assert "/manage/folders/quick" not in manage_page.text

    # Author can open /manage/titles/new (includes existing folder datalist)
    form_page = author_client.get("/manage/titles/new")
    assert form_page.status_code == 200
    assert 'value="eng"' in form_page.text

    # Author rejected when targeting root or a nonexistent folder
    root_submit = author_client.post(
        "/manage/titles/new",
        data={"name": "Root Ghost", "folder_path": ""},
        follow_redirects=False,
    )
    assert root_submit.status_code == 400
    assert "Root folder is not allowed" in root_submit.text

    bad_submit = author_client.post(
        "/manage/titles/new",
        data={"name": "Ghost", "folder_path": "unknown-dir"},
        follow_redirects=False,
    )
    assert bad_submit.status_code == 400
    assert "does not exist" in bad_submit.text

    # Author succeeds when creating a Title in existing folder 'eng'
    ok_submit = author_client.post(
        "/manage/titles/new",
        data={
            "name": "API Gateway",
            "folder_path": "eng",
            "description": "Gateway routing rules",
        },
        follow_redirects=False,
    )
    assert ok_submit.status_code == 303
    assert ok_submit.headers["location"] == "/kb/eng/api-gateway"

    # Author can quick-add a Title in existing folder 'eng'
    quick_ok = author_client.post(
        "/manage/titles/quick",
        data={"name": "Cache Layer", "folder_path": "eng", "return_to": "/manage/titles"},
        follow_redirects=False,
    )
    assert quick_ok.status_code == 303
    assert "error=" not in quick_ok.headers["location"]
    assert author_client.get("/kb/eng/cache-layer").status_code == 200

    # Author still gets 403 on Title edit/delete and Folder creation
    t_id = admin_client.get("/api/v1/titles/eng/api-gateway", headers=hdr).json()["id"]
    assert author_client.get(f"/manage/titles/{t_id}/edit").status_code == 403
    assert (
        author_client.post(f"/manage/titles/{t_id}/delete", follow_redirects=False).status_code
        == 403
    )
    assert author_client.get("/manage/folders/new").status_code == 403


def test_web_ui_wiki_links_curate_edit_archive_and_backlinks(tmp_path: Path) -> None:
    """Wiki HTML hides archived links and shows backlinks; Curate shows hidden links when active_only=0 and edits links."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_links_web_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_links_web_admin"}

    t_a = client.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Gateway"}).json()
    t_b = client.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Auth"}).json()
    t_c = client.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Billing"}).json()
    src = client.post(
        "/api/v1/sources/url",
        headers=hdr,
        json={"canonical_url": "https://example.com/gw", "title": "Gateway Spec"},
    ).json()
    commit = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": t_a["id"],
                    "heading_path": ["Routing"],
                    "content_md": "**Auth check**\n\nGateway delegates auth verification.",
                    "source_uuid": src["uuid"],
                    "linked_title_refs": [t_b["full_path"]],
                }
            ],
        },
    ).json()
    rec_uuid = commit["created_records"][0]["uuid"]

    def _wiki_body(html_text: str) -> str:
        return html_text.split('<div class="card wiki-body">', 1)[1]

    # Wiki page shows outgoing link and target page shows backlink
    wiki_a = client.get("/kb/eng/gateway")
    assert wiki_a.status_code == 200
    assert 'href="/kb/eng/auth"' in _wiki_body(wiki_a.text)

    wiki_b = client.get("/kb/eng/auth")
    assert wiki_b.status_code == 200
    assert "Linked From (1)" in wiki_b.text
    assert f'/kb/eng/gateway#rec-{rec_uuid}' in wiki_b.text

    # Archive Auth -> hidden from Wiki HTML & Curate active_only=1, visible in Curate active_only=0
    assert (
        client.patch(
            f"/api/v1/titles/{t_b['id']}",
            headers=hdr,
            json={"status": "archived"},
        ).status_code
        == 200
    )
    wiki_a_arch = client.get("/kb/eng/gateway")
    assert 'href="/kb/eng/auth"' not in _wiki_body(wiki_a_arch.text)

    curate_active = client.get("/kb/eng/gateway?mode=manage")
    assert "eng/auth (archived)" not in curate_active.text

    curate_all = client.get("/kb/eng/gateway?mode=manage&active_only=0")
    assert "eng/auth (archived)" in curate_all.text

    # Edit record in active_only=1 adding Billing link -> preserves hidden archived Auth link
    edit_resp = client.post(
        f"/records/{rec_uuid}/edit",
        data={
            "content_md": "**Auth check**\n\nGateway delegates auth and billing.",
            "locator": "",
            "title_id": t_a["id"],
            "heading_path_str": "Routing",
            "status_val": "active",
            "linked_title_ids": [t_c["id"]],
            "active_only": "1",
        },
        follow_redirects=False,
    )
    assert edit_resp.status_code == 303
    assert 'href="/kb/eng/billing"' in _wiki_body(client.get("/kb/eng/gateway").text)

    # Restore Auth -> both Auth and Billing links appear on Wiki page
    assert (
        client.patch(
            f"/api/v1/titles/{t_b['id']}",
            headers=hdr,
            json={"status": "active"},
        ).status_code
        == 200
    )
    wiki_a_restored = client.get("/kb/eng/gateway")
    assert 'href="/kb/eng/auth"' in _wiki_body(wiki_a_restored.text)
    assert 'href="/kb/eng/billing"' in _wiki_body(wiki_a_restored.text)

    # Edit record in active_only=0 removing Auth link -> only Billing remains
    edit_rm = client.post(
        f"/records/{rec_uuid}/edit",
        data={
            "content_md": "**Auth check**\n\nGateway delegates billing.",
            "locator": "",
            "title_id": t_a["id"],
            "heading_path_str": "Routing",
            "status_val": "active",
            "linked_title_ids": [t_c["id"]],
            "active_only": "0",
        },
        follow_redirects=False,
    )
    assert edit_rm.status_code == 303
    wiki_a_final = client.get("/kb/eng/gateway")
    assert 'href="/kb/eng/auth"' not in _wiki_body(wiki_a_final.text)
    assert 'href="/kb/eng/billing"' in _wiki_body(wiki_a_final.text)

    # PATCH /api/v1/records/{uuid} with linked_title_ids: blank rejected, default omits archived links
    assert (
        client.patch(
            f"/api/v1/records/{rec_uuid}",
            headers=hdr,
            json={"linked_title_ids": ["  "]},
        ).status_code
        == 422
    )
    patch_res = client.patch(
        f"/api/v1/records/{rec_uuid}",
        headers=hdr,
        json={"linked_title_ids": [t_b["id"], t_c["id"]]},
    )
    assert patch_res.status_code == 200
    assert sorted(lt["full_path"] for lt in patch_res.json()["linked_titles"]) == [
        "eng/auth",
        "eng/billing",
    ]

    # Archive Auth then PATCH record content -> response omits archived link without dropping it
    client.patch(f"/api/v1/titles/{t_b['id']}", headers=hdr, json={"status": "archived"})
    patch_content = client.patch(
        f"/api/v1/records/{rec_uuid}",
        headers=hdr,
        json={"content_md": "**Auth check**\n\nGateway delegates auth & billing."},
    )
    assert patch_content.status_code == 200
    assert [lt["full_path"] for lt in patch_content.json()["linked_titles"]] == ["eng/billing"]

    # Put Billing inside a separate folder 'core' and rename 'core' -> 'platform': external Gateway syncs immediately
    assert (
        client.patch(
            f"/api/v1/titles/{t_c['id']}",
            headers=hdr,
            json={"folder_path": "core"},
        ).status_code
        == 200
    )
    assert 'href="/kb/core/billing"' in _wiki_body(client.get("/kb/eng/gateway").text)
    rename_resp = client.post(
        "/api/v1/folders/rename",
        headers=hdr,
        json={"old_path": "core", "new_path": "platform"},
    )
    assert rename_resp.status_code == 200
    assert 'href="/kb/platform/billing"' in _wiki_body(client.get("/kb/eng/gateway").text)
    assert (cfg.kb_dir / "eng" / "gateway.md").read_text(encoding="utf-8").find(
        "/kb/platform/billing"
    ) != -1

    # Ambiguous bare slug on /manage/titles/{id}/delete is handled gracefully (303 redirect, not 500/422)
    client.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Shared"})
    client.post("/api/v1/titles", headers=hdr, json={"folder_path": "platform", "name": "Shared"})
    ambig_del = client.post("/manage/titles/shared/delete", follow_redirects=False)
    assert ambig_del.status_code == 303


def test_web_ui_manage_lint_rbac_filters_and_links(tmp_path: Path) -> None:
    """Verify /manage/lint RBAC (reader 403, author/admin 200), nav visibility, filters, and jump links."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_lint_web_admin",
    )
    app = create_app(cfg)
    admin_client = TestClient(app)
    admin_client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_lint_web_admin"}

    admin_client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "alice", "display_name": "Alice", "role": "author", "password": "apw"},
    )
    admin_client.post(
        "/api/v1/users",
        headers=hdr,
        json={"username": "bob", "display_name": "Bob", "role": "reader", "password": "bpw"},
    )
    t_resp = admin_client.post(
        "/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "No Desc Title"}
    ).json()

    author_client = TestClient(app)
    author_client.post("/login", data={"username": "alice", "password": "apw"}, follow_redirects=False)
    reader_client = TestClient(app)
    reader_client.post("/login", data={"username": "bob", "password": "bpw"}, follow_redirects=False)

    # Reader gets 403 and does not see Lint link in topbar; author & admin see it
    assert reader_client.get("/manage/lint").status_code == 403
    assert 'href="/manage/lint"' not in reader_client.get("/").text
    assert 'href="/manage/lint"' in author_client.get("/").text

    # Author can open /manage/lint and sees missing_title_description + jump link
    lint_page = author_client.get("/manage/lint")
    assert lint_page.status_code == 200
    assert "Knowledge Base Lint" in lint_page.text
    assert "missing_title_description" in lint_page.text
    assert f'/manage/titles/{t_resp["id"]}/edit' in lint_page.text
    assert "ask_knowledge_gap" not in lint_page.text

    # Filters (folder + severity + invalid override validation error banner)
    filtered = author_client.get("/manage/lint?folder=eng&severity=warning&check=missing_title_description")
    assert filtered.status_code == 200
    assert "has no routing description" in filtered.text
    assert "has no active records" not in filtered.text

    bad_override = admin_client.get("/manage/lint?bloated_heading=abc")
    assert bad_override.status_code == 200
    assert "must be an integer" in bad_override.text

    # Title input, duplicate_similarity override, and folder+title validation error
    assert 'name="title"' in lint_page.text
    assert 'name="duplicate_similarity"' in lint_page.text
    sim_page = author_client.get("/manage/lint?duplicate_similarity=0.5")
    assert sim_page.status_code == 200
    conflict_page = author_client.get("/manage/lint?folder=eng&title=eng/no-desc-title")
    assert conflict_page.status_code == 200
    assert "Specify either folder or title" in conflict_page.text

    # Quick-create/delete redirects strip stale ?error= from return_to and emit ?msg= when no return_to
    page_with_err = author_client.get("/manage/titles?error=stale_banner")
    assert 'name="return_to" value="/manage/titles"' in page_with_err.text
    quick_f = admin_client.post(
        "/manage/folders/quick",
        data={"parent_path": "", "name": "qa", "return_to": "/manage/folders?error=old"},
        follow_redirects=False,
    )
    assert quick_f.status_code == 303
    assert quick_f.headers["location"] == "/manage/folders"

    quick_t = author_client.post(
        "/manage/titles/quick",
        data={"folder_path": "qa", "name": "Smoke"},
        follow_redirects=False,
    )
    assert quick_t.status_code == 303
    assert "msg=Created%20qa%2Fsmoke" in quick_t.headers["location"]

    del_t = admin_client.post(
        f"/manage/titles/{t_resp['id']}/delete",
        data={"return_to": "/manage/titles?error=old"},
        follow_redirects=False,
    )
    assert del_t.status_code == 303
    assert del_t.headers["location"] == "/manage/titles"

    # Security headers & Cache-Control: no-store on sensitive token pages
    assert lint_page.headers.get("x-frame-options") == "SAMEORIGIN"
    assert lint_page.headers.get("x-content-type-options") == "nosniff"
    assert lint_page.headers.get("referrer-policy") == "same-origin"
    assert "frame-ancestors 'self'" in (lint_page.headers.get("content-security-policy") or "")

    acct_resp = author_client.get("/account")
    assert acct_resp.status_code == 200
    assert acct_resp.headers.get("cache-control") == "no-store"

    alice = next(
        u for u in admin_client.get("/api/v1/users", headers=hdr).json() if u["username"] == "alice"
    )
    edit_user_resp = admin_client.get(f"/manage/users/{alice['id']}/edit")
    assert edit_user_resp.status_code == 200
    assert edit_user_resp.headers.get("cache-control") == "no-store"


def test_web_ui_renders_inline_record_image_and_source_preview(tmp_path: Path) -> None:
    """Verify inline /sources/<uuid>/raw images render in Wiki view and on Source viewer page."""
    import io

    from PIL import Image

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_img_admin",
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "pw"}, follow_redirects=False)
    hdr = {"Authorization": "Bearer mk_img_admin"}

    client.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Visuals"})
    buf = io.BytesIO()
    Image.new("RGB", (200, 140), color=(30, 110, 200)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    src = client.post(
        "/api/v1/sources/upload",
        headers=hdr,
        files={"file": ("diagram.png", png_bytes, "image/png")},
        data={"title": "Service Diagram", "parsed_markdown": "OAuth service diagram"},
    ).json()

    commit = client.post(
        "/api/v1/ingest/commit",
        headers=hdr,
        json={
            "primary_source_uuid": src["uuid"],
            "entries": [
                {
                    "title_ref": "eng/visuals",
                    "heading_path": ["Architecture"],
                    "content_md": (
                        f"**Service Diagram**\n\nToken exchange sequence.\n\n"
                        f"![Service Diagram](/sources/{src['uuid']}/raw)\n\n"
                        f"![Evil](https://evil.example.com/x.png)"
                    ),
                    "source_uuid": src["uuid"],
                }
            ],
        },
    )
    assert commit.status_code == 201

    wiki_resp = client.get("/kb/eng/visuals")
    assert wiki_resp.status_code == 200
    assert f'<img class="wiki-inline-image" src="/sources/{src["uuid"]}/raw"' in wiki_resp.text
    assert "https://evil.example.com/x.png" not in wiki_resp.text

    src_page = client.get(f"/sources/{src['uuid']}")
    assert src_page.status_code == 200
    assert "<h2>Image Preview</h2>" in src_page.text
    assert f'<img class="source-image-preview" src="/sources/{src["uuid"]}/raw"' in src_page.text

    raw_img = client.get(f"/sources/{src['uuid']}/raw")
    assert raw_img.status_code == 200
    assert raw_img.headers["content-type"].startswith("image/png")
    assert raw_img.content == png_bytes
