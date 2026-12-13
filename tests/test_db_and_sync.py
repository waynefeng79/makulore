"""Tests for SQLite repository, nested headings, record lifecycle, Markdown sync, and FTS5."""

from __future__ import annotations

from pathlib import Path

import pytest

from makulore.db.database import Database
from makulore.db.repository import ConflictError, MakuloreRepository, NotFoundError, ValidationError
from makulore.markdown_sync.renderer import MarkdownSyncManager, render_markdown_to_html
from makulore.models import (
    AskTraceUpdate,
    CommitEntryPayload,
    CommitRequest,
    FolderUpsert,
    HeadingContextRequest,
    IngestionPlan,
    IngestionPlanEntry,
    IngestionSourceSpec,
    RecordUpdate,
    TitleCreate,
    TitleUpdate,
)


def _setup_repo(tmp_path: Path) -> tuple[MakuloreRepository, MarkdownSyncManager]:
    db = Database(tmp_path / "makulore.sqlite3")
    db.initialize()
    repo = MakuloreRepository(db)
    sync = MarkdownSyncManager(tmp_path / "kb")
    return repo, sync


def test_title_folder_tree_and_markdown_sync_on_move_and_delete(tmp_path: Path) -> None:
    repo, sync = _setup_repo(tmp_path)

    t1 = repo.create_title(
        TitleCreate(
            folder_path="platform/auth",
            name="OAuth2 Service",
            description="Authentication flows",
            system_prompt="Extract token lifetimes.",
        )
    )
    t2 = repo.create_title(TitleCreate(folder_path="", name="Glossary", description="Terms"))
    sync.write_title(t1)
    sync.write_title(t2)

    expected_md = tmp_path / "kb" / "platform" / "auth" / "oauth2-service.md"
    assert expected_md.exists()
    assert "# OAuth2 Service" in expected_md.read_text(encoding="utf-8")

    # Tree structure
    tree = repo.build_folder_tree()
    assert [n.name for n in tree] == ["platform", "Glossary"]
    assert tree[0].kind == "folder"
    assert tree[0].children[0].name == "auth"

    # Update/move title to another folder; old file and empty dirs must be cleaned up
    updated, old_rel = repo.update_title(
        t1.id, TitleUpdate(folder_path="security", slug="oauth-core")
    )
    new_path = sync.write_title(updated, old_relpath=old_rel)
    assert new_path == (tmp_path / "kb" / "security" / "oauth-core.md").resolve()
    assert new_path.exists()
    assert not expected_md.exists()
    assert not (tmp_path / "kb" / "platform").exists()

    # Delete title removes .md file
    del_rel = repo.delete_title(t2.id)
    sync.delete_title_file(del_rel)
    assert not (tmp_path / "kb" / "glossary.md").exists()


def test_path_traversal_rejected(tmp_path: Path) -> None:
    repo, _ = _setup_repo(tmp_path)
    with pytest.raises(ValidationError):
        repo.create_title(TitleCreate(folder_path="../etc", name="Bad"))
    with pytest.raises(ValidationError):
        repo.create_title(TitleCreate(folder_path="..!/etc", name="BadPunct"))
    with pytest.raises(ValidationError):
        repo.create_title(TitleCreate(folder_path="C:/windows", name="Bad2"))


def test_delete_empty_folder_wildcard_and_unicode_fts(tmp_path: Path) -> None:
    repo, _ = _setup_repo(tmp_path)
    repo.upsert_folder(FolderUpsert(path="a_b", description="Empty underscore folder"))
    repo.upsert_folder(FolderUpsert(path="axb/sub", description="Unrelated folder with title"))
    repo.create_title(TitleCreate(folder_path="axb/sub", name="Keep Me", description="架构设计"))

    assert repo.delete_empty_folder("a_b") is True
    # Deleting a_b must NOT delete axb/sub
    assert repo.get_folder("axb/sub").description == "Unrelated folder with title"

    # Unicode FTS5 search works
    hits = repo.search("架构设计")
    assert any(h.entity_type == "title" and h.title_path == "axb/sub/keep-me" for h in hits)

    # FTS5 snippets escape raw HTML while wrapping matches in <mark>
    src = repo.create_source(
        source_type="url",
        title="XSS Probe",
        canonical_url="https://example.com/xss",
        parsed_markdown="See <script>alert(1)</script> token_xss here.",
        ingested_by="alice",
    )
    hits_xss = repo.search("token_xss")
    src_hit = next(h for h in hits_xss if h.entity_id == src.uuid)
    assert "<script>" not in src_hit.snippet
    assert "&lt;script&gt;" in src_hit.snippet
    assert "<mark>token_xss</mark>" in src_hit.snippet


def test_nested_headings_cross_title_duplication_and_supersede(tmp_path: Path) -> None:
    repo, sync = _setup_repo(tmp_path)
    t_arch = repo.create_title(TitleCreate(folder_path="backend", name="Architecture"))
    t_ops = repo.create_title(TitleCreate(folder_path="ops", name="Runbooks"))

    src = repo.create_source(
        source_type="file",
        title="auth-design.pdf",
        original_filename="auth-design.pdf",
        stored_relpath="dummy/auth-design.pdf",
        sha256="abc123",
        ingested_by="alice",
    )

    plan = IngestionPlan(
        source=IngestionSourceSpec(source_type="file", title="auth-design.pdf"),
        entries=[
            IngestionPlanEntry(
                title_ref="backend/architecture",
                heading_path=["Security", "Token Lifetimes"],
                content_md="Access tokens expire after **15 minutes**.",
                locator="Page 3",
            ),
            IngestionPlanEntry(
                title_ref=t_ops.id,
                heading_path=["Incident Response"],
                content_md="Access tokens expire after **15 minutes** (rotate signing key on leak).",
                locator="Page 3",
            ),
        ],
    )
    val = repo.validate_plan(plan)
    assert val.valid
    assert all(e.heading_status == "NEW" for e in val.entries)

    commit_res, affected = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=e.title_ref,
                    heading_path=e.heading_path,
                    content_md=e.content_md,
                    locator=e.locator,
                    source_uuid=src.uuid,
                )
                for e in plan.entries
            ],
        ),
        ingested_by="alice",
    )
    sync.sync_titles(repo, affected)
    assert len(commit_res.created_records) == 2
    first_rec_uuid = commit_res.created_records[0].uuid

    # Second validation sees EXISTING headings
    val2 = repo.validate_plan(plan)
    assert all(e.heading_status == "EXISTING" for e in val2.entries)

    # Supersede first record
    src2 = repo.create_source(
        source_type="url",
        title="PROJ-123",
        canonical_url="https://jira.example.com/browse/PROJ-123",
        ingested_by="bob",
    )
    commit2, aff2 = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src2.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref="backend/architecture",
                    heading_path=["Security", "Token Lifetimes"],
                    content_md="Access tokens now expire after **5 minutes**.",
                    supersedes_uuid=first_rec_uuid,
                    source_uuid=src2.uuid,
                )
            ],
        ),
        ingested_by="bob",
    )
    sync.sync_titles(repo, aff2)
    assert first_rec_uuid in commit2.superseded_record_uuids

    arch_md = (tmp_path / "kb" / "backend" / "architecture.md").read_text(encoding="utf-8")
    assert "## Security" in arch_md
    assert "### Token Lifetimes" in arch_md
    assert "5 minutes" in arch_md
    assert "15 minutes" not in arch_md
    assert f"/sources/{src2.uuid}" in arch_md
    assert "https://jira.example.com/browse/PROJ-123" in arch_md

    html = render_markdown_to_html(arch_md)
    assert '<h2 id="security">Security</h2>' in html
    assert '<h3 id="token-lifetimes">Token Lifetimes</h3>' in html
    assert f'id="rec-{commit2.created_records[0].uuid}"' in html

    xss_html = render_markdown_to_html("Hello <script>alert(1)</script>\n\n<img src=x onerror=alert(1)>")
    assert "<script>" not in xss_html
    assert "<img " not in xss_html
    assert "&lt;script&gt;" in xss_html

    # History preserved in DB when include_inactive=True
    detail_with_hist = repo.get_title_by_ref(t_arch.id, include_inactive=True)
    leaf_records = detail_with_hist.headings[0].children[0].records
    assert len(leaf_records) == 2
    assert {r.status for r in leaf_records} == {"active", "superseded"}

    # FTS5 search including punctuation query like PROJ-123
    hits_proj = repo.search("PROJ-123")
    assert any(h.entity_type == "source" and h.entity_id == src2.uuid for h in hits_proj)
    hits_tok = repo.search("5 minutes", entity_type="record")
    assert len(hits_tok) == 1
    assert hits_tok[0].entity_id == commit2.created_records[0].uuid

    # Archive record via update_record removes it from rendered .md, active headings, and FTS
    _, aff3 = repo.update_record(
        commit2.created_records[0].uuid, RecordUpdate(status="archived")
    )
    sync.sync_titles(repo, aff3)
    arch_md_after = (tmp_path / "kb" / "backend" / "architecture.md").read_text(encoding="utf-8")
    assert "5 minutes" not in arch_md_after
    assert "## Security" not in arch_md_after
    assert "### Token Lifetimes" not in arch_md_after
    assert repo.get_title_by_ref(t_arch.id, include_inactive=False).headings == []
    assert len(repo.get_title_by_ref(t_arch.id, include_inactive=True).headings) == 1
    assert repo.search("5 minutes", entity_type="record") == []


def test_folder_shared_prompts_and_descriptions_inherit_hierarchically(tmp_path: Path) -> None:
    repo, _ = _setup_repo(tmp_path)

    repo.upsert_folder(
        FolderUpsert(
            path="",
            description="Global engineering knowledge",
            system_prompt="Always cite dates in ISO-8601.",
        )
    )
    repo.upsert_folder(
        FolderUpsert(
            path="platform",
            description="Core platform services",
            system_prompt="Include SLA numbers when mentioned.",
        )
    )
    repo.upsert_folder(
        FolderUpsert(
            path="platform/auth",
            description="Authentication & authorization",
            system_prompt="",
        )
    )

    t = repo.create_title(
        TitleCreate(
            folder_path="platform/auth",
            name="OAuth2",
            description="OAuth2 tokens",
            system_prompt="Extract token TTLs.",
        )
    )

    assert [fp.path for fp in t.inherited_prompts] == ["", "platform", "platform/auth"]
    assert "[Global Folder Prompt]\nAlways cite dates in ISO-8601." in t.effective_system_prompt
    assert "[Folder Prompt: platform]\nInclude SLA numbers when mentioned." in t.effective_system_prompt
    assert "[Title Prompt: OAuth2]\nExtract token TTLs." in t.effective_system_prompt

    # Folder tree reflects shared folder description and prompt badge
    tree = repo.build_folder_tree()
    plat_node = next(n for n in tree if n.kind == "folder" and n.path == "platform")
    assert plat_node.description == "Core platform services"
    assert plat_node.has_system_prompt is True
    auth_node = plat_node.children[0]
    assert auth_node.path == "platform/auth"
    assert auth_node.description == "Authentication & authorization"
    assert auth_node.has_system_prompt is False

    # Clearing parent folder metadata removes it from inheritance without touching Titles
    assert repo.delete_folder_metadata("platform") is True
    t_after = repo.get_title_by_ref(t.id)
    assert [fp.path for fp in t_after.inherited_prompts] == ["", "platform/auth"]
    assert "Include SLA numbers" not in t_after.effective_system_prompt


def test_zero_entry_plan_and_commit_are_rejected(tmp_path: Path) -> None:
    from pydantic import ValidationError as PydanticValidationError

    repo, _ = _setup_repo(tmp_path)
    src = repo.create_source(
        source_type="url",
        title="Unmatched Doc",
        canonical_url="https://example.com/unmatched",
        ingested_by="alice",
    )

    empty_plan = IngestionPlan(
        source=IngestionSourceSpec(
            source_type="url",
            title="Unmatched Doc",
            canonical_url="https://example.com/unmatched",
        ),
        entries=[],
    )
    report = repo.validate_plan(empty_plan)
    assert report.valid is False
    assert any("at least 1 entry" in err for err in report.errors)

    with pytest.raises(PydanticValidationError):
        CommitRequest(primary_source_uuid=src.uuid, entries=[])

    with pytest.raises(ValidationError, match="at least 1 entry"):
        repo.commit_ingestion(
            CommitRequest.model_construct(
                primary_source_uuid=src.uuid,
                reingest_mode="append",
                entries=[],
            ),
            ingested_by="alice",
        )


def test_empty_headings_auto_pruned_on_delete_move_and_source_delete(tmp_path: Path) -> None:
    repo, sync = _setup_repo(tmp_path)
    t = repo.create_title(TitleCreate(folder_path="eng", name="Runbook"))
    src = repo.create_source(
        source_type="url",
        title="Runbook Doc",
        canonical_url="https://example.com/runbook",
        ingested_by="alice",
    )

    # 1. Delete single record under nested A > B > C -> entire empty chain is pruned from DB & FTS
    commit1, aff1 = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t.id,
                    heading_path=["A", "B", "C"],
                    content_md="Step 1: Restart worker.",
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    sync.sync_titles(repo, aff1)
    assert len(repo.get_title_by_ref(t.id, include_inactive=True).headings) == 1

    rec1_uuid = commit1.created_records[0].uuid
    aff_del = repo.delete_record(rec1_uuid)
    sync.sync_titles(repo, aff_del)

    assert repo.get_title_by_ref(t.id, include_inactive=True).headings == []
    with repo.db.readonly() as conn:
        h_count = conn.execute(
            "SELECT COUNT(*) AS c FROM headings WHERE title_id = ?", (t.id,)
        ).fetchone()["c"]
        assert h_count == 0
    md_empty = (tmp_path / "kb" / "eng" / "runbook.md").read_text(encoding="utf-8")
    assert "_No knowledge records ingested yet._" in md_empty

    # 2. Move record from X > Y to X > Z -> empty leaf Y is pruned, X and Z remain
    commit2, aff2 = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t.id,
                    heading_path=["X", "Y"],
                    content_md="Config timeout = 30s.",
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    sync.sync_titles(repo, aff2)
    rec2_uuid = commit2.created_records[0].uuid
    _, aff_move = repo.update_record(rec2_uuid, RecordUpdate(heading_path=["X", "Z"]))
    sync.sync_titles(repo, aff_move)

    detail_after_move = repo.get_title_by_ref(t.id, include_inactive=True)
    assert len(detail_after_move.headings) == 1
    assert detail_after_move.headings[0].name == "X"
    assert [c.name for c in detail_after_move.headings[0].children] == ["Z"]

    # 3. Delete Source -> cascades records, prunes now-empty X > Z headings, clears FTS5
    aff_src_del, _ = repo.delete_source(src.uuid)
    sync.sync_titles(repo, aff_src_del)
    assert t.id in aff_src_del
    assert repo.get_title_by_ref(t.id, include_inactive=True).headings == []
    assert repo.search("Config timeout", entity_type="record") == []
    assert repo.search("Runbook Doc", entity_type="source") == []


def test_folder_rename_moves_subfolders_titles_md_and_live_search_paths(tmp_path: Path) -> None:
    repo, sync = _setup_repo(tmp_path)
    repo.upsert_folder(
        FolderUpsert(path="eng", description="Engineering", system_prompt="Eng prompt")
    )
    repo.upsert_folder(
        FolderUpsert(
            path="eng/backend", description="Backend services", system_prompt="Backend prompt"
        )
    )
    t_root = repo.create_title(TitleCreate(folder_path="eng", name="Standards"))
    t_sub = repo.create_title(TitleCreate(folder_path="eng/backend", name="Auth"))
    sync.write_title(t_root)
    sync.write_title(t_sub)

    src = repo.create_source(
        source_type="url",
        title="Auth Spec",
        canonical_url="https://example.com/auth-spec",
        ingested_by="alice",
    )
    commit_res, aff = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_sub.id,
                    heading_path=["JWT"],
                    content_md="Rotate signing keys quarterly via Vault.",
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    sync.sync_titles(repo, aff)
    rec_uuid = commit_res.created_records[0].uuid

    assert (tmp_path / "kb" / "eng" / "standards.md").exists()
    assert (tmp_path / "kb" / "eng" / "backend" / "auth.md").exists()

    # Rename eng -> platform
    renamed, moved_titles = repo.rename_folder("eng", "platform", actor="alice")
    for tid, old_relpath in moved_titles:
        sync.sync_title(repo, tid, old_relpath=old_relpath)

    assert renamed.path == "platform"
    assert renamed.description == "Engineering"
    assert renamed.system_prompt == "Eng prompt"
    assert renamed.title_count == 2

    folder_paths = {f.path for f in repo.list_folders()}
    assert "eng" not in folder_paths
    assert "eng/backend" not in folder_paths
    assert "platform" in folder_paths
    assert "platform/backend" in folder_paths

    # Subfolder prompt/description preserved
    sub_folder = repo.get_folder("platform/backend")
    assert sub_folder.description == "Backend services"
    assert sub_folder.system_prompt == "Backend prompt"

    # Markdown files moved and empty old directory removed
    assert not (tmp_path / "kb" / "eng").exists()
    assert (tmp_path / "kb" / "platform" / "standards.md").exists()
    assert (tmp_path / "kb" / "platform" / "backend" / "auth.md").exists()

    # search() resolves live title_path/url WITHOUT reindexing record rows in search_index
    with repo.db.readonly() as conn:
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(search_index)").fetchall()
        }
        assert "title_path" not in cols
        map_row = conn.execute(
            "SELECT title_id, fts_rowid FROM search_index_map WHERE entity_type = 'record' AND entity_id = ?",
            (rec_uuid,),
        ).fetchone()
        assert map_row is not None
        assert map_row["title_id"] == t_sub.id
        fts_row = conn.execute(
            "SELECT body FROM search_index WHERE rowid = ?",
            (map_row["fts_rowid"],),
        ).fetchone()
        assert fts_row is not None
        assert "quarterly" in fts_row["body"]

    rec_hits = repo.search("quarterly Vault", entity_type="record")
    assert len(rec_hits) == 1
    assert rec_hits[0].title_path == "platform/backend/auth"
    assert rec_hits[0].url == f"/kb/platform/backend/auth#rec-{rec_uuid}"

    # Title FTS metadata was refreshed so searching by the new folder name matches moved Titles
    title_hits = repo.search("platform", entity_type="title")
    assert {h.entity_id for h in title_hits} == {t_root.id, t_sub.id}

    # Curation history recorded the folder move on moved Titles
    events = repo.list_curation_events(title_id=t_sub.id)
    assert any(
        e.entity_type == "title"
        and e.action == "updated"
        and e.actor == "alice"
        and e.changes.get("folder_path") == {"old": "eng/backend", "new": "platform/backend"}
        for e in events
    )

    # Validation & collision guards
    with pytest.raises(ValidationError):
        repo.rename_folder("", "other")
    with pytest.raises(ValidationError):
        repo.rename_folder("platform", "platform/nested")
    repo.upsert_folder(FolderUpsert(path="existing", description="Exists"))
    with pytest.raises(ConflictError):
        repo.rename_folder("platform", "existing")


def test_build_text_patch_diffs_before_capping_long_content(tmp_path: Path) -> None:
    """Edits near the end of >4000-char records produce an accurate unified diff without truncating out the change."""
    db = Database(tmp_path / "makulore.db")
    db.initialize()
    repo = MakuloreRepository(db)

    repo.create_title(TitleCreate(name="Long Doc", folder_path="eng"))
    src = repo.create_source(
        source_type="url",
        title="Long Src",
        canonical_url="https://example.com/long",
        ingested_by="alice",
    )
    prefix = "\n".join(f"Line {i:04d}: " + ("x" * 35) for i in range(120))
    assert len(prefix) > 4500
    old_text = f"{prefix}\nFinal config value: alpha"
    new_text = f"{prefix}\nFinal config value: beta"

    commit_res, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref="eng/long-doc",
                    heading_path=["Limits"],
                    content_md=old_text,
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    rec = commit_res.created_records[0]
    repo.update_record(rec.uuid, RecordUpdate(content_md=new_text), actor="alice")

    events = repo.list_curation_events(record_uuid=rec.uuid)
    diff_text = events[0].changes["content_md"]["diff"]
    assert "-Final config value: alpha" in diff_text
    assert "+Final config value: beta" in diff_text


def test_move_heading_anchor_and_empty_parent_pruning(tmp_path: Path) -> None:
    """Anchor-relative heading move works with hidden inactive headings and prunes emptied ancestor headings."""
    db = Database(tmp_path / "makulore.db")
    db.initialize()
    repo = MakuloreRepository(db)

    title = repo.create_title(TitleCreate(name="Anchors", folder_path="eng"))
    src = repo.create_source(
        source_type="url",
        title="Src",
        canonical_url="https://example.com/a",
        ingested_by="alice",
    )
    commit_res, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref="eng/anchors",
                    heading_path=["First"],
                    content_md="First body",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref="eng/anchors",
                    heading_path=["HiddenSection"],
                    content_md="Hidden body",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref="eng/anchors",
                    heading_path=["EmptyHolder", "NestedTopic"],
                    content_md="Nested body",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref="eng/anchors",
                    heading_path=["Last"],
                    content_md="Last body",
                    source_uuid=src.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    # Mark HiddenSection's record archived so HiddenSection becomes invisible in active-only view
    hidden_rec = commit_res.created_records[1]
    repo.update_record(hidden_rec.uuid, RecordUpdate(status="archived"), actor="alice")

    full_detail = repo.get_title_by_ref(title.id, include_inactive=True)
    by_name = {h.name: h for h in full_detail.headings}
    nested = by_name["EmptyHolder"].children[0]

    # Move NestedTopic out of EmptyHolder right before Last using anchor ID
    repo.move_heading(
        title.id,
        nested.id,
        None,
        before_heading_id=by_name["Last"].id,
        actor="alice",
    )

    updated = repo.get_title_by_ref(title.id, include_inactive=True)
    names = [h.name for h in updated.headings]
    assert "EmptyHolder" not in names  # EmptyHolder pruned cleanly
    assert names == ["First", "HiddenSection", "NestedTopic", "Last"]


def test_title_archive_and_restore_guards(tmp_path: Path) -> None:
    """Archiving removes Title from catalog/FTS/.md, blocks ingestion/moves into it, and restores losslessly."""
    repo, sync = _setup_repo(tmp_path)

    t1 = repo.create_title(TitleCreate(folder_path="eng", name="Service"))
    t2 = repo.create_title(TitleCreate(folder_path="ops", name="Runbook"))
    src = repo.create_source(
        source_type="url",
        title="Spec",
        canonical_url="https://example.com/spec",
        ingested_by="alice",
    )
    commit_res, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref="eng/service",
                    heading_path=["Limits"],
                    content_md="Queue capacity is 4096.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref="ops/runbook",
                    heading_path=["Ops"],
                    content_md="Alert at 80% memory.",
                    source_uuid=src.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    rec_t1 = commit_res.created_records[0]
    rec_t2 = commit_res.created_records[1]
    sync.sync_all(repo)
    assert (tmp_path / "kb" / "eng" / "service.md").exists()

    # Archive t1
    archived_detail, old_rel = repo.update_title(
        "eng/service", TitleUpdate(status="archived"), actor="alice"
    )
    assert archived_detail.status == "archived"
    sync.apply_title_update(archived_detail, old_relpath=old_rel)
    assert not (tmp_path / "kb" / "eng" / "service.md").exists()

    # Catalog, tree, search, stats exclude t1; include_archived includes t1
    assert [t.id for t in repo.list_titles_catalog()] == [t2.id]
    assert {t.id for t in repo.list_titles_catalog(include_archived=True)} == {t1.id, t2.id}
    assert repo.search("4096") == []
    assert repo.search("Service", entity_type="title") == []
    assert repo.get_stats()["titles"] == 1
    assert repo.get_stats()["records"] == 1

    # Folder containing archived title still cannot be deleted
    with pytest.raises(ValidationError):
        repo.delete_empty_folder("eng")

    # Plan validation, commit, and record move into archived title are rejected
    report = repo.validate_plan(
        IngestionPlan(
            source=IngestionSourceSpec(
                source_type="url",
                title="S",
                canonical_url="https://example.com/s2",
                parsed_markdown="body",
            ),
            entries=[
                IngestionPlanEntry(
                    title_ref="eng/service",
                    heading_path=["Limits"],
                    content_md="New rule",
                )
            ],
        )
    )
    assert report.valid is False
    assert "archived" in report.errors[0].lower()
    with pytest.raises(ValidationError):
        repo.commit_ingestion(
            CommitRequest(
                primary_source_uuid=src.uuid,
                entries=[
                    CommitEntryPayload(
                        title_ref="eng/service",
                        heading_path=["Limits"],
                        content_md="Should fail",
                        source_uuid=src.uuid,
                    )
                ],
            ),
            ingested_by="alice",
        )
    with pytest.raises(ValidationError):
        repo.update_record(rec_t2.uuid, RecordUpdate(title_id=t1.id), actor="alice")

    # Restore t1 cleanly (lossless record preservation & FTS + .md restored)
    restored_detail, old_rel2 = repo.update_title(
        t1.id, TitleUpdate(status="active"), actor="alice"
    )
    sync.apply_title_update(restored_detail, old_relpath=old_rel2)
    assert restored_detail.status == "active"
    assert (tmp_path / "kb" / "eng" / "service.md").exists()
    assert len(repo.search("4096", entity_type="record")) == 1
    assert repo.get_title_by_ref(t1.id).headings[0].records[0].uuid == rec_t1.uuid
    events = repo.list_curation_events(title_id=t1.id)
    assert [e.action for e in events[:2]] == ["restored", "archived"]


def test_audit_batch_db_and_renderer_regressions(tmp_path: Path) -> None:
    """Verify fence closing, TOC anchor sync, reingest isolation, heading moves, and no-op skips."""
    from makulore.markdown_sync.renderer import _close_unclosed_fences, compute_heading_anchors

    repo, sync = _setup_repo(tmp_path)

    # 1. _close_unclosed_fences ignores inline ```code``` and 4-space indented code, closes real fences
    inline_sample = "```inline``` text stays open\nRegular line"
    assert _close_unclosed_fences(inline_sample) == inline_sample
    indented_sample = "    ```\n    indented code block\n"
    assert _close_unclosed_fences(indented_sample) == indented_sample
    unclosed_sample = "```python\nx = 1"
    assert _close_unclosed_fences(unclosed_sample).endswith("\n```")

    # 2. Root 'batch' slug rejected, con.v1 folder rejected, bare slug prefers active title
    with pytest.raises(ValidationError):
        repo.create_title(TitleCreate(folder_path="", name="Batch"))
    with pytest.raises(ValidationError):
        repo.upsert_folder(FolderUpsert(path="con.v1"))

    t_active = repo.create_title(TitleCreate(folder_path="team", name="Runbook"))
    t_arch = repo.create_title(TitleCreate(folder_path="legacy", name="Runbook"))
    repo.update_title(t_arch.id, TitleUpdate(status="archived"), actor="admin")
    assert repo.get_title_by_ref("runbook").id == t_active.id

    # 3. Archived title protects records from reingest_mode, and explicit supersedes_uuid works with replace_previous
    src_primary = repo.create_source(
        source_type="file", title="Spec", original_filename="spec.md", ingested_by="alice"
    )
    src_shared = repo.create_source(
        source_type="file", title="Shared Att", original_filename="att.pdf", ingested_by="alice"
    )
    res1, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src_primary.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_active.id,
                    heading_path=["Setup"],
                    content_md="Active fact v1",
                    source_uuid=src_primary.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_active.id,
                    heading_path=["Shared"],
                    content_md="Shared att fact",
                    source_uuid=src_shared.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    rec_v1 = res1.created_records[0].uuid
    rec_shared = res1.created_records[1].uuid
    # Put another record from src_primary into t_arch before archiving another title
    t_other_arch = repo.create_title(TitleCreate(folder_path="old", name="Archived Target"))
    repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src_primary.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_other_arch.id,
                    heading_path=["Notes"],
                    content_md="Should remain untouched when archived",
                    source_uuid=src_primary.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    repo.update_title(t_other_arch.id, TitleUpdate(status="archived"), actor="admin")

    res2, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src_primary.uuid,
            reingest_mode="replace_previous",
            entries=[
                CommitEntryPayload(
                    title_ref=t_active.id,
                    heading_path=["Setup"],
                    content_md="Active fact v2",
                    supersedes_uuid=rec_v1,
                    source_uuid=src_primary.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_active.id,
                    heading_path=["Shared"],
                    content_md="Keep shared untouched",
                    source_uuid=src_shared.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    # Explicit supersedes_uuid record superseded cleanly (not deleted) and archived title record survived
    assert rec_v1 in res2.superseded_record_uuids
    assert rec_v1 not in res2.replaced_record_uuids
    assert len(repo.get_title_by_ref(t_other_arch.id).headings[0].records) == 1
    # Shared attachment record was NOT wiped by src_primary replace_previous
    active_uuids = {r.uuid for h in repo.get_title_by_ref(t_active.id).headings for r in h.records}
    assert rec_shared in active_uuids

    # 4. update_record distinguishes ["A / B"] from ["A", "B"] and no-op returns empty affected set
    rec_new_uuid = res2.created_records[0].uuid
    updated_ab, _ = repo.update_record(
        rec_new_uuid, RecordUpdate(heading_path=["A / B"]), actor="alice"
    )
    assert updated_ab.heading_path == ["A / B"]
    updated_nested, affected_nested = repo.update_record(
        rec_new_uuid, RecordUpdate(heading_path=["A", "B"]), actor="alice"
    )
    assert updated_nested.heading_path == ["A", "B"]
    assert t_active.id in affected_nested
    assert not any(h.name == "A / B" for h in repo.get_title_by_ref(t_active.id).headings)

    _, noop_rec_aff = repo.update_record(rec_new_uuid, RecordUpdate(locator=""), actor="alice")
    assert noop_rec_aff == set()
    _, noop_title_rel = repo.update_title(t_active.id, TitleUpdate(name=t_active.name), actor="alice")
    assert noop_title_rel == ""

    # 5. move_heading rejects invalid sibling and archived titles
    t_detail = repo.get_title_by_ref(t_active.id)
    first_hid = t_detail.headings[0].id
    with pytest.raises(ValidationError):
        repo.move_heading(t_active.id, first_hid, None, before_heading_id="missing-id")
    with pytest.raises(ValidationError):
        repo.reorder_headings(t_other_arch.id, None, [repo.get_title_by_ref(t_other_arch.id).headings[0].id])

    # 6. compute_heading_anchors syncs with rendered_html even when an earlier record body contains # headings
    first_rec_id = repo.get_title_by_ref(t_active.id).headings[0].records[0].uuid
    repo.update_record(
        first_rec_id,
        RecordUpdate(content_md="# Body Heading\n\nCollision check"),
        actor="alice",
    )
    repo.update_record(
        rec_new_uuid,
        RecordUpdate(content_md="Some text", heading_path=["Body Heading"]),
        actor="alice",
    )
    d_sync = repo.get_title_by_ref(t_active.id)
    md_text = sync.read_title_markdown(d_sync)
    html_out = render_markdown_to_html(md_text)
    anchors = compute_heading_anchors(d_sync.name, d_sync.headings, rendered_html=html_out)
    body_hnode = [h for h in d_sync.headings if h.name == "Body Heading"][0]
    assert anchors[body_hnode.id] == "body-heading-2"
    assert f'id="{anchors[body_hnode.id]}"' in html_out

    # 7. search supports folder/slug title_id
    assert len(repo.search("Some text", title_id="team/runbook")) == 1


def test_makulore_ask_repo_retrieval_quotas_and_hydration(tmp_path: Path) -> None:
    """Verify relaxed Q&A FTS5, heading-first 2-step retrieval, quotas, ID-only traces, and hydration."""
    from makulore.models import AskRetrieveRequest, AskTraceUpdate

    repo, _ = _setup_repo(tmp_path)
    t_auth = repo.create_title(
        TitleCreate(folder_path="platform", name="Auth Service", description="JWT tokens and Redis")
    )
    t_ops = repo.create_title(
        TitleCreate(folder_path="ops", name="Deploy Notes", description="Rollout procedures")
    )
    src = repo.create_source(
        source_type="file", title="Auth Design", original_filename="auth.md", ingested_by="alice"
    )
    res_commit, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_auth.id,
                    heading_path=["Security", "Token Rotation"],
                    content_md="Refresh token rotates every 24h in Redis.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_auth.id,
                    heading_path=["Security", "JWKS Keys"],
                    content_md="JWKS public keys are cached for 5 minutes.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_auth.id,
                    heading_path=["General"],
                    content_md="Service startup validates Redis TLS certificates.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_ops.id,
                    heading_path=["Notes"],
                    content_md="Logical backups run nightly.",
                    source_uuid=src.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    rec_token = res_commit.created_records[0].uuid
    rec_jwks = res_commit.created_records[1].uuid
    rec_general = res_commit.created_records[2].uuid

    # 1. Step 1: exact-token single-pass OR BM25 (stopwords ignored, no prefix '*' or plural stripping)
    # Also 'General' heading surfaces via bm25_hits when question mentions certificates!
    prep = repo.ask_prepare(
        "How do we handle token and certificates?",
        asked_by="alice",
        record_hit_quota=20,
    )
    assert prep.ask_id
    all_headings = {h.id: h for t in prep.titles for h in t.headings}
    assert prep.total_active_headings == len(all_headings)
    assert any(h.name == "Token Rotation" and h.bm25_hits >= 1 for h in all_headings.values())
    assert any(h.name == "General" and h.bm25_hits >= 1 for h in all_headings.values())

    # Exact token matching avoids '*' noise ('log' does not match 'Logical') and s-stripping ('tokens' does not match 'token')
    prep_log = repo.ask_prepare("log", asked_by="alice", record_trace=False)
    assert prep_log.ask_id == ""
    assert prep_log.bm25_record_uuids == []
    prep_plural = repo.ask_prepare("tokens", asked_by="alice", record_trace=False)
    assert prep_plural.bm25_record_uuids == []

    # Shared catalog helper: include_empty_titles=True includes empty Titles while ask excludes them
    empty_title = repo.create_title(TitleCreate(folder_path="eng", name="Empty Draft"))
    full_cat = repo.get_heading_catalog(include_empty_titles=True)
    assert any(t.id == empty_title.id and t.headings == [] for t in full_cat.titles)
    prep_after_empty = repo.ask_prepare("certificates", asked_by="alice")
    assert not any(t.id == empty_title.id for t in prep_after_empty.titles)

    # 2. Step 2: Selecting parent 'Security' expands to both child headings (Token Rotation + JWKS Keys)
    sec_heading = next(h for h in all_headings.values() if h.name == "Security")
    gen_heading = next(h for h in all_headings.values() if h.name == "General")
    ret = repo.ask_retrieve(
        AskRetrieveRequest(
            ask_id=prep.ask_id,
            heading_ids=[sec_heading.id, gen_heading.id],
            record_quota=2,
        ),
        actor="alice",
    )
    assert ret.total_matching_records == 3
    assert ret.records_truncated is True
    assert ret.record_quota == 2
    assert len(ret.records) == 2

    # Default dual-cap (record_quota=None -> default_record_quota=40) returns all matching records cleanly
    ret_all = repo.ask_retrieve(
        AskRetrieveRequest(
            ask_id=prep.ask_id,
            heading_ids=[sec_heading.id, gen_heading.id],
            queries=["JWKS"],
        ),
        actor="alice",
        default_record_quota=40,
    )
    assert ret_all.records_truncated is False
    assert ret_all.record_quota == 40
    ret_uuids = {r.uuid for r in ret_all.records}
    assert {rec_token, rec_jwks, rec_general}.issubset(ret_uuids)

    # 3. Save answer & feedback, then verify ID-only trace hydration survives deletions
    updated = repo.update_ask_trace(
        prep.ask_id,
        AskTraceUpdate(
            answer_md="Tokens rotate every 24h.",
            cited_record_uuids=[rec_token],
            feedback="good",
            feedback_note="Clear citation",
        ),
        actor="alice",
    )
    assert updated.feedback == "good"
    assert updated.feedback_at is not None
    assert updated.has_answer is True

    # Delete one record and verify hydrated trace reports 'deleted' gracefully
    repo.delete_record(rec_jwks, actor="alice")
    detail = repo.get_ask_trace(prep.ask_id)
    assert detail.answer_md == "Tokens rotate every 24h."
    assert any(r.uuid == rec_jwks and r.status == "deleted" for r in detail.step2_records)
    assert detail.cited_records[0].uuid == rec_token
    assert detail.cited_records[0].status == "active"

    # Clear feedback back to 'none'
    cleared = repo.update_ask_trace(
        prep.ask_id, AskTraceUpdate(feedback="none", feedback_note=""), actor="alice"
    )
    assert cleared.feedback == "none"
    assert cleared.feedback_at is None


def test_ask_audit_regressions_migration_ranking_unicode_and_chunks(tmp_path: Path) -> None:
    """Verify FTS heading_path migration, heading priority over queries, Unicode/contractions, and chunking."""
    import sqlite3

    from makulore.config import ServerConfig
    from makulore.db.repository import _build_ask_fts_query
    from makulore.models import AskRetrieveRequest
    from makulore.server.app import create_app

    # 1. Pre-28e3155 DB with heading_path UNINDEXED auto-migrates and rebuilds FTS on startup
    old_data_dir = tmp_path / "legacy_data"
    old_data_dir.mkdir()
    legacy_db_path = old_data_dir / "makulore.sqlite3"
    legacy_db = Database(legacy_db_path)
    legacy_db.initialize()
    legacy_repo = MakuloreRepository(legacy_db)
    legacy_title = legacy_repo.create_title(TitleCreate(folder_path="ops", name="Auth"))
    legacy_src = legacy_repo.create_source(
        source_type="file", title="Legacy Auth", original_filename="auth.md", ingested_by="alice"
    )
    legacy_repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=legacy_src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=legacy_title.id,
                    heading_path=["KerberosKeytab"],
                    content_md="Generic placeholder body text.",
                    source_uuid=legacy_src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    # Simulate old FTS table with heading_path UNINDEXED
    conn = sqlite3.connect(legacy_db_path)
    conn.executescript(
        """
        DROP TABLE search_index;
        DELETE FROM search_index_map;
        CREATE VIRTUAL TABLE search_index USING fts5(
            entity_type UNINDEXED,
            entity_id UNINDEXED,
            title_id UNINDEXED,
            heading_path UNINDEXED,
            body,
            metadata,
            tokenize = 'unicode61'
        );
        """
    )
    conn.close()

    migrated_app = create_app(ServerConfig(data_dir=old_data_dir, auth_mode="trusted"))
    migrated_prep = migrated_app.state.repo.ask_prepare("KerberosKeytab", asked_by="alice")
    assert len(migrated_prep.bm25_record_uuids) == 1

    # 2. _build_ask_fts_query handles contractions, Unicode, >24 words, and exact-token OR without plural stripping
    or_q = _build_ask_fts_query("What's the database's café 東京 port configuration?")
    assert '"s"' not in or_q and '"what"' not in or_q
    assert '"café"' in or_q and '"東京"' in or_q and '"database"' in or_q
    assert _build_ask_fts_query("tokens buses") == '"tokens" OR "buses"'
    long_q = "the " * 25 + "uniquesentinel"
    assert '"uniquesentinel"' in _build_ask_fts_query(long_q)

    # 3. ask_retrieve keeps explicit heading_ids selections even when broad queries exceed record_quota
    repo, _ = _setup_repo(tmp_path / "rank")
    t1 = repo.create_title(TitleCreate(folder_path="eng", name="Spec"))
    s1 = repo.create_source(
        source_type="file", title="SpecDoc", original_filename="spec.md", ingested_by="alice"
    )
    commit1, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=s1.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t1.id,
                    heading_path=["ChosenParent", "Leaf"],
                    content_md="Exact answer buried here without query keyword.",
                    source_uuid=s1.uuid,
                ),
                *[
                    CommitEntryPayload(
                        title_ref=t1.id,
                        heading_path=["Noise", f"Item {i}"],
                        content_md=f"deployment procedure variant {i}",
                        source_uuid=s1.uuid,
                    )
                    for i in range(6)
                ],
            ],
        ),
        ingested_by="alice",
    )
    chosen_rec_uuid = commit1.created_records[0].uuid
    chosen_leaf_id = commit1.created_records[0].heading_id

    # Full heading tree is returned without truncation (>100 headings not needed; >2 headings never truncated)
    prep_full = repo.ask_prepare("buried", asked_by="alice")
    kept_full = [h for t in prep_full.titles for h in t.headings]
    assert prep_full.total_active_headings == len(kept_full) == 9
    assert any(h.id == chosen_leaf_id and h.bm25_hits >= 1 for h in kept_full)

    # get_headings_context returns ONLY records under the selected heading subtree (omitting Noise records)
    t_empty = repo.create_title(TitleCreate(folder_path="eng", name="Brand New", system_prompt="Be brief."))
    contexts = repo.get_headings_context(
        HeadingContextRequest(heading_ids=[chosen_leaf_id], title_refs=[t_empty.full_path])
    )
    assert len(contexts) == 2
    ctx_empty, ctx_spec = contexts[0], contexts[1]
    assert ctx_empty.id == t_empty.id and ctx_empty.selected_headings == []
    assert "Be brief." in ctx_empty.effective_system_prompt
    assert ctx_spec.id == t1.id
    assert len(ctx_spec.existing_heading_paths) == 9
    assert [sh.id for sh in ctx_spec.selected_headings] == [chosen_leaf_id]
    assert [r.uuid for r in ctx_spec.selected_headings[0].records] == [chosen_rec_uuid]

    prep_rank = repo.ask_prepare("answer", asked_by="alice")
    ret_rank = repo.ask_retrieve(
        AskRetrieveRequest(
            ask_id=prep_rank.ask_id,
            heading_ids=[chosen_leaf_id],
            queries=["deployment"],
            record_quota=3,
        ),
        actor="alice",
    )
    assert ret_rank.records[0].uuid == chosen_rec_uuid

    # 4. Chunked IN hydration handles >1000 cited IDs gracefully
    many_ids = [chosen_rec_uuid, *(f"missing-{i}" for i in range(1100))]
    trace = repo.get_ask_trace(prep_rank.ask_id)
    assert trace.id == prep_rank.ask_id
    chunk_rows = repo._batch_heading_paths_for_rows
    assert callable(chunk_rows)
    with repo.db.connection() as c2:
        c2.execute(
            "UPDATE ask_traces SET cited_record_uuids_json = ? WHERE id = ?",
            (__import__("json").dumps(many_ids), prep_rank.ask_id),
        )
    hydrated_many = repo.get_ask_trace(prep_rank.ask_id)
    assert len(hydrated_many.cited_records) == 1101
    assert hydrated_many.cited_records[0].uuid == chosen_rec_uuid


def test_ask_retrieve_elastic_dual_cap_85_15(tmp_path: Path) -> None:
    """Verify elastic 85%/15% dual-cap between selected headings and unseen BM25/RRF records."""
    from makulore.models import AskRetrieveRequest

    repo, _ = _setup_repo(tmp_path)
    t_main = repo.create_title(TitleCreate(folder_path="eng", name="Gateway"))
    t_other = repo.create_title(TitleCreate(folder_path="eng", name="Notes"))
    src = repo.create_source(
        source_type="file", title="Gateway Spec", original_filename="gw.md", ingested_by="alice"
    )

    entries: list[CommitEntryPayload] = []
    # 25 structural records under selected heading ('Selected') + 2 under small heading ('Tiny')
    for i in range(25):
        entries.append(
            CommitEntryPayload(
                title_ref=t_main.id,
                heading_path=["Selected"],
                content_md=f"Selected gateway timeout rule #{i}.",
                source_uuid=src.uuid,
            )
        )
    for i in range(2):
        entries.append(
            CommitEntryPayload(
                title_ref=t_main.id,
                heading_path=["Tiny"],
                content_md=f"Tiny baseline note #{i}.",
                source_uuid=src.uuid,
            )
        )
    # 10 unseen records under another Title mentioning the question keyword ('zephyrflag')
    for i in range(10):
        entries.append(
            CommitEntryPayload(
                title_ref=t_other.id,
                heading_path=["Misc"],
                content_md=f"Unseen operational quirk #{i} involving zephyrflag.",
                source_uuid=src.uuid,
            )
        )

    commit, _ = repo.commit_ingestion(
        CommitRequest(primary_source_uuid=src.uuid, entries=entries),
        ingested_by="alice",
    )
    selected_uuids = {r.uuid for r in commit.created_records[:25]}
    tiny_uuids = {r.uuid for r in commit.created_records[25:27]}
    unseen_uuids = {r.uuid for r in commit.created_records[27:]}

    selected_hid = commit.created_records[0].heading_id
    tiny_hid = commit.created_records[25].heading_id

    # 1. Both groups oversized (25 structural, 10 unseen BM25, cap=20 -> 17 (85%) + 3 (15%))
    prep1 = repo.ask_prepare("How does zephyrflag affect timeout?", asked_by="alice")
    ret1 = repo.ask_retrieve(
        AskRetrieveRequest(ask_id=prep1.ask_id, heading_ids=[selected_hid], record_quota=20),
        actor="alice",
    )
    assert len(ret1.records) == 20
    assert ret1.record_quota == 20
    assert ret1.total_matching_records == 35
    assert ret1.records_truncated is True
    got1_s = [r for r in ret1.records if r.uuid in selected_uuids]
    got1_b = [r for r in ret1.records if r.uuid in unseen_uuids]
    assert len(got1_s) == 17
    assert len(got1_b) == 3
    assert all("bm25" in r.matched_by for r in got1_b)

    # 2. Headings oversized (25), unseen BM25 empty (0), cap=20 -> boundary shifts right (20 structural)
    prep2 = repo.ask_prepare("completelyunmatchedtokenxyz", asked_by="alice")
    ret2 = repo.ask_retrieve(
        AskRetrieveRequest(ask_id=prep2.ask_id, heading_ids=[selected_hid], record_quota=20),
        actor="alice",
    )
    assert len(ret2.records) == 20
    assert ret2.total_matching_records == 25
    assert ret2.records_truncated is True
    assert all(r.uuid in selected_uuids for r in ret2.records)

    # 3. Headings small (2), unseen BM25 oversized (10), cap=10 -> boundary shifts left (2 structural + 8 BM25)
    prep3 = repo.ask_prepare("How does zephyrflag work?", asked_by="alice")
    ret3 = repo.ask_retrieve(
        AskRetrieveRequest(ask_id=prep3.ask_id, heading_ids=[tiny_hid], record_quota=10),
        actor="alice",
    )
    assert len(ret3.records) == 10
    assert ret3.total_matching_records == 12
    assert ret3.records_truncated is True
    assert {r.uuid for r in ret3.records[:2]} == tiny_uuids
    assert all(r.uuid in unseen_uuids and "bm25" in r.matched_by for r in ret3.records[2:])

    # 4. Both groups under cap (2 structural + 10 unseen, cap=20 -> all 12 returned, truncated=False)
    ret4 = repo.ask_retrieve(
        AskRetrieveRequest(ask_id=prep3.ask_id, heading_ids=[tiny_hid], record_quota=20),
        actor="alice",
    )
    assert len(ret4.records) == 12
    assert ret4.records_truncated is False
    assert {r.uuid for r in ret4.records} == (tiny_uuids | unseen_uuids)


def test_audit_regression_repository_and_renderer(tmp_path: Path) -> None:
    """Verify FTS atomic migration, source propagation, implicit folders, archived supersedes, active BM25, and anchors."""
    from makulore.markdown_sync.renderer import compute_heading_anchors, render_markdown_to_html
    from makulore.models import (
        FolderUpsert,
        HeadingNode,
        IngestionAttachmentSpec,
        IngestionPlan,
        IngestionPlanEntry,
        IngestionSourceSpec,
        RecordSummary,
        TitleUpdate,
    )

    db = Database(tmp_path / "audit.sqlite3")
    db.initialize()
    repo = MakuloreRepository(db)

    # 1. Legacy heading_path UNINDEXED FTS schema migrates atomically inside transaction
    with db.connection() as conn:
        conn.execute("DROP TABLE search_index")
        conn.execute(
            """
            CREATE VIRTUAL TABLE search_index USING fts5(
                entity_type UNINDEXED,
                entity_id UNINDEXED,
                title_id UNINDEXED,
                heading_path UNINDEXED,
                body,
                metadata,
                tokenize = 'unicode61'
            )
            """
        )
    repo.rebuild_fts()
    with db.readonly() as conn:
        sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'search_index'"
        ).fetchone()
    assert sql_row is not None
    assert "heading_path UNINDEXED" not in str(sql_row["sql"])

    # 2. Implicit parent folder of an empty explicit subfolder appears in list_folders and succeeds in get_folder
    repo.upsert_folder(FolderUpsert(path="parent-dir/leaf-dir", description="Leaf"))
    folder_paths = [f.path for f in repo.list_folders()]
    assert "parent-dir" in folder_paths
    assert "parent-dir/leaf-dir" in folder_paths
    parent_detail = repo.get_folder("parent-dir")
    assert parent_detail.path == "parent-dir"

    # 3. update_source_content with changed filename/source_type propagates affected_title_ids & updates record FTS
    t_active = repo.create_title(TitleCreate(folder_path="eng", name="Runbook"))
    src = repo.create_source(
        source_type="url",
        title="Deployment Guide",
        canonical_url="https://example.com/guide",
        parsed_markdown="Original guide",
        ingested_by="alice",
    )
    commit_res, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_active.id,
                    heading_path=["Deploy"],
                    content_md="Use token deployment steps.",
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    rec_uuid = commit_res.created_records[0].uuid
    _, _, affected = repo.update_source_content(
        src.uuid,
        source_type="file",
        original_filename="updated_guide_unique_name.pdf",
        stored_relpath=f"{src.uuid}/updated_guide_unique_name.pdf",
    )
    assert t_active.id in affected
    hits = repo.search("updated_guide_unique_name", entity_type="record")
    assert any(h.entity_id == rec_uuid for h in hits)

    # 4. Archived Title record cannot be targeted by supersedes_uuid in validate_plan or commit_ingestion
    t_arch = repo.create_title(TitleCreate(folder_path="eng", name="OldSpec"))
    arch_commit, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_arch.id,
                    heading_path=["Legacy"],
                    content_md="Old spec content",
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    arch_rec_uuid = arch_commit.created_records[0].uuid
    repo.update_title(t_arch.id, TitleUpdate(status="archived"), actor="alice")

    bad_plan = IngestionPlan(
        source=IngestionSourceSpec(
            source_type="url",
            title="New Guide",
            canonical_url="https://example.com/new",
            attachments=[],
        ),
        entries=[
            IngestionPlanEntry(
                title_ref=t_active.id,
                heading_path=["Deploy"],
                content_md="Updated rule",
                supersedes_uuid=arch_rec_uuid,
            )
        ],
    )
    report = repo.validate_plan(bad_plan)
    assert report.valid is False
    assert any("archived" in err.lower() for err in report.errors)
    with pytest.raises(ConflictError, match="archived"):
        repo.commit_ingestion(
            CommitRequest(
                primary_source_uuid=src.uuid,
                entries=[
                    CommitEntryPayload(
                        title_ref=t_active.id,
                        heading_path=["Deploy"],
                        content_md="Updated rule",
                        supersedes_uuid=arch_rec_uuid,
                        source_uuid=src.uuid,
                    )
                ],
            ),
            ingested_by="alice",
        )

    # 5. ask_prepare ignores stale inactive FTS record entries
    with db.connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO search_index (entity_type, entity_id, title_id, heading_path, body, metadata)
            VALUES ('record', ?, ?, 'Legacy', 'staleghostkeyword', 'meta')
            """,
            (arch_rec_uuid, t_arch.id),
        )
        conn.execute(
            "INSERT INTO search_index_map (entity_type, entity_id, title_id, fts_rowid) VALUES ('record', ?, ?, ?)",
            (arch_rec_uuid, t_arch.id, int(cur.lastrowid)),
        )
    prep = repo.ask_prepare("staleghostkeyword", asked_by="alice")
    assert arch_rec_uuid not in prep.bm25_record_uuids

    # 6. compute_heading_anchors fallback matches render_markdown_to_html for inline Markdown & skips inactive headings
    md_doc = "# Title\n\n## `API` & **Auth**\n\nBody\n"
    rendered = render_markdown_to_html(md_doc, strip_yaml_frontmatter=False)
    active_rec = RecordSummary(
        uuid="r1",
        title_id="t1",
        heading_id="h_active",
        heading_path=["`API` & **Auth**"],
        source_id="s1",
        source_title="Src",
        source_type="url",
        content_md="Body",
        status="active",
        ingested_by="alice",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    h_empty = HeadingNode(
        id="h_empty",
        title_id="t1",
        name="`API` & **Auth**",
        path=["`API` & **Auth**"],
        level=2,
        sort_order=0,
        created_at="2026-01-01T00:00:00Z",
        records=[],
    )
    h_active = HeadingNode(
        id="h_active",
        title_id="t1",
        name="`API` & **Auth**",
        path=["`API` & **Auth**"],
        level=2,
        sort_order=1,
        created_at="2026-01-01T00:00:00Z",
        records=[active_rec],
    )
    anchors_with_html = compute_heading_anchors("Title", [h_empty, h_active], rendered_html=rendered)
    anchors_fallback = compute_heading_anchors("Title", [h_empty, h_active])
    assert anchors_fallback["h_active"] == anchors_with_html["h_active"]
    assert "h_empty" not in anchors_fallback

    # Unused import guard check
    _ = IngestionAttachmentSpec


def test_ingestion_plan_with_proposed_new_titles_and_atomicity(tmp_path: Path) -> None:
    """Validate and atomically commit proposed new_titles in existing folders, with rollback on failure."""
    repo, sync = _setup_repo(tmp_path)

    # Admin sets up an empty folder 'eng/services' and an existing title in 'ops'
    repo.upsert_folder(
        FolderUpsert(
            path="eng/services",
            description="Service docs",
            system_prompt="Keep API limits explicit.",
        )
    )
    existing = repo.create_title(TitleCreate(folder_path="ops", name="Payments"))
    archived = repo.create_title(TitleCreate(folder_path="eng/services", name="Legacy API"))
    repo.update_title(archived.id, TitleUpdate(status="archived"))

    src_spec = IngestionSourceSpec(
        source_type="url",
        title="Billing Spec",
        canonical_url="https://example.com/billing",
    )

    # 1. Validation rejects root folder, nonexistent folder, archived conflict, duplicate proposed title, and ambiguous bare slug
    bad_plan = IngestionPlan(
        source=src_spec,
        new_titles=[
            TitleCreate(folder_path="", name="Root Disallowed"),
            TitleCreate(folder_path="missing-folder", name="Ghost"),
            TitleCreate(folder_path="eng/services", name="Legacy API"),
            TitleCreate(folder_path="eng/services", name="Billing"),
            TitleCreate(folder_path="eng/services", name="Billing"),
            TitleCreate(folder_path="eng/services", name="Payments"),
        ],
        entries=[
            IngestionPlanEntry(
                title_ref="missing-folder/ghost",
                heading_path=["Overview"],
                content_md="Should report failed proposed title.",
            ),
            IngestionPlanEntry(
                title_ref="payments",
                heading_path=["Limits"],
                content_md="Ambiguous across ops/payments and eng/services/payments.",
            ),
        ],
    )
    bad_report = repo.validate_plan(bad_plan)
    assert bad_report.valid is False
    assert any("Root folder is not allowed" in e for e in bad_report.errors)
    assert any("does not exist" in e for e in bad_report.errors)
    assert any("archived" in e for e in bad_report.errors)
    assert any("Duplicate proposed title path" in e for e in bad_report.errors)
    assert any("failed validation" in e for e in bad_report.errors)
    assert any("Ambiguous title reference" in e for e in bad_report.errors)

    # 2. Valid plan with proposed new title in existing non-root folder + unused proposed title warning
    good_plan = IngestionPlan(
        source=src_spec,
        new_titles=[
            TitleCreate(
                folder_path="eng/services",
                name="Billing API",
                description="Billing endpoints and webhooks",
                system_prompt="Extract rate limits.",
            ),
            TitleCreate(folder_path="ops", name="Unused Ops Note"),
        ],
        entries=[
            IngestionPlanEntry(
                title_ref="eng/services/billing-api",
                heading_path=["Rate Limits"],
                content_md="**Burst cap**\n\n100 req/s per tenant.",
                locator="Section 2",
            ),
            IngestionPlanEntry(
                title_ref=existing.id,
                heading_path=["Billing Link"],
                content_md="**Service link**\n\nBilling API handles retries.",
            ),
        ],
    )
    good_report = repo.validate_plan(good_plan)
    assert good_report.valid is True, good_report.errors
    assert len(good_report.new_titles) == 2
    assert good_report.new_titles[0].status == "NEW"
    assert good_report.new_titles[0].full_path == "eng/services/billing-api"
    assert good_report.entries[0].title_status == "NEW"
    assert good_report.entries[0].heading_status == "NEW"
    assert good_report.entries[1].title_status == "EXISTING"
    assert any("ops/unused-ops-note" in w for w in good_report.warnings)

    # 3. Atomic rollback: if an entry fails during commit_ingestion, proposed title is NOT left behind
    src = repo.create_source(
        source_type="url",
        title="Billing Spec",
        canonical_url="https://example.com/billing",
        ingested_by="alice",
    )
    with pytest.raises(NotFoundError):
        repo.commit_ingestion(
            CommitRequest(
                primary_source_uuid=src.uuid,
                new_titles=[
                    TitleCreate(
                        folder_path="eng/services",
                        name="Rollback Title",
                    )
                ],
                entries=[
                    CommitEntryPayload(
                        title_ref="eng/services/rollback-title",
                        heading_path=["Overview"],
                        content_md="Should roll back.",
                        supersedes_uuid="nonexistent-record-uuid",
                        source_uuid=src.uuid,
                    )
                ],
            ),
            ingested_by="alice",
        )
    with pytest.raises(NotFoundError):
        repo.get_title_by_ref("eng/services/rollback-title")

    # 4. Commit succeeds atomically: creates title + heading + record + FTS + .md + curation log
    commit_res, affected_ids = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            new_titles=[
                TitleCreate(
                    folder_path="eng/services",
                    name="Billing API",
                    description="Billing endpoints and webhooks",
                    system_prompt="Extract rate limits.",
                )
            ],
            entries=[
                CommitEntryPayload(
                    title_ref="eng/services/billing-api",
                    heading_path=["Rate Limits"],
                    content_md="**Burst cap**\n\n100 req/s per tenant.",
                    locator="Section 2",
                    source_uuid=src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    assert commit_res.created_titles == ["eng/services/billing-api"]
    assert len(commit_res.created_records) == 1
    assert commit_res.created_records[0].title_full_path == "eng/services/billing-api"

    sync.sync_titles(repo, affected_ids)
    created_title = repo.get_title_by_ref("eng/services/billing-api")
    assert "Keep API limits explicit." in created_title.effective_system_prompt
    assert "Extract rate limits." in created_title.effective_system_prompt
    assert (tmp_path / "kb" / "eng" / "services" / "billing-api.md").is_file()
    hits = repo.search("Burst cap")
    assert any(h.title_path == "eng/services/billing-api" for h in hits)
    events = repo.list_curation_events(title_id=created_title.id)
    assert any(e.entity_type == "title" and e.action == "created" and e.actor == "alice" for e in events)

    # 5. Regression checks: archived-only implicit folder rejected, invalid root does not shadow active bare slug,
    # and errored entry targeting a valid proposed title does not trigger a false unused-title warning
    retired_only = repo.create_title(TitleCreate(folder_path="retired", name="Old Doc"))
    repo.update_title(retired_only.id, TitleUpdate(status="archived"))
    with pytest.raises(ValidationError, match="does not exist"):
        repo.create_title(
            TitleCreate(folder_path="retired", name="New Doc"),
            require_existing_folder=True,
        )

    reg_plan = IngestionPlan(
        source=src_spec,
        new_titles=[
            TitleCreate(folder_path="retired", name="Hidden Folder Doc"),
            TitleCreate(folder_path="", name="Payments"),
            TitleCreate(folder_path="eng/services", name="Webhooks"),
        ],
        entries=[
            IngestionPlanEntry(
                title_ref="payments",
                heading_path=["Overview"],
                content_md="Should resolve to existing active ops/payments.",
            ),
            IngestionPlanEntry(
                title_ref="eng/services/webhooks",
                heading_path=["Retries"],
                content_md="Valid proposed title, bad source_ref.",
                source_ref="att-missing",
            ),
        ],
    )
    reg_report = repo.validate_plan(reg_plan)
    assert reg_report.valid is False
    assert reg_report.new_titles[0].status == "ERROR"
    assert "does not exist" in (reg_report.new_titles[0].error or "")
    assert reg_report.entries[0].title_full_path == "ops/payments"
    assert reg_report.entries[0].title_status == "EXISTING"
    assert reg_report.entries[0].error is None
    assert reg_report.entries[1].title_status == "NEW"
    assert not any("eng/services/webhooks" in w for w in reg_report.warnings)


def test_relational_record_links_lifecycle_archive_rename_delete(tmp_path: Path) -> None:
    """Relational record_links validate strictly, render cleanly, survive archive/restore/rename, and cascade on delete."""
    repo, sync = _setup_repo(tmp_path)
    repo.upsert_folder(FolderUpsert(path="eng", description="Engineering"))

    t_auth = repo.create_title(TitleCreate(folder_path="eng", name="Auth Service"))
    t_pay = repo.create_title(TitleCreate(folder_path="eng", name="Payments"))
    t_old = repo.create_title(TitleCreate(folder_path="eng", name="Legacy"))
    repo.update_title(t_old.id, TitleUpdate(status="archived"))

    src_spec = IngestionSourceSpec(
        source_type="url",
        title="Arch Notes",
        canonical_url="https://example.com/arch",
    )

    # 1. Validation rejects missing, archived, and self-linked titles
    bad_plan = IngestionPlan(
        source=src_spec,
        entries=[
            IngestionPlanEntry(
                title_ref="eng/payments",
                heading_path=["Security"],
                content_md="Uses Auth Service.",
                linked_title_refs=["eng/payments", "eng/legacy", "eng/missing"],
            )
        ],
    )
    bad_report = repo.validate_plan(bad_plan)
    assert bad_report.valid is False
    assert any("own Title" in e for e in bad_report.errors)
    assert any("archived" in e for e in bad_report.errors)
    assert any("does not exist" in e for e in bad_report.errors)

    # 2. Valid plan linking to both existing title and proposed new title
    good_plan = IngestionPlan(
        source=src_spec,
        new_titles=[TitleCreate(folder_path="eng", name="Rate Limits")],
        entries=[
            IngestionPlanEntry(
                title_ref="eng/payments",
                heading_path=["Security"],
                content_md="**Token check**\n\nValidates JWT tokens and applies tenant quotas.",
                linked_title_refs=["eng/auth-service", "eng/rate-limits"],
            ),
            IngestionPlanEntry(
                title_ref="eng/rate-limits",
                heading_path=["Quotas"],
                content_md="**Default cap**\n\n100 req/s.",
            ),
        ],
    )
    good_report = repo.validate_plan(good_plan)
    assert good_report.valid is True, good_report.errors
    assert good_report.entries[0].linked_title_paths == ["eng/auth-service", "eng/rate-limits"]

    src = repo.create_source(
        source_type="url",
        title="Arch Notes",
        canonical_url="https://example.com/arch",
        ingested_by="alice",
    )
    commit_res, affected = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            new_titles=[TitleCreate(folder_path="eng", name="Rate Limits")],
            entries=[
                CommitEntryPayload(
                    title_ref="eng/payments",
                    heading_path=["Security"],
                    content_md="**Token check**\n\nValidates JWT tokens and applies tenant quotas.",
                    source_uuid=src.uuid,
                    linked_title_refs=["eng/auth-service", "eng/rate-limits"],
                ),
                CommitEntryPayload(
                    title_ref="eng/rate-limits",
                    heading_path=["Quotas"],
                    content_md="**Default cap**\n\n100 req/s.",
                    source_uuid=src.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    sync.sync_titles(repo, affected)
    pay_rec = commit_res.created_records[0]
    assert [lt.full_path for lt in pay_rec.linked_titles] == ["eng/auth-service", "eng/rate-limits"]

    # Exported .md includes clickable links and target Title exposes backlinks
    pay_md = (tmp_path / "kb" / "eng" / "payments.md").read_text(encoding="utf-8")
    assert "[Auth Service](/kb/eng/auth-service)" in pay_md
    assert "[Rate Limits](/kb/eng/rate-limits)" in pay_md
    auth_detail = repo.get_title_by_ref(t_auth.id)
    assert len(auth_detail.backlinks) == 1
    assert auth_detail.backlinks[0].record_uuid == pay_rec.uuid
    assert auth_detail.backlinks[0].source_title_full_path == "eng/payments"

    # 3. Archive target title -> hidden from active view & .md, visible in include_inactive=True,
    # preserved when editing with preserve_archived_links=True, and restored automatically
    t_limits = repo.get_title_by_ref("eng/rate-limits")
    archived_auth, old_rel = repo.update_title(t_auth.id, TitleUpdate(status="archived"))
    sync.apply_title_update(archived_auth, old_relpath=old_rel, repo=repo)

    pay_active = repo.get_title_by_ref(t_pay.id, include_inactive=False)
    assert [lt.full_path for lt in pay_active.headings[0].records[0].linked_titles] == [
        "eng/rate-limits"
    ]
    pay_all = repo.get_title_by_ref(t_pay.id, include_inactive=True)
    assert [
        (lt.full_path, lt.status) for lt in pay_all.headings[0].records[0].linked_titles
    ] == [("eng/auth-service", "archived"), ("eng/rate-limits", "active")]
    pay_md_arch = (tmp_path / "kb" / "eng" / "payments.md").read_text(encoding="utf-8")
    assert "auth-service" not in pay_md_arch
    assert "[Rate Limits](/kb/eng/rate-limits)" in pay_md_arch

    # Editing in active_only mode preserves the hidden archived link,
    # and default include_archived_links=False omits archived links from the returned RecordWithTitle
    upd_pay, eff = repo.update_record(
        pay_rec.uuid,
        RecordUpdate(
            content_md="**Token check**\n\nValidates JWT tokens cleanly.",
            linked_title_ids=[t_limits.id],
        ),
        actor="alice",
        preserve_archived_links=True,
    )
    assert [lt.full_path for lt in upd_pay.linked_titles] == ["eng/rate-limits"]
    sync.sync_titles(repo, eff)

    # Restore Auth Service -> link automatically returns
    restored_auth, old_rel2 = repo.update_title(t_auth.id, TitleUpdate(status="active"))
    sync.apply_title_update(restored_auth, old_relpath=old_rel2, repo=repo)
    pay_md_restored = (tmp_path / "kb" / "eng" / "payments.md").read_text(encoding="utf-8")
    assert "[Auth Service](/kb/eng/auth-service)" in pay_md_restored

    # 4. Rename target title -> link path & name update automatically in referencing .md
    renamed_auth, old_rel3 = repo.update_title(
        t_auth.id, TitleUpdate(name="Identity Service", slug="identity-service")
    )
    sync.apply_title_update(renamed_auth, old_relpath=old_rel3, repo=repo)
    pay_md_renamed = (tmp_path / "kb" / "eng" / "payments.md").read_text(encoding="utf-8")
    assert "[Identity Service](/kb/eng/identity-service)" in pay_md_renamed

    # 5. Reject blank link ref, archived title, or self-link on update_record
    with pytest.raises(ValidationError, match="cannot be blank"):
        repo.update_record(pay_rec.uuid, RecordUpdate(linked_title_ids=["   "]), actor="alice")
    with pytest.raises(ValidationError, match="archived"):
        repo.update_record(pay_rec.uuid, RecordUpdate(linked_title_ids=[t_old.id]), actor="alice")
    with pytest.raises(ValidationError, match="own Title"):
        repo.update_record(pay_rec.uuid, RecordUpdate(linked_title_ids=[t_pay.id]), actor="alice")

    # 6. Delete target title -> cascades record_links and re-syncs referencing .md cleanly
    ref_ids = repo.list_referencing_title_ids([t_limits.id])
    del_rel = repo.delete_title(t_limits.id)
    sync.delete_title_file(del_rel)
    sync.sync_titles(repo, ref_ids)
    pay_md_after_del = (tmp_path / "kb" / "eng" / "payments.md").read_text(encoding="utf-8")
    assert "rate-limits" not in pay_md_after_del
    assert "[Identity Service](/kb/eng/identity-service)" in pay_md_after_del

    # 7. Moving record onto a Title it linked to automatically drops the now-self link
    moved_rec, moved_aff = repo.update_record(
        pay_rec.uuid, RecordUpdate(title_id=t_auth.id), actor="alice"
    )
    sync.sync_titles(repo, moved_aff)
    assert moved_rec.linked_titles == []

    # 8. list_active_title_details skips backlinks, and trailing backslashes in linked Title names escape cleanly
    t_slash = repo.create_title(TitleCreate(folder_path="eng", name=r"Edge Case [v1] \ "))
    slash_name_fix = repo.create_title(
        TitleCreate(folder_path="eng", name=r"TrailingSlash\\", slug="trailing-slash")
    )
    _, slash_eff = repo.update_record(
        pay_rec.uuid,
        RecordUpdate(title_id=t_pay.id, linked_title_ids=[slash_name_fix.id, t_slash.id]),
        actor="alice",
    )
    sync.sync_titles(repo, slash_eff)
    pay_md_slash = (tmp_path / "kb" / "eng" / "payments.md").read_text(encoding="utf-8")
    assert r"[TrailingSlash\\\\](/kb/eng/trailing-slash)" in pay_md_slash
    assert r"[Edge Case \[v1\] \\](/kb/eng/edge-case-v1)" in pay_md_slash
    assert all(td.backlinks == [] for td in repo.list_active_title_details())


def test_lint_kb_deterministic_checks_scoping_and_thresholds(tmp_path: Path) -> None:
    """Exercise all 14 deterministic lint checks, folder/title scoping, thresholds, and limit/truncation."""
    from datetime import UTC, datetime, timedelta

    repo, _ = _setup_repo(tmp_path)

    # Folders: empty explicit folder 'unused-folder' + populated 'eng' and 'ops'
    repo.upsert_folder(FolderUpsert(path="unused-folder", description="Idle"))
    repo.upsert_folder(FolderUpsert(path="eng", description="Engineering"))
    repo.upsert_folder(FolderUpsert(path="ops", description="Operations"))

    # Titles: missing description, empty, bloated heading/title, deep heading, orphan, archived target
    t_no_desc = repo.create_title(TitleCreate(folder_path="eng", name="Auth Service", description=""))
    repo.create_title(
        TitleCreate(folder_path="eng", name="Empty Guide", description="Has no records")
    )
    t_orphan = repo.create_title(
        TitleCreate(folder_path="ops", name="Isolated Ops", description="No links")
    )
    t_archived = repo.create_title(
        TitleCreate(folder_path="ops", name="Old Wiki", description="Deprecated")
    )

    # Sources: active direct source, parent+child attachment source, completely orphan source
    src_main = repo.create_source(
        source_type="url",
        title="Main Doc",
        canonical_url="https://example.com/main",
        ingested_by="alice",
    )
    src_parent = repo.create_source(
        source_type="url",
        title="Email Thread",
        canonical_url="https://example.com/email",
        ingested_by="alice",
    )
    src_att = repo.create_source(
        source_type="file",
        title="att.pdf",
        original_filename="att.pdf",
        stored_relpath="x/att.pdf",
        sha256="a" * 64,
        parent_source_uuid=src_parent.uuid,
        ingested_by="alice",
    )
    src_orphan = repo.create_source(
        source_type="url",
        title="Unused Ref",
        canonical_url="https://example.com/unused",
        ingested_by="alice",
    )

    # Commit records triggering bloated_heading/title, deep_heading, near_duplicate_records,
    # unlinked_title_mention, archived_target_link, child-attachment non-orphan, dangling_superseded, stale_record
    commit_res, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src_main.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_no_desc.id,
                    heading_path=["L1", "L2", "L3", "L4"],
                    content_md="**Rate limiter settings**\n\nAllows 100 requests per second per tenant across Isolated Ops clusters.",
                    source_uuid=src_main.uuid,
                    linked_title_refs=[t_archived.id],
                ),
                CommitEntryPayload(
                    title_ref=t_no_desc.id,
                    heading_path=["L1", "L2", "L3", "L4"],
                    content_md="**Rate limiter settings**\n\nAllows 100 requests per second per tenant across production clusters.",
                    source_uuid=src_att.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_no_desc.id,
                    heading_path=["L1", "L2", "L3", "L4"],
                    content_md="**Token expiry**\n\nAccess tokens expire after 15 minutes.",
                    source_uuid=src_main.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_orphan.id,
                    heading_path=["Runbook"],
                    content_md="**Standalone step**\n\nRestart worker process on maintenance alert.",
                    source_uuid=src_main.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    rec_first = commit_res.created_records[0]
    rec_third = commit_res.created_records[2]

    # Archive target title so rec_first now triggers archived_target_link
    repo.update_title(t_archived.id, TitleUpdate(status="archived"))

    # Create a dangling superseded record (superseded_by_uuid=None) and backdate rec_third as stale
    with repo.db.connection() as conn:
        old_ts = (datetime.now(UTC) - timedelta(days=240)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        conn.execute(
            "UPDATE records SET updated_at = ? WHERE uuid = ?",
            (old_ts, rec_third.uuid),
        )
        conn.execute(
            """
            INSERT INTO records (uuid, title_id, heading_id, source_id, content_md, locator, status, superseded_by_uuid, ingested_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, '', 'superseded', NULL, 'alice', ?, ?)
            """,
            ("dangling-sup-1", t_no_desc.id, rec_first.heading_id, src_main.uuid, "Old fact", old_ts, old_ts),
        )

    # Create ask_traces: 1 bad feedback trace
    prep = repo.ask_prepare("How do workers handle retries?", asked_by="bob")
    repo.update_ask_trace(
        prep.ask_id,
        AskTraceUpdate(feedback="bad", feedback_note="Missing"),
        actor="bob",
        is_admin=False,
    )

    # Full admin lint with small thresholds to fire all 14 checks
    report = repo.lint_kb(
        include_ask_gaps=True,
        bloated_heading=2,
        bloated_title=2,
        stale_days=90,
        duplicate_similarity=0.5,
    )
    found_codes = {iss.code for iss in report.issues}
    expected_all = {
        "missing_title_description",
        "empty_title",
        "empty_folder",
        "bloated_heading",
        "bloated_title",
        "deep_heading",
        "orphan_title",
        "archived_target_link",
        "unlinked_title_mention",
        "dangling_superseded",
        "near_duplicate_records",
        "orphan_source",
        "stale_record",
        "ask_knowledge_gap",
    }
    assert found_codes == expected_all

    # Parent source of an active child attachment is NOT flagged as orphan_source; unused source IS flagged
    orphan_src_ids = {iss.source_uuid for iss in report.issues if iss.code == "orphan_source"}
    assert src_orphan.uuid in orphan_src_ids
    assert src_parent.uuid not in orphan_src_ids

    # Folder scoping excludes empty_folder outside 'ops', orphan_source, and ask_knowledge_gap
    ops_report = repo.lint_kb(folder_path="ops", include_ask_gaps=True)
    assert ops_report.scoped_folder == "ops"
    assert ops_report.scanned_titles == 1
    assert {iss.code for iss in ops_report.issues} == {"orphan_title"}

    # Title scoping + custom higher thresholds clears bloated_* and stale_record
    auth_report = repo.lint_kb(
        title_ref="eng/auth-service",
        bloated_heading=10,
        bloated_title=10,
        stale_days=365,
        duplicate_similarity=0.99,
    )
    auth_codes = {iss.code for iss in auth_report.issues}
    assert "bloated_heading" not in auth_codes
    assert "bloated_title" not in auth_codes
    assert "stale_record" not in auth_codes
    assert "near_duplicate_records" not in auth_codes

    # Truncation preserves accurate total_issues & counts
    limited = repo.lint_kb(include_ask_gaps=True, bloated_heading=2, bloated_title=2, limit=3)
    assert limited.truncated is True
    assert len(limited.issues) == 3
    assert limited.total_issues > 3

    # Unknown check raises ValidationError; include_ask_gaps=False hides ask gaps
    with pytest.raises(ValidationError, match="Unknown lint check"):
        repo.lint_kb(checks=["no_such_check"])
    author_report = repo.lint_kb(include_ask_gaps=False)
    assert "ask_knowledge_gap" not in {iss.code for iss in author_report.issues}


def test_lint_kb_chains_severity_scope_conflict_and_unicode(tmp_path: Path) -> None:
    """Verify multi-hop supersede chains, pre-limit severity filter, scope conflict check, and Unicode tokens."""
    repo, _ = _setup_repo(tmp_path)
    t_eng = repo.create_title(
        TitleCreate(folder_path="eng", name="Deploy Guide", description="Deployment steps")
    )
    src = repo.create_source(
        source_type="url",
        title="Deploy Doc",
        canonical_url="https://example.com/deploy",
        ingested_by="alice",
    )
    com, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_eng.id,
                    heading_path=["SSL"],
                    content_md="**Déploiement sécurisé**\n\nConfigurer certificat numérique interne pour production.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_eng.id,
                    heading_path=["SSL"],
                    content_md="**Déploiement sécurisé**\n\nConfigurer certificat numérique interne pour staging.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_eng.id,
                    heading_path=["Chain"],
                    content_md="**Current Fact**\n\nLatest value v3.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_eng.id,
                    heading_path=["Chain"],
                    content_md="**Archived Target**\n\nWill be archived.",
                    source_uuid=src.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    rec_active = com.created_records[2]
    rec_arch = com.created_records[3]
    repo.update_record(rec_arch.uuid, RecordUpdate(status="archived"), actor="alice")

    # Add multi-hop valid chain (hop-a -> hop-b -> rec_active), dead-end chain (dead-a -> dead-b -> NULL),
    # archived target (arch-a -> rec_arch), and 2-node cycle (cyc-a <-> cyc-b).
    with repo.db.connection() as conn:
        now_ts = "2026-12-01T00:00:00Z"
        rows = [
            ("hop-b", t_eng.id, rec_active.heading_id, src.uuid, "Old v2", "superseded", rec_active.uuid),
            ("hop-a", t_eng.id, rec_active.heading_id, src.uuid, "Old v1", "superseded", "hop-b"),
            ("dead-b", t_eng.id, rec_active.heading_id, src.uuid, "Dead end", "superseded", None),
            ("dead-a", t_eng.id, rec_active.heading_id, src.uuid, "Points to dead end", "superseded", "dead-b"),
            ("arch-a", t_eng.id, rec_active.heading_id, src.uuid, "Points to archived", "superseded", rec_arch.uuid),
            ("cyc-a", t_eng.id, rec_active.heading_id, src.uuid, "Cycle A", "superseded", None),
            ("cyc-b", t_eng.id, rec_active.heading_id, src.uuid, "Cycle B", "superseded", "cyc-a"),
        ]
        for r_uuid, tid, hid, sid, md, st, sup_tgt in rows:
            conn.execute(
                """
                INSERT INTO records (uuid, title_id, heading_id, source_id, content_md, locator, status, superseded_by_uuid, ingested_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, '', ?, ?, 'alice', ?, ?)
                """,
                (r_uuid, tid, hid, sid, md, st, sup_tgt, now_ts, now_ts),
            )
        conn.execute(
            "UPDATE records SET superseded_by_uuid = 'cyc-b' WHERE uuid = 'cyc-a'"
        )

    # Multi-hop active chain is valid; dead-end, archived-target, and cycle are flagged
    sup_report = repo.lint_kb(checks=["dangling_superseded"])
    flagged_uuids = {iss.record_uuid for iss in sup_report.issues}
    assert "hop-a" not in flagged_uuids
    assert "hop-b" not in flagged_uuids
    assert {"dead-a", "dead-b", "arch-a", "cyc-a", "cyc-b"} <= flagged_uuids

    # Unicode accented words participate in near_duplicate_records
    dup_report = repo.lint_kb(checks=["near_duplicate_records"], duplicate_similarity=0.5)
    assert len(dup_report.issues) == 1

    # Severity filtering applies before limit truncation while preserving summary counts
    info_only = repo.lint_kb(severity="info", limit=1, bloated_title=2, duplicate_similarity=0.5)
    assert info_only.counts_by_severity["warning"] > 0
    assert info_only.counts_by_severity["info"] > 0
    assert len(info_only.issues) == 1
    assert info_only.issues[0].severity == "info"

    with pytest.raises(ValidationError, match="Unknown lint severity"):
        repo.lint_kb(severity="critical")  # type: ignore[arg-type]

    # Passing both folder and title raises ValidationError
    with pytest.raises(ValidationError, match="either folder or title"):
        repo.lint_kb(folder_path="eng", title_ref="eng/deploy-guide")


def test_archived_immutability_supersedes_status_and_lint_counts_scope(tmp_path: Path) -> None:
    """Verify archived titles block record edits/deletes, supersedes_uuid requires active records, and lint counts/slugs behave safely."""
    repo, _ = _setup_repo(tmp_path)
    t_arch = repo.create_title(TitleCreate(folder_path="eng", name="Legacy", description="Old"))
    t_go = repo.create_title(TitleCreate(folder_path="", name="Go", description="Go runtime"))
    t_notes = repo.create_title(TitleCreate(folder_path="eng", name="Notes", description="Notes"))

    src = repo.create_source(
        source_type="url",
        title="Ref",
        canonical_url="https://example.com/ref",
        ingested_by="alice",
    )
    com, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_arch.id,
                    heading_path=["Sec"],
                    content_md="**Fact**\n\nLegacy item.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_notes.id,
                    heading_path=["General"],
                    content_md="**Sentence**\n\nPlease go ahead with deployment.",
                    source_uuid=src.uuid,
                ),
            ],
        ),
        ingested_by="alice",
    )
    arch_rec = com.created_records[0]
    notes_rec = com.created_records[1]

    # Archiving title blocks update_record and delete_record; archiving a record blocks supersedes_uuid
    repo.update_title(t_arch.id, TitleUpdate(status="archived"), actor="alice")
    with pytest.raises(ValidationError, match="archived title"):
        repo.update_record(arch_rec.uuid, RecordUpdate(content_md="Updated"), actor="alice")
    with pytest.raises(ValidationError, match="archived title"):
        repo.delete_record(arch_rec.uuid, actor="alice")

    repo.update_record(notes_rec.uuid, RecordUpdate(status="archived"), actor="alice")
    plan_report = repo.validate_plan(
        IngestionPlan(
            source=IngestionSourceSpec(
                source_type="url",
                title="Ref",
                canonical_url="https://example.com/ref",
            ),
            entries=[
                IngestionPlanEntry(
                    title_ref=t_go.id,
                    heading_path=["H"],
                    content_md="Newer fact",
                    supersedes_uuid=notes_rec.uuid,
                )
            ],
        )
    )
    assert plan_report.valid is False
    assert "not active" in (plan_report.entries[0].error or "")
    with pytest.raises(ConflictError, match="not active"):
        repo.commit_ingestion(
            CommitRequest(
                primary_source_uuid=src.uuid,
                entries=[
                    CommitEntryPayload(
                        title_ref=t_go.id,
                        heading_path=["H"],
                        content_md="Newer fact",
                        source_uuid=src.uuid,
                        supersedes_uuid=notes_rec.uuid,
                    )
                ],
            ),
            ingested_by="alice",
        )

    # Restore active record containing "go" — short root slug "go" must NOT trigger unlinked_title_mention
    repo.update_record(notes_rec.uuid, RecordUpdate(status="active"), actor="alice")
    mention_report = repo.lint_kb(checks=["unlinked_title_mention"])
    assert all(iss.metadata.get("target_title_id") != t_go.id for iss in mention_report.issues)

    # counts_by_code matches filtered severity when severity="info"
    info_report = repo.lint_kb(severity="info")
    assert set(info_report.counts_by_code) == {iss.code for iss in info_report.issues}
    assert sum(info_report.counts_by_code.values()) == info_report.total_issues


def test_batch_c_fts_isolation_version_migration_sync_and_perf(tmp_path: Path) -> None:
    """Verify Batch C: records_fts isolation, user_version migration, sync races, delete_title_with_refs, and query opts."""
    from makulore.db.database import CURRENT_SCHEMA_VERSION

    # 1. Fresh DB gets CURRENT_SCHEMA_VERSION immediately without redundant rebuild flag
    db_path = tmp_path / "batch_c.sqlite3"
    db = Database(db_path)
    db.initialize()
    assert db.fts_needs_rebuild is False
    with db.readonly() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == CURRENT_SCHEMA_VERSION

    repo = MakuloreRepository(db)
    sync = MarkdownSyncManager(tmp_path / "kb")

    repo.upsert_folder(FolderUpsert(path="eng/backend", description="Backend"))
    repo.upsert_folder(FolderUpsert(path="eng/empty", description="Truly empty"))
    t_main = repo.create_title(
        TitleCreate(folder_path="eng/backend", name="API Auth", description="Auth details")
    )
    t_target = repo.create_title(
        TitleCreate(folder_path="eng/backend", name="Token Store", description="Storage")
    )

    # Create a source with huge repeated noise in parsed_markdown, while the extracted record only talks about tokens
    noisy_source = repo.create_source(
        source_type="url",
        title="Noisy Spec",
        canonical_url="https://example.com/noisy-spec",
        parsed_markdown=("quantumflux " * 500) + "\nRelevant paragraph.",
        ingested_by="alice",
    )
    com, _ = repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=noisy_source.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_main.id,
                    heading_path=["Overview"],
                    content_md="**Token Rule**\n\nAccess tokens expire in 60 minutes.",
                    source_uuid=noisy_source.uuid,
                    linked_title_refs=[t_target.id],
                )
            ],
        ),
        ingested_by="alice",
    )
    rec_uuid = com.created_records[0].uuid
    sync.sync_titles(repo, {t_main.id, t_target.id})

    # 2. records_fts isolates Q&A from sources.parsed_markdown, while search_index still indexes sources
    with db.readonly() as conn:
        assert repo._run_ask_fts_query(conn, "quantumflux", limit=10) == []
        hits = repo._run_ask_fts_query(conn, "tokens expire", limit=10, include_snippet=True)
        assert len(hits) == 1 and hits[0][0] == rec_uuid and "expire" in hits[0][1].lower()
    assert any(h.entity_type == "source" for h in repo.search("quantumflux"))

    # 3. Simulate pre-v2 DB needing backfill: reset user_version=0 and wipe records_fts*
    with db.connection() as conn:
        conn.execute("DELETE FROM records_fts")
        conn.execute("DELETE FROM records_fts_map")
        conn.execute("PRAGMA user_version = 0")

    db_reopened = Database(db_path)
    db_reopened.initialize()
    assert db_reopened.fts_needs_rebuild is True
    # Before rebuild_fts() runs, user_version must stay 0 so crash recovery remains intact
    with db_reopened.readonly() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 0

    repo2 = MakuloreRepository(db_reopened)
    repo2.rebuild_fts()
    assert db_reopened.fts_needs_rebuild is False
    with db_reopened.readonly() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == CURRENT_SCHEMA_VERSION
        hits_after = repo2._run_ask_fts_query(conn, "tokens", limit=10)
        assert [h[0] for h in hits_after] == [rec_uuid]

    # 4. read_title_markdown heals stale disk file; apply_title_update(..., repo=repo2) writes fresh DB state
    stale_snapshot = repo2.get_title_by_ref(t_main.id)
    updated_detail, _ = repo2.update_title(
        t_main.id,
        TitleUpdate(description="Updated fresh description"),
        actor="alice",
    )
    disk_path = tmp_path / "kb" / "eng" / "backend" / "api-auth.md"
    disk_path.write_text("# Stale Disk File\n", encoding="utf-8")
    healed_md = sync.read_title_markdown(updated_detail)
    assert "Updated fresh description" in healed_md
    assert "Updated fresh description" in disk_path.read_text(encoding="utf-8")

    disk_path.write_text("# Corrupted\n", encoding="utf-8")
    sync.apply_title_update(stale_snapshot, repo=repo2)
    assert "Updated fresh description" in disk_path.read_text(encoding="utf-8")

    # 5. lint_kb empty_folder does not flag parent 'eng' when 'eng/backend' has active titles, but flags 'eng/empty'
    empty_report = repo2.lint_kb(checks=["empty_folder"])
    flagged_folders = {iss.folder_path for iss in empty_report.issues}
    assert "eng" not in flagged_folders
    assert "eng/backend" not in flagged_folders
    assert "eng/empty" in flagged_folders

    # 6. list_ask_traces projected counts match get_ask_trace exactly
    from makulore.models import AskRetrieveRequest, AskTraceSummary

    prep = repo2.ask_prepare("When do access tokens expire?", asked_by="alice")
    main_title_cat = next(t for t in prep.titles if t.id == t_main.id)
    ret = repo2.ask_retrieve(
        AskRetrieveRequest(
            ask_id=prep.ask_id,
            heading_ids=[main_title_cat.headings[0].id],
            queries=["expire"],
        ),
        actor="alice",
    )
    assert len(ret.records) == 1
    repo2.update_ask_trace(
        prep.ask_id,
        AskTraceUpdate(answer_md="60 minutes.", cited_record_uuids=[rec_uuid]),
        actor="alice",
    )
    listed = repo2.list_ask_traces(limit=10)
    full_trace = repo2.get_ask_trace(prep.ask_id)
    assert len(listed) == 1
    expected_summary = AskTraceSummary.model_validate(
        {k: getattr(full_trace, k) for k in AskTraceSummary.model_fields}
    )
    assert listed[0] == expected_summary
    assert listed[0].has_answer is True
    assert listed[0].step2_query_count == 1
    assert listed[0].cited_record_count == 1

    # 7. delete_title_with_refs atomically collects referencing title IDs before CASCADE delete
    relpath, ref_ids = repo2.delete_title_with_refs(t_target.id)
    assert relpath == "eng/backend/token-store.md"
    assert ref_ids == {t_main.id}
    sync.delete_title_file(relpath)
    sync.sync_titles(repo2, ref_ids)
    assert "Token Store" not in disk_path.read_text(encoding="utf-8")


def test_inline_markdown_image_sanitization_and_asset_validation(tmp_path: Path) -> None:
    """Verify only /sources/<uuid>/raw renders as <img> and validate_plan rejects bad asset:// refs."""
    valid_html = render_markdown_to_html(
        "![Architecture Diagram](/sources/12345678-1234-1234-1234-123456789abc/raw)"
    )
    assert '<a class="wiki-image-link" href="/sources/12345678-1234-1234-1234-123456789abc/raw"' in valid_html
    assert '<img class="wiki-inline-image" src="/sources/12345678-1234-1234-1234-123456789abc/raw"' in valid_html

    for unsafe_md in (
        "![External](https://evil.example.com/tracker.png)",
        "![DataURI](data:image/png;base64,AAAA)",
        "![Traversal](/sources/../secrets/raw)",
        "![Unresolved](asset://img-1)",
    ):
        unsafe_html = render_markdown_to_html(unsafe_md)
        assert "<img" not in unsafe_html
        assert "[Image:" in unsafe_html

    repo, _ = _setup_repo(tmp_path)
    t_eng = repo.create_title(TitleCreate(folder_path="eng", name="Media"))
    plan_bad = IngestionPlan(
        source=IngestionSourceSpec(
            source_type="file",
            title="Deck",
            local_path=str(tmp_path / "deck.pptx"),
            original_filename="deck.pptx",
            parsed_markdown="Slide content",
        ),
        entries=[
            IngestionPlanEntry(
                title_ref=t_eng.id,
                heading_path=["Diagrams"],
                content_md="Summary\n\n![Missing](asset://img-99)",
            )
        ],
    )
    rep_bad = repo.validate_plan(plan_bad)
    assert rep_bad.valid is False
    assert any("img-99" in err for err in rep_bad.errors)

    plan_ok = IngestionPlan(
        source=IngestionSourceSpec(
            source_type="file",
            title="Snap",
            local_path=str(tmp_path / "snap.png"),
            original_filename="snap.png",
            parsed_markdown="![Snap](asset://primary)",
        ),
        entries=[
            IngestionPlanEntry(
                title_ref=t_eng.id,
                heading_path=["Diagrams"],
                content_md=(
                    "Summary mentioning `asset://literal-uri`.\n\n"
                    "```yaml\nuri: asset://code-only\nimg: ![x](asset://code-img)\n```\n\n"
                    "![Snap](asset://primary)"
                ),
            )
        ],
    )
    rep_ok = repo.validate_plan(plan_ok)
    assert rep_ok.valid is True

    # Embedded child image referenced only via /sources/<uuid>/raw in content_md is NOT an orphan_source
    parent_src = repo.create_source(
        source_type="file",
        title="Deck.pptx",
        original_filename="deck.pptx",
        stored_relpath="p/deck.pptx",
        sha256="p" * 64,
        mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        size_bytes=100,
        parsed_markdown="Slide 1",
        ingested_by="alice",
    )
    child_img = repo.create_source(
        source_type="file",
        title="img-1.png",
        original_filename="img-1.png",
        stored_relpath="c/img-1.png",
        sha256="c" * 64,
        mime_type="image/png",
        size_bytes=100,
        parent_source_uuid=parent_src.uuid,
        parsed_markdown="",
        ingested_by="alice",
    )
    repo.commit_ingestion(
        CommitRequest(
            primary_source_uuid=parent_src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_eng.id,
                    heading_path=["Diagrams"],
                    content_md=f"**Slide Diagram**\n\n![Fig](/sources/{child_img.uuid}/raw)",
                    source_uuid=parent_src.uuid,
                )
            ],
        ),
        ingested_by="alice",
    )
    orphan_report = repo.lint_kb(checks=["orphan_source"])
    flagged_src_ids = {iss.source_uuid for iss in orphan_report.issues}
    assert child_img.uuid not in flagged_src_ids
    assert parent_src.uuid not in flagged_src_ids
