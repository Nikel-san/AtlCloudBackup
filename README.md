# Jira Backup Python

[![datree-badge](https://s3.amazonaws.com/catalog.static.datree.io/datree-badge-28px.svg)](https://datree.io/?src=badge)
[![Python 3.7+](https://img.shields.io/badge/python-3.7+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

A Python-based backup tool for Atlassian Cloud Jira and Confluence instances with multi-cloud storage support and automated scheduling.

## 🚀 Features

- **Jira & Confluence Backups**: Create backups for both Jira and Confluence Cloud instances
- **Multi-Cloud Support**: Stream backups directly to AWS S3, Google Cloud Storage, or Azure Blob Storage
- **Local Download**: Option to download backup files locally
- **Cross-Platform Scheduling**: Automatically create cron jobs (Linux/macOS) or scheduled tasks (Windows)
- **Configuration Wizard**: Interactive setup for easy configuration
- **API Token Authentication**: Secure authentication using Atlassian API tokens
- **Playwright Web UI Mode**: Browser-based fallback that drives the Atlassian admin UI directly (useful when REST APIs are unavailable)

## 📋 Prerequisites

- Python 3.7 or higher
- Atlassian Cloud account (Jira and/or Confluence)
- API token from [Atlassian](https://id.atlassian.com/manage/api-tokens)
- (Optional) Cloud storage account: AWS, Google Cloud, or Azure

## 🛠️ Installation

1. **Clone the repository**
   ```bash
   git clone https://github.com/yourusername/jira-backup-py.git
   cd jira-backup-py
   ```

2. **Create a virtual environment**
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

3. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

4. **Install Playwright browser** *(only needed for Playwright mode)*
   ```bash
   playwright install chromium
   # On CI / headless Linux servers also install OS dependencies:
   playwright install --with-deps chromium
   ```

5. **Generate API token**
   - Go to [Atlassian API Tokens](https://id.atlassian.com/manage/api-tokens) and create a token
   
5. **Configure the application**
   - Create a `config.yaml` file with your settings (see Configuration section below)
   - Or run the configuration wizard: `python backup.py -w`

## ⚙️ Configuration

### Configuration File Setup

Create a `config.yaml` file with your settings:

```yaml
---
HOST_URL: "your-instance.atlassian.net"
USER_EMAIL: "your.email@company.com"
API_TOKEN: "your-api-token"
INCLUDE_ATTACHMENTS: false
DOWNLOAD_LOCALLY: true
UNZIP_BACKUP: false  # set to true to extract into backups/jira or backups/confluence and remove the zip

# AWS S3 Configuration (optional)
UPLOAD_TO_S3:
  S3_BUCKET: "my-backup-bucket"
  AWS_ACCESS_KEY_ID: "your-access-key"
  AWS_SECRET_ACCESS_KEY: "your-secret-key"
  AWS_S3_REGION: "us-east-1"

# Google Cloud Storage Configuration (optional)
UPLOAD_TO_GCP:
  GCP_PROJECT_ID: "my-project-id"
  GCS_BUCKET: "my-backup-bucket"
  GCP_SERVICE_ACCOUNT_KEY: "/path/to/service-account-key.json"

# Azure Blob Storage Configuration (optional)
UPLOAD_TO_AZURE:
  AZURE_ACCOUNT_NAME: "mystorageaccount"
  AZURE_CONTAINER: "my-backup-container"
  AZURE_CONNECTION_STRING: "DefaultEndpointsProtocol=https;AccountName=..."
  # OR use AZURE_ACCOUNT_KEY instead of connection string
  # AZURE_ACCOUNT_KEY: "your-account-key"

# Custom Filename (optional)
#  Supports placeholders:
# - {timestamp} - Current timestamp (DDMMYYYY_HHMM)
# - {date} - Current date (YYYY-MM-DD)
# - {time} - Current time (HHMM)
# - {uuid} - UUID from backup URL
# - {type} - Backup type (jira/confluence)
CUSTOM_FILENAME:
  JIRA: "jira.{timestamp}"
  CONFLUENCE: "confluence.{timestamp}"
```

### Playwright Web UI Mode

Playwright mode is a browser-based fallback that drives the Atlassian Cloud admin
UI directly.  It is useful when the backup REST APIs are unavailable or when you
prefer UI-based automation.

**Enable via CLI flag:**

```bash
python backup.py -j --playwright
python backup.py -c --playwright
```

**Enable in `config.yaml`:**

```yaml
USE_PLAYWRIGHT: true
PLAYWRIGHT_HEADLESS: true          # false lets you watch the browser / complete MFA manually
PLAYWRIGHT_MFA_TIMEOUT: 120        # seconds to wait for manual MFA when headless=false
PLAYWRIGHT_LOGIN_TIMEOUT: 300      # seconds to wait for each login page navigation step (default 5 min)
USER_PASSWORD: "service-account-password"
BROWSER_PROFILES_DIR: "browser_profiles"
# TENANT: "optional-profile-name"
# TOTP_SECRET: "base32-authenticator-secret"
```

Use a dedicated Atlassian service account with permission to export the chosen
product. `USER_EMAIL` and `USER_PASSWORD` are used for browser login and WebSudo;
`API_TOKEN` is still needed for REST API operations. If the account uses an
authenticator app, set `TOTP_SECRET` to its Base32 secret to generate codes
automatically. Otherwise, use headed mode to complete MFA manually.

Chromium stores its persistent profile under `browser_profiles/<hostname>` by
default; `TENANT` overrides the directory name. Relative `BROWSER_PROFILES_DIR`
paths are resolved against the script directory. Use a distinct profile for
each tenant and account, and do not run two browsers against the same profile
concurrently. Existing `PLAYWRIGHT_COOKIES_FILE` files are no longer imported;
the first run creates a fresh profile and signs in again.

The profile contains active session tokens. Protect it, the password and TOTP
secret with restrictive filesystem permissions; never commit them. Custom profile
locations must also be excluded from Git and Docker build contexts. WebSudo
password challenges on Jira and Confluence backup pages are handled automatically.
Interactive challenges, CAPTCHA, and third-party SSO may still require intervention.

If a backup button is disabled, Playwright waits up to 120 seconds for it to
become enabled. If it remains disabled, the existing visible backup link is
used if available; otherwise the backup fails.

**Limitations:**

| Limitation | Notes |
|---|---|
| Third-party SSO (Okta, Azure AD, etc.) | Not supported — use REST API mode or configure an Atlassian API-token bypass |
| MFA / two-step verification | Set `TOTP_SECRET` for authenticator codes, or use `PLAYWRIGHT_HEADLESS: false` to complete MFA manually |
| Headless Linux / CI | Run `playwright install --with-deps chromium` to install OS-level dependencies |
| Atlassian UI changes | Selectors use ARIA roles/labels for stability, but may need updates if Atlassian redesigns admin pages |

### Configuration Wizard

For interactive setup, run:
```bash
python backup.py -w
```

This will guide you through setting up basic Jira credentials, S3 configuration, and Playwright mode.

## 🐳 Docker

### Pre-built image

Release images are published automatically to the GitHub Container Registry on every `v*` tag:

```bash
# Pull the latest release
docker pull ghcr.io/tomaskovacik/jira-backup-py:latest

# Pull a specific version
docker pull ghcr.io/tomaskovacik/jira-backup-py:v1.0.0
```

### Build the image locally

```bash
docker build -t jira-backup-py .
```

### Run a backup

Mount your `config.yaml` and (optionally) a local directory to persist downloaded backups:

```bash
# Backup Jira
docker run --rm \
  -v /path/to/config.yaml:/backup/config.yaml:ro \
  -v /path/to/local/backups:/backup/backups \
  jira-backup-py -j

# Backup Confluence
docker run --rm \
  -v /path/to/config.yaml:/backup/config.yaml:ro \
  -v /path/to/local/backups:/backup/backups \
  jira-backup-py -c
```

> **Note**: Omit the `-v /path/to/local/backups` mount if you upload backups directly to S3/GCP/Azure and do not need a local copy.

### Playwright mode inside Docker

Chromium and its OS dependencies are pre-installed in the image. Enable Playwright mode via `config.yaml` (`USE_PLAYWRIGHT: true`) or the CLI flag:

```bash
docker run --rm \
  -v /path/to/config.yaml:/backup/config.yaml:ro \
  -v /path/to/private/browser_profiles:/backup/browser_profiles \
  jira-backup-py -j --playwright
```

The mounted profile directory must be writable by the container's `appuser`
(UID 1000). Without a persistent mount, the browser profile is lost when the
container is removed. If `BROWSER_PROFILES_DIR` points elsewhere, mount that path
instead. Docker Compose likewise needs a profile volume for persistent sessions.

### Docker Compose

A `docker-compose.yml` is included for quick, one-command backups.

**Prerequisites** — before running, copy the example config and fill in your credentials:

```bash
cp config.yaml.example config.yaml
# Edit config.yaml with your HOST_URL, USER_EMAIL, API_TOKEN, etc.
```

Then run the desired backup:

```bash
# Backup Jira
docker compose --profile jira up

# Backup Confluence
docker compose --profile confluence up
```

Both services mount `./config.yaml` (read-only) and persist downloaded backups to `./backups/`. To pin a specific release instead of `latest`, edit the `image:` field in `docker-compose.yml`:

```yaml
image: ghcr.io/tomaskovacik/jira-backup-py:v1.0.0
```

## 🚀 Usage

### Manual Backup

```bash
# Backup Jira (default)
python backup.py -j

# Backup Confluence
python backup.py -c

# Run configuration wizard
python backup.py -w
```

### Automated Scheduling

Set up scheduled backups using system schedulers:

```bash
# Setup automated Jira backup every 4 days at 10:00 AM (default)
python backup.py -s

# Setup automated Confluence backup every 7 days at 2:30 PM  
python backup.py -s --schedule-days 7 --schedule-time 14:30 --schedule-service confluence

# Setup automated Jira backup every 2 days at 6:00 AM
python backup.py -s --schedule-days 2 --schedule-time 06:00 --schedule-service jira
```

This will create:
- **Linux/macOS**: A cron job in your crontab
- **Windows**: A scheduled task in Task Scheduler

### Command Line Options

| Option | Description |
|--------|-------------|
| `-j, --jira` | Backup Jira (default if no service specified) |
| `-c, --confluence` | Backup Confluence |
| `-p, --playwright` | Use Playwright web UI mode instead of REST API |
| `-w, --wizard` | Run configuration wizard |
| `-s, --schedule` | Setup automated scheduled backup |
| `--schedule-days` | Frequency in days for scheduled backup (default: 4) |
| `--schedule-time` | Time for scheduled backup in HH:MM format (default: 10:00) |
| `--schedule-service` | Service for scheduled backup (jira/confluence, default: jira) |

## 🔧 Advanced Configuration

### Minimal Configuration

If you only want to download backups locally without cloud storage:

```yaml
---
HOST_URL: "your-instance.atlassian.net"
USER_EMAIL: "your.email@company.com"
API_TOKEN: "your-api-token"
INCLUDE_ATTACHMENTS: false
DOWNLOAD_LOCALLY: true
UNZIP_BACKUP: false  # set to true to extract into backups/jira or backups/confluence and remove the zip
```

Simply omit the `UPLOAD_TO_XXX` sections you don't need.

### Multiple Cloud Providers

You can configure multiple cloud storage providers simultaneously - the script will upload to all configured destinations:

```yaml
UPLOAD_TO_S3:
  S3_BUCKET: "my-s3-bucket"
  # ... S3 config

UPLOAD_TO_GCP:
  GCS_BUCKET: "my-gcs-bucket"
  # ... GCP config

UPLOAD_TO_AZURE:
  AZURE_CONTAINER: "my-azure-container"
  # ... Azure config
```

### Restic Integration

If you want automatic deduplicated and encrypted offsite backups with restic, use `POST_BACKUP_COMMAND`.

Docker Compose `depends_on: <service>: condition: service_completed_successfully` only helps with one-off `docker compose up` runs. It does **not** automatically re-trigger restic after recurring executions scheduled by cron on the host, cron inside a container, or any other scheduler.

`POST_BACKUP_COMMAND` runs automatically after every successful backup that is downloaded locally and/or uploaded, whether you start it manually, from cron, or inside Docker.

```yaml
DOWNLOAD_LOCALLY: true
UNZIP_BACKUP: true   # better deduplication - restic chunks individual files, not a zip
POST_BACKUP_COMMAND: "restic backup /app/backups && restic forget --keep-last 30 --prune"
```

Running restic in the same Docker container is supported, but you need the restic binary available there—either install it in the `Dockerfile` or mount it into the container as a volume.

> **Warning:** Only set `POST_BACKUP_COMMAND` to a command you trust and control, because it is executed by the shell.

> **Tip**: `UNZIP_BACKUP: true` dramatically improves deduplication ratios because restic can chunk the individual extracted files instead of re-processing one large zip archive.

## 🤝 Contributing

Contributions are welcome! Please feel free to submit issues and pull requests.

## 📝 Changelog

- **2026-05-11**: Added `UNZIP_BACKUP` option to extract downloaded backups into `backups/jira` or `backups/confluence` and remove the zip on success
- **2026-04-21**: Added Playwright web UI mode as a fallback backup driver
- **2025-06-24**: Added separate cron schedules for Jira and Confluence backups
- **2025-06-24**: Made cloud storage configuration sections optional
- **2025-06-24**: Added automated scheduling support for backup tasks
- **2025-06-23**: Added Google Cloud Storage and Azure Blob Storage support
- **2020-09-04**: Added Confluence backup support
- **2019-01-16**: Updated to use API tokens instead of passwords

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 🙏 Acknowledgments

- Original concept inspired by [Atlassian Labs' automatic-cloud-backup](https://bitbucket.org/atlassianlabs/automatic-cloud-backup/)
- Thanks to all contributors who have helped improve this project

## 📞 Support

- **Issues**: [GitHub Issues](https://github.com/yourusername/jira-backup-py/issues)

---

**Note**: This tool is not officially supported by Atlassian. Use at your own risk and always verify your backups are working correctly.
