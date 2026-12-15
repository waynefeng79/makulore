# Makulore Deployment & Client Configuration Guide

Makulore splits cleanly into:
1. **Makulore Server** — runs either on **localhost** (single developer) or on a **dedicated team server** (Docker or bare-metal Linux), storing SQLite + uploads + synced Markdown in one data directory.
2. **Client Workstation (`makulore` CLI + coding-agent skill/MCP)** — runs on each engineer's laptop/workstation and connects to whichever server you point it at (`http://127.0.0.1:8000` or `https://kb.your-company.internal`).

---

## 1. Server Setup: Localhost

Use localhost mode when trying Makulore solo or running a personal knowledge base.

### Option A: Native Python on Localhost

From the repository root:

```bash
uv sync --extra dev
```

* **Zero-login local mode (`trusted`)** — convenient for solo localhost use (no bearer token needed):
  ```bash
  uv run makulore serve --host 127.0.0.1 --port 8000 --data-dir ./data --auth-mode trusted
  ```
* **Token auth mode (`token`, default)** — exercises the same login & API-token flow as a team server:
  ```bash
  uv run makulore serve --host 127.0.0.1 --port 8000 --data-dir ./data --auth-mode token
  ```
  On the very first boot in `token` mode (when no users exist yet), Makulore prints the initial `admin` username, password, and API token to the console.

Open `http://127.0.0.1:8000` in your browser.

### Option B: Docker on Localhost

1. Create `.env` from `.env.example`:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to bind only to loopback and set credentials (optional — blank password/token auto-generates on first boot):
   ```dotenv
   MAKULORE_BIND_HOST=127.0.0.1
   MAKULORE_PORT=8000
   MAKULORE_AUTH_MODE=token
   MAKULORE_ADMIN_USER=admin
   MAKULORE_ADMIN_PASSWORD=dev-password
   MAKULORE_ADMIN_TOKEN=mk_local_dev_token
   ```
2. Build and start:
   ```bash
   docker compose up --build -d
   ```
3. If you left `MAKULORE_ADMIN_PASSWORD` / `MAKULORE_ADMIN_TOKEN` blank, inspect the first-boot credentials printed by the server:
   ```bash
   docker compose logs makulore
   ```
4. Stop or rebuild later:
   ```bash
   docker compose down
   docker compose up --build -d
   ```

---

## 2. Server Setup: Dedicated Team Server

Use `token` authentication (`MAKULORE_AUTH_MODE=token`) and HTTPS termination on any shared team server.

### Option A: Docker Compose on a Dedicated Server (Recommended)

1. Clone the repository on the server:
   ```bash
   git clone <your-repo-url> makulore
   cd makulore
   cp .env.example .env
   ```
2. Edit `.env` with strong secrets:
   ```dotenv
   # Use 127.0.0.1 if Nginx/Caddy sits on the same host (recommended),
   # or 0.0.0.0 if accessing port 8000 directly on a trusted LAN.
   MAKULORE_BIND_HOST=127.0.0.1
   MAKULORE_PORT=8000

   MAKULORE_AUTH_MODE=token
   MAKULORE_ALLOW_ANON_READ=false

   MAKULORE_ADMIN_USER=admin
   MAKULORE_ADMIN_PASSWORD=replace-with-strong-password
   MAKULORE_ADMIN_TOKEN=replace-with-strong-initial-token
   MAKULORE_SECRET_KEY=replace-with-random-32plus-char-secret
   # Required when terminating HTTPS in Caddy or Nginx on the same host:
   MAKULORE_TRUST_PROXY_HEADERS=true
   ```
   Generate random values on Linux/macOS with:
   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
3. Start the container:
   ```bash
   docker compose up --build -d
   docker compose logs -f makulore
   ```
4. All persistent state lives in `/data` inside the container (`makulore.sqlite3`, `uploads/`, `kb/`, `.secret_key`), backed by the `makulore_data` Docker volume (or replace `makulore_data:/data` in `docker-compose.yml` with `./data:/data` if you prefer a host bind mount).

> **Note:** `MAKULORE_ADMIN_*` environment variables only bootstrap the first `admin` user when the `users` table is empty. Afterward, manage users, passwords, and API tokens in the Web UI under `/manage/users` and `/account`.

### Reverse Proxy with HTTPS (Caddy / Nginx)

Keep `MAKULORE_BIND_HOST=127.0.0.1` so port `8000` is not directly exposed, set `MAKULORE_TRUST_PROXY_HEADERS=true` so CSRF checks and `Secure` session cookies honor `X-Forwarded-Proto`, and put Caddy or Nginx in front.

**Caddy (`Caddyfile`):**
```caddyfile
kb.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

For private IPs or internal hostnames using Caddy's built-in internal CA:
```caddyfile
10.0.0.5 {
    tls internal
    reverse_proxy 127.0.0.1:8000
}
```
Copy Caddy's root certificate (for example `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`) to each client workstation and point Makulore CLI/MCP at it:
```bash
makulore config set --server https://10.0.0.5 --token "mk_your_token" --ca-cert ./certs/caddy-root.crt
```

**Nginx:**
```nginx
server {
    listen 443 ssl;
    server_name kb.example.com;

    # Allow larger PDF / PPTX / Outlook .msg uploads
    client_max_body_size 100M;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### Option B: Bare-Metal Linux `systemd` Service (Without Docker)

```bash
python3 -m venv /opt/makulore/.venv
/opt/makulore/.venv/bin/pip install /path/to/makulore
```

Create `/etc/makulore/makulore.env`:
```dotenv
MAKULORE_DATA_DIR=/var/lib/makulore
MAKULORE_HOST=127.0.0.1
MAKULORE_PORT=8000
MAKULORE_AUTH_MODE=token
MAKULORE_ALLOW_ANON_READ=false
MAKULORE_TRUST_PROXY_HEADERS=true
MAKULORE_SECRET_KEY=replace-with-random-secret
```

Create `/etc/systemd/system/makulore.service`:
```ini
[Unit]
Description=Makulore Knowledge Base Server
After=network.target

[Service]
Type=simple
User=makulore
EnvironmentFile=/etc/makulore/makulore.env
ExecStart=/opt/makulore/.venv/bin/makulore serve
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Then enable and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now makulore
```

### Backups & Upgrades

- **Backup:** All state resides in the server data directory (`MAKULORE_DATA_DIR`, `/data` in Docker). Copy `makulore.sqlite3` (using `sqlite3 ... ".backup ..."` for hot backups) along with `uploads/` and `.secret_key`. (`kb/` is deterministically regenerated from SQLite.)
- **Upgrade (Docker):**
  ```bash
  git pull
  docker compose up --build -d
  ```

### Server Environment Variables Reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `MAKULORE_DATA_DIR` | `./data` (`/data` in Docker) | Root directory for `makulore.sqlite3`, `uploads/`, `kb/`, `.secret_key`. |
| `MAKULORE_HOST` | `127.0.0.1` (`0.0.0.0` in Docker CMD) | Bind address for `makulore serve`. |
| `MAKULORE_PORT` | `8000` | HTTP port (`makulore serve`; in Docker Compose, sets the published host port forwarding to container port `8000`). |
| `MAKULORE_BIND_HOST` | `0.0.0.0` | Docker Compose host interface (`127.0.0.1` or `0.0.0.0`). |
| `MAKULORE_AUTH_MODE` | `token` | `token` (API tokens + session cookies) or `trusted` (header-based, LAN/localhost only). |
| `MAKULORE_ALLOW_ANON_READ` | `false` | Set `true` to allow unauthenticated read-only Web UI & search access (`makulore ask` / `/api/v1/ask/*` still require a logged-in user/token). |
| `MAKULORE_ADMIN_USER` | `admin` | Initial admin username created on first boot in `token` mode. |
| `MAKULORE_ADMIN_PASSWORD` | *(random)* | Initial admin password on first boot (auto-generated if omitted). |
| `MAKULORE_ADMIN_TOKEN` | *(random)* | Initial admin API bearer token on first boot (auto-generated if omitted). |
| `MAKULORE_SECRET_KEY` | *(persisted file)* | Session cookie signing key (auto-generated into `<data_dir>/.secret_key` if omitted). |
| `MAKULORE_TRUST_PROXY_HEADERS` | `false` | Set `true` behind a TLS-terminating reverse proxy (Caddy/Nginx) to trust `X-Forwarded-Proto`/`X-Forwarded-Host` for CSRF checks and `Secure` cookies. |
| `MAKULORE_ASK_HIT_QUOTA` | `20` | Default Step 1 `makulore ask` BM25 record-hint quota (hard cap `100`). |
| `MAKULORE_ASK_RECORD_QUOTA` | `40` | Default Step 2 `makulore ask` total record cap using an elastic 85%/15% dual split between selected headings and unseen BM25/RRF hits (hard cap `500`). |
| `MAKULORE_LINT_BLOATED_HEADING` | `15` | Default heading record-count threshold for `bloated_heading` lint checks. |
| `MAKULORE_LINT_BLOATED_TITLE` | `40` | Default title record-count threshold for `bloated_title` lint checks. |
| `MAKULORE_LINT_STALE_DAYS` | `180` | Default age threshold in days for `stale_record` lint checks. |
| `MAKULORE_LINT_DUPLICATE_SIMILARITY` | `0.65` | Default token Jaccard similarity threshold for `near_duplicate_records` lint checks. |

---

## 3. Client Workstation Setup (CLI, `PATH`, Tokens, and Agents)

Each engineer who ingests documents or runs coding-agent workflows needs the `makulore` CLI installed locally—even when the Makulore server runs in Docker or on a remote dedicated server.

### Step 1: Install `makulore` onto `PATH`

Using `uv tool install` makes `makulore` available everywhere without activating a virtualenv:

```powershell
# Windows (PowerShell)
uv tool install -e <path-to-makulore>
uv tool update-shell
```

```bash
# macOS / Linux
uv tool install -e /path/to/makulore
uv tool update-shell
```

Open a new terminal, then verify:
```bash
makulore --help
```

*(To install directly from Git without cloning a dev checkout: `uv tool install git+https://<repo-url>`.)*

### Step 2: Configure Server URL & API Token

Each engineer signs into the Makulore Web UI (`/login`) -> clicks **Account** (`/account`) -> creates a personal API token and copies it (tokens are shown once). An admin can also issue a token via `makulore users token <user_id>`.

You can configure the client with **either** `~/.makulore/config.toml` **or** environment variables. Environment variables override values in `config.toml`.

#### Option A: Persistent Config File (`makulore config set`)

* **Connecting to a dedicated server (`token` mode):**
  ```bash
  makulore config set --server https://kb.example.com --token "mk_your_personal_token"
  ```
* **Connecting to localhost (`token` mode):**
  ```bash
  makulore config set --server http://127.0.0.1:8000 --token "mk_your_token"
  ```
* **Connecting to localhost (`trusted` mode):**
  ```bash
  makulore config set --server http://127.0.0.1:8000 --user "alice"
  ```

Settings are saved to `~/.makulore/config.toml` (override path with `MAKULORE_CONFIG_PATH`). Check active settings with:
```bash
makulore config show
```

#### Option B: Client Environment Variables (Overrides `config.toml`)

Useful when switching between localhost and production servers, running CI/automation, or keeping tokens out of `config.toml`:

**Windows PowerShell (current terminal session):**
```powershell
$env:MAKULORE_SERVER_URL = "https://kb.example.com"
$env:MAKULORE_TOKEN = "mk_your_personal_token"
```

**Windows PowerShell (persist for current user across new terminals & IDE sessions):**
```powershell
[Environment]::SetEnvironmentVariable("MAKULORE_SERVER_URL", "https://kb.example.com", "User")
[Environment]::SetEnvironmentVariable("MAKULORE_TOKEN", "mk_your_personal_token", "User")
```

*(Restart Antigravity / VS Code / terminal after setting persistent Windows user environment variables so coding agents inherit them.)*

**macOS / Linux (`~/.bashrc` or `~/.zshrc`):**
```bash
export MAKULORE_SERVER_URL="https://kb.example.com"
export MAKULORE_TOKEN="mk_your_personal_token"
```

#### Client Environment Variables Reference

| Variable | Overrides `config.toml` key | Purpose |
| --- | --- | --- |
| `MAKULORE_SERVER_URL` | `server_url` | Server base URL, e.g. `http://127.0.0.1:8000` or `https://kb.example.com`. |
| `MAKULORE_TOKEN` | `token` | Personal API bearer token (`token` auth mode). |
| `MAKULORE_USER` | `user_name` | Engineer username sent via `X-Makulore-User` (`trusted` auth mode). |
| `MAKULORE_CONFIG_PATH` | *(config file path)* | Custom path instead of `~/.makulore/config.toml`. |
| `MAKULORE_CA_CERT` | `ca_cert` | Path to a custom PEM CA certificate (e.g. Caddy `tls internal` `root.crt`) trusted by Makulore CLI & MCP (also configurable via `makulore config set --ca-cert <path>`). |
| `MAKULORE_TEMP_DIR` | `temp_dir` | Custom parent directory for temporary ingestion staging folders (`makulore_prep_*`) instead of the OS temp directory (also configurable via `makulore config set --temp-dir <path>`). |
| `JIRA_URL`, `CONFLUENCE_URL` | `jira_url`, `confluence_url` | Origin safety guard (e.g. `https://jira.example.com`). Makulore only attaches auth headers when the target URL has the exact same scheme + host, preventing accidental token leakage to unrelated URLs. |
| `JIRA_PERSONAL_TOKEN`, `CONFLUENCE_PERSONAL_TOKEN` | `jira_personal_token`, `confluence_personal_token` | Personal Access Token for self-hosted Jira/Confluence Data Center & Server (`Authorization: Bearer <token>`; no email needed). |
| `JIRA_EMAIL` + `JIRA_API_TOKEN`, `CONFLUENCE_EMAIL` + `CONFLUENCE_API_TOKEN` | `jira_email`/`jira_api_token`, `confluence_email`/`confluence_api_token` | Only for Atlassian Cloud (`*.atlassian.net`, HTTP Basic auth); leave blank when using Personal Access Tokens. |
| `MAKULORE_DECISION_PROVIDER` | `decision_provider` | Optional Stage 1 decision model provider: `none` (default), `jev` (TypeSafe AI Jev), or `google` (Google Gemini Decisions API). |
| `MAKULORE_DECISION_API_KEY` | `decision_api_key` | API key for the configured decision model (when `decision_provider` is `jev` or `google`, falls back to `TYPESAFE_API_KEY` or `GEMINI_API_KEY`/`GOOGLE_API_KEY`). |
| `MAKULORE_DECISION_MODEL`, `MAKULORE_DECISION_BASE_URL`, `MAKULORE_DECISION_THRESHOLD`, `MAKULORE_DECISION_TIMEOUT` | `decision_model`, `decision_base_url`, `decision_threshold`, `decision_timeout` | Optional model/endpoint/threshold/timeout overrides (`jev-latest` / `gemini-decision-1`, default threshold `0.3`, default timeout `30.0` seconds in `1.0..120.0`; Stage 1 `ask` uses an elastic 85%/15% split between decision matches and unseen `bm25_hits > 0` headings). |

Configure optional decision-model triage via CLI (`--decision` / `--no-decision` overrides per command):
```bash
# TypeSafe AI Jev
makulore config set --decision-provider jev --decision-api-key "<typesafe-key>"

# Or Google Gemini Decisions API
makulore config set --decision-provider google --decision-api-key "<gemini-key>"
```

Verify connectivity:
```bash
makulore titles list
```

### Step 3: Install the Coding-Agent Skills (`makulore skill install`)

Makulore ships three standard Agent Skills—[makulore-ingest](../skills/makulore-ingest/SKILL.md), [makulore-ask](../skills/makulore-ask/SKILL.md), and [makulore-lint](../skills/makulore-lint/SKILL.md)—compatible with **Antigravity**, **Claude Code**, **GitHub Copilot**, **Codex**, and **Cursor**.

Install all three globally for all supported agents:

```bash
makulore skill install
```

By default this installs all three skills globally (`--skill all --agent all --scope global`) into:
- Antigravity: `~/.gemini/config/skills/makulore-{ingest,ask,lint}`
- Claude Code: `~/.claude/skills/makulore-{ingest,ask,lint}`
- Shared standard (`~/.agents/skills/makulore-{ingest,ask,lint}`, picked up by GitHub Copilot, Codex, and Cursor)

*(Passing explicit `--agent copilot`, `--agent codex`, or `--agent cursor` installs into `~/.copilot/skills`, `~/.codex/skills`, or `~/.cursor/skills` respectively.)*

Useful variations:
```bash
# Install for specific agent(s) only
makulore skill install --agent antigravity --agent copilot

# Create symlinks / Windows junctions instead of copying (stays synced with editable install)
makulore skill install --link --force

# Install into a single project repo (.agents/skills + .claude/skills)
makulore skill install --scope project --project-dir /path/to/repo

# Install Copilot's repo-specific .github/skills folder as well
makulore skill install --scope project --agent all --agent copilot
```

### Step 4: Install the MCP Server (`makulore mcp install`, Recommended)

Running Makulore via persistent stdio MCP eliminates shell cold-start overhead during Q&A and ingestion:

```bash
# Install globally for Antigravity, Copilot, Claude Code, Cursor, and Codex by default
# (pass --agent vscode explicitly if you also want legacy VS Code mcp.json)
makulore mcp install
```

Useful variations:
```bash
# Install for specific agent(s) only (pass --agent vscode for legacy VS Code mcp.json)
makulore mcp install --agent antigravity --agent copilot

# Install into a project workspace (.agents/mcp_config.json, .mcp.json, .cursor/mcp.json, .codex/config.toml)
makulore mcp install --scope project --project-dir /path/to/repo

# Also write legacy VS Code workspace .vscode/mcp.json if needed
makulore mcp install --scope project --agent all --agent vscode

# Point to an explicit executable path instead of relying on PATH (or update an existing entry)
makulore mcp install --command /path/to/makulore --force

# Remove only the Makulore entry while keeping other configured MCP servers intact
makulore mcp uninstall
```

Note that `makulore` must be reachable (on `PATH` or via `--command`) and configured via `~/.makulore/config.toml` or client environment variables. Restart/reload your IDE or agent after installing so it spawns `makulore mcp`.
