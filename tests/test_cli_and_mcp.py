"""Tests for Typer CLI commands, interactive plan editing, and MCP server tools."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import makulore.cli as cli_mod
import makulore.client.mcp_server as mcp_mod
from makulore.client.api_client import MakuloreClient
from makulore.client.ingest import commit_plan, prepare_ingestion
from makulore.config import ServerConfig
from makulore.models import IngestionPlan, IngestionPlanEntry, TitleCreate
from makulore.server.app import create_app


class _TestClientTransport(httpx.BaseTransport):
    """Bridges Starlette TestClient to an httpx.BaseTransport for MakuloreClient."""

    def __init__(self, app: object) -> None:
        self._tc = TestClient(app)  # type: ignore[arg-type]

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self._tc.request(
            method=request.method,
            url=str(request.url),
            headers=list(request.headers.items()),
            content=request.read(),
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=list(resp.headers.items()),
            content=resp.content,
            request=request,
        )

    def close(self) -> None:
        self._tc.close()


def _sync_client(app: object, user_name: str = "cli-tester") -> MakuloreClient:
    return MakuloreClient(
        server_url="http://testserver",
        user_name=user_name,
        transport=_TestClientTransport(app),
    )


def _make_test_client(tmp_path: Path) -> tuple[object, MakuloreClient]:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="trusted",
    )
    app = create_app(cfg)
    return app, _sync_client(app, user_name="cli-tester")


@pytest.fixture(autouse=True)
def _isolate_client_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent CLI/MCP tests from reading host ~/.makulore/config.toml or live decision keys."""
    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(tmp_path / "isolated_config.toml"))
    for key in (
        "MAKULORE_DECISION_PROVIDER",
        "MAKULORE_DECISION_API_KEY",
        "MAKULORE_DECISION_MODEL",
        "MAKULORE_DECISION_BASE_URL",
        "MAKULORE_DECISION_THRESHOLD",
        "MAKULORE_DECISION_TIMEOUT",
        "MAKULORE_TEMP_DIR",
        "TYPESAFE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)


def test_cli_end_to_end_prepare_validate_commit_and_search(tmp_path: Path, monkeypatch) -> None:
    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "cli-tester"))

    runner = CliRunner()

    # Create a folder prompt and a Title via CLI
    res_fset = runner.invoke(
        cli_mod.app,
        [
            "folders",
            "set",
            "--path",
            "services",
            "--description",
            "Microservices and gateways",
            "--prompt",
            "Always note timeouts and limits.",
        ],
    )
    assert res_fset.exit_code == 0, res_fset.output

    res_create = runner.invoke(
        cli_mod.app,
        [
            "titles",
            "create",
            "--folder",
            "services",
            "--name",
            "Gateway",
            "--description",
            "API gateway routing and rate limits",
            "--prompt",
            "Extract rate limits.",
        ],
    )
    assert res_create.exit_code == 0, res_create.output

    # Prepare ingestion from local file
    sample = tmp_path / "gateway-notes.md"
    sample.write_text("# Gateway Update\n\nGlobal rate limit is 5000 req/min.", encoding="utf-8")
    stage_dir = tmp_path / "stage"

    res_prep = runner.invoke(
        cli_mod.app,
        ["ingest", "prepare", str(sample), "--out", str(stage_dir), "--json"],
    )
    assert res_prep.exit_code == 0, res_prep.output
    prep_data = json.loads(res_prep.output)
    assert len(prep_data["catalog"]["titles"]) == 1
    assert prep_data["chunked"] is False
    assert len(prep_data["chunks"]) == 1
    assert "5000 req/min" in prep_data["chunks"][0]["content_md"]
    assert any(
        f["path"] == "services"
        and f["description"] == "Microservices and gateways"
        and f["has_system_prompt"] is True
        and "system_prompt" not in f
        for f in prep_data["catalog"]["folders"]
    )
    plan_path = Path(prep_data["plan_template_path"])
    assert plan_path.exists()

    # Batch-fetch matched title via CLI (includes inherited folder prompt)
    res_get = runner.invoke(cli_mod.app, ["titles", "get", "services/gateway", "--json"])
    assert res_get.exit_code == 0, res_get.output
    assert "Extract rate limits." in res_get.output
    assert "Always note timeouts and limits." in res_get.output

    # Populate plan.json
    plan = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    plan.entries = [
        IngestionPlanEntry(
            title_ref="services/gateway",
            heading_path=["Rate Limiting"],
            content_md="Global rate limit is **5000 req/min**.",
        )
    ]
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    # Validate
    res_val = runner.invoke(cli_mod.app, ["ingest", "validate", str(plan_path), "--json"])
    assert res_val.exit_code == 0, res_val.output
    val_json = json.loads(res_val.output)
    assert val_json["valid"] is True
    assert val_json["entries"][0]["heading_status"] == "NEW"

    # Commit --yes
    res_commit = runner.invoke(
        cli_mod.app, ["ingest", "commit", str(plan_path), "--yes", "--json"]
    )
    assert res_commit.exit_code == 0, res_commit.output
    commit_json = json.loads(res_commit.output)
    assert len(commit_json["created_records"]) == 1

    # Search via CLI
    res_search = runner.invoke(cli_mod.app, ["search", "5000", "--json"])
    assert res_search.exit_code == 0, res_search.output
    hits = json.loads(res_search.output)
    assert len(hits) >= 1

    # Skill print
    res_skill = runner.invoke(cli_mod.app, ["skill", "print"])
    assert res_skill.exit_code == 0
    assert "Two-Stage Ingestion Pipeline" in res_skill.output
    api_client.close()


def test_interactive_commit_edit_loop_updates_plan_before_commit(tmp_path: Path, monkeypatch) -> None:
    _, api_client = _make_test_client(tmp_path)
    api_client.create_title(TitleCreate(folder_path="eng", name="Build", description="CI/CD"))
    api_client.create_title(TitleCreate(folder_path="eng", name="Release", description="Releases"))

    src_file = tmp_path / "ci.txt"
    src_file.write_text("Build timeout is 30m.", encoding="utf-8")
    prep = prepare_ingestion(api_client, str(src_file), out_dir=tmp_path / "stage")
    plan_path = Path(prep.plan_template_path or "")

    plan = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    plan.entries = [
        IngestionPlanEntry(
            title_ref="eng/build",
            heading_path=["Timeouts"],
            content_md="Build timeout is 30m.",
        )
    ]
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    # Simulate user pressing 'e' to edit target Title and content, then 'y' to commit
    def fake_editor(p: Path) -> IngestionPlan:
        edited = IngestionPlan.model_validate_json(p.read_text(encoding="utf-8"))
        edited.entries[0].title_ref = "eng/release"
        edited.entries[0].content_md = "Release build timeout is **45m**."
        p.write_text(edited.model_dump_json(indent=2), encoding="utf-8")
        return edited

    monkeypatch.setattr("makulore.client.ingest.edit_plan_in_editor", fake_editor)
    answers = iter(["e", "y"])
    res = commit_plan(api_client, plan_path, yes=False, input_fn=lambda _: next(answers))
    assert res is not None
    assert res.created_records[0].title_full_path == "eng/release"
    assert "45m" in res.created_records[0].content_md
    api_client.close()


def test_mcp_tool_functions(tmp_path: Path, monkeypatch) -> None:
    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "mcp-agent"))

    f_set = mcp_mod.set_folder_prompt(
        path="data",
        description="Data engineering pipelines",
        system_prompt="Record schedule and SLA.",
    )
    assert f_set["path"] == "data"
    assert any(f["path"] == "data" for f in mcp_mod.list_folders())

    created = mcp_mod.create_title(name="Data Pipeline", folder_path="data", description="ETL jobs")
    assert created["full_path"] == "data/data-pipeline"
    assert "Record schedule and SLA." in created["effective_system_prompt"]

    catalog = mcp_mod.list_titles()
    assert len(catalog) == 1

    prep = mcp_mod.prepare_ingestion_tool(
        target="-",
        url="https://docs.example.com/etl",
        title="ETL Doc",
        prefetched_content="Airflow runs hourly DAGs.",
    )
    plan_path = Path(prep["plan_template_path"])
    plan = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    plan.entries = [
        IngestionPlanEntry(
            title_ref="data/data-pipeline",
            heading_path=["Scheduling"],
            content_md="Airflow executes hourly DAGs.",
        )
    ]
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    val = mcp_mod.validate_ingestion_plan(plan.model_dump())
    assert val["valid"] is True

    committed = mcp_mod.commit_ingestion_plan(str(plan_path))
    assert len(committed["created_records"]) == 1

    hits = mcp_mod.search_kb("Airflow")
    assert len(hits) >= 1
    api_client.close()


def test_cli_user_and_account_management(tmp_path: Path, monkeypatch) -> None:
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_cli_admin",
    )
    app = create_app(cfg)

    def client_with_token(tok: str) -> MakuloreClient:
        return MakuloreClient(
            server_url="http://testserver",
            token=tok,
            transport=_TestClientTransport(app),
        )

    runner = CliRunner()
    monkeypatch.setattr(cli_mod, "_get_client", lambda: client_with_token("mk_cli_admin"))

    # Admin creates user, updates profile/role, sets password, issues token
    assert (
        runner.invoke(
            cli_mod.app,
            ["users", "create", "--username", "dave", "--name", "Dave", "--password", "pw1"],
        ).exit_code
        == 0
    )
    users_res = runner.invoke(cli_mod.app, ["users", "list", "--json"])
    assert users_res.exit_code == 0
    dave = next(u for u in json.loads(users_res.output) if u["username"] == "dave")

    assert (
        runner.invoke(
            cli_mod.app,
            ["users", "update", dave["id"], "--name", "David", "--email", "dave@example.com"],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli_mod.app,
            ["users", "password", dave["id"], "--new-password", "pw2"],
        ).exit_code
        == 0
    )

    # Switch CLI client to Dave's personal token and run `makulore account ...`
    dave_tok = client_with_token("mk_cli_admin").create_token(dave["id"], name="dave-cli")
    monkeypatch.setattr(cli_mod, "_get_client", lambda: client_with_token(dave_tok.token))

    show_res = runner.invoke(cli_mod.app, ["account", "show", "--json"])
    assert show_res.exit_code == 0
    assert json.loads(show_res.output)["display_name"] == "David"

    upd_res = runner.invoke(cli_mod.app, ["account", "update", "--name", "Dave M.", "--json"])
    assert upd_res.exit_code == 0
    assert json.loads(upd_res.output)["display_name"] == "Dave M."

    tok_res = runner.invoke(cli_mod.app, ["account", "token-create", "--name", "extra", "--json"])
    assert tok_res.exit_code == 0
    extra_id = json.loads(tok_res.output)["id"]

    assert runner.invoke(cli_mod.app, ["account", "token-revoke", extra_id]).exit_code == 0


def test_cli_outlook_target_prepare_commit_and_dedup_by_message_id(
    tmp_path: Path, monkeypatch
) -> None:
    import sys
    import types

    app, api_client = _make_test_client(tmp_path)
    api_client.create_title(TitleCreate(folder_path="comms", name="Decisions", description="Email decisions"))
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "outlook-user"))

    export_counter = {"n": 0}

    def fake_outlook_export(staging_dir: Path) -> Path:
        export_counter["n"] += 1
        out = staging_dir / f"Release_Decision_{export_counter['n']}.msg"
        # Different raw bytes on each export, simulating Outlook SaveAs timestamp drift
        out.write_bytes(f"outlook-ole-bytes-export-{export_counter['n']}".encode())
        return out

    class FakeMsg:
        subject = "Release Decision"
        sender = "lead@example.com"
        to = "team@example.com"
        cc = ""
        date = "2026-12-05"
        messageId = "<Release-Decision-77@example.com>"
        body = "Ship v2.4 on Tuesday."
        htmlBody = None
        attachments: list[object] = []

        def close(self) -> None:
            pass

    monkeypatch.setattr("makulore.client.ingest.export_current_outlook_email", fake_outlook_export)
    monkeypatch.setitem(sys.modules, "extract_msg", types.SimpleNamespace(openMsg=lambda p: FakeMsg()))

    runner = CliRunner()
    stage1 = tmp_path / "outlook_stage_1"
    res1 = runner.invoke(
        cli_mod.app, ["ingest", "prepare", "outlook", "--out", str(stage1), "--json"]
    )
    assert res1.exit_code == 0, res1.output
    data1 = json.loads(res1.output)
    assert data1["duplicate"] is None
    assert data1["source"]["canonical_url"] == "mid:release-decision-77@example.com"

    plan_path = Path(data1["plan_template_path"])
    plan = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    plan.entries = [
        IngestionPlanEntry(
            title_ref="comms/decisions",
            heading_path=["Release Window"],
            content_md="Ship **v2.4** on Tuesday.",
        )
    ]
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    res_commit = runner.invoke(
        cli_mod.app, ["ingest", "commit", str(plan_path), "--yes", "--json"]
    )
    assert res_commit.exit_code == 0, res_commit.output
    committed_src_uuid = json.loads(res_commit.output)["primary_source_uuid"]

    # Second Outlook export produces different file bytes/SHA-256, yet detects duplicate via Message-ID
    stage2 = tmp_path / "outlook_stage_2"
    res2 = runner.invoke(
        cli_mod.app, ["ingest", "prepare", "outlook", "--out", str(stage2), "--json"]
    )
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(res2.output)
    assert data2["source"]["sha256"] != data1["source"]["sha256"]
    assert data2["duplicate"] is not None
    assert data2["duplicate"]["uuid"] == committed_src_uuid
    api_client.close()


def test_cli_clipboard_and_raw_text_ingestion(tmp_path: Path, monkeypatch) -> None:
    app, api_client = _make_test_client(tmp_path)
    api_client.create_title(TitleCreate(folder_path="infra", name="Cache", description="Redis cache"))
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "teams-user"))

    cf_html = (
        "Version:0.9\r\n<html><body><!--StartFragment-->"
        "<p><strong>Bob:</strong> Use <code>maxmemory-policy allkeys-lru</code> in Teams.</p>"
        "<!--EndFragment--></body></html>"
    )
    monkeypatch.setattr(
        "makulore.client.ingest.read_clipboard",
        lambda: (cf_html, "Bob: Use maxmemory-policy allkeys-lru in Teams."),
    )

    runner = CliRunner()
    stage_clip1 = tmp_path / "clip_stage_1"
    res_clip1 = runner.invoke(
        cli_mod.app,
        ["ingest", "prepare", "clipboard", "--title", "Teams Redis Note", "--out", str(stage_clip1), "--json"],
    )
    assert res_clip1.exit_code == 0, res_clip1.output
    clip_data1 = json.loads(res_clip1.output)
    assert clip_data1["source"]["source_type"] == "file"
    assert clip_data1["duplicate"] is None
    assert "`maxmemory-policy allkeys-lru`" in clip_data1["chunks"][0]["content_md"]

    plan_path = Path(clip_data1["plan_template_path"])
    plan = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    plan.entries = [
        IngestionPlanEntry(
            title_ref="infra/cache",
            heading_path=["Eviction"],
            content_md="Use `maxmemory-policy allkeys-lru` for Redis caches.",
        )
    ]
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    res_commit = runner.invoke(
        cli_mod.app, ["ingest", "commit", str(plan_path), "--yes", "--json"]
    )
    assert res_commit.exit_code == 0, res_commit.output
    committed_uuid = json.loads(res_commit.output)["primary_source_uuid"]

    # Re-ingesting identical clipboard message detects duplicate via SHA-256
    stage_clip2 = tmp_path / "clip_stage_2"
    res_clip2 = runner.invoke(
        cli_mod.app,
        ["ingest", "prepare", "clipboard", "--title", "Teams Redis Note", "--out", str(stage_clip2), "--json"],
    )
    assert res_clip2.exit_code == 0, res_clip2.output
    assert json.loads(res_clip2.output)["duplicate"]["uuid"] == committed_uuid

    # Clipboard with Teams Copy-Link URL registers as URL source
    res_clip_url = runner.invoke(
        cli_mod.app,
        [
            "ingest",
            "prepare",
            "clipboard",
            "--url",
            "https://teams.microsoft.com/l/message/19:chan/999",
            "--out",
            str(tmp_path / "clip_stage_url"),
            "--json",
        ],
    )
    assert res_clip_url.exit_code == 0, res_clip_url.output
    url_data = json.loads(res_clip_url.output)
    assert url_data["source"]["source_type"] == "url"
    assert url_data["source"]["canonical_url"] == "https://teams.microsoft.com/l/message/19:chan/999"

    # Raw text passage without --url via `--text`
    res_text = runner.invoke(
        cli_mod.app,
        [
            "ingest",
            "prepare",
            "-",
            "--text",
            "Cluster failover timeout is 15s.",
            "--title",
            "Failover Note",
            "--out",
            str(tmp_path / "text_stage"),
            "--json",
        ],
    )
    assert res_text.exit_code == 0, res_text.output
    text_data = json.loads(res_text.output)
    assert text_data["source"]["source_type"] == "file"
    assert text_data["source"]["title"] == "Failover Note"
    assert "Cluster failover timeout is 15s." in text_data["chunks"][0]["content_md"]
    api_client.close()


def test_commit_zero_entry_plan_fails_without_registering_source(tmp_path: Path) -> None:
    from makulore.client.ingest import prepare_ingestion

    _, api_client = _make_test_client(tmp_path)
    sample = tmp_path / "unmatched.txt"
    sample.write_text("Some unmatched team message.", encoding="utf-8")
    digest = hashlib.sha256(sample.read_bytes()).hexdigest()

    prep_dir = tmp_path / "prep_zero"
    prep = prepare_ingestion(api_client, str(sample), out_dir=prep_dir)
    assert Path(prep.plan_template_path).exists()

    with pytest.raises(ValueError, match="Validation failed"):
        commit_plan(api_client, Path(prep.plan_template_path), yes=True, quiet=True)

    assert api_client.check_source(sha256=digest).exists is False
    api_client.close()


def test_cli_skill_install_global_project_link_and_force(tmp_path: Path, monkeypatch) -> None:
    from makulore.config import find_skill_path

    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    runner = CliRunner()
    # Default install: installs makulore-ingest, makulore-ask, and makulore-lint globally (antigravity, claude, agents)
    res1 = runner.invoke(cli_mod.app, ["skill", "install", "--json"])
    assert res1.exit_code == 0, res1.output
    data1 = json.loads(res1.output)
    assert len(data1) == 9
    assert {d["skill"] for d in data1} == {"makulore-ingest", "makulore-ask", "makulore-lint"}
    assert [d["agent"] for d in data1 if d["skill"] == "makulore-ingest"] == [
        "antigravity",
        "claude",
        "agents",
    ]
    assert all(d["status"] == "installed" and d["mode"] == "copy" for d in data1)
    for item in data1:
        assert (Path(item["path"]) / "SKILL.md").is_file()

    # Re-running without --force skips existing targets
    res2 = runner.invoke(cli_mod.app, ["skill", "install", "--json"])
    assert res2.exit_code == 0, res2.output
    assert all(d["status"] == "skipped" for d in json.loads(res2.output))

    # Re-running with --force updates existing targets
    res3 = runner.invoke(cli_mod.app, ["skill", "install", "--force", "--json"])
    assert res3.exit_code == 0, res3.output
    assert all(d["status"] == "updated" for d in json.loads(res3.output))

    # Project scope deduplicates agents sharing .agents/skills and installs requested skill subset
    proj = tmp_path / "repo"
    proj.mkdir()
    res_proj = runner.invoke(
        cli_mod.app,
        [
            "skill",
            "install",
            "--skill",
            "ask",
            "--scope",
            "project",
            "--project-dir",
            str(proj),
            "--agent",
            "antigravity",
            "--agent",
            "codex",
            "--agent",
            "claude",
            "--json",
        ],
    )
    assert res_proj.exit_code == 0, res_proj.output
    proj_data = json.loads(res_proj.output)
    assert len(proj_data) == 2
    assert (proj / ".agents" / "skills" / "makulore-ask" / "SKILL.md").is_file()
    assert (proj / ".claude" / "skills" / "makulore-ask" / "SKILL.md").is_file()
    assert not (proj / ".agents" / "skills" / "makulore-ingest").exists()

    # Link mode (Windows junction / POSIX symlink), then overwrite cleanly back to copy mode
    res_link = runner.invoke(
        cli_mod.app,
        ["skill", "install", "--skill", "ingest", "--agent", "copilot", "--link", "--force", "--json"],
    )
    assert res_link.exit_code == 0, res_link.output
    link_data = json.loads(res_link.output)
    assert link_data[0]["mode"] == "link"
    assert link_data[0]["status"] == "installed"
    assert (Path(link_data[0]["path"]) / "SKILL.md").is_file()

    res_unlink_copy = runner.invoke(
        cli_mod.app,
        ["skill", "install", "--skill", "ingest", "--agent", "copilot", "--copy", "--force", "--json"],
    )
    assert res_unlink_copy.exit_code == 0, res_unlink_copy.output
    unlink_data = json.loads(res_unlink_copy.output)
    assert unlink_data[0]["mode"] == "copy"
    assert unlink_data[0]["status"] == "updated"
    assert find_skill_path("makulore-ingest").is_file()
    assert find_skill_path("makulore-ask").is_file()
    assert find_skill_path("makulore-lint").is_file()


def test_cli_folders_set_partial_and_serve_env_vars(tmp_path: Path, monkeypatch) -> None:
    """folders set preserves omitted fields and serve honors MAKULORE_* env vars when flags omitted."""
    import uvicorn

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="trusted",
        allow_anon_read=False,
    )
    app = create_app(cfg)
    monkeypatch.setattr(
        cli_mod,
        "_get_client",
        lambda: MakuloreClient(
            server_url="http://testserver",
            user_name="cli-tester",
            transport=_TestClientTransport(app),
        ),
    )

    runner = CliRunner()
    res1 = runner.invoke(
        cli_mod.app,
        ["folders", "set", "--path", "eng", "--description", "Eng desc", "--prompt", "Eng prompt", "--json"],
    )
    assert res1.exit_code == 0, res1.output

    # Updating only --description leaves system_prompt intact
    res2 = runner.invoke(
        cli_mod.app,
        ["folders", "set", "--path", "eng", "--description", "Updated eng desc", "--json"],
    )
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(res2.output)
    assert data2["description"] == "Updated eng desc"
    assert data2["system_prompt"] == "Eng prompt"

    # serve command honors MAKULORE_* env vars when CLI flags are not supplied
    captured: dict[str, object] = {}

    def fake_run(fastapi_app, host: str, port: int) -> None:
        captured["host"] = host
        captured["port"] = port
        captured["config"] = fastapi_app.state.config

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setenv("MAKULORE_DATA_DIR", str(tmp_path / "serve-data"))
    monkeypatch.setenv("MAKULORE_HOST", "0.0.0.0")
    monkeypatch.setenv("MAKULORE_PORT", "9123")
    monkeypatch.setenv("MAKULORE_AUTH_MODE", "trusted")
    monkeypatch.setenv("MAKULORE_ALLOW_ANON_READ", "true")

    res_serve = runner.invoke(cli_mod.app, ["serve"])
    assert res_serve.exit_code == 0, res_serve.output
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9123
    serve_cfg = captured["config"]
    assert isinstance(serve_cfg, ServerConfig)
    assert serve_cfg.auth_mode == "trusted"
    assert serve_cfg.allow_anon_read is True

    # Unknown agent exits with error
    res_bad = runner.invoke(cli_mod.app, ["skill", "install", "--agent", "nope"])
    assert res_bad.exit_code != 0


def test_cli_titles_archive_restore_and_include_archived(tmp_path: Path, monkeypatch) -> None:
    """CLI titles archive/restore/list --include-archived update Title visibility end-to-end."""
    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="trusted",
        allow_anon_read=False,
    )
    app = create_app(cfg)
    monkeypatch.setattr(
        cli_mod,
        "_get_client",
        lambda: MakuloreClient(
            server_url="http://testserver",
            user_name="cli-admin",
            transport=_TestClientTransport(app),
        ),
    )

    runner = CliRunner()
    res_create = runner.invoke(
        cli_mod.app,
        ["titles", "create", "--name", "Cache Layer", "--folder", "eng", "--json"],
    )
    assert res_create.exit_code == 0, res_create.output

    res_arch = runner.invoke(cli_mod.app, ["titles", "archive", "eng/cache-layer", "--json"])
    assert res_arch.exit_code == 0, res_arch.output
    assert json.loads(res_arch.output)["status"] == "archived"

    res_list_default = runner.invoke(cli_mod.app, ["titles", "list", "--json"])
    assert res_list_default.exit_code == 0
    assert json.loads(res_list_default.output) == []

    res_list_all = runner.invoke(
        cli_mod.app, ["titles", "list", "--include-archived", "--json"]
    )
    assert res_list_all.exit_code == 0
    listed_all = json.loads(res_list_all.output)
    assert len(listed_all) == 1
    assert listed_all[0]["status"] == "archived"

    res_restore = runner.invoke(cli_mod.app, ["titles", "restore", "eng/cache-layer", "--json"])
    assert res_restore.exit_code == 0, res_restore.output
    assert json.loads(res_restore.output)["status"] == "active"

    res_list_after = runner.invoke(cli_mod.app, ["titles", "list", "--json"])
    assert len(json.loads(res_list_after.output)) == 1


def test_audit_batch_ingest_append_cli_json_markup_and_mcp_errors(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify append 409 reuse, attachment force=False, CLI json/Rich escaping, and MCP ToolError."""
    from mcp.server.mcpserver.exceptions import ToolError

    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "cli-tester"))
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "mcp-tester"))

    api_client.create_title(TitleCreate(folder_path="eng", name="Append Target"))
    shared_src = tmp_path / "shared.md"
    shared_src.write_text("# Shared Doc\n\nFact A and Fact B.", encoding="utf-8")

    runner = CliRunner()
    # Ingest once, then ingest again with mode='append' -> must succeed reusing existing source!
    p1_res = runner.invoke(
        cli_mod.app, ["ingest", "prepare", str(shared_src), "--out", str(tmp_path / "s1"), "--json"]
    )
    assert p1_res.exit_code == 0, p1_res.output
    p1_path = Path(json.loads(p1_res.output)["plan_template_path"])
    plan1 = IngestionPlan.model_validate_json(p1_path.read_text(encoding="utf-8"))
    plan1.entries = [
        IngestionPlanEntry(title_ref="eng/append-target", heading_path=["One"], content_md="Fact A")
    ]
    p1_path.write_text(plan1.model_dump_json(indent=2), encoding="utf-8")
    assert commit_plan(api_client, p1_path, yes=True, quiet=True) is not None

    p2_res = runner.invoke(
        cli_mod.app, ["ingest", "prepare", str(shared_src), "--out", str(tmp_path / "s2"), "--json"]
    )
    p2_path = Path(json.loads(p2_res.output)["plan_template_path"])
    plan2 = IngestionPlan.model_validate_json(p2_path.read_text(encoding="utf-8"))
    plan2.reingest_mode = "append"
    plan2.entries = [
        IngestionPlanEntry(title_ref="eng/append-target", heading_path=["Two"], content_md="Fact B")
    ]
    p2_path.write_text(plan2.model_dump_json(indent=2), encoding="utf-8")
    c2 = commit_plan(api_client, p2_path, yes=True, quiet=True)
    assert c2 is not None and len(c2.created_records) == 1
    assert len(api_client.get_title("eng/append-target").headings) == 2

    # CLI --dry-run --json outputs valid JSON, and interactive --json rejects safely
    dry_res = runner.invoke(
        cli_mod.app, ["ingest", "commit", str(p2_path), "--dry-run", "--json"]
    )
    assert dry_res.exit_code == 0, dry_res.output
    assert json.loads(dry_res.output)["dry_run"] is True

    bad_json_res = runner.invoke(cli_mod.app, ["ingest", "commit", str(p2_path), "--json"])
    assert bad_json_res.exit_code != 0

    # Rich markup in download path does not crash
    dl_path = tmp_path / "[bracket]" / "shared.md"
    dl_res = runner.invoke(
        cli_mod.app, ["sources", "download", c2.primary_source_uuid, "--out", str(dl_path)]
    )
    assert dl_res.exit_code == 0, dl_res.output

    # MCP tool errors surface actionable ToolError messages
    with pytest.raises(ToolError, match="not found"):
        mcp_mod.get_source("nonexistent-uuid")


def test_makulore_ask_cli_and_mcp_workflow(tmp_path: Path, monkeypatch) -> None:
    """Verify full makulore ask CLI subcommands and MCP ask_* tools."""
    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "ask-cli"))
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "ask-mcp"))

    t = api_client.create_title(TitleCreate(folder_path="eng", name="Caching"))
    note = tmp_path / "cache.md"
    note.write_text("Redis TTL is 3600s for sessions.", encoding="utf-8")
    src = api_client.upload_source(note, title="Cache Spec")
    from makulore.models import CommitEntryPayload, CommitRequest

    commit = api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t.id,
                    heading_path=["Redis", "TTL"],
                    content_md="Session cache uses 3600s TTL.",
                    source_uuid=src.uuid,
                )
            ],
        )
    )
    rec_uuid = commit.created_records[0].uuid

    runner = CliRunner()
    prep_res = runner.invoke(
        cli_mod.app,
        ["ask", "prepare", "What is the Redis TTL?", "--json"],
    )
    assert prep_res.exit_code == 0, prep_res.output
    assert "\n" not in prep_res.output.strip()
    prep_data = json.loads(prep_res.output)
    ask_id = prep_data["ask_id"]
    prep_title = prep_data["titles"][0]
    assert prep_title["path"] == "eng/caching"
    assert prep_title["recs"] == 1
    parent_h, leaf_h = prep_title["headings"]
    assert parent_h["path"] == "Redis"
    assert "title_id" not in parent_h
    assert "bm25_hits" not in parent_h
    assert "snippet" not in parent_h
    assert leaf_h["path"] == "Redis > TTL"
    assert leaf_h["bm25_hits"] >= 1
    hid = parent_h["id"]

    ret_res = runner.invoke(
        cli_mod.app,
        ["ask", "retrieve", "--ask-id", ask_id, "--heading-id", hid, "--record-quota", "10", "--json"],
    )
    assert ret_res.exit_code == 0, ret_res.output
    assert "\n" not in ret_res.output.strip()
    ret_data = json.loads(ret_res.output)
    cli_rec = ret_data["records"][0]
    assert cli_rec["uuid"] == rec_uuid
    assert cli_rec["title"] == "eng/caching"
    assert cli_rec["heading"] == "Redis > TTL"
    assert cli_rec["source_title"] == "Cache Spec"
    assert cli_rec["content_md"] == "Session cache uses 3600s TTL."
    assert "title_id" not in cli_rec
    assert "heading_id" not in cli_rec
    assert "status" not in cli_rec

    ans_res = runner.invoke(
        cli_mod.app,
        ["ask", "answer", ask_id, "--text", "Redis TTL is 3600s.", "--cited", rec_uuid, "--json"],
    )
    assert ans_res.exit_code == 0, ans_res.output
    assert json.loads(ans_res.output)["cited_record_count"] == 1

    fb_res = runner.invoke(
        cli_mod.app,
        ["ask", "feedback", ask_id, "good", "--note", "Fast answer", "--json"],
    )
    assert fb_res.exit_code == 0, fb_res.output
    assert json.loads(fb_res.output)["feedback"] == "good"

    list_res = runner.invoke(cli_mod.app, ["ask", "list", "--feedback", "good", "--json"])
    assert list_res.exit_code == 0, list_res.output
    assert any(item["id"] == ask_id for item in json.loads(list_res.output))

    show_res = runner.invoke(cli_mod.app, ["ask", "show", ask_id, "--json"])
    assert show_res.exit_code == 0, show_res.output
    assert json.loads(show_res.output)["answer_md"] == "Redis TTL is 3600s."

    del_res = runner.invoke(cli_mod.app, ["ask", "delete", ask_id, "--yes"])
    assert del_res.exit_code == 0, del_res.output

    # MCP workflow (compact output)
    m_prep = mcp_mod.ask_prepare("What is the Redis TTL?")
    m_ask_id = m_prep["ask_id"]
    m_parent_h = m_prep["titles"][0]["headings"][0]
    assert m_parent_h["path"] == "Redis"
    assert "title_id" not in m_parent_h
    assert "bm25_hits" not in m_parent_h
    m_hid = m_parent_h["id"]
    m_ret = mcp_mod.ask_retrieve(m_ask_id, heading_ids=[m_hid])
    m_rec = m_ret["records"][0]
    assert m_rec["uuid"] == rec_uuid
    assert m_rec["title"] == "eng/caching"
    assert m_rec["heading"] == "Redis > TTL"
    assert m_rec["source_title"] == "Cache Spec"
    assert "title_id" not in m_rec
    assert "heading_id" not in m_rec
    assert "status" not in m_rec
    m_ans = mcp_mod.ask_save_answer(m_ask_id, "3600s.", [rec_uuid])
    assert m_ans["has_answer"] is True
    m_fb = mcp_mod.ask_set_feedback(m_ask_id, "bad", "Too brief")
    assert m_fb["feedback"] == "bad"


def test_mcp_install_and_uninstall_cli(tmp_path: Path, monkeypatch) -> None:
    """Verify bare `makulore mcp` compatibility plus `mcp install` / `mcp uninstall`."""
    import tomllib

    from makulore.client.mcp_install import install_mcp, resolve_mcp_targets, uninstall_mcp

    runner = CliRunner()

    # 1. Bare `makulore mcp` still runs the stdio server
    called: list[str] = []
    monkeypatch.setattr(mcp_mod, "run_mcp_server", lambda: called.append("served"))
    bare_res = runner.invoke(cli_mod.app, ["mcp"])
    assert bare_res.exit_code == 0, bare_res.output
    assert called == ["served"]

    # 2. Global install isolates to monkeypatched home_dir, APPDATA & COPILOT_HOME and preserves existing keys/siblings
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("APPDATA", str(fake_home / "AppData" / "Roaming"))
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    claude_cfg = fake_home / ".claude.json"
    claude_cfg.write_text(
        json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "npx", "args": ["foo"]}}}),
        encoding="utf-8",
    )
    ag_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
    ag_cfg.parent.mkdir(parents=True)
    ag_cfg.write_text("   \n", encoding="utf-8")

    codex_cfg = fake_home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text(
        '# Keep this comment\nmodel = "gpt-5"\n\n[mcp_servers.other]\ncommand = "other-mcp"\nargs = ["serve"]\n',
        encoding="utf-8",
    )

    inst_res = runner.invoke(cli_mod.app, ["mcp", "install", "--json"])
    assert inst_res.exit_code == 0, inst_res.output
    items = json.loads(inst_res.output)
    assert {item["agent"] for item in items} == {"antigravity", "copilot", "claude", "cursor", "codex"}
    assert all(item["status"] == "installed" for item in items)

    claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert claude_data["theme"] == "dark"
    assert claude_data["mcpServers"]["other"] == {"command": "npx", "args": ["foo"]}
    assert claude_data["mcpServers"]["makulore"] == {"command": "makulore", "args": ["mcp"]}

    assert json.loads(ag_cfg.read_text(encoding="utf-8")) == {
        "mcpServers": {"makulore": {"command": "makulore", "args": ["mcp"]}}
    }

    copilot_path = next(Path(i["path"]) for i in items if i["agent"] == "copilot")
    assert copilot_path == fake_home / ".copilot" / "mcp-config.json"
    assert json.loads(copilot_path.read_text(encoding="utf-8")) == {
        "mcpServers": {"makulore": {"command": "makulore", "args": ["mcp"]}}
    }

    # Explicit `--agent vscode` still targets legacy VS Code mcp.json ('servers' + type=stdio)
    vs_global_res = runner.invoke(cli_mod.app, ["mcp", "install", "--agent", "vscode", "--json"])
    assert vs_global_res.exit_code == 0, vs_global_res.output
    vs_global_items = json.loads(vs_global_res.output)
    assert [i["agent"] for i in vs_global_items] == ["vscode"]
    vscode_path = Path(vs_global_items[0]["path"])
    assert json.loads(vscode_path.read_text(encoding="utf-8")) == {
        "servers": {"makulore": {"type": "stdio", "command": "makulore", "args": ["mcp"]}}
    }

    codex_raw = codex_cfg.read_text(encoding="utf-8")
    assert "# Keep this comment" in codex_raw
    codex_parsed = tomllib.loads(codex_raw)
    assert codex_parsed["model"] == "gpt-5"
    assert codex_parsed["mcp_servers"]["other"] == {"command": "other-mcp", "args": ["serve"]}
    assert codex_parsed["mcp_servers"]["makulore"] == {"command": "makulore", "args": ["mcp"]}

    # 3. Idempotent re-run reports unchanged; conflict skips without --force, updates with --force
    unchanged_res = runner.invoke(cli_mod.app, ["mcp", "install", "--json"])
    assert unchanged_res.exit_code == 0, unchanged_res.output
    assert all(item["status"] == "unchanged" for item in json.loads(unchanged_res.output))

    win_cmd = r"C:\Tools\makulore.exe"
    skipped_res = runner.invoke(cli_mod.app, ["mcp", "install", "--command", win_cmd, "--json"])
    assert skipped_res.exit_code == 0, skipped_res.output
    assert all(item["status"] == "skipped" for item in json.loads(skipped_res.output))
    assert json.loads(ag_cfg.read_text(encoding="utf-8"))["mcpServers"]["makulore"]["command"] == "makulore"

    updated_res = runner.invoke(cli_mod.app, ["mcp", "install", "--command", win_cmd, "--force", "--json"])
    assert updated_res.exit_code == 0, updated_res.output
    assert all(item["status"] == "updated" for item in json.loads(updated_res.output))
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["mcp_servers"]["makulore"]["command"] == win_cmd

    # 4. Project scope deduplicates copilot & claude (.mcp.json) and supports explicit legacy vscode (.vscode/mcp.json)
    proj = tmp_path / "repo"
    proj.mkdir()
    targets = resolve_mcp_targets(["copilot", "claude"], scope="project", project_dir=proj)
    assert len(targets) == 1
    assert targets[0][1] == proj.resolve() / ".mcp.json"

    proj_root_mcp = proj / ".mcp.json"
    proj_dedup_res = runner.invoke(
        cli_mod.app,
        ["mcp", "install", "--scope", "project", "--project-dir", str(proj), "--agent", "copilot", "--agent", "claude", "--json"],
    )
    assert proj_dedup_res.exit_code == 0, proj_dedup_res.output
    assert len(json.loads(proj_dedup_res.output)) == 1
    assert json.loads(proj_root_mcp.read_text(encoding="utf-8")) == {
        "mcpServers": {"makulore": {"command": "makulore", "args": ["mcp"]}}
    }

    proj_vscode = proj / ".vscode" / "mcp.json"
    proj_vscode.parent.mkdir(parents=True)
    proj_vscode.write_text(
        json.dumps({"servers": {"sibling": {"type": "stdio", "command": "sib"}}}),
        encoding="utf-8",
    )

    proj_res = runner.invoke(
        cli_mod.app,
        ["mcp", "install", "--scope", "project", "--project-dir", str(proj), "--agent", "vscode", "--json"],
    )
    assert proj_res.exit_code == 0, proj_res.output
    proj_items = json.loads(proj_res.output)
    assert len(proj_items) == 1
    assert proj_items[0]["status"] == "installed"
    proj_vscode_data = json.loads(proj_vscode.read_text(encoding="utf-8"))
    assert "sibling" in proj_vscode_data["servers"]
    assert proj_vscode_data["servers"]["makulore"]["type"] == "stdio"

    # 5. Uninstall removes only makulore, keeping siblings, and second uninstall returns not_found
    uninst_res = runner.invoke(cli_mod.app, ["mcp", "uninstall", "--json"])
    assert uninst_res.exit_code == 0, uninst_res.output
    assert all(item["status"] == "removed" for item in json.loads(uninst_res.output))
    assert "other" in json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "makulore" not in json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]
    codex_after_uninst = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert "other" in codex_after_uninst["mcp_servers"]
    assert "makulore" not in codex_after_uninst["mcp_servers"]

    uninst2_res = runner.invoke(cli_mod.app, ["mcp", "uninstall", "--json"])
    assert uninst2_res.exit_code == 0, uninst2_res.output
    assert all(item["status"] == "not_found" for item in json.loads(uninst2_res.output))

    # 6. Corrupt JSON / TOML raises ValueError without overwriting files
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / ".mcp.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        install_mcp(["claude"], scope="project", project_dir=corrupt_dir)
    assert (corrupt_dir / ".mcp.json").read_text(encoding="utf-8") == "{bad json"

    (corrupt_dir / ".codex").mkdir()
    (corrupt_dir / ".codex" / "config.toml").write_text("bad = [", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid TOML"):
        uninstall_mcp(["codex"], scope="project", project_dir=corrupt_dir)
    assert (corrupt_dir / ".codex" / "config.toml").read_text(encoding="utf-8") == "bad = ["

    # 7. Hardened TOML edge cases: multiline string, array-of-tables [[...]], non-BMP Unicode, inline dotted error
    toml_proj = tmp_path / "toml_edge"
    toml_proj.mkdir()
    codex_edge = toml_proj / ".codex" / "config.toml"
    codex_edge.parent.mkdir(parents=True)
    codex_edge.write_text(
        (
            '[prompts]\ntext = """\n[mcp_servers.makulore]\nfake = true\n"""\n\n'
            '[mcp_servers.makulore]\ncommand = "old"\nargs = ["x"]\n\n'
            '[[mcp_servers.makulore.hooks]]\nevent = "start"\n\n'
            '# Comment belonging to sibling\n[mcp_servers.keep]\ncommand = "keep"\nargs = []\n'
        ),
        encoding="utf-8",
    )
    install_mcp(["codex"], scope="project", project_dir=toml_proj, force=True, command="makulore-🚀")
    edge_text = codex_edge.read_text(encoding="utf-8")
    edge_parsed = tomllib.loads(edge_text)
    assert "[mcp_servers.makulore]\nfake = true" in edge_parsed["prompts"]["text"]
    assert edge_parsed["mcp_servers"]["makulore"] == {"command": "makulore-🚀", "args": ["mcp"]}
    assert "hooks" not in edge_parsed["mcp_servers"]["makulore"]
    assert "# Comment belonging to sibling" in edge_text
    assert edge_parsed["mcp_servers"]["keep"] == {"command": "keep", "args": []}

    # Dotted-key inline entry cannot be partially stripped
    inline_proj = tmp_path / "toml_inline"
    inline_proj.mkdir()
    (inline_proj / ".codex").mkdir()
    (inline_proj / ".codex" / "config.toml").write_text(
        '[mcp_servers]\nmakulore.command = "x"\n\n[mcp_servers.makulore.env]\nFOO = "1"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Failed to completely remove|non-section"):
        uninstall_mcp(["codex"], scope="project", project_dir=inline_proj)

    # 8. config set does not persist MAKULORE_TOKEN env var; client rejects path traversal; CLI handles errors cleanly
    cfg_file = tmp_path / "cfg.toml"
    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("MAKULORE_TOKEN", "mk_secret_from_env")
    cfg_res = runner.invoke(cli_mod.app, ["config", "set", "--server", "https://kb.example.com"])
    assert cfg_res.exit_code == 0, cfg_res.output
    assert "mk_secret_from_env" not in cfg_file.read_text(encoding="utf-8")

    # Path traversal rejected in MakuloreClient
    traversal_client = MakuloreClient("http://localhost:8000", token="t")
    with pytest.raises(ValueError, match="Invalid"):
        traversal_client.get_title("../users/123")
    with pytest.raises(ValueError, match="Invalid"):
        traversal_client.get_ask_trace("..")
    traversal_client.close()

    # skill path/print reject --skill all; ask answer rejects --text + --file
    assert runner.invoke(cli_mod.app, ["skill", "path", "--skill", "all"]).exit_code != 0
    assert (
        runner.invoke(
            cli_mod.app,
            ["ask", "answer", "any-id", "--text", "hi", "--file", str(cfg_file)],
        ).exit_code
        != 0
    )

    # ask_save_answer rejects blank markdown
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="blank"):
        mcp_mod.ask_save_answer("any-id", "   ")


def test_mcp_inline_plan_json_ingestion(tmp_path: Path, monkeypatch) -> None:
    """Verify pure-MCP ingestion commits cleanly using inline `plan_json` without editing plan files."""
    from mcp.server.mcpserver.exceptions import ToolError

    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "inline-mcp"))

    title = api_client.create_title(TitleCreate(folder_path="eng", name="Queues"))
    prep = mcp_mod.prepare_ingestion_tool(
        target="-",
        title="Queue Limits",
        prefetched_content="Max queue depth is 5000.",
    )
    assert any(t["id"] == title.id for t in prep["catalog"]["titles"])

    inline_entries = [
        {
            "title_ref": "eng/queues",
            "heading_path": ["Limits"],
            "content_md": "Max queue depth is **5000** messages.",
            "locator": "Inline note",
            "source_ref": "primary",
        }
    ]
    full_plan_json = json.loads(Path(prep["plan_template_path"]).read_text(encoding="utf-8"))
    full_plan_json["entries"] = inline_entries
    report = mcp_mod.validate_ingestion_plan(plan_json=full_plan_json)
    assert report["valid"] is True

    # Neither or multiple plan inputs raise ToolError
    with pytest.raises(ToolError, match="Provide either"):
        mcp_mod.commit_ingestion_plan()
    with pytest.raises(ToolError, match="Provide either"):
        mcp_mod.commit_ingestion_plan(plan_file_path=prep["plan_template_path"], plan_json=full_plan_json)

    committed = mcp_mod.commit_ingestion_plan(plan_json=full_plan_json)
    assert len(committed["created_records"]) == 1
    assert "5000" in api_client.get_title("eng/queues").headings[0].records[0].content_md


def test_chunk_markdown_and_staged_chunks(tmp_path: Path) -> None:
    """Verify structure-aware PDF/Slide/Sheet/Table chunking and safe staged chunk loading."""
    from makulore.client.chunker import chunk_markdown, read_staged_chunks, write_staged_chunks

    # 1. Small source stays 1 inline chunk with inferred locator
    small = "## Page 1\n\nShort summary note."
    small_chunks = chunk_markdown(small, max_chunk_chars=500)
    assert len(small_chunks) == 1
    assert small_chunks[0].chunk_id == "primary-1"
    assert small_chunks[0].locator == "Page 1"
    assert small_chunks[0].content_md == small

    # 2. Unstructured page-only PDF packs paragraph blocks cleanly across pages
    pdf_md = "\n\n".join(f"## Page {i}\n\n{'Alpha beta gamma. ' * 8}" for i in range(1, 5))
    pdf_chunks = chunk_markdown(pdf_md, max_chunk_chars=360)
    assert len(pdf_chunks) == 2
    assert pdf_chunks[0].locator == "Pages 1-2"
    assert pdf_chunks[1].locator == "Pages 3-4"

    # 2b. Markdown passages spanning page markers stay intact across pages and break on major headings
    mixed_doc = (
        "## Page 1\n\n# Chapter 1\n\n"
        + ("First page of chapter one. " * 6)
        + "\n\n## Page 2\n\n"
        + ("Second page continues chapter one. " * 6)
        + "\n\n## Page 3\n\n# Chapter 2\n\n"
        + ("Separate chapter starts here. " * 4)
    )
    mixed_chunks = chunk_markdown(mixed_doc, max_chunk_chars=480)
    assert len(mixed_chunks) == 2
    assert "Chapter 1" in mixed_chunks[0].locator and "Pages 1-2" in mixed_chunks[0].locator
    assert "Second page continues chapter one." in mixed_chunks[0].content_md
    assert "Chapter 2" not in mixed_chunks[0].content_md
    assert "Chapter 2" in mixed_chunks[1].locator and "Page 3" in mixed_chunks[1].locator

    # 2c. Heading hierarchy (H1..H4) propagates parent heading breadcrumbs onto child chunks
    hier_doc = (
        "# Architecture\n\nSystem overview.\n\n"
        "## Auth\n\nToken authentication overview.\n\n"
        "### OAuth2\n\n"
        + ("OAuth2 authorization code flow details. " * 4)
        + "\n\n#### PKCE\n\n"
        + ("PKCE code challenge verifier steps. " * 4)
    )
    hier_chunks = chunk_markdown(hier_doc, max_chunk_chars=240)
    assert len(hier_chunks) >= 2
    assert any(c.content_md.startswith("# Architecture\n## Auth") for c in hier_chunks[1:])
    assert any("Architecture > Auth > OAuth2 > PKCE" in c.locator for c in hier_chunks)

    # 3. PPTX slides and XLSX sheets (including oversized Markdown pipe-table header preservation)
    slides_md = "\n\n".join(f"## Slide {i}: Topic {i}\n\n{'Bullet detail. ' * 8}" for i in range(1, 4))
    slide_chunks = chunk_markdown(slides_md, max_chunk_chars=240)
    assert slide_chunks[0].locator.startswith("Slide")

    table_rows = "\n".join(f"| item-{i:02d} | value-{i:02d} | description text |" for i in range(1, 15))
    sheet_md = f"## Sheet: Limits\n\n| Key | Val | Notes |\n| --- | --- | --- |\n{table_rows}"
    sheet_chunks = chunk_markdown(sheet_md, max_chunk_chars=260)
    assert len(sheet_chunks) >= 2
    assert all("(part " in c.locator and "Sheet: Limits" in c.locator for c in sheet_chunks)
    assert "| Key | Val | Notes |\n| --- | --- | --- |" in sheet_chunks[0].content_md
    assert all(c.content_md.startswith("| Key | Val | Notes |\n| --- | --- | --- |") for c in sheet_chunks[1:])

    # 4. Write & read staged chunks + path traversal protection
    staged = write_staged_chunks(tmp_path / "stage", pdf_chunks)
    assert Path(staged[0].chunk_path or "").is_file()
    loaded = read_staged_chunks(tmp_path / "stage", chunk_ids=["primary-2"])
    assert [c.chunk_id for c in loaded] == ["primary-2"]
    assert "## Page 3" in loaded[0].content_md

    with pytest.raises(ValueError, match="Invalid chunk_id"):
        read_staged_chunks(tmp_path / "stage", chunk_ids=["../secret"])


def test_mcp_chunked_ingestion_and_get_headings_end_to_end(tmp_path: Path, monkeypatch) -> None:
    """Verify full unified Stage 1/2 chunked ingest -> get_ingestion_chunks -> get_headings -> plan_template_path commit."""
    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "chunk-agent"))

    t_main = api_client.create_title(
        TitleCreate(folder_path="eng", name="Platform", system_prompt="Keep records concise.")
    )
    t_empty = api_client.create_title(
        TitleCreate(folder_path="eng", name="Runbooks", description="Ops playbooks")
    )
    seed_src = api_client.register_url_source(
        __import__("makulore.models", fromlist=["SourceUrlCreate"]).SourceUrlCreate(
            canonical_url="https://docs.example.com/seed", title="Seed"
        )
    )
    api_client.commit_ingestion(
        __import__("makulore.models", fromlist=["CommitRequest", "CommitEntryPayload"]).CommitRequest(
            primary_source_uuid=seed_src.uuid,
            entries=[
                __import__("makulore.models", fromlist=["CommitEntryPayload"]).CommitEntryPayload(
                    title_ref=t_main.id,
                    heading_path=["Auth"],
                    content_md="Existing auth fact.",
                    source_uuid=seed_src.uuid,
                ),
                __import__("makulore.models", fromlist=["CommitEntryPayload"]).CommitEntryPayload(
                    title_ref=t_main.id,
                    heading_path=["Unrelated"],
                    content_md="Should not be fetched in Stage 2.",
                    source_uuid=seed_src.uuid,
                ),
            ],
        )
    )

    large_doc = "\n\n".join(
        f"## Page {i}\n\n" + (f"Section {i} token expiry policy is {i * 10} minutes. " * 6)
        for i in range(1, 5)
    )
    prep = mcp_mod.prepare_ingestion_tool(
        target="-",
        url="https://docs.example.com/big-spec",
        title="Big Spec",
        prefetched_content=large_doc,
        max_chunk_chars=300,
    )
    assert prep["chunked"] is True
    assert len(prep["chunks"]) >= 2
    assert all("content_md" not in c for c in prep["chunks"])
    assert "parsed_markdown" not in prep["source"]
    assert any(t["id"] == t_empty.id and t["headings"] == [] for t in prep["catalog"]["titles"])

    auth_hid = next(
        h["id"]
        for t in prep["catalog"]["titles"]
        if t["id"] == t_main.id
        for h in t["headings"]
        if h["path"] == "Auth"
    )

    # Read only needed chunk on demand
    c_loaded = mcp_mod.get_ingestion_chunks(prep["staging_dir"], chunk_ids=["primary-2"])
    assert len(c_loaded) == 1 and "Section" in c_loaded[0]["content_md"]

    # Stage 2 get_headings returns ONLY selected Auth records (not Unrelated!) + empty Runbooks prompt
    contexts = mcp_mod.get_headings(heading_ids=[auth_hid], title_refs=[t_empty.full_path])
    by_tid = {c["id"]: c for c in contexts}
    assert set(by_tid) == {t_main.id, t_empty.id}
    assert [sh["id"] for sh in by_tid[t_main.id]["selected_headings"]] == [auth_hid]
    assert "Should not be fetched" not in json.dumps(contexts)

    entries = [
        {
            "title_ref": "eng/platform",
            "heading_path": ["Auth"],
            "content_md": "Token expiry policy updated to **30 minutes**.",
            "locator": prep["chunks"][1]["locator"],
            "source_ref": "primary",
        }
    ]
    val = mcp_mod.validate_ingestion_plan(
        plan_template_path=prep["plan_template_path"],
        entries=entries,
    )
    assert val["valid"] is True
    assert Path(prep["staging_dir"]).exists()

    committed = mcp_mod.commit_ingestion_plan(
        plan_template_path=prep["plan_template_path"],
        entries=entries,
    )
    assert len(committed["created_records"]) == 1
    assert not Path(prep["staging_dir"]).exists()
    stored_src = api_client.get_source(committed["primary_source_uuid"])
    assert "## Page 1" in stored_src.parsed_markdown and "## Page 4" in stored_src.parsed_markdown
    api_client.close()


def test_cli_headings_get_and_ingest_chunks(tmp_path: Path, monkeypatch) -> None:
    """Verify CLI `makulore headings get` and `makulore ingest chunks` commands."""
    runner = CliRunner()
    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "ops-user"))

    t = api_client.create_title(TitleCreate(folder_path="ops", name="Deploy"))
    src = tmp_path / "deploy.md"
    src.write_text("# Rollout\n\nUse blue/green.\n\n# Rollback\n\nRevert Helm release.", encoding="utf-8")
    stage = tmp_path / "stage"

    prep_res = runner.invoke(
        cli_mod.app,
        ["ingest", "prepare", str(src), "--out", str(stage), "--max-chunk-chars", "220", "--json"],
    )
    assert prep_res.exit_code == 0, prep_res.output
    prep_json = json.loads(prep_res.output)
    assert prep_json["catalog"]["titles"][0]["id"] == t.id

    chunks_res = runner.invoke(cli_mod.app, ["ingest", "chunks", str(stage), "--json"])
    assert chunks_res.exit_code == 0, chunks_res.output
    chunks_data = json.loads(chunks_res.output)
    assert len(chunks_data) >= 1 and "blue/green" in chunks_data[0]["content_md"]

    hdg_res = runner.invoke(cli_mod.app, ["headings", "get", "--title", "ops/deploy", "--json"])
    assert hdg_res.exit_code == 0, hdg_res.output
    assert json.loads(hdg_res.output)[0]["id"] == t.id
    api_client.close()


def test_decision_client_jev_and_google_wire_formats_and_batching() -> None:
    """Verify Jev & Google Decisions API request schemas, batching (>500), and error handling."""
    import httpx

    from makulore.client.decision_model import DecisionClient, DecisionModelError

    jev_requests: list[tuple[str, dict[str, str], dict[str, object]]] = []

    def jev_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        jev_requests.append((str(request.url), dict(request.headers), body))
        q_keys = list(body["questions"].keys())
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "answers": {k: {"type": "noul", "noul": 0.91 if k == "q0" else 0.12} for k in q_keys},
            },
        )

    with DecisionClient("jev", "ts_key_123", transport=httpx.MockTransport(jev_handler)) as jc:
        many_q = {f"q{i}": f"Question {i}" for i in range(620)}
        scores = jc.score_noul("Test state", many_q)

    assert len(jev_requests) == 2  # batched at 500 + 120
    assert jev_requests[0][0] == "https://api.typesafe.ai/v1/systemone"
    assert jev_requests[0][1]["authorization"] == "Bearer ts_key_123"
    assert jev_requests[0][2]["model"] == "jev-latest"
    assert jev_requests[0][2]["state"] == "Test state"
    assert len(scores) == 620 and scores["q0"] == pytest.approx(0.91)

    google_requests: list[tuple[str, dict[str, str], dict[str, object]]] = []

    def google_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        google_requests.append((str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json={"answers": {"k1": {"type": "noul", "noul": 0.88, "confidence": 0.88}}},
        )

    with DecisionClient("google", "gem_key_456", transport=httpx.MockTransport(google_handler)) as gc:
        g_scores = gc.score_noul("Google input", {"k1": "Matches?"})

    assert len(google_requests) == 1
    assert google_requests[0][0] == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert google_requests[0][1]["x-goog-api-key"] == "gem_key_456"
    assert google_requests[0][2]["model"] == "gemini-decision-1"
    assert google_requests[0][2]["input"] == "Google input"
    assert g_scores["k1"] == pytest.approx(0.88)

    # HTTP 500 raises DecisionModelError cleanly
    err_client = DecisionClient(
        "jev",
        "ts_err",
        transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")),
    )
    with err_client, pytest.raises(DecisionModelError, match="HTTP 500"):
        err_client.score_noul("state", {"a": "b"})


def test_client_config_decision_env_and_masking(tmp_path: Path, monkeypatch) -> None:
    """Verify opt-in provider env fallback and API key masking in `config show`."""
    from makulore.config import ClientConfig

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(cfg_path))
    for k in (
        "MAKULORE_DECISION_PROVIDER",
        "MAKULORE_DECISION_API_KEY",
        "TYPESAFE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    # Provider='none' ignores TYPESAFE_API_KEY / GEMINI_API_KEY and defaults threshold to 0.3
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts_should_not_autoenable")
    cfg_none = ClientConfig.load(cfg_path)
    assert cfg_none.decision_provider == "none"
    assert cfg_none.decision_enabled() is False
    assert cfg_none.decision_api_key == ""
    assert cfg_none.decision_threshold == pytest.approx(0.3)

    # Provider='jev' picks up TYPESAFE_API_KEY fallback
    monkeypatch.setenv("MAKULORE_DECISION_PROVIDER", "jev")
    cfg_jev = ClientConfig.load(cfg_path)
    assert cfg_jev.decision_enabled() is True
    assert cfg_jev.decision_api_key == "ts_should_not_autoenable"

    # Provider='google' picks up GEMINI_API_KEY fallback
    monkeypatch.setenv("MAKULORE_DECISION_PROVIDER", "google")
    monkeypatch.setenv("GEMINI_API_KEY", "gem_secret_token_999")
    cfg_google = ClientConfig.load(cfg_path)
    assert cfg_google.decision_enabled() is True
    assert cfg_google.decision_api_key == "gem_secret_token_999"

    # CLI `config set` + `config show` masks decision_api_key
    runner = CliRunner()
    monkeypatch.delenv("MAKULORE_DECISION_PROVIDER", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    res_set = runner.invoke(
        cli_mod.app,
        [
            "config",
            "set",
            "--decision-provider",
            "jev",
            "--decision-api-key",
            "ts_live_secret_xyz",
            "--decision-threshold",
            "0.6",
        ],
    )
    assert res_set.exit_code == 0, res_set.output
    res_show = runner.invoke(cli_mod.app, ["config", "show"])
    assert res_show.exit_code == 0, res_show.output
    shown = json.loads(res_show.output)
    assert shown["decision_provider"] == "jev"
    assert shown["decision_api_key"] == "ts_liv..."
    assert "ts_live_secret_xyz" not in res_show.output
    assert shown["decision_threshold"] == pytest.approx(0.6)


def test_decision_model_ask_one_shot_and_fallback(tmp_path: Path, monkeypatch) -> None:
    """Verify MCP `ask_prepare` auto-retrieves via mocked Google Decisions API and falls back cleanly on error."""
    import httpx
    from mcp.server.mcpserver.exceptions import ToolError

    from makulore.client.decision_model import DecisionClient
    from makulore.models import CommitEntryPayload, CommitRequest, SourceUrlCreate

    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "ask-dec-user"))

    t = api_client.create_title(TitleCreate(folder_path="eng", name="Caching", description="Redis policies"))
    t_other = api_client.create_title(TitleCreate(folder_path="eng", name="Storage", description="Disk throughput"))
    src = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://docs.example.com/redis", title="Redis Spec")
    )
    src_other = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://docs.example.com/storage", title="Storage Spec")
    )
    commit = api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t.id,
                    heading_path=["TTL"],
                    content_md="Default Redis TTL is **3600s**.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_other.id,
                    heading_path=["Disk"],
                    content_md="NVMe sequential write bandwidth is 3 GB/s.",
                    source_uuid=src_other.uuid,
                ),
            ],
        )
    )
    ttl_hid = commit.created_records[0].heading_id

    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("MAKULORE_DECISION_PROVIDER", "google")
    monkeypatch.setenv("GEMINI_API_KEY", "gem_test_key")

    orig_from_config = DecisionClient.from_config
    mode = {"behavior": "match"}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if mode["behavior"] == "error":
            return httpx.Response(503, text="upstream unavailable")
        body = json.loads(request.content.decode("utf-8"))
        answers = {}
        for hid in body["questions"]:
            score = 0.94 if (mode["behavior"] == "match" and hid == ttl_hid) else 0.1
            answers[hid] = {"type": "noul", "noul": score, "confidence": score}
        return httpx.Response(200, json={"answers": answers})

    monkeypatch.setattr(
        DecisionClient,
        "from_config",
        classmethod(lambda cls, cfg: orig_from_config(cfg, transport=httpx.MockTransport(mock_handler))),
    )

    # 1. One-shot match auto-retrieves Stage 2 records directly
    res = mcp_mod.ask_prepare("What is the Redis TTL?")
    assert res["auto_retrieved"] is True
    assert "titles" not in res
    assert len(res["records"]) >= 1
    assert res["records"][0]["heading"] == "TTL"
    assert "3600s" in res["records"][0]["content_md"]
    assert res["decision_triage"]["provider"] == "google"
    assert [
        h["id"]
        for h in res["decision_triage"]["selected_headings"]
        if h["channel"] == "decision"
    ] == [ttl_hid]

    # 2. Zero matches returns full catalog + top_candidates diagnostics
    mode["behavior"] = "none"
    res_none = mcp_mod.ask_prepare("Completely unrelated query?")
    assert res_none["auto_retrieved"] is False
    assert "titles" in res_none and len(res_none["decision_triage"]["top_candidates"]) == 2

    # 3. API error falls back cleanly when auto, or raises ToolError when explicitly forced
    mode["behavior"] = "error"
    res_err = mcp_mod.ask_prepare("TTL again?")
    assert res_err["auto_retrieved"] is False
    assert "HTTP 503" in res_err["decision_triage_error"]
    assert "titles" in res_err

    with pytest.raises(ToolError, match="HTTP 503"):
        mcp_mod.ask_prepare("Force failure?", use_decision_model=True)
    api_client.close()


def test_decision_model_ingest_chunk_triage_and_auto_context(tmp_path: Path, monkeypatch) -> None:
    """Verify MCP `prepare_ingestion_tool` triages chunks via mocked Jev and auto-fetches extraction_context."""
    import httpx

    from makulore.client.decision_model import DecisionClient
    from makulore.models import CommitEntryPayload, CommitRequest, SourceUrlCreate

    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "ingest-dec-user"))

    t_auth = api_client.create_title(
        TitleCreate(folder_path="eng", name="Auth", system_prompt="Extract token rules.")
    )
    t_deploy = api_client.create_title(
        TitleCreate(folder_path="eng", name="Deploy", system_prompt="Extract deployment steps.")
    )
    seed = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://docs.example.com/seed2", title="Seed2")
    )
    seed_commit = api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=seed.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_auth.id,
                    heading_path=["JWT"],
                    content_md="JWT signed with RS256.",
                    source_uuid=seed.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_auth.id,
                    heading_path=["Unused"],
                    content_md="Unmatched secret heading record.",
                    source_uuid=seed.uuid,
                ),
            ],
        )
    )
    jwt_hid = seed_commit.created_records[0].heading_id

    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(tmp_path / "missing2.toml"))
    monkeypatch.setenv("MAKULORE_DECISION_PROVIDER", "jev")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts_ingest_key")

    orig_from_config = DecisionClient.from_config
    mode = {"fail": False}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if mode["fail"]:
            return httpx.Response(502, text="bad gateway")
        body = json.loads(request.content.decode("utf-8"))
        state = body["state"]
        answers: dict[str, dict[str, object]] = {}
        for qk in body["questions"]:
            score = 0.05
            if "JWT rotation" in state and qk == f"h:{jwt_hid}":
                score = 0.92
            elif "Helm chart" in state and qk == f"t:{t_deploy.id}":
                score = 0.87
            answers[qk] = {"type": "noul", "noul": score}
        return httpx.Response(200, json={"model": body["model"], "answers": answers})

    monkeypatch.setattr(
        DecisionClient,
        "from_config",
        classmethod(lambda cls, cfg: orig_from_config(cfg, transport=httpx.MockTransport(mock_handler))),
    )

    doc_text = "\n\n".join(
        [
            "## Page 1\n\n" + ("JWT rotation happens every 24 hours. " * 6),
            "## Page 2\n\n" + ("Cafeteria menu includes pasta and salad. " * 6),
            "## Page 3\n\n" + ("Helm chart deploy runs via argocd sync. " * 6),
        ]
    )
    prep = mcp_mod.prepare_ingestion_tool(
        target="-",
        url="https://docs.example.com/ops-notes",
        title="Ops Notes",
        prefetched_content=doc_text,
        max_chunk_chars=300,
    )
    assert prep["chunked"] is True
    assert "catalog" not in prep and prep["catalog_summary"]["title_count"] == 2
    triage = prep["decision_triage"]
    assert triage["provider"] == "jev"
    assert len(triage["chunk_matches"]) == 2
    assert len(triage["skipped_chunk_ids"]) == 1
    assert triage["matched_heading_ids"] == [jwt_hid]
    assert triage["matched_title_ids"] == [t_deploy.id]

    # Matched chunks are inlined; skipped cafeteria chunk omits content_md
    by_cid = {c["chunk_id"]: c for c in prep["chunks"]}
    assert "content_md" not in by_cid[triage["skipped_chunk_ids"][0]]
    for m in triage["chunk_matches"]:
        assert "content_md" in by_cid[m["chunk_id"]]

    # Auto-fetched extraction_context omits Unused heading records
    ctx_json = json.dumps(prep["extraction_context"])
    assert "JWT signed with RS256." in ctx_json
    assert "Unmatched secret heading record." not in ctx_json

    committed = mcp_mod.commit_ingestion_plan(
        plan_template_path=prep["plan_template_path"],
        entries=[
            {
                "title_ref": t_auth.full_path,
                "heading_path": ["JWT"],
                "content_md": "JWT keys rotate every **24 hours**.",
                "locator": "Page 1",
                "source_ref": "primary",
            }
        ],
    )
    assert len(committed["created_records"]) == 1

    # Fallback when decision API fails
    mode["fail"] = True
    fallback = mcp_mod.prepare_ingestion_tool(
        target="-",
        title="Fallback Doc",
        prefetched_content="Plain fallback text.",
    )
    assert "catalog" in fallback
    assert "HTTP 502" in fallback["decision_triage_error"]
    api_client.close()


def test_triage_ask_headings_elastic_85_15_channels() -> None:
    """Verify default 0.3 threshold and elastic 85%/15% split between decision and BM25 channels."""
    import httpx

    from makulore.client.decision_model import DecisionClient, triage_ask_headings
    from makulore.models import HeadingCatalogItem, TitleOutlineItem

    headings = [
        *[
            HeadingCatalogItem(
                id=f"d-{i}",
                title_id="t1",
                name=f"Dec {i}",
                path=[f"Dec {i}"],
                level=2,
                record_count=1,
                bm25_hits=0,
            )
            for i in range(22)
        ],
        *[
            HeadingCatalogItem(
                id=f"b-{i}",
                title_id="t1",
                name=f"BM25 {i}",
                path=[f"BM25 {i}"],
                level=2,
                record_count=1,
                bm25_hits=10 - i,
                sample_snippet=f"hit {i}",
            )
            for i in range(6)
        ],
    ]
    titles = [
        TitleOutlineItem(
            id="t1",
            folder_path="eng",
            slug="core",
            full_path="eng/core",
            name="Core",
            record_count=28,
            headings=headings,
        )
    ]

    score_map: dict[str, float] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "answers": {
                    k: {"type": "noul", "noul": score_map.get(k, 0.05)}
                    for k in body["questions"]
                },
            },
        )

    with DecisionClient("jev", "ts_k", transport=httpx.MockTransport(handler)) as dc:
        # 1. Both channels oversized (22 >= 0.3, 6 unseen bm25 < 0.3, max_headings=20 -> 17 decision + 3 bm25)
        score_map = {f"d-{i}": (0.95 - i * 0.02) for i in range(22)}
        score_map["d-21"] = 0.35  # verify 0.35 stays selected under default threshold=0.3
        res1 = triage_ask_headings(dc, "Question?", titles, [], max_headings=20)
        assert res1.threshold == pytest.approx(0.3)
        dec1 = [h for h in res1.selected_headings if h.channel == "decision"]
        bm1 = [h for h in res1.selected_headings if h.channel == "bm25"]
        assert len(res1.selected_headings) == 20
        assert len(dec1) == 17
        assert len(bm1) == 3
        assert [h.id for h in bm1] == ["b-0", "b-1", "b-2"]

        # 2. BM25 channel empty (score >= threshold for all or bm25_hits=0) -> shifts right to 20 decision headings
        no_bm25_titles = [
            TitleOutlineItem(
                id="t1",
                folder_path="eng",
                slug="core",
                full_path="eng/core",
                name="Core",
                record_count=22,
                headings=headings[:22],
            )
        ]
        res2 = triage_ask_headings(dc, "Question?", no_bm25_titles, [], max_headings=20)
        assert len(res2.selected_headings) == 20
        assert all(h.channel == "decision" for h in res2.selected_headings)

        # 3. Decision small (2), BM25 oversized (6), max_headings=5 -> shifts left to 2 decision + 3 bm25
        score_map = {"d-0": 0.9, "d-1": 0.35}  # 0.35 passes default 0.3
        res3 = triage_ask_headings(dc, "Question?", titles, [], max_headings=5)
        assert len(res3.selected_headings) == 5
        dec3 = [h for h in res3.selected_headings if h.channel == "decision"]
        bm3 = [h for h in res3.selected_headings if h.channel == "bm25"]
        assert [h.id for h in dec3] == ["d-0", "d-1"]
        assert [h.id for h in bm3] == ["b-0", "b-1", "b-2"]


def test_audit_regression_decision_config_chunker_cli_and_adf(tmp_path: Path, monkeypatch) -> None:
    """Verify triage global caps, NaN/bool score rejection, config isolation, temp dir cleanup, CLI answer citations, chunker, and ADF tables."""
    import math
    import re
    import tempfile

    from makulore.client.chunker import chunk_markdown
    from makulore.client.decision_model import (
        DecisionClient,
        DecisionModelError,
        triage_ingest_chunks,
    )
    from makulore.client.ingest import prepare_ingestion
    from makulore.config import ClientConfig
    from makulore.models import (
        AskTraceUpdate,
        CommitEntryPayload,
        CommitRequest,
        HeadingCatalogItem,
        HeadingCatalogResponse,
        SourceChunk,
        SourceUrlCreate,
        TitleOutlineItem,
    )
    from makulore.parsers.web import _adf_to_text

    runner = CliRunner()

    # 1. ClientConfig.load clears file-sourced key/model/base_url when env switches provider & normalizes case
    cfg_path = tmp_path / "client_cfg.toml"
    cfg_path.write_text(
        'decision_provider = "JEV"\n'
        'decision_api_key = "ts_file_key"\n'
        'decision_model = "jev-custom"\n'
        'decision_base_url = "https://custom.jev.example"\n',
        encoding="utf-8",
    )
    loaded_upper = ClientConfig.load(cfg_path, include_env=False)
    assert loaded_upper.decision_provider == "jev"

    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("MAKULORE_DECISION_PROVIDER", "google")
    monkeypatch.setenv("GEMINI_API_KEY", "gm_env_key")
    switched = ClientConfig.load(cfg_path, include_env=True)
    assert switched.decision_provider == "google"
    assert switched.decision_api_key == "gm_env_key"
    assert switched.decision_model == ""
    assert switched.decision_base_url == ""

    # 2. DecisionClient rejects bool, NaN, and Infinity noul scores
    for bad_val in (True, float("nan"), float("inf")):
        bad_transport = httpx.MockTransport(
            lambda _req, val=bad_val: httpx.Response(
                200,
                content=json.dumps({"answers": {"q1": {"type": "noul", "noul": val}}}).encode()
                if isinstance(val, bool)
                else f'{{"answers": {{"q1": {{"type": "noul", "noul": {"NaN" if math.isnan(val) else "Infinity"}}}}}}}'.encode(),
            )
        )
        with DecisionClient("jev", "ts_k", transport=bad_transport) as dc:
            with pytest.raises(DecisionModelError, match="Invalid"):
                dc.score_noul("state", {"q1": "Yes?"})

    # 3. triage_ingest_chunks globally caps matched_heading_ids <= 200 and matched_title_ids <= 50
    many_titles = [
        TitleOutlineItem(
            id=f"t{i}",
            folder_path="eng",
            slug=f"doc-{i}",
            full_path=f"eng/doc-{i}",
            name=f"Doc {i}",
            record_count=1,
            headings=[],
        )
        for i in range(60)
    ]
    many_titles_with_h = TitleOutlineItem(
        id="t-h",
        folder_path="eng",
        slug="headings-doc",
        full_path="eng/headings-doc",
        name="Headings Doc",
        record_count=220,
        headings=[
            HeadingCatalogItem(
                id=f"h{i}",
                title_id="t-h",
                name=f"H{i}",
                path=[f"H{i}"],
                level=2,
                record_count=1,
            )
            for i in range(220)
        ],
    )
    big_catalog = HeadingCatalogResponse(
        total_active_headings=220,
        titles=[*many_titles, many_titles_with_h],
    )
    chunks = [
        SourceChunk(chunk_id=f"c-{idx}", source_ref="primary", locator="", char_count=10, preview="x", content_md="x")
        for idx in range(25)
    ]

    def cap_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        m = re.search(r"Source Chunk \(c-(\d+),", body["state"])
        c_idx = int(m.group(1)) if m else 0
        h_start = c_idx * 10
        t_start = c_idx * 3
        answers: dict[str, dict[str, object]] = {}
        for k in body["questions"]:
            if k.startswith("h:h") and k[3:].isdigit():
                num = int(k[3:])
                val = 0.99 if h_start <= num < h_start + 10 else 0.1
            elif k.startswith("t:t") and k[3:].isdigit():
                num = int(k[3:])
                val = 0.99 if t_start <= num < t_start + 3 else 0.1
            else:
                val = 0.1
            answers[k] = {"type": "noul", "noul": val}
        return httpx.Response(200, json={"model": body["model"], "answers": answers})

    with DecisionClient("jev", "ts_k", transport=httpx.MockTransport(cap_handler)) as dc:
        triage = triage_ingest_chunks(dc, chunks, big_catalog, max_workers=1)
    assert len(triage.matched_heading_ids) == 200
    assert len(triage.matched_title_ids) == 50

    # 4. prepare_ingestion does not leak temp dir when use_decision_model=True fails validation
    app, api_client = _make_test_client(tmp_path)
    before_dirs = {p.name for p in Path(tempfile.gettempdir()).glob("makulore_prep_*")}
    isolated_cfg = ClientConfig(server_url="http://testserver", decision_provider="none")
    with pytest.raises(ValueError, match="Decision model requested"):
        prepare_ingestion(
            api_client,
            "-",
            stdin_content="hello",
            client_config=isolated_cfg,
            use_decision_model=True,
        )
    after_dirs = {p.name for p in Path(tempfile.gettempdir()).glob("makulore_prep_*")}
    assert after_dirs == before_dirs

    # 5. makulore ask answer without --cited preserves previously saved cited_record_uuids
    api_client.create_title(TitleCreate(folder_path="ops", name="Runbook"))
    src = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://example.com/ops", title="Ops", parsed_markdown="Keep cited.")
    )
    committed = api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref="ops/runbook",
                    heading_path=["Alerts"],
                    content_md="Acknowledge page in 5m.",
                    source_uuid=src.uuid,
                )
            ],
        )
    )
    cited_uuid = committed.created_records[0].uuid
    prep_ask = api_client.ask_prepare("How to handle alerts?")
    api_client.ask_retrieve(prep_ask.ask_id, heading_ids=[committed.created_records[0].heading_id])
    api_client.update_ask_trace(
        prep_ask.ask_id,
        AskTraceUpdate(answer_md="Initial answer", cited_record_uuids=[cited_uuid]),
    )
    monkeypatch.setattr(cli_mod, "_get_client", lambda: _sync_client(app, "cli-user"))
    ans_res = runner.invoke(
        cli_mod.app,
        ["ask", "answer", prep_ask.ask_id, "--text", "Updated answer without --cited"],
    )
    assert ans_res.exit_code == 0, ans_res.output
    trace = api_client.get_ask_trace(prep_ask.ask_id)
    assert trace.answer_md == "Updated answer without --cited"
    assert trace.cited_record_uuids == [cited_uuid]

    # 6. Chunker ignores fenced headings/page markers, avoids heading-only orphan chunks, and keeps fitting child passages whole
    fenced_md = (
        "## Real Section\n\n"
        + ("Intro body sentence. " * 15)
        + "\n\n```markdown\n## Fake Heading\n## Page 99\n```\n\n"
        + ("More real body text. " * 15)
    )
    fenced_chunks = chunk_markdown(fenced_md, max_chunk_chars=300)
    assert all("Page 99" not in c.locator and "Fake Heading" not in c.locator for c in fenced_chunks)

    long_line_md = "# Root Section\n\nParent intro body.\n\n## " + ("C" * 350)
    long_line_chunks = chunk_markdown(long_line_md, max_chunk_chars=220)
    assert all(c.content_md.strip() != "# Root Section" for c in long_line_chunks)
    assert all(len(c.content_md) <= 220 for c in long_line_chunks)

    fitting_child_md = (
        "# Very Long Parent Heading That Leaves Little Room In Prefix " + ("P" * 120) + "\n\n"
        + "## Small Intro\n\n"
        + ("Intro filler. " * 10)
        + "\n\n## Child Fits Alone\n\n"
        + ("Exact fitting sentence. " * 6)
    )
    fit_chunks = chunk_markdown(fitting_child_md, max_chunk_chars=260)
    child_chunks = [c for c in fit_chunks if "Child Fits Alone" in c.content_md]
    assert len(child_chunks) == 1
    assert "(part " not in child_chunks[0].locator

    # 7. _adf_to_text counts exact table columns even when cell text contains literal '|'
    adf_table = {
        "type": "table",
        "content": [
            {
                "type": "tableRow",
                "content": [
                    {"type": "tableHeader", "content": [{"type": "text", "text": "Key"}]},
                    {"type": "tableHeader", "content": [{"type": "text", "text": "A | B | C"}]},
                ],
            },
            {
                "type": "tableRow",
                "content": [
                    {"type": "tableCell", "content": [{"type": "text", "text": "x"}]},
                    {"type": "tableCell", "content": [{"type": "text", "text": "1 | 2"}]},
                ],
            },
        ],
    }
    rendered_table = _adf_to_text(adf_table)
    sep_line = rendered_table.splitlines()[1]
    assert sep_line == "| --- | --- |"


def test_custom_ingestion_temp_dir_and_mcp_out_dir(tmp_path: Path, monkeypatch) -> None:
    """Verify custom temp_dir (config/env/CLI), auto-cleanup inside custom temp_dir, and MCP out_dir."""
    from makulore.config import ClientConfig

    app, api_client = _make_test_client(tmp_path)
    monkeypatch.setattr(mcp_mod, "get_client", lambda: _sync_client(app, "custom-temp"))
    api_client.create_title(TitleCreate(folder_path="eng", name="Storage"))

    runner = CliRunner()
    custom_temp = tmp_path / "custom_staging_root" / "nested"

    # 1. CLI config set --temp-dir persists to config.toml and supports resetting to ''
    res_set = runner.invoke(cli_mod.app, ["config", "set", "--temp-dir", str(custom_temp)])
    assert res_set.exit_code == 0, res_set.output
    loaded_cfg = ClientConfig.load()
    assert loaded_cfg.resolved_temp_dir() == custom_temp.resolve()

    # MAKULORE_TEMP_DIR overrides config.toml temp_dir
    env_temp = tmp_path / "env_staging_root"
    monkeypatch.setenv("MAKULORE_TEMP_DIR", str(env_temp))
    env_cfg = ClientConfig.load()
    assert env_cfg.resolved_temp_dir() == env_temp.resolve()

    # 2. prepare_ingestion creates makulore_prep_* inside configured temp_dir and commit_plan cleans it up
    prep = prepare_ingestion(
        api_client,
        "-",
        title="Custom Temp Source",
        stdin_content="Custom temp staging body.",
        client_config=env_cfg,
    )
    staging = Path(prep.staging_dir)
    assert staging.parent == env_temp.resolve()
    assert staging.name.startswith("makulore_prep_")
    assert Path(prep.plan_template_path or "").exists()

    plan_path = Path(prep.plan_template_path or "")
    plan_obj = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8-sig"))
    plan_obj.entries = [
        IngestionPlanEntry(
            title_ref="eng/storage",
            heading_path=["Temp"],
            content_md="Staged via custom temp_dir.",
        )
    ]
    plan_path.write_text(plan_obj.model_dump_json(indent=2), encoding="utf-8")

    committed = commit_plan(api_client, plan_path, yes=True, quiet=True, client_config=env_cfg)
    assert committed is not None
    assert not staging.exists()
    assert env_temp.exists()

    monkeypatch.delenv("MAKULORE_TEMP_DIR", raising=False)
    res_reset = runner.invoke(cli_mod.app, ["config", "set", "--temp-dir", ""])
    assert res_reset.exit_code == 0, res_reset.output
    assert ClientConfig.load().resolved_temp_dir() is None

    # 3. MCP prepare_ingestion_tool supports explicit out_dir and commit preserves explicit out_dir
    explicit_out = tmp_path / "explicit_mcp_stage"
    prep_mcp = mcp_mod.prepare_ingestion_tool(
        target="-",
        title="MCP Explicit Out",
        prefetched_content="Explicit out_dir content.",
        out_dir=str(explicit_out),
    )
    assert Path(prep_mcp["staging_dir"]).resolve() == explicit_out.resolve()
    assert Path(prep_mcp["plan_template_path"]).exists()

    committed_mcp = mcp_mod.commit_ingestion_plan(
        plan_template_path=prep_mcp["plan_template_path"],
        entries=[
            {
                "title_ref": "eng/storage",
                "heading_path": ["MCP"],
                "content_md": "Staged via MCP explicit out_dir.",
                "source_ref": "primary",
            }
        ],
    )
    assert len(committed_mcp["created_records"]) == 1
    assert explicit_out.exists()


def test_chunk_markdown_preserves_complete_sections_top_down() -> None:
    """Verify top-down section-tree chunking keeps complete sections intact across nesting levels."""
    from makulore.client.chunker import chunk_markdown

    def _body(chars: int, word: str) -> str:
        return (word + " ") * (chars // (len(word) + 1))

    # 1. Small ## S1 + fitting ## S2 (with 3x 3.8k ### children) + ## S3 -> S2 stays intact
    md1 = (
        "# Doc\n\n## S1\n\n"
        + _body(1000, "aaa")
        + "\n\n## S2\n\n"
        + "".join(f"### S2.{sub}\n\n{_body(3800, 'bbb')}\n\n" for sub in "abc")
        + "## S3\n\n"
        + _body(3000, "ccc")
    )
    chunks1 = chunk_markdown(md1, max_chunk_chars=12000)
    assert len(chunks1) == 3
    assert "## S1" in chunks1[0].content_md and "## S2" not in chunks1[0].content_md
    assert (
        "## S2" in chunks1[1].content_md
        and "### S2.a" in chunks1[1].content_md
        and "### S2.b" in chunks1[1].content_md
        and "### S2.c" in chunks1[1].content_md
    )
    assert "## S3" in chunks1[2].content_md
    assert all(c.char_count <= 12000 for c in chunks1)

    # 2. No # H1 title: four ~5k ## sections (each with 3 ### children) stay 4 whole sections
    md2 = "".join(
        f"## Sec{n}\n\n{_body(300, 'ddd')}\n\n"
        + "".join(f"### Sec{n}.{i}\n\n{_body(1500, 'eee')}\n\n" for i in range(1, 4))
        for n in range(1, 5)
    )
    chunks2 = chunk_markdown(md2, max_chunk_chars=12000)
    assert len(chunks2) == 4
    for n, ch in enumerate(chunks2, start=1):
        assert f"## Sec{n}" in ch.content_md
        for i in range(1, 4):
            assert f"### Sec{n}.{i}" in ch.content_md

    # 3. Oversized ## A: fitting ### A2 (with 3x 2.7k #### children) is not cut by greedy fill from ### A1
    md3 = (
        "# Doc\n\n## A\n\n### A1\n\n"
        + _body(5000, "fff")
        + "\n\n### A2\n\n"
        + "".join(f"#### A2.{sub}\n\n{_body(2700, 'ggg')}\n\n" for sub in "abc")
        + "### A3\n\n"
        + _body(3000, "hhh")
    )
    chunks3 = chunk_markdown(md3, max_chunk_chars=12000)
    assert len(chunks3) == 3
    assert "### A1" in chunks3[0].content_md and "### A2" not in chunks3[0].content_md
    assert (
        "### A2" in chunks3[1].content_md
        and "#### A2.a" in chunks3[1].content_md
        and "#### A2.b" in chunks3[1].content_md
        and "#### A2.c" in chunks3[1].content_md
    )
    assert "### A3" in chunks3[2].content_md

    # 4. Bare # Doc parent before an oversized leaf ## Big never emits a standalone '# Doc' chunk
    md4 = "# Doc\n\n## Big\n\n" + ("Z" * 13000)
    chunks4 = chunk_markdown(md4, max_chunk_chars=12000)
    assert len(chunks4) == 2
    assert all(c.content_md.strip() != "# Doc" for c in chunks4)
    assert chunks4[0].content_md.startswith("# Doc\n\n## Big")
    assert all(c.char_count <= 12000 for c in chunks4)


def test_mcp_author_proposes_new_title_in_existing_folder_and_commits_atomically(
    tmp_path: Path, monkeypatch
) -> None:
    """End-to-end MCP workflow: author validates & atomically commits a proposed Title + Heading + Record."""
    from io import StringIO

    from rich.console import Console

    from makulore.client import mcp_server as mcp_mod
    from makulore.client.ingest import build_plan_from_template, render_plan_preview
    from makulore.models import ValidationReport

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_mcp_admin_tok",
    )
    app = create_app(cfg)
    tc = TestClient(app)
    admin_hdr = {"Authorization": "Bearer mk_mcp_admin_tok"}

    # Admin creates an author user and an existing empty folder 'eng'
    u_resp = tc.post(
        "/api/v1/users",
        headers=admin_hdr,
        json={"username": "alice", "display_name": "Alice", "role": "author", "password": "apw"},
    )
    assert u_resp.status_code == 201
    tok_resp = tc.post(
        f"/api/v1/users/{u_resp.json()['id']}/tokens",
        headers=admin_hdr,
        json={"name": "mcp"},
    )
    author_token = tok_resp.json()["token"]
    f_resp = tc.put(
        "/api/v1/folders",
        headers=admin_hdr,
        json={"path": "eng", "description": "Engineering topics", "system_prompt": "Keep numbers exact."},
    )
    assert f_resp.status_code == 200

    author_tc = TestClient(app, headers={"Authorization": f"Bearer {author_token}"})

    class _AuthorClient(MakuloreClient):
        def __init__(self) -> None:
            self.base_url = "http://testserver"
            self.token = author_token
            self.trusted_user = ""
            self.timeout = 30.0
            self._client = author_tc

        def close(self) -> None:
            pass

    monkeypatch.setattr(mcp_mod, "_tool_client", lambda: _AuthorClient())

    doc_path = tmp_path / "payments_notes.md"
    doc_path.write_text("# Payments API\n\nWebhooks retry up to 5 times with backoff.\n", encoding="utf-8")

    prep = mcp_mod.prepare_ingestion_tool(target=str(doc_path))
    assert prep["catalog"]["titles"] == []
    assert any(f["path"] == "eng" for f in prep["catalog"]["folders"])
    tpl_path = prep["plan_template_path"]

    # Proposed title at root or in nonexistent folder fails validation (and preview prioritizes error over description)
    root_val = mcp_mod.validate_ingestion_plan(
        plan_template_path=tpl_path,
        new_titles=[
            {
                "folder_path": "",
                "name": "Root Payments",
                "description": "Should not hide error in preview",
            }
        ],
        entries=[
            {
                "title_ref": "root-payments",
                "heading_path": ["Webhooks"],
                "content_md": "**Retry limit**\n\nUp to 5 retries.",
            }
        ],
    )
    assert root_val["valid"] is False
    assert any("Root folder is not allowed" in e for e in root_val["errors"])
    err_buf = StringIO()
    err_plan_obj = build_plan_from_template(
        Path(tpl_path),
        [
            {
                "title_ref": "root-payments",
                "heading_path": ["Webhooks"],
                "content_md": "**Retry limit**\n\nUp to 5 retries.",
            }
        ],
        new_titles=[
            {
                "folder_path": "",
                "name": "Root Payments",
                "description": "Should not hide error in preview",
            }
        ],
    )
    render_plan_preview(
        err_plan_obj,
        ValidationReport.model_validate(root_val),
        console=Console(file=err_buf, force_terminal=False, width=160),
    )
    assert "Root folder is not allowed" in err_buf.getvalue()
    assert "Should not hide error in preview" not in err_buf.getvalue()

    # Combining plan_file_path with new_titles raises a clear ToolError instead of silently ignoring new_titles
    with pytest.raises(mcp_mod.ToolError, match="Do not pass"):
        mcp_mod.commit_ingestion_plan(
            plan_file_path=tpl_path,
            new_titles=[{"folder_path": "eng", "name": "Ignored"}],
        )

    bad_val = mcp_mod.validate_ingestion_plan(
        plan_template_path=tpl_path,
        new_titles=[{"folder_path": "no-such-folder", "name": "Payments API"}],
        entries=[
            {
                "title_ref": "no-such-folder/payments-api",
                "heading_path": ["Webhooks"],
                "content_md": "**Retry limit**\n\nUp to 5 retries.",
            }
        ],
    )
    assert bad_val["valid"] is False
    assert any("does not exist" in e for e in bad_val["errors"])

    # Proposed title in existing folder 'eng' validates cleanly
    new_titles = [
        {
            "folder_path": "eng",
            "name": "Payments API",
            "description": "Payments webhooks and billing rules",
        }
    ]
    entries = [
        {
            "title_ref": "eng/payments-api",
            "heading_path": ["Webhooks"],
            "content_md": "**Retry limit**\n\nWebhooks retry up to 5 times with backoff.",
            "locator": "Payments API",
        }
    ]
    val = mcp_mod.validate_ingestion_plan(
        plan_template_path=tpl_path,
        new_titles=new_titles,
        entries=entries,
    )
    assert val["valid"] is True, val["errors"]
    assert val["new_titles"][0]["status"] == "NEW"
    assert val["new_titles"][0]["full_path"] == "eng/payments-api"
    assert val["entries"][0]["title_status"] == "NEW"
    assert val["entries"][0]["heading_status"] == "NEW"

    # Preview renders Proposed New Titles & [NEW TITLE] marker
    buf = StringIO()
    plan_obj = build_plan_from_template(Path(tpl_path), entries, new_titles=new_titles)
    render_plan_preview(
        plan_obj,
        ValidationReport.model_validate(val),
        console=Console(file=buf, force_terminal=False, width=120),
    )
    preview_text = buf.getvalue()
    assert "Proposed New Titles" in preview_text
    assert "eng/payments-api" in preview_text
    assert "NEW TITLE" in preview_text

    # Before human confirmation, Title does NOT exist yet on server
    assert tc.get("/api/v1/titles/eng/payments-api", headers=admin_hdr).status_code == 404

    # Human confirms -> atomic commit creates Title + Heading + Record + .md
    committed = mcp_mod.commit_ingestion_plan(
        plan_template_path=tpl_path,
        new_titles=new_titles,
        entries=entries,
    )
    assert committed["created_titles"] == ["eng/payments-api"]
    assert len(committed["created_records"]) == 1
    assert committed["created_records"][0]["title_full_path"] == "eng/payments-api"

    # Server now has the Title, inherited folder prompt, record, and synced Markdown file
    detail = tc.get("/api/v1/titles/eng/payments-api", headers=admin_hdr)
    assert detail.status_code == 200
    assert "Keep numbers exact." in detail.json()["effective_system_prompt"]
    assert (cfg.kb_dir / "eng" / "payments-api.md").is_file()

    # Follow-up MCP ingest with linked_title_refs linking to eng/payments-api & surfaced in ask_retrieve
    doc2 = tmp_path / "billing_notes.md"
    doc2.write_text("# Billing\n\nBilling calls Payments API webhooks.\n", encoding="utf-8")
    prep2 = mcp_mod.prepare_ingestion_tool(target=str(doc2))
    val2 = mcp_mod.validate_ingestion_plan(
        plan_template_path=prep2["plan_template_path"],
        new_titles=[{"folder_path": "eng", "name": "Billing"}],
        entries=[
            {
                "title_ref": "eng/billing",
                "heading_path": ["Integration"],
                "content_md": "**Webhook hook**\n\nBilling listens to Payments API webhooks.",
                "linked_title_refs": ["eng/payments-api"],
            }
        ],
    )
    assert val2["valid"] is True, val2["errors"]
    assert val2["entries"][0]["linked_title_paths"] == ["eng/payments-api"]
    com2 = mcp_mod.commit_ingestion_plan(
        plan_template_path=prep2["plan_template_path"],
        new_titles=[{"folder_path": "eng", "name": "Billing"}],
        entries=[
            {
                "title_ref": "eng/billing",
                "heading_path": ["Integration"],
                "content_md": "**Webhook hook**\n\nBilling listens to Payments API webhooks.",
                "linked_title_refs": ["eng/payments-api"],
            }
        ],
    )
    assert com2["created_records"][0]["linked_titles"][0]["full_path"] == "eng/payments-api"

    ask_p = mcp_mod.ask_prepare(question="How does Billing integrate with Payments API?")
    billing_hids = [
        h["id"]
        for t in ask_p["titles"]
        if t["path"] == "eng/billing"
        for h in t["headings"]
    ]
    ask_r = mcp_mod.ask_retrieve(ask_id=ask_p["ask_id"], heading_ids=billing_hids)
    assert ask_r["records"][0]["linked_titles"] == ["eng/payments-api"]


def test_cli_and_mcp_lint_kb_and_update_record_fix_flow(tmp_path: Path, monkeypatch) -> None:
    """Exercise makulore lint CLI, MCP lint_kb, and MCP update_record resolving an unlinked mention."""
    from contextlib import contextmanager

    from makulore.client import mcp_server as mcp_mod
    from makulore.models import CommitEntryPayload, CommitRequest, SourceUrlCreate

    app, api_client = _make_test_client(tmp_path)
    t_auth = api_client.create_title(
        TitleCreate(folder_path="eng", name="Auth Service", description="Auth tokens")
    )
    t_pay = api_client.create_title(
        TitleCreate(folder_path="eng", name="Payments", description="Billing & payments")
    )
    src = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://example.com/pay", title="Pay Spec")
    )
    com = api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_pay.id,
                    heading_path=["Security"],
                    content_md="**Token verify**\n\nCalls Auth Service for JWT validation.",
                    source_uuid=src.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_auth.id,
                    heading_path=["Tokens"],
                    content_md="**Signing key**\n\nRotates every 30 days.",
                    source_uuid=src.uuid,
                ),
            ],
        )
    )
    pay_rec = com.created_records[0]

    # CLI `makulore lint --json`
    @contextmanager
    def _fake_client():
        yield api_client

    monkeypatch.setattr(cli_mod, "_api_client", _fake_client)
    runner = CliRunner()
    cli_res = runner.invoke(cli_mod.app, ["lint", "--check", "unlinked_title_mention", "--json"])
    assert cli_res.exit_code == 0, cli_res.output
    cli_payload = json.loads(cli_res.output)
    assert cli_payload["total_issues"] == 1
    assert cli_payload["issues"][0]["code"] == "unlinked_title_mention"
    assert cli_payload["issues"][0]["metadata"]["target_title_path"] == "eng/auth-service"

    # MCP lint_kb -> detects unlinked_title_mention; MCP update_record adds the link -> lint_kb clears it
    monkeypatch.setattr(mcp_mod, "_tool_client", _fake_client)
    lint1 = mcp_mod.lint_kb(checks=["unlinked_title_mention"])
    assert lint1["total_issues"] == 1
    assert lint1["issues"][0]["record_uuid"] == pay_rec.uuid

    updated = mcp_mod.update_record(
        record_uuid=pay_rec.uuid,
        linked_title_ids=[t_auth.id],
    )
    assert [lt["full_path"] for lt in updated["linked_titles"]] == ["eng/auth-service"]

    lint2 = mcp_mod.lint_kb(checks=["unlinked_title_mention", "orphan_title"])
    assert lint2["total_issues"] == 0
    assert (app.state.config.kb_dir / "eng" / "payments.md").read_text(encoding="utf-8").find(
        "[Auth Service](/kb/eng/auth-service)"
    ) != -1

    # CLI non-JSON Rich table output safely escapes square brackets and supports --severity
    api_client.register_url_source(
        SourceUrlCreate(
            canonical_url="https://example.com/brackets",
            title="Brackets [v1] [/red]",
        )
    )
    cli_table_res = runner.invoke(cli_mod.app, ["lint", "--check", "orphan_source"])
    assert cli_table_res.exit_code == 0, cli_table_res.output
    assert "[v1]" in cli_table_res.output
    assert "[/red]" in cli_table_res.output

    cli_info_res = runner.invoke(cli_mod.app, ["lint", "--severity", "info", "--json"])
    assert cli_info_res.exit_code == 0, cli_info_res.output
    info_payload = json.loads(cli_info_res.output)
    assert len(info_payload["issues"]) >= 1
    assert all(iss["severity"] == "info" for iss in info_payload["issues"])
    mcp_info = mcp_mod.lint_kb(severity="info")
    assert len(mcp_info["issues"]) >= 1
    assert all(iss["severity"] == "info" for iss in mcp_info["issues"])
    api_client.close()


def test_cli_export_okf_zip_structure_frontmatter_and_links(tmp_path: Path, monkeypatch) -> None:
    """Exercise `makulore export okf` ZIP structure, frontmatter type/tags, reserved names, relative links, and folder scoping."""
    import zipfile
    from contextlib import contextmanager

    from makulore.models import CommitEntryPayload, CommitRequest, FolderUpsert, SourceUrlCreate

    _app, api_client = _make_test_client(tmp_path)
    api_client.upsert_folder(FolderUpsert(path="a", description="Top A folder"))
    api_client.upsert_folder(FolderUpsert(path="a/b", description="Nested B folder"))
    api_client.upsert_folder(FolderUpsert(path="a/b/c", description="Leaf C folder"))
    api_client.upsert_folder(FolderUpsert(path="ops", description="Operations"))

    t_nested = api_client.create_title(
        TitleCreate(
            folder_path="a/b/c",
            name="Deep Service",
            description="Service living under a/b/c",
        )
    )
    t_reserved = api_client.create_title(
        TitleCreate(
            folder_path="a/b",
            name="Index",
            description="Reserved slug collision check",
        )
    )
    t_ops = api_client.create_title(
        TitleCreate(
            folder_path="ops",
            name="Runbooks",
            description="Ops playbooks",
        )
    )
    t_root = api_client.create_title(
        TitleCreate(
            folder_path="",
            name="Overview",
            description="Root overview",
        )
    )

    src_url = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://example.com/spec", title="Spec URL")
    )
    local_doc = tmp_path / "design.pdf"
    local_doc.write_bytes(b"%PDF-1.4\n%fake\n")
    src_file = api_client.upload_source(
        local_doc,
        title="Design Spec PDF",
        parsed_markdown="# Design Spec\n\nDetails.",
    )
    api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src_url.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t_nested.id,
                    heading_path=["Deploy"],
                    content_md="**Rollout**\n\nDeploy step for deep service.",
                    source_uuid=src_url.uuid,
                    linked_title_refs=[t_ops.id, t_reserved.id],
                ),
                CommitEntryPayload(
                    title_ref=t_nested.id,
                    heading_path=["Deploy"],
                    content_md="**Architecture PDF**\n\nUploaded specification.",
                    locator="Page 2",
                    source_uuid=src_file.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_ops.id,
                    heading_path=["Alerts"],
                    content_md="**Alerting**\n\nPage on-call engineer.",
                    source_uuid=src_url.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_reserved.id,
                    heading_path=["Links"],
                    content_md="**Directory**\n\nIndex guidance.",
                    source_uuid=src_url.uuid,
                ),
                CommitEntryPayload(
                    title_ref=t_root.id,
                    heading_path=["Intro"],
                    content_md="**Welcome**\n\nKB entrypoint.",
                    source_uuid=src_url.uuid,
                ),
            ],
        )
    )

    @contextmanager
    def _fake_client():
        yield api_client

    monkeypatch.setattr(cli_mod, "_api_client", _fake_client)
    runner = CliRunner()

    out_zip = tmp_path / "wiki-okf.zip"
    res = runner.invoke(cli_mod.app, ["export", "okf", "--output", str(out_zip), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["titles_exported"] == 4
    assert payload["scoped_folder"] is None
    assert out_zip.is_file()

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        expected_indexes = {
            "index.md",
            "a/index.md",
            "a/b/index.md",
            "a/b/c/index.md",
            "ops/index.md",
        }
        assert expected_indexes <= names
        assert "a/b/c/deep-service.md" in names
        assert "a/b/index-page.md" in names
        assert "ops/runbooks.md" in names
        assert "overview.md" in names

        root_index = zf.read("index.md").decode("utf-8")
        assert root_index.startswith("---\nokf_version: \"0.3\"\n")
        assert "(a/b/c/index.md)" in root_index
        assert "(a/b/c/deep-service.md)" in root_index

        for sub_idx in ("a/index.md", "a/b/index.md", "a/b/c/index.md", "ops/index.md"):
            content = zf.read(sub_idx).decode("utf-8")
            assert not content.startswith("---")
            assert "[Parent Index](../index.md)" in content
        assert "[Index](index-page.md)" in zf.read("a/b/index.md").decode("utf-8")

        deep_md = zf.read("a/b/c/deep-service.md").decode("utf-8")
        assert "type: a\n" in deep_md
        assert 'resource: "http://testserver/kb/a/b/c/deep-service"\n' in deep_md
        assert "tags: [a, b, c]\n" in deep_md
        assert "status: stable\n" in deep_md
        assert 'url: "https://example.com/spec"\n' in deep_md
        assert 'filename: design.pdf\n' in deep_md
        assert f'url: "http://testserver/sources/{src_file.uuid}"\n' in deep_md
        assert "[Spec URL](https://example.com/spec)" in deep_md
        assert f"[Design Spec PDF](http://testserver/sources/{src_file.uuid}) (Page 2)" in deep_md
        assert "[Runbooks](../../../ops/runbooks.md)" in deep_md
        assert "[Index](../index-page.md)" in deep_md
        assert "(/kb/" not in deep_md
        assert "(/sources/" not in deep_md

        root_md = zf.read("overview.md").decode("utf-8")
        assert "type: concept\n" in root_md
        assert "tags: []\n" in root_md

        ops_md = zf.read("ops/runbooks.md").decode("utf-8")
        assert "## Referenced By" not in ops_md
        assert "deep-service.md" not in ops_md

    # Scoped export (`--folder a/b`) with --base-url override
    scoped_zip = tmp_path / "scoped-okf.zip"
    scoped_res = runner.invoke(
        cli_mod.app,
        [
            "export",
            "okf",
            "--output",
            str(scoped_zip),
            "--folder",
            "a/b",
            "--base-url",
            "https://kb.example.com/",
        ],
    )
    assert scoped_res.exit_code == 0, scoped_res.output
    assert "Makulore OKF Export" in scoped_res.output
    with zipfile.ZipFile(scoped_zip, "r") as zf:
        scoped_names = set(zf.namelist())
        assert "ops/runbooks.md" not in scoped_names
        assert "overview.md" not in scoped_names
        assert "a/b/c/deep-service.md" in scoped_names
        assert "a/b/index-page.md" in scoped_names
        scoped_deep = zf.read("a/b/c/deep-service.md").decode("utf-8")
        assert 'resource: "https://kb.example.com/kb/a/b/c/deep-service"\n' in scoped_deep
        assert f'url: "https://kb.example.com/sources/{src_file.uuid}"\n' in scoped_deep
        assert 'url: "https://example.com/spec"\n' in scoped_deep
        assert "ops/runbooks.md" not in scoped_deep
        assert "[Index](../index-page.md)" in scoped_deep

    api_client.close()


def test_batch_a_installers_cli_json_records_okf_and_decision_fixes(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify Batch A fixes: skill_install path safety, TOML multiline preservation, CLI JSON/records update, OKF edge cases, and decision triage."""
    import zipfile
    from contextlib import contextmanager

    import httpx

    from makulore.client.decision_model import DecisionClient, triage_ingest_chunks
    from makulore.client.mcp_install import _strip_toml_server_sections
    from makulore.client.okf_export import _yaml_scalar, build_okf_bundle_files
    from makulore.client.skill_install import install_skill, resolve_skill_targets
    from makulore.models import (
        CommitEntryPayload,
        CommitRequest,
        FolderCatalogItem,
        FolderUpsert,
        HeadingCatalogResponse,
        SourceChunk,
        SourceUrlCreate,
        TitleOutlineItem,
        TitleUpdate,
    )

    # 1. skill_install: relative Path("SKILL.md") resolves parent name; invalid skill_name rejected
    skill_src_dir = tmp_path / "my-skill"
    skill_src_dir.mkdir()
    (skill_src_dir / "SKILL.md").write_text("---\nname: my-skill\ndescription: x\n---\n", encoding="utf-8")
    monkeypatch.chdir(skill_src_dir)
    home = tmp_path / "home"
    inst = install_skill(
        agents=["claude"],
        scope="global",
        force=True,
        home_dir=home,
        source_skill_file=Path("SKILL.md"),
    )
    assert inst[0].skill == "my-skill"
    assert (home / ".claude" / "skills" / "my-skill" / "SKILL.md").is_file()
    for bad in ("", ".", "..", "a/b", "a\\b"):
        with pytest.raises(ValueError, match="Invalid skill name"):
            resolve_skill_targets(["claude"], home_dir=home, skill_name=bad)

    # 2. mcp_install: _strip_toml_server_sections preserves unrelated multiline strings with \n\n\n
    toml_raw = (
        '[general]\n'
        'prompt = """Line 1\n\n\nLine 2"""\n\n'
        '[mcp_servers.makulore]\n'
        'command = "makulore"\n\n'
        '[other]\nflag = true\n'
    )
    stripped_toml, changed = _strip_toml_server_sections(toml_raw, "makulore")
    assert changed is True
    assert 'prompt = """Line 1\n\n\nLine 2"""' in stripped_toml
    assert "makulore" not in stripped_toml
    assert "[other]\nflag = true\n" in stripped_toml

    # 3. CLI records update + pure JSON on FORCE_COLOR=1 + OKF edge cases
    _app, api_client = _make_test_client(tmp_path)
    api_client.upsert_folder(FolderUpsert(path="", description="Global root desc"))
    api_client.upsert_folder(FolderUpsert(path="platform", description="Platform root"))
    api_client.upsert_folder(FolderUpsert(path="platform/auth", description=""))
    t1 = api_client.create_title(
        TitleCreate(
            folder_path="platform/auth",
            name="Tokens",
            description="Line one\nLine two",
        )
    )
    t_arch = api_client.create_title(
        TitleCreate(folder_path="platform/auth", name="Old Auth", description="Deprecated")
    )
    src = api_client.register_url_source(
        SourceUrlCreate(canonical_url="https://example.com/auth", title="Auth")
    )
    com = api_client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=src.uuid,
            entries=[
                CommitEntryPayload(
                    title_ref=t1.id,
                    heading_path=["JWT"],
                    content_md="**JWT**\n\nExpires in 15m.",
                    source_uuid=src.uuid,
                    linked_title_refs=[t_arch.id],
                )
            ],
        )
    )
    rec = com.created_records[0]
    api_client.update_title(t_arch.id, TitleUpdate(status="archived"))

    @contextmanager
    def _fake_client():
        yield api_client

    monkeypatch.setattr(cli_mod, "_api_client", _fake_client)
    monkeypatch.setenv("FORCE_COLOR", "1")
    runner = CliRunner()

    rec_res = runner.invoke(
        cli_mod.app,
        ["records", "update", rec.uuid, "--content", "**JWT**\n\nExpires in 10m.", "--json"],
    )
    assert rec_res.exit_code == 0, rec_res.output
    assert json.loads(rec_res.output)["content_md"].endswith("10m.")

    lint_json_res = runner.invoke(cli_mod.app, ["lint", "--json"])
    assert lint_json_res.exit_code == 0, lint_json_res.output
    assert "\x1b[" not in lint_json_res.output
    assert "total_issues" in json.loads(lint_json_res.output)

    # Case-insensitive --folder, --include-archived preserves link to archived target, no root desc leak
    okf_zip = tmp_path / "case-okf.zip"
    okf_res = runner.invoke(
        cli_mod.app,
        [
            "export",
            "okf",
            "--output",
            str(okf_zip),
            "--folder",
            "Platform/Auth",
            "--include-archived",
            "--json",
        ],
    )
    assert okf_res.exit_code == 0, okf_res.output
    assert "\x1b[" not in okf_res.output
    assert json.loads(okf_res.output)["titles_exported"] == 2
    with zipfile.ZipFile(okf_zip, "r") as zf:
        root_idx = zf.read("index.md").decode("utf-8")
        assert "Global root desc" not in root_idx
        assert "Tokens](platform/auth/tokens.md) (`platform`) — Line one Line two" in root_idx
        assert "platform/auth/old-auth.md" in zf.namelist()
        assert "status: deprecated\n" in zf.read("platform/auth/old-auth.md").decode("utf-8")

    # Archived target link preserved in bundle when caller provides archived linked_titles
    from makulore.models import HeadingNode, LinkedTitleItem, RecordSummary, TitleDetail

    archived_target = TitleDetail(
        id="arch-id",
        folder_path="platform/auth",
        slug="old-auth",
        full_path="platform/auth/old-auth",
        name="Old Auth",
        description="Deprecated",
        system_prompt="",
        status="archived",
        created_at="2026-12-01T00:00:00Z",
        updated_at="2026-12-01T00:00:00Z",
    )
    active_with_arch_link = TitleDetail(
        id="tok-id",
        folder_path="platform/auth",
        slug="tokens",
        full_path="platform/auth/tokens",
        name="Tokens",
        description="",
        system_prompt="",
        status="active",
        created_at="2026-12-01T00:00:00Z",
        updated_at="2026-12-01T00:00:00Z",
        headings=[
            HeadingNode(
                id="h1",
                title_id="tok-id",
                name="JWT",
                path=["JWT"],
                level=2,
                created_at="2026-12-01T00:00:00Z",
                records=[
                    RecordSummary(
                        uuid="rec-12345678",
                        title_id="tok-id",
                        heading_id="h1",
                        heading_path=["JWT"],
                        source_id="src-12345678",
                        source_title="Auth",
                        content_md="Body",
                        linked_titles=[
                            LinkedTitleItem(
                                id="arch-id",
                                full_path="platform/auth/old-auth",
                                name="Old Auth",
                                status="archived",
                            )
                        ],
                        ingested_by="alice",
                        created_at="2026-12-01T00:00:00Z",
                        updated_at="2026-12-01T00:00:00Z",
                    )
                ],
            )
        ],
    )
    arch_bundle = build_okf_bundle_files([active_with_arch_link, archived_target], [])
    assert "[Old Auth](old-auth.md)" in arch_bundle["platform/auth/tokens.md"]

    assert _yaml_scalar("2026-04-01") == '"2026-04-01"'
    assert _yaml_scalar("0x10") == '"0x10"'
    assert _yaml_scalar("y") == '"y"'
    empty_scoped_bundle = build_okf_bundle_files(
        [], [FolderCatalogItem(path="", description="Global root desc")], bundle_description=""
    )
    assert "Global root desc" not in empty_scoped_bundle["index.md"]

    # 4. decision_model: retry on 503 + post-cap covered_title_ids
    attempts = 0

    def _retry_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"answers": {"q1": {"noul": 0.9}}})

    monkeypatch.setattr("makulore.client.decision_model.time.sleep", lambda _s: None)
    dc = DecisionClient(
        provider="jev",
        api_key="k",
        model="m",
        base_url="https://decision.invalid/v1",
        transport=httpx.MockTransport(_retry_handler),
    )
    assert dc.score_noul("state", {"q1": "yes?"}) == {"q1": 0.9}
    assert attempts == 2
    dc.close()

    # Post-cap covered_title_ids: t1 heading h1 on c1 loses cap to t2 heading h2, so c2's t1 match must stay eligible
    class _PostCapClient:
        provider = "jev"
        model = "m"

        def score_noul(self, state: str, _qs: dict[str, str]) -> dict[str, float]:
            if "(c1," in state:
                return {"h:h1": 0.5, "h:h2": 0.9}
            return {"t:t1": 0.7}

    catalog = HeadingCatalogResponse(
        folders_catalog=[FolderCatalogItem(path="eng", description="Engineering")],
        titles=[
            TitleOutlineItem(
                id="t1",
                folder_path="eng",
                slug="a",
                full_path="eng/a",
                name="A",
                headings=[
                    {"id": "h1", "title_id": "t1", "name": "H1", "path": ["H1"], "level": 2, "record_count": 1}
                ],
            ),
            TitleOutlineItem(
                id="t2",
                folder_path="eng",
                slug="b",
                full_path="eng/b",
                name="B",
                headings=[
                    {"id": "h2", "title_id": "t2", "name": "H2", "path": ["H2"], "level": 2, "record_count": 1}
                ],
            ),
        ],
    )
    triage = triage_ingest_chunks(
        _PostCapClient(),  # type: ignore[arg-type]
        [
            SourceChunk(chunk_id="c1", source_ref="doc", content_md="text1"),
            SourceChunk(chunk_id="c2", source_ref="doc", content_md="text2"),
        ],
        catalog,
        max_total_headings=1,
    )
    assert triage.matched_heading_ids == ["h2"]
    assert triage.matched_title_ids == ["t1"]
    assert triage.chunk_matches[0].heading_ids == ["h2"]
    assert triage.chunk_matches[1].new_heading_title_ids == ["t1"]
    api_client.close()


def test_chunk_markdown_commonmark_nested_and_indented_fences() -> None:
    """Verify CommonMark FenceTracker ignores nested 3-backtick blocks inside 4-backtick fences and 4-space indents."""
    from makulore.client.chunker import chunk_markdown
    from makulore.utils import FenceTracker

    tracker = FenceTracker()
    assert tracker.step("````markdown") is True
    assert tracker.in_fence is True
    # 3-backtick fence inside a 4-backtick fence must NOT close it
    assert tracker.step("```python") is False
    assert tracker.in_fence is True
    assert tracker.step("```") is False
    assert tracker.in_fence is True
    # 4-space indented fence cannot open or close
    assert tracker.step("    ````") is False
    assert tracker.in_fence is True
    # Closing requires >= 4 backticks with empty info string
    assert tracker.step("````") is True
    assert tracker.in_fence is False
    # Opening backtick fence with backtick in info string is forbidden per CommonMark
    assert tracker.step("```foo`bar") is False
    assert tracker.in_fence is False

    md = (
        "# Guide\n\n"
        "## Real Section\n\n"
        "````markdown\n"
        "```bash\n"
        "## Fake Heading Inside Fence\n"
        "echo ok\n"
        "```\n"
        "    ```\n"
        "## Still Inside Outer Fence\n"
        "````\n\n"
        "## Next Real Section\n\n"
        + ("Outside body sentence. " * 6)
        + "\n"
    )
    chunks = chunk_markdown(md, max_chunk_chars=220)
    assert len(chunks) == 2
    assert "## Fake Heading Inside Fence" in chunks[0].content_md
    assert "## Still Inside Outer Fence" in chunks[0].content_md
    assert "Real Section" in chunks[0].locator
    assert chunks[1].locator == "Guide > Next Real Section"


def test_image_and_pptx_media_ingest_mcp_and_okf_bundle(tmp_path: Path, monkeypatch) -> None:
    """End-to-end: PNG & PPTX embedded images -> MCP get_ingestion_media -> commit rewrite -> OKF assets."""
    import zipfile

    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches

    from makulore.client import mcp_server as mcp_mod
    from makulore.client.ingest import build_plan_from_template, commit_plan, prepare_ingestion
    from makulore.client.okf_export import export_okf_from_client
    from makulore.config import ClientConfig
    from makulore.models import IngestionPlanEntry

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_media_admin",
    )
    app = create_app(cfg)
    tc = TestClient(app)
    hdr = {"Authorization": "Bearer mk_media_admin"}
    tc.put("/api/v1/folders", headers=hdr, json={"path": "eng", "description": "Engineering"})
    tc.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Media"})
    tc.close()

    client_cfg = ClientConfig(
        server_url="http://testserver",
        token="mk_media_admin",
        user_name="admin",
        decision_provider="none",
        temp_dir=str(tmp_path / "prep_tmp"),
    )
    api_client = MakuloreClient(
        "http://testserver",
        token="mk_media_admin",
        transport=_TestClientTransport(app),
    )

    # 1. Standalone PNG image prepare + MCP media inspection + commit
    png_path = tmp_path / "flow.png"
    Image.new("RGB", (240, 160), color=(20, 120, 210)).save(png_path, format="PNG")
    prep_png = prepare_ingestion(
        api_client, str(png_path), client_config=client_cfg, use_decision_model=False
    )
    assert prep_png.source.metadata["media_type"] == "image"
    media_items = mcp_mod.get_ingestion_media(prep_png.staging_dir or "", ref_ids=["primary"])
    assert len(media_items) == 2
    assert "ref_id=primary" in media_items[0].text
    assert media_items[1].type == "image" and media_items[1].mime_type == "image/png"

    png_plan = build_plan_from_template(
        Path(prep_png.plan_template_path or ""),
        [
            IngestionPlanEntry(
                title_ref="eng/media",
                heading_path=["Diagrams"],
                content_md="**Token Flow**\n\nAccess flow diagram.\n\n![Token Flow](asset://primary)",
            )
        ],
    )
    png_res = commit_plan(
        api_client,
        plan=png_plan,
        yes=True,
        quiet=True,
        cleanup_dir=Path(prep_png.staging_dir or ""),
        client_config=client_cfg,
    )
    assert png_res is not None
    assert f"![Token Flow](/sources/{png_res.primary_source_uuid}/raw)" in png_res.created_records[0].content_md
    # Server source metadata must NOT retain local workstation inspect_path
    png_src_detail = api_client.get_source(png_res.primary_source_uuid)
    assert "inspect_path" not in png_src_detail.metadata
    # Raw image source's parsed_markdown got synthesized with extracted record text for search
    assert len(api_client.search("Access flow diagram", entity_type="source")) >= 1

    # 2. PPTX with two embedded figures: inspect img-1 via MCP, reference ONLY img-1 in committed record
    fig1 = tmp_path / "fig1.png"
    fig2 = tmp_path / "fig2.png"
    Image.new("RGB", (220, 180), color=(200, 80, 40)).save(fig1, format="PNG")
    Image.new("RGB", (220, 180), color=(60, 170, 90)).save(fig2, format="PNG")
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[5])
    s1.shapes.title.text = "Architecture"
    s1.shapes.add_picture(str(fig1), Inches(1), Inches(2), width=Inches(2))
    s1.shapes.add_picture(str(fig2), Inches(4), Inches(2), width=Inches(2))
    pptx_path = tmp_path / "arch.pptx"
    prs.save(str(pptx_path))

    prep_pptx = prepare_ingestion(
        api_client, str(pptx_path), client_config=client_cfg, use_decision_model=False
    )
    assert len(prep_pptx.source.attachments) == 2
    pptx_media = mcp_mod.get_ingestion_media(prep_pptx.staging_dir or "", ref_ids=["img-1"])
    assert len(pptx_media) == 2 and "ref_id=img-1" in pptx_media[0].text

    pptx_plan = build_plan_from_template(
        Path(prep_pptx.plan_template_path or ""),
        [
            IngestionPlanEntry(
                title_ref="eng/media",
                heading_path=["Slides"],
                content_md=(
                    "**Slide 1 Figure**\n\nCore architecture.\n\n"
                    r"![Arch \[v2\]](asset://img-1)"
                    "\n\n```md\n![Example](asset://img-999)\n```"
                ),
                locator="Slide 1 / Image 1",
            )
        ],
    )
    pptx_res = commit_plan(
        api_client,
        plan=pptx_plan,
        yes=True,
        quiet=True,
        cleanup_dir=Path(prep_pptx.staging_dir or ""),
        client_config=client_cfg,
    )
    assert pptx_res is not None
    # Primary PPTX + only 1 referenced figure (img-1) uploaded; img-2 was NOT uploaded
    pptx_detail = api_client.get_source(pptx_res.primary_source_uuid)
    assert len(pptx_detail.children) == 1
    child_uuid = pptx_detail.children[0].uuid
    child_detail = api_client.get_source(child_uuid)
    assert "inspect_path" not in child_detail.metadata
    assert rf"![Arch \[v2\]](/sources/{child_uuid}/raw)" in pptx_res.created_records[0].content_md
    assert "![Example](asset://img-999)" in pptx_res.created_records[0].content_md

    # Embedded figure referenced via /sources/<uuid>/raw must not be flagged as orphan_source
    orphan_rep = api_client.lint_kb(checks=["orphan_source"])
    assert all(iss.source_uuid != child_uuid for iss in orphan_rep.issues)

    # 3. OKF export bundles both referenced PNG images under assets/ and rewrites Markdown links (including escaped brackets)
    okf_zip = tmp_path / "wiki-media-okf.zip"
    exp = export_okf_from_client(api_client, okf_zip)
    assert exp.titles_exported == 1
    with zipfile.ZipFile(okf_zip, "r") as zf:
        names = set(zf.namelist())
        assert f"assets/{png_res.primary_source_uuid}.png" in names
        assert f"assets/{child_uuid}.png" in names
        media_md = zf.read("eng/media.md").decode("utf-8")
        assert f"../assets/{png_res.primary_source_uuid}.png" in media_md
        assert rf"![Arch \[v2\]](../assets/{child_uuid}.png)" in media_md
    api_client.close()


def test_confluence_image_ingest_mcp_and_commit(tmp_path: Path, monkeypatch) -> None:
    """End-to-end: Confluence page image -> prepare_ingestion -> MCP get_ingestion_media -> commit child image."""
    import io
    from contextlib import contextmanager

    import httpx as real_httpx
    from PIL import Image

    from makulore.client import mcp_server as mcp_mod
    from makulore.client.ingest import build_plan_from_template, commit_plan, prepare_ingestion
    from makulore.config import ClientConfig
    from makulore.models import IngestionPlanEntry

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_conf_admin",
    )
    app = create_app(cfg)
    tc = TestClient(app)
    hdr = {"Authorization": "Bearer mk_conf_admin"}
    tc.put("/api/v1/folders", headers=hdr, json={"path": "eng", "description": "Engineering"})
    tc.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Confluence"})
    tc.close()

    buf = io.BytesIO()
    Image.new("RGB", (240, 180), color=(30, 120, 200)).save(buf, format="PNG")
    arch_png = buf.getvalue()

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs):
        req = real_httpx.Request(method, url)
        if "/wiki/rest/api/content/42/child/attachment" in url:
            yield real_httpx.Response(
                200,
                request=req,
                json={
                    "_links": {"base": "https://wiki.example.com/wiki"},
                    "results": [
                        {
                            "title": "arch.png",
                            "metadata": {"mediaType": "image/png"},
                            "_links": {"download": "/download/attachments/42/arch.png"},
                        }
                    ],
                },
            )
            return
        if "/wiki/rest/api/content/42" in url:
            yield real_httpx.Response(
                200,
                request=req,
                json={
                    "title": "Architecture",
                    "space": {"key": "ENG"},
                    "version": {"number": 2},
                    "_links": {"base": "https://wiki.example.com/wiki"},
                    "body": {
                        "storage": {
                            "value": (
                                '<ac:image><ri:attachment ri:filename="arch.png"/>'
                                '<ac:caption><p>Arch Diagram</p></ac:caption></ac:image>'
                            )
                        }
                    },
                },
            )
            return
        if "/wiki/download/attachments/42/arch.png" in url:
            yield real_httpx.Response(200, request=req, headers={"content-type": "image/png"}, content=arch_png)
            return
        yield real_httpx.Response(404, request=req)

    monkeypatch.setattr("makulore.parsers.web.httpx.stream", fake_stream)
    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(tmp_path / "no_cfg.toml"))
    client_cfg = ClientConfig(
        server_url="http://testserver",
        token="mk_conf_admin",
        user_name="admin",
        decision_provider="none",
        confluence_url="https://wiki.example.com",
        confluence_personal_token="cpat",
        temp_dir=str(tmp_path / "prep_conf"),
    )
    api_client = MakuloreClient(
        "http://testserver",
        token="mk_conf_admin",
        transport=_TestClientTransport(app),
    )

    page_url = "https://wiki.example.com/wiki/spaces/ENG/pages/42/Architecture"
    prep = prepare_ingestion(
        api_client,
        page_url,
        client_config=client_cfg,
        use_decision_model=False,
    )
    assert prep.source.metadata["extracted_image_count"] == 1
    assert "![Arch Diagram](asset://img-1)" in prep.chunks[0].content_md

    media_items = mcp_mod.get_ingestion_media(prep.staging_dir or "", ref_ids=["img-1"])
    assert len(media_items) == 2
    assert "ref_id=img-1" in media_items[0].text
    assert media_items[1].type == "image" and media_items[1].mime_type == "image/png"

    plan = build_plan_from_template(
        Path(prep.plan_template_path or ""),
        [
            IngestionPlanEntry(
                title_ref="eng/confluence",
                heading_path=["Diagrams"],
                content_md="**Architecture**\n\nCore layout.\n\n![Arch Diagram](asset://img-1)",
            )
        ],
    )
    res = commit_plan(
        api_client,
        plan=plan,
        yes=True,
        quiet=True,
        cleanup_dir=Path(prep.staging_dir or ""),
        client_config=client_cfg,
    )
    assert res is not None
    primary_detail = api_client.get_source(res.primary_source_uuid)
    assert primary_detail.canonical_url == page_url
    assert len(primary_detail.children) == 1
    child_uuid = primary_detail.children[0].uuid
    assert f"![Arch Diagram](/sources/{child_uuid}/raw)" in res.created_records[0].content_md
    api_client.close()


def test_email_with_inline_image_and_pdf_figure_ingest_mcp_and_commit(tmp_path: Path) -> None:
    """End-to-end: .eml inline CID image + attached PDF figure -> get_ingestion_media -> commit child sources."""
    import io
    from email.message import EmailMessage

    from fpdf import FPDF
    from PIL import Image

    from makulore.client import mcp_server as mcp_mod
    from makulore.client.ingest import build_plan_from_template, commit_plan, prepare_ingestion
    from makulore.config import ClientConfig
    from makulore.models import IngestionPlanEntry

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_eml_admin",
    )
    app = create_app(cfg)
    tc = TestClient(app)
    hdr = {"Authorization": "Bearer mk_eml_admin"}
    tc.put("/api/v1/folders", headers=hdr, json={"path": "comms", "description": "Emails"})
    tc.post("/api/v1/titles", headers=hdr, json={"folder_path": "comms", "name": "Emails"})
    tc.close()

    def _png_bytes(w: int, h: int, color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (w, h), color=color).save(buf, format="PNG")
        return buf.getvalue()

    inline_png = _png_bytes(240, 180, (25, 130, 200))
    pdf_fig_path = tmp_path / "pdf_fig.png"
    pdf_fig_path.write_bytes(_png_bytes(220, 170, (210, 90, 40)))
    pdf_path = tmp_path / "spec.pdf"
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(text="Spec PDF Diagram")
    pdf.image(str(pdf_fig_path), x=15, y=30, w=50)
    pdf.output(str(pdf_path))

    msg = EmailMessage()
    msg["Subject"] = "Architecture Mail"
    msg["From"] = "lead@example.com"
    msg["To"] = "team@example.com"
    msg["Message-ID"] = "<eml-e2e-1@example.com>"
    msg.set_content("Fallback plain text.")
    msg.add_alternative(
        '<html><body><p>Mail body.</p><img src="cid:shot1@example.com" alt="Mail Shot"></body></html>',
        subtype="html",
    )
    msg.get_payload()[1].add_related(
        inline_png,
        maintype="image",
        subtype="png",
        cid="<shot1@example.com>",
        filename="mail_shot.png",
    )
    msg.add_attachment(
        pdf_path.read_bytes(),
        maintype="application",
        subtype="pdf",
        filename="spec.pdf",
    )
    eml_path = tmp_path / "arch.eml"
    eml_path.write_bytes(msg.as_bytes())

    client_cfg = ClientConfig(
        server_url="http://testserver",
        token="mk_eml_admin",
        user_name="admin",
        decision_provider="none",
        temp_dir=str(tmp_path / "prep_eml"),
    )
    api_client = MakuloreClient(
        "http://testserver",
        token="mk_eml_admin",
        transport=_TestClientTransport(app),
    )

    prep = prepare_ingestion(
        api_client,
        str(eml_path),
        client_config=client_cfg,
        use_decision_model=False,
    )
    primary_chunks = [c for c in prep.chunks if c.source_ref == "primary"]
    att_chunks = [c for c in prep.chunks if c.source_ref == "att-1"]
    assert any("![Mail Shot](asset://img-1)" in c.content_md for c in primary_chunks)
    assert any("![Page 1 Figure 1](asset://att-1-img-1)" in c.content_md for c in att_chunks)

    media_items = mcp_mod.get_ingestion_media(
        prep.staging_dir or "", ref_ids=["img-1", "att-1-img-1"]
    )
    assert len(media_items) == 4
    assert "ref_id=img-1" in media_items[0].text
    assert media_items[1].type == "image" and media_items[1].mime_type == "image/png"
    assert "ref_id=att-1-img-1" in media_items[2].text
    assert media_items[3].type == "image" and media_items[3].mime_type == "image/png"

    plan = build_plan_from_template(
        Path(prep.plan_template_path or ""),
        [
            IngestionPlanEntry(
                title_ref="comms/emails",
                heading_path=["Inline"],
                content_md="**Inline Shot**\n\nEmail screenshot.\n\n![Inline](asset://img-1)",
                source_ref="primary",
            ),
            IngestionPlanEntry(
                title_ref="comms/emails",
                heading_path=["Attachments"],
                content_md="**PDF Diagram**\n\nSpec diagram.\n\n![Diagram](asset://att-1-img-1)",
                source_ref="att-1",
                locator="Attachment: spec.pdf / Page 1 / Figure 1",
            ),
        ],
    )
    res = commit_plan(
        api_client,
        plan=plan,
        yes=True,
        quiet=True,
        cleanup_dir=Path(prep.staging_dir or ""),
        client_config=client_cfg,
    )
    assert res is not None
    primary_detail = api_client.get_source(res.primary_source_uuid)
    assert len(primary_detail.children) == 3
    inline_rec_md = res.created_records[0].content_md
    pdf_fig_rec_md = res.created_records[1].content_md
    assert "asset://" not in inline_rec_md and "/sources/" in inline_rec_md and "/raw)" in inline_rec_md
    assert "asset://" not in pdf_fig_rec_md and "/sources/" in pdf_fig_rec_md and "/raw)" in pdf_fig_rec_md

    # Email inline image, attached PDF, and PDF child figure must not be flagged as orphan_source
    uploaded_ids = {res.primary_source_uuid, *(c.uuid for c in primary_detail.children)}
    orphan_rep = api_client.lint_kb(checks=["orphan_source"])
    assert all(iss.source_uuid not in uploaded_ids for iss in orphan_rep.issues)
    api_client.close()


def test_ask_and_get_source_media_mcp(tmp_path: Path, monkeypatch) -> None:
    """Verify makulore-ask retrieves image URLs and `get_source_media` fetches/downscales KB images."""
    from PIL import Image

    from makulore.client import mcp_server as mcp_mod
    from makulore.client.ingest import build_plan_from_template, commit_plan, prepare_ingestion
    from makulore.config import ClientConfig
    from makulore.models import IngestionPlanEntry

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        auth_mode="token",
        admin_user="admin",
        admin_password="pw",
        admin_token="mk_ask_media",
    )
    app = create_app(cfg)
    tc = TestClient(app)
    hdr = {"Authorization": "Bearer mk_ask_media"}
    tc.put("/api/v1/folders", headers=hdr, json={"path": "eng", "description": "Engineering"})
    tc.post("/api/v1/titles", headers=hdr, json={"folder_path": "eng", "name": "Diagrams"})
    tc.close()

    def _ask_sync_client():
        return MakuloreClient(
            "http://testserver",
            token="mk_ask_media",
            transport=_TestClientTransport(app),
        )

    monkeypatch.setattr(mcp_mod, "get_client", _ask_sync_client)
    api_client = _ask_sync_client()
    client_cfg = ClientConfig(
        server_url="http://testserver",
        token="mk_ask_media",
        user_name="admin",
        decision_provider="none",
        temp_dir=str(tmp_path / "prep_ask_media"),
    )

    big_png = tmp_path / "topology.png"
    Image.new("RGB", (2000, 1000), color=(35, 115, 205)).save(big_png, format="PNG")
    prep = prepare_ingestion(
        api_client, str(big_png), client_config=client_cfg, use_decision_model=False
    )
    plan = build_plan_from_template(
        Path(prep.plan_template_path or ""),
        [
            IngestionPlanEntry(
                title_ref="eng/diagrams",
                heading_path=["Topology"],
                content_md="**Topology Diagram**\n\nIngress flows to API pods.\n\n![Topology Diagram](asset://primary)",
            )
        ],
    )
    res = commit_plan(
        api_client,
        plan=plan,
        yes=True,
        quiet=True,
        cleanup_dir=Path(prep.staging_dir or ""),
        client_config=client_cfg,
    )
    assert res is not None
    img_uuid = res.primary_source_uuid

    note_md = tmp_path / "note.md"
    note_md.write_text("# Note\n\nPlain text note.", encoding="utf-8")
    md_src = api_client.upload_source(note_md, title="Plain Note")

    # 1. ask_prepare -> ask_retrieve returns record containing `/sources/<img_uuid>/raw` and `server_url`
    ask_prep = mcp_mod.ask_prepare("What does the topology diagram show?", use_decision_model=False)
    assert ask_prep["server_url"] == "http://testserver"
    hid = ask_prep["titles"][0]["headings"][0]["id"]
    ask_ret = mcp_mod.ask_retrieve(ask_prep["ask_id"], heading_ids=[hid])
    assert ask_ret["server_url"] == "http://testserver"
    rec_md = ask_ret["records"][0]["content_md"]
    assert f"![Topology Diagram](/sources/{img_uuid}/raw)" in rec_md

    # 2. get_source_media fetches stored KB image, deduplicates input IDs, and downscales >1600px to 1600x800
    media = mcp_mod.get_source_media([img_uuid, img_uuid])
    assert len(media) == 2
    assert f"source_uuid={img_uuid}" in media[0].text
    assert f"url=http://testserver/sources/{img_uuid}/raw" in media[0].text
    assert "size=1600x800" in media[0].text
    assert media[1].type == "image" and media[1].mime_type == "image/png"

    # 3. Error guards: empty list, >5 UUIDs, non-image source, and fetch byte limit
    with pytest.raises(mcp_mod.ToolError, match="at least one"):
        mcp_mod.get_source_media([])
    with pytest.raises(mcp_mod.ToolError, match="at most 5"):
        mcp_mod.get_source_media([f"00000000-0000-0000-0000-00000000000{i}" for i in range(6)])
    with pytest.raises(mcp_mod.ToolError, match="not an image"):
        mcp_mod.get_source_media([md_src.uuid])
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        api_client.fetch_source_bytes(img_uuid, max_bytes=10)
    api_client.close()


def test_custom_ca_cert_config_client_and_mcp_rotation(tmp_path: Path, monkeypatch) -> None:
    """Verify `--ca-cert`, `MAKULORE_CA_CERT`, SSLContext wiring, MCP rotation, and invalid cert rejection."""
    import os
    import shutil
    import ssl
    import time

    import certifi

    from makulore.client import mcp_server as mcp_mod
    from makulore.config import ClientConfig

    cfg_path = tmp_path / "client_config.toml"
    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(cfg_path))
    for var in ("MAKULORE_SERVER_URL", "MAKULORE_TOKEN", "MAKULORE_USER", "MAKULORE_CA_CERT"):
        monkeypatch.delenv(var, raising=False)

    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    ca_file = certs_dir / "caddy-root.crt"
    shutil.copyfile(certifi.where(), ca_file)

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    try:
        # 1. Relative `--ca-cert` is validated and persisted as an absolute path
        res_set = runner.invoke(
            cli_mod.app,
            ["config", "set", "--server", "https://10.0.0.5", "--ca-cert", r".\certs\caddy-root.crt"],
        )
        assert res_set.exit_code == 0, res_set.output

        loaded = ClientConfig.load()
        assert loaded.server_url == "https://10.0.0.5"
        assert loaded.ca_cert == str(ca_file.resolve())
        assert loaded.resolved_ca_cert() == ca_file.resolve()

        res_show = runner.invoke(cli_mod.app, ["config", "show"])
        assert res_show.exit_code == 0, res_show.output
        assert str(ca_file.resolve()) in json.loads(res_show.output)["ca_cert"]

        # 2. MakuloreClient.from_config wires an SSLContext trusting the CA file
        with MakuloreClient.from_config(loaded) as client:
            assert client.ca_cert == str(ca_file.resolve())
            pool_ctx = client._client._transport._pool._ssl_context
            assert isinstance(pool_ctx, ssl.SSLContext)
            assert pool_ctx.cert_store_stats()["x509_ca"] >= 1

        # 3. MCP shared client rotates when CA cert path or cert file mtime changes
        mcp_mod._close_shared_client()
        client_one = mcp_mod.get_client()
        assert client_one.ca_cert == str(ca_file.resolve())
        assert mcp_mod.get_client() is client_one

        ca_file2 = certs_dir / "caddy-root-v2.crt"
        shutil.copyfile(certifi.where(), ca_file2)
        monkeypatch.setenv("MAKULORE_CA_CERT", str(ca_file2))
        assert ClientConfig.load().resolved_ca_cert() == ca_file2.resolve()
        client_two = mcp_mod.get_client()
        assert client_two is not client_one
        assert client_two.ca_cert == str(ca_file2.resolve())

        # Touch/rewrite ca_file2 with a newer mtime -> rotates in place too
        cur_mtime = ca_file2.stat().st_mtime_ns
        time.sleep(0.01)
        ca_file2.write_bytes(ca_file2.read_bytes())
        if ca_file2.stat().st_mtime_ns == cur_mtime:
            os.utime(ca_file2, ns=(cur_mtime, cur_mtime + 1_000_000))
        client_three = mcp_mod.get_client()
        assert client_three is not client_two

        # 4. Reset `--ca-cert ""` clears config.toml
        monkeypatch.delenv("MAKULORE_CA_CERT", raising=False)
        res_clear = runner.invoke(cli_mod.app, ["config", "set", "--ca-cert", ""])
        assert res_clear.exit_code == 0, res_clear.output
        assert ClientConfig.load().ca_cert == ""
        with MakuloreClient.from_config() as reset_client:
            assert reset_client.ca_cert == ""

        # 5. Missing and corrupt non-PEM CA files are rejected cleanly without clobbering config
        res_valid = runner.invoke(
            cli_mod.app,
            ["config", "set", "--ca-cert", str(ca_file)],
        )
        assert res_valid.exit_code == 0

        res_missing = runner.invoke(
            cli_mod.app,
            ["config", "set", "--ca-cert", str(certs_dir / "missing.crt")],
        )
        assert res_missing.exit_code == 1
        assert "not found" in res_missing.output.lower()
        assert ClientConfig.load().ca_cert == str(ca_file.resolve())

        bad_pem = certs_dir / "bad.crt"
        bad_pem.write_text("not a pem certificate", encoding="utf-8")
        res_bad = runner.invoke(cli_mod.app, ["config", "set", "--ca-cert", str(bad_pem)])
        assert res_bad.exit_code == 1
        assert ClientConfig.load().ca_cert == str(ca_file.resolve())

        with pytest.raises(ValueError, match="not found"):
            MakuloreClient("https://10.0.0.5", ca_cert=certs_dir / "missing.crt")
        with pytest.raises(ValueError, match="Invalid CA certificate"):
            MakuloreClient("https://10.0.0.5", ca_cert=bad_pem)
    finally:
        mcp_mod._close_shared_client()
