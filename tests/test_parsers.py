"""Tests for all document, email, and web/JIRA/Confluence parsers."""

from __future__ import annotations

import json
import types
from email.message import EmailMessage
from pathlib import Path

import httpx
import openpyxl
from docx import Document
from fpdf import FPDF
from pptx import Presentation

from makulore.config import ClientConfig
from makulore.parsers import parse_local_file
from makulore.parsers.web import fetch_web_url, parse_stdin_url


def test_parse_txt_md_json(tmp_path: Path) -> None:
    txt_p = tmp_path / "notes.txt"
    txt_p.write_text("Hello team\nLine 2", encoding="utf-8")
    doc_txt = parse_local_file(txt_p)
    assert doc_txt.title == "notes"
    assert "Hello team" in doc_txt.parsed_markdown

    md_p = tmp_path / "arch.md"
    md_p.write_text("# Core Engine\n\nDetails here.", encoding="utf-8")
    doc_md = parse_local_file(md_p)
    assert doc_md.title == "Core Engine"

    json_p = tmp_path / "cfg.json"
    json_p.write_text(json.dumps({"port": 8080, "tls": True}), encoding="utf-8")
    doc_json = parse_local_file(json_p)
    assert '"port": 8080' in doc_json.parsed_markdown
    assert doc_json.metadata["top_level_keys"] == ["port", "tls"]


def test_parse_pdf_docx_xlsx_pptx(tmp_path: Path) -> None:
    # PDF
    pdf_p = tmp_path / "sample.pdf"
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(200, 10, text="Quarterly SLA is 99.95 percent.")
    pdf.output(str(pdf_p))
    doc_pdf = parse_local_file(pdf_p)
    assert "## Page 1" in doc_pdf.parsed_markdown
    assert "99.95" in doc_pdf.parsed_markdown

    # DOCX
    docx_p = tmp_path / "spec.docx"
    d = Document()
    d.add_heading("Service Spec", level=1)
    d.add_paragraph("Uses gRPC over TLS.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Env"
    tbl.cell(0, 1).text = "URL"
    tbl.cell(1, 0).text = "prod"
    tbl.cell(1, 1).text = "https://api.example.com"
    d.save(str(docx_p))
    doc_docx = parse_local_file(docx_p)
    assert doc_docx.title == "Service Spec"
    assert "| Env | URL |" in doc_docx.parsed_markdown
    assert "https://api.example.com" in doc_docx.parsed_markdown

    # XLSX
    xlsx_p = tmp_path / "limits.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Quotas"
    ws.append(["Tier", "RPM"])
    ws.append(["Enterprise", 10000])
    wb.save(str(xlsx_p))
    doc_xlsx = parse_local_file(xlsx_p)
    assert "## Sheet: Quotas" in doc_xlsx.parsed_markdown
    assert "| Enterprise | 10000 |" in doc_xlsx.parsed_markdown

    # PPTX
    pptx_p = tmp_path / "deck.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Q4 Roadmap"
    slide.placeholders[1].text = "Launch v2 gateway"
    slide.notes_slide.notes_text_frame.text = "Target date is Dec 15."
    prs.save(str(pptx_p))
    doc_pptx = parse_local_file(pptx_p)
    assert doc_pptx.title == "Q4 Roadmap"
    assert "Launch v2 gateway" in doc_pptx.parsed_markdown
    assert "Target date is Dec 15." in doc_pptx.parsed_markdown


def test_parse_eml_with_attachment_and_mocked_msg(tmp_path: Path, monkeypatch) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Deploy Freeze"
    msg["From"] = "lead@example.com"
    msg["To"] = "eng@example.com"
    msg["Message-ID"] = "<Freeze-123@example.com>"
    msg.set_content("Freeze starts Friday at 18:00 UTC.")
    msg.add_attachment(
        b'{"freeze_window": "Fri 18:00 UTC"}',
        maintype="application",
        subtype="json",
        filename="window.json",
    )
    eml_p = tmp_path / "freeze.eml"
    eml_p.write_bytes(msg.as_bytes())

    doc_eml = parse_local_file(eml_p, staging_dir=tmp_path / "stage", extract_attachments=True)
    assert doc_eml.title == "Deploy Freeze"
    assert doc_eml.canonical_url == "mid:freeze-123@example.com"
    assert "Freeze starts Friday" in doc_eml.parsed_markdown
    assert len(doc_eml.attachments) == 1
    assert doc_eml.attachments[0].original_filename == "window.json"
    assert '"freeze_window": "Fri 18:00 UTC"' in doc_eml.attachments[0].parsed_markdown

    # Mock extract_msg for .msg parsing sharing identical Message-ID
    class FakeAtt:
        longFilename = "notes.txt"
        shortFilename = "notes.txt"
        data = b"Attached note body"

    class FakeMsg:
        subject = "Outlook Mail"
        sender = "alice@example.com"
        to = "team@example.com"
        cc = ""
        date = "2026-12-01"
        messageId = "<FREEZE-123@example.com>"
        body = "Please review attached notes."
        htmlBody = None
        attachments = [FakeAtt()]

        def close(self) -> None:
            pass

    fake_module = types.SimpleNamespace(openMsg=lambda p: FakeMsg())
    import sys

    monkeypatch.setitem(sys.modules, "extract_msg", fake_module)
    msg_p = tmp_path / "sample.msg"
    msg_p.write_bytes(b"fake-ole-msg")

    doc_msg = parse_local_file(msg_p, staging_dir=tmp_path / "stage_msg")
    assert doc_msg.title == "Outlook Mail"
    assert doc_msg.canonical_url == doc_eml.canonical_url == "mid:freeze-123@example.com"
    assert "Please review attached notes." in doc_msg.parsed_markdown
    assert len(doc_msg.attachments) == 1
    assert "Attached note body" in doc_msg.attachments[0].parsed_markdown

    # Missing Message-ID falls back deterministically to email-sha256:
    FakeMsg.messageId = ""
    doc_draft = parse_local_file(msg_p, staging_dir=tmp_path / "stage_draft")
    assert doc_draft.canonical_url is not None
    assert doc_draft.canonical_url.startswith("email-sha256:")


def test_outlook_com_export_wrapper(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from makulore.parsers import outlook_com

    monkeypatch.setattr(outlook_com.os, "name", "nt")
    stage = tmp_path / "outlook_stage"

    def fake_run(cmd, env=None, **_kwargs):
        assert env and "MAKULORE_OUT_DIR" in env
        out = Path(env["MAKULORE_OUT_DIR"]) / "Current Mail.msg"
        out.write_bytes(b"ole-msg-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{out}\n", stderr="")

    monkeypatch.setattr(outlook_com.subprocess, "run", fake_run)
    exported = outlook_com.export_current_outlook_email(stage)
    assert exported.is_file()
    assert exported.name == "Current Mail.msg"

    def fake_fail(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Classic Outlook not running")

    monkeypatch.setattr(outlook_com.subprocess, "run", fake_fail)
    import pytest

    with pytest.raises(RuntimeError, match="Classic Outlook not running"):
        outlook_com.export_current_outlook_email(stage)


def test_clipboard_cf_html_and_build_text_document(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from makulore.parsers import clipboard

    cf_html = (
        "Version:0.9\r\n"
        "StartHTML:00000097\r\n"
        "EndHTML:00000310\r\n"
        "<html><body><!--StartFragment-->"
        "<div><strong>Alice Chen</strong> <span>10:15 AM</span>"
        "<p>Set <code>REDIS_TTL=300</code> on prod-cache.</p></div>"
        "<!--EndFragment--></body></html>"
    )
    frag = clipboard.extract_cf_html_fragment(cf_html)
    assert frag.startswith("<div><strong>Alice Chen</strong>")
    assert "Version:0.9" not in frag

    doc1 = clipboard.build_text_document(
        "Alice Chen 10:15 AM Set REDIS_TTL=300 on prod-cache.",
        staging_dir=tmp_path / "clip1",
        html_content=cf_html,
        title="Teams Cache Notes",
    )
    assert doc1.source_type == "file"
    assert doc1.title == "Teams Cache Notes"
    assert "**Alice Chen**" in doc1.parsed_markdown
    assert "`REDIS_TTL=300`" in doc1.parsed_markdown
    assert doc1.sha256

    # Identical clipboard content produces identical SHA-256
    doc2 = clipboard.build_text_document(
        "Alice Chen 10:15 AM Set REDIS_TTL=300 on prod-cache.",
        staging_dir=tmp_path / "clip2",
        html_content=cf_html,
        title="Teams Cache Notes",
    )
    assert doc2.sha256 == doc1.sha256

    # With a Teams message link URL, produces a canonical URL source
    doc_url = clipboard.build_text_document(
        "Deploy window is 18:00 UTC.",
        staging_dir=tmp_path / "clip3",
        url="https://teams.microsoft.com/l/message/19:abc/12345",
    )
    assert doc_url.source_type == "url"
    assert doc_url.canonical_url == "https://teams.microsoft.com/l/message/19:abc/12345"

    # Windows read_clipboard wrapper parses JSON payload cleanly
    monkeypatch.setattr(clipboard.os, "name", "nt")
    monkeypatch.setattr(
        clipboard.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"html": cf_html, "text": "plain fallback"}) + "\n",
            stderr="",
        ),
    )
    html_out, text_out = clipboard.read_clipboard()
    assert "Alice Chen" in html_out
    assert text_out == "plain fallback"


def test_web_jira_confluence_and_stdin_parsers(tmp_path: Path, monkeypatch) -> None:
    seen_auth_headers: list[tuple[str, str | None]] = []

    def fake_get(url: str, **kwargs):
        seen_auth_headers.append((url, (kwargs.get("headers") or {}).get("Authorization")))
        req = httpx.Request("GET", url)
        if "/rest/api/3/issue/PLAT-42" in url:
            return httpx.Response(
                200,
                request=req,
                json={
                    "fields": {
                        "summary": "Upgrade Postgres to 17",
                        "status": {"name": "In Progress"},
                        "issuetype": {"name": "Task"},
                        "labels": ["database"],
                        "description": {
                            "type": "doc",
                            "content": [
                                {"type": "paragraph", "content": [{"type": "text", "text": "Use logical replication."}]}
                            ],
                        },
                        "comment": {"comments": []},
                    }
                },
            )
        if "/wiki/rest/api/content/9988" in url:
            return httpx.Response(
                200,
                request=req,
                json={
                    "title": "Cache Architecture",
                    "space": {"key": "ENG"},
                    "version": {"number": 4},
                    "body": {"storage": {"value": "<h2>Redis</h2><p>TTL is 300s.</p>"}},
                },
            )
        return httpx.Response(
            200,
            request=req,
            headers={"content-type": "text/html"},
            text="<html><head><title>API Docs</title></head><body><main><h1>Endpoints</h1><p>GET /health</p></main></body></html>",
        )

    from contextlib import contextmanager

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs):
        yield fake_get(url, **kwargs)

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "stream", fake_stream)
    for var in ("JIRA_EMAIL", "JIRA_API_TOKEN", "CONFLUENCE_EMAIL", "CONFLUENCE_API_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MAKULORE_CONFIG_PATH", str(tmp_path / "nonexistent_config.toml"))
    monkeypatch.setenv("JIRA_URL", "https://jira.example.com")
    monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "jpat")
    monkeypatch.setenv("CONFLUENCE_URL", "https://wiki.example.com")
    monkeypatch.setenv("CONFLUENCE_PERSONAL_TOKEN", "cpat")
    cfg = ClientConfig.load()
    assert cfg.jira_personal_token == "jpat"
    assert cfg.confluence_personal_token == "cpat"

    jira_doc = fetch_web_url("https://jira.example.com/browse/PLAT-42", cfg)
    assert jira_doc.title == "PLAT-42: Upgrade Postgres to 17"
    assert "Use logical replication." in jira_doc.parsed_markdown
    assert any("jira.example.com" in u and auth == "Bearer jpat" for u, auth in seen_auth_headers)

    conf_doc = fetch_web_url("https://wiki.example.com/wiki/spaces/ENG/pages/9988/Cache", cfg)
    assert conf_doc.title == "Cache Architecture"
    assert "TTL is 300s." in conf_doc.parsed_markdown
    assert any("wiki.example.com" in u and auth == "Bearer cpat" for u, auth in seen_auth_headers)

    # Untrusted JIRA/Confluence lookalike host must NOT receive Atlassian credentials
    seen_auth_headers.clear()
    fetch_web_url("https://evil.example.net/browse/PLAT-42", cfg)
    assert seen_auth_headers and all(auth is None for _, auth in seen_auth_headers)

    # Invalid Confluence pageId & non-HTTP scheme are rejected
    import pytest

    with pytest.raises(ValueError):
        fetch_web_url("https://wiki.example.com/?pageId=123/../admin", cfg)
    with pytest.raises(ValueError):
        parse_stdin_url("javascript:alert(1)", "xss")

    web_doc = fetch_web_url("https://docs.example.com/api", cfg)
    assert web_doc.title == "API Docs"
    assert "GET /health" in web_doc.parsed_markdown

    stdin_doc = parse_stdin_url("https://internal.example.com/sso-page", "<h1>SSO Page</h1>\n\nSecret info")
    assert stdin_doc.title == "SSO Page"
    assert "Secret info" in stdin_doc.parsed_markdown


def test_pptx_groupshape_and_jira_adf_heading_extraction(tmp_path: Path) -> None:
    """PPTX GroupShapes are extracted recursively and JIRA ADF multi-node headings render cleanly."""
    from pptx import Presentation
    from pptx.util import Inches

    from makulore.parsers.office import parse_pptx_file
    from makulore.parsers.web import _adf_to_text

    pptx_path = tmp_path / "grouped.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    if slide.shapes.title:
        slide.shapes.title.text = "Grouped Overview"
    group = slide.shapes.add_group_shape()
    tb = group.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    tb.text_frame.text = "Grouped Service Details"
    prs.save(str(pptx_path))

    title, _, md = parse_pptx_file(pptx_path)
    assert title == "Grouped Overview"
    assert "Grouped Service Details" in md

    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "heading",
                "attrs": {"level": 3},
                "content": [
                    {"type": "text", "text": "Rollout "},
                    {"type": "text", "text": "Checklist"},
                ],
            },
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Verify canary metrics."}],
            },
        ],
    }
    rendered = _adf_to_text(adf)
    assert "### Rollout Checklist" in rendered
    assert "Verify canary metrics." in rendered


def test_audit_batch_parser_fixes(tmp_path: Path, monkeypatch) -> None:
    """Verify Windows reserved filenames, EML rfc822, XLSX chartsheet/blank rows, and web streaming/context paths."""
    from contextlib import contextmanager

    import pytest
    from openpyxl.chart import BarChart

    from makulore.parsers._utils import sanitize_filename

    # 1. Multi-dot Windows reserved filename
    assert sanitize_filename("CON.tar.gz").startswith("file_")

    # 2. EML with message/rfc822 attachment preserves attachment without merging body
    outer = EmailMessage()
    outer["Subject"] = "Outer Email"
    outer["From"] = "alice@example.com"
    outer["To"] = "bob@example.com"
    outer["Message-ID"] = "<outer@example.com>"
    outer.set_content("Outer body only.")
    inner = EmailMessage()
    inner["Subject"] = "Attached Message"
    inner["From"] = "carol@example.com"
    inner.set_content("Secret inner email body.")
    outer.add_attachment(inner)
    eml_path = tmp_path / "nested.eml"
    eml_path.write_bytes(outer.as_bytes())
    eml_doc = parse_local_file(eml_path, staging_dir=tmp_path / "eml_stage")
    assert "Secret inner email body." not in eml_doc.parsed_markdown
    assert len(eml_doc.attachments) == 1
    assert eml_doc.attachments[0].original_filename.endswith(".eml")

    # 3. XLSX skips chartsheets and counts non-empty rows toward limit
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    for _ in range(5):
        ws.append([])
    ws.append(["Key", "Val"])
    ws.append(["timeout", 30])
    cs = wb.create_chartsheet("SummaryChart")
    cs.add_chart(BarChart())
    xlsx_path = tmp_path / "charts.xlsx"
    wb.save(str(xlsx_path))
    xlsx_doc = parse_local_file(xlsx_path)
    assert "Chart sheet skipped" in xlsx_doc.parsed_markdown
    assert "timeout" in xlsx_doc.parsed_markdown

    # 4. Self-hosted JIRA/Confluence context path & non-object JSON + web byte cap
    seen_urls: list[str] = []

    def fake_get(url: str, **kwargs):
        seen_urls.append(url)
        req = httpx.Request("GET", url)
        if "/jira/rest/api/3/issue/OPS-7" in url:
            return httpx.Response(200, request=req, json={"fields": {"summary": "Subpath", "status": {"name": "Open"}, "issuetype": {"name": "Bug"}, "description": "ok", "comment": {"comments": []}}})
        if "/docs/rest/api/content/55" in url:
            return httpx.Response(200, request=req, json={"title": "Subpath Conf", "space": {"key": "OPS"}, "version": {"number": 1}, "body": {"storage": {"value": "<p>Subpath works</p>"}}})
        return httpx.Response(404, request=req)

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs):
        req = httpx.Request(method, url)
        if url == "https://example.com/huge":
            yield httpx.Response(200, request=req, headers={"content-type": "text/plain", "content-length": str(20 * 1024 * 1024)}, content=b"x")
        elif url == "https://example.com/bin":
            yield httpx.Response(200, request=req, headers={"content-type": "application/octet-stream"}, content=b"\x00\x01")
        elif "/rest/api/" in url:
            yield fake_get(url, **kwargs)
        else:
            yield httpx.Response(200, request=req, headers={"content-type": "text/plain"}, content=b"ok")

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "stream", fake_stream)
    cfg = ClientConfig(server_url="http://127.0.0.1:8000")
    assert "OPS-7: Subpath" == fetch_web_url("https://intra.example.com/jira/browse/OPS-7", cfg).title
    assert any("/jira/rest/api/3/issue/OPS-7" in u for u in seen_urls)
    assert "Subpath Conf" == fetch_web_url("https://intra.example.com/docs/spaces/OPS/pages/55", cfg).title
    assert any("/docs/rest/api/content/55" in u for u in seen_urls)

    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        fetch_web_url("https://example.com/huge", cfg)
    with pytest.raises(ValueError, match="Unsupported non-text"):
        fetch_web_url("https://example.com/bin", cfg)
    with pytest.raises(ValueError, match="empty"):
        parse_stdin_url("https://example.com/empty", "   ")


def test_parser_security_ssrf_redirects_zip_bomb_corrupt_and_html(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify SSRF/redirect/userinfo blocks, OOXML zip-bomb & corrupt file wrapping, and HTML sanitization."""
    import zipfile
    from contextlib import contextmanager

    import pytest

    from makulore.parsers import parse_local_file
    from makulore.parsers._utils import html_to_markdown
    from makulore.parsers.office import MAX_OOXML_ENTRIES
    from makulore.parsers.web import _origin_matches, fetch_generic_url

    # 1. SSRF and embedded userinfo rejection
    with pytest.raises(ValueError, match="Blocked unsafe"):
        fetch_generic_url("http://127.0.0.1:8000/secret")
    with pytest.raises(ValueError, match="Blocked unsafe"):
        fetch_generic_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError, match="Credentials"):
        fetch_generic_url("https://user:pass@example.com/doc")

    assert _origin_matches("https://jira.example.com:443", "https://jira.example.com") is True
    assert _origin_matches("https://jira.example.com:8443", "https://jira.example.com") is False

    # 2. Redirect target SSRF block
    @contextmanager
    def redirect_stream(method: str, url: str, **kwargs):
        req = httpx.Request(method, url)
        if url == "https://example.com/redir":
            yield httpx.Response(
                302,
                request=req,
                headers={"location": "http://169.254.169.254/latest/meta-data/"},
            )
        else:
            yield httpx.Response(200, request=req, text="should not reach")

    monkeypatch.setattr(httpx, "stream", redirect_stream)
    with pytest.raises(ValueError, match="Blocked unsafe"):
        fetch_generic_url("https://example.com/redir")

    # 3. Corrupt DOCX and PDF raise ValueError (not raw BadZipFile / PdfReadError)
    bad_docx = tmp_path / "corrupt.docx"
    bad_docx.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="Invalid OOXML archive"):
        parse_local_file(bad_docx)

    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"not a pdf")
    with pytest.raises(ValueError, match="Failed to parse"):
        parse_local_file(bad_pdf)

    # 4. OOXML entry-count zip bomb rejected
    bomb_xlsx = tmp_path / "many.xlsx"
    with zipfile.ZipFile(bomb_xlsx, "w") as zf:
        for idx in range(MAX_OOXML_ENTRIES + 2):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", "<x/>")
    with pytest.raises(ValueError, match="entries"):
        parse_local_file(bomb_xlsx)

    # 5. html_to_markdown strips data: URIs and keeps multi-<article> pages intact
    sample_html = (
        "<html><body>"
        '<img src="data:image/png;base64,AAAA"/>'
        "<article><h2>One</h2><p>First card.</p></article>"
        "<article><h2>Two</h2><p>Second card.</p></article>"
        "</body></html>"
    )
    _, md_out = html_to_markdown(sample_html, prefer_main=True)
    assert "data:image" not in md_out
    assert "First card." in md_out
    assert "Second card." in md_out


def test_parse_standalone_image_clipboard_and_embedded_figures(tmp_path: Path, monkeypatch) -> None:
    """Verify standalone image parsing, clipboard screenshot capture, and PDF/DOCX/PPTX figure extraction."""
    import io

    import pytest
    from PIL import Image, ImageGrab
    from pptx.util import Inches

    from makulore.parsers.clipboard import read_clipboard_image

    def _make_png(path: Path, w: int, h: int, color: tuple[int, int, int]) -> Path:
        img = Image.new("RGB", (w, h), color=color)
        img.save(path, format="PNG")
        return path

    # 1. Standalone image with oversized preview downscale & escaped bracket alt text
    big_png = _make_png(tmp_path / "arch_[v2].png", 2600, 1200, (12, 85, 160))
    staging = tmp_path / "staging_raw"
    raw_doc = parse_local_file(big_png, staging_dir=staging)
    assert raw_doc.mime_type == "image/png"
    assert raw_doc.metadata["media_type"] == "image"
    assert raw_doc.metadata["width"] == 2600
    assert raw_doc.metadata["height"] == 1200
    assert r"![arch_\[v2\]](asset://primary)" in raw_doc.parsed_markdown
    preview_p = Path(raw_doc.metadata["inspect_path"])
    assert preview_p.exists() and preview_p != big_png.resolve()
    with Image.open(preview_p) as pv:
        assert max(pv.size) <= 2048

    # Reject disguised non-image and unsupported SVG
    fake_png = tmp_path / "fake.png"
    fake_png.write_bytes(b"not a real png payload")
    with pytest.raises(ValueError, match="Invalid or unsafe image"):
        parse_local_file(fake_png)

    svg_file = tmp_path / "vector.svg"
    svg_file.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported file extension"):
        parse_local_file(svg_file)

    # 2. Clipboard image capture
    clip_img = Image.new("RGB", (240, 180), color=(90, 40, 200))
    monkeypatch.setattr(ImageGrab, "grabclipboard", lambda: clip_img)
    clip_dest = read_clipboard_image(tmp_path / "clip_stage")
    assert clip_dest is not None and clip_dest.exists() and clip_dest.name == "clipboard-image.png"

    # 3. Embedded PPTX figure extraction (skips <150px icon, dedups repeated logo, stages unique chart)
    tiny_icon = _make_png(tmp_path / "tiny.png", 64, 64, (200, 200, 200))
    logo_img = _make_png(tmp_path / "logo.png", 220, 180, (10, 140, 80))
    chart_img = _make_png(tmp_path / "chart.png", 320, 200, (220, 90, 30))

    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[5])
    s1.shapes.title.text = "Overview"
    s1.shapes.add_picture(str(tiny_icon), Inches(1), Inches(1), width=Inches(1))
    s1.shapes.add_picture(str(logo_img), Inches(1), Inches(2), width=Inches(2))
    s1.shapes.add_picture(str(chart_img), Inches(4), Inches(2), width=Inches(2))
    s2 = prs.slides.add_slide(prs.slide_layouts[5])
    s2.shapes.title.text = "Followup"
    s2.shapes.add_picture(str(logo_img), Inches(1), Inches(2), width=Inches(2))
    pptx_p = tmp_path / "deck.pptx"
    prs.save(str(pptx_p))

    pptx_doc = parse_local_file(pptx_p, staging_dir=tmp_path / "stage_pptx")
    assert pptx_doc.metadata["extracted_image_count"] == 2
    assert len(pptx_doc.attachments) == 2
    assert "![Slide 1 Image 1](asset://img-1)" in pptx_doc.parsed_markdown
    assert "![Slide 1 Image 2](asset://img-2)" in pptx_doc.parsed_markdown
    assert pptx_doc.parsed_markdown.count("asset://img-") == 2

    # 4. Embedded DOCX figure extraction (including image-only paragraph)
    doc = Document()
    doc.add_heading("System Design", level=1)
    img_para = doc.add_paragraph()
    img_para.add_run().add_picture(str(chart_img))
    docx_p = tmp_path / "design.docx"
    doc.save(str(docx_p))

    docx_doc = parse_local_file(docx_p, staging_dir=tmp_path / "stage_docx")
    assert len(docx_doc.attachments) == 1
    assert "![Figure 1](asset://img-1)" in docx_doc.parsed_markdown
    assert Path(docx_doc.attachments[0].local_path).is_file()

    # 5. Embedded PDF figure extraction
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(text="Network Topology")
    buf = io.BytesIO()
    Image.new("RGB", (240, 180), color=(40, 120, 210)).save(buf, format="PNG")
    buf.seek(0)
    pdf.image(buf, x=15, y=30, w=60)
    pdf_p = tmp_path / "topo.pdf"
    pdf.output(str(pdf_p))

    pdf_doc = parse_local_file(pdf_p, staging_dir=tmp_path / "stage_pdf")
    assert len(pdf_doc.attachments) == 1
    assert "![Page 1 Figure 1](asset://img-1)" in pdf_doc.parsed_markdown
    assert pdf_doc.attachments[0].metadata["locator"] == "Page 1 / Figure 1"
