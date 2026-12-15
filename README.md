# Makulore

**Makulore** is a shared engineering knowledge base designed for coding-agent-driven ingestion and browser-based team browsing.

## Key Capabilities

- **Thin Server + SQLite Single Source of Truth**: FastAPI + SQLite (`WAL` + `FTS5`) stores Sources, Folders, Titles, nested Headings, UUID-tracked Records, and a per-Title/per-Record Curation History diff audit log, with role-based access control (`reader`, `author`, `admin`).
- **One-Way Markdown Folder Tree & Archiving**: Every active Title maps to `<data_dir>/kb/<folder_path>/<slug>.md` and is regenerated automatically from SQLite on every mutation, then rendered as HTML in the Web UI with clickable Source links and drag-and-drop TOC heading organization. Titles can also be archived (hiding them from sidebar/search/ingestion and removing `.md` files) and restored losslessly.
- **Multi-Format Local, Clipboard, Outlook & Web Ingestion**: Supports `.msg`, `.eml` (with inline `cid:`/attached images and extraction of attached docs plus their embedded figures as linked child Sources), Classic Outlook COM (`outlook`), Teams/rich-HTML or screenshot clipboard (`clipboard`), raw text (`- --text`), standalone images (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif` rendered inline in Wiki pages), `.pdf`, `.docx`, `.xlsx`, `.pptx` (with deduplicated embedded figure extraction), `.txt`, `.md`, `.json`, plus JIRA, Confluence (including embedded/attached images), and generic web URLs (built-in fetchers or agent-fetched stdin mode).
- **Coding-Agent-Driven Two-Stage Ingestion, Heading-First Q&A & KB Lint**: No LLM keys required on the server (with optional client-side Stage 1 triage via `jev` or `google`). Coding agents use `makulore` CLI or `makulore mcp` + the bundled skills (`makulore-ingest` for ingestion, `makulore-ask` for traced Q&A with user feedback, and `makulore-lint` for structural & semantic KB health checks).

## Quickstart: Localhost Server

### Native Python

```bash
uv sync --extra dev
uv run makulore serve --host 127.0.0.1 --port 8000 --auth-mode trusted
```

In `token` mode (default when `--auth-mode` is omitted), first boot prints the initial `admin` username, password, and API token. Open `http://127.0.0.1:8000` in your browser.

### Local Docker

```bash
cp .env.example .env
# Optional: set MAKULORE_BIND_HOST=127.0.0.1 in .env for localhost-only
docker compose up --build -d
docker compose logs makulore   # shows generated admin credentials if left blank
```

## Quickstart: Dedicated Team Server (Docker)

1. Copy `.env.example` to `.env` and set strong `MAKULORE_ADMIN_PASSWORD`, `MAKULORE_ADMIN_TOKEN`, `MAKULORE_SECRET_KEY`, and `MAKULORE_AUTH_MODE=token` (with `MAKULORE_BIND_HOST=127.0.0.1` and `MAKULORE_TRUST_PROXY_HEADERS=true` behind Caddy/Nginx HTTPS).
2. Start the server:
   ```bash
   docker compose up --build -d
   ```

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for reverse-proxy (Caddy/Nginx), `systemd`, backup, and server environment variable details.

## Client Workstation & Coding Agent Setup

Each engineer installs `makulore` on `PATH`, points it at the localhost or team server, and installs the skills and MCP server:

1. **Install CLI onto `PATH`** (`uv tool install` works from any folder without activating `.venv`):
   ```bash
   uv tool install -e /path/to/makulore
   uv tool update-shell
   ```
2. **Configure server URL & token** (saved to `~/.makulore/config.toml`, or override via `MAKULORE_SERVER_URL`, `MAKULORE_TOKEN`, and `MAKULORE_CA_CERT` env vars):
   ```bash
   makulore config set --server https://kb.example.com --token "<your-token>"
   # Or for internal HTTPS CAs (e.g., Caddy `tls internal`):
   makulore config set --server https://10.0.0.5 --token "<your-token>" --ca-cert ./certs/caddy-root.crt
   # Or for localhost trusted mode:
   makulore config set --server http://127.0.0.1:8000 --user "<your-name>"
   ```
   **Windows browser access with an internal CA:** To avoid certificate warnings in Chrome/Edge when opening the Web UI over HTTPS with Caddy `tls internal`, install the root certificate into your Windows Current User Trusted Root store and restart the browser:
   ```powershell
   Import-Certificate -FilePath .\certs\caddy-root.crt -CertStoreLocation Cert:\CurrentUser\Root
   ```
   *(Or double-click `caddy-root.crt` -> **Install Certificate...** -> **Current User** -> **Place all certificates in the following store** -> **Trusted Root Certification Authorities**. For Firefox, either enable `security.enterprise_roots.enabled = true` in `about:config` or import `caddy-root.crt` in Settings -> Certificates -> Authorities.)*
3. **Install the coding-agent skills** (`makulore-ingest`, `makulore-ask`, and `makulore-lint`; supports Antigravity, Claude Code, GitHub Copilot, Codex, and Cursor):
   ```bash
   makulore skill install
   ```
   Useful flags: `--skill all|ingest|ask|lint`, `--agent antigravity|claude|copilot|codex|cursor|agents|all`, `--scope global|project`, `--link`, `--force`. You can inspect a bundled path anytime via `makulore skill path --skill ingest|ask|lint`.
4. **Install the MCP Server (recommended for low-latency agent Q&A)**:
   ```bash
   makulore mcp install
   ```
   Safely merges the `makulore` stdio entry (without overwriting sibling servers) into Antigravity, Copilot, Claude Code, Cursor, and Codex by default (plus VS Code via `--agent vscode`, `--scope global|project`, `--command`, `--force`, and `makulore mcp uninstall`). Bare `makulore mcp` starts the stdio server.
5. **Export as an Open Knowledge Format (OKF) bundle**:
   ```bash
   makulore export okf --output wiki-okf.zip
   ```
   Exports active pages into an OKF `0.3` Markdown + YAML frontmatter `.zip` archive (`type` set to the top folder below root, `tags` set to the folder path segments, portable relative links, and `index.md` directory maps). Supports `--folder` scoping and `--include-archived`.

## Documentation

- **Deployment, `PATH`, Env Vars & Agent Setup**: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- **Design Specification**: [docs/DESIGN.md](docs/DESIGN.md)
