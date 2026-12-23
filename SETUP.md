# Set up Hydra Maintainer

Run Hydra Maintainer locally, connect a GitHub App and verify your first workflow. The clone URL and `.github/hiero-bot.yml` filename still use the original repository name.

[Configure the app](#5-create-a-github-app) · [Run locally](#7-run-the-bot) · [Verify the setup](#9-verify-the-setup)

## Prerequisites

Before getting started, ensure you have the following installed:

- Python 3.11 or later
- Git
- A GitHub account
- A GitHub App (required for webhook events)
- ngrok or Cloudflare Tunnel (for local webhook testing)

---

## 1. Clone the Repository

```bash
git clone https://github.com/AnthropicBots/hiero-bot-py.git
cd hiero-bot-py
```

---

## 2. Create a Virtual Environment

### Linux/macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

---

## 3. Install Dependencies

```bash
pip install -r requirements.txt
```

For local development, install the test, lint, and audit tools as well:

```bash
pip install -r requirements-dev.txt
```

---

## 4. Configure Environment Variables

Copy the example environment file.

### Linux/macOS

```bash
cp .env.example .env
```

### Windows

```powershell
Copy-Item .env.example .env
```

Open `.env` and configure the required values:

```text
GITHUB_APP_ID=<your_github_app_id>
GITHUB_PRIVATE_KEY=<your_private_key>
GITHUB_WEBHOOK_SECRET=<your_webhook_secret>
```

Optional environment variables:

```text
ANTHROPIC_API_KEY=<your_anthropic_api_key>
DATABASE_URL=<your_postgres_or_sqlite_url>
LOG_LEVEL=info
ENVIRONMENT=development
```

> **Note:** If `DATABASE_URL` is not specified, the bot uses the default SQLite database (`hiero_bot.db`), which is recommended for local development.

---

## 5. Create a GitHub App

Open [GitHub App settings](https://github.com/settings/apps) and create an app with a unique name. To use the Serpent icon, upload the [white app badge](branding/serpent-brand-kit/06-github/app-badge-white-200.png) on a black background. See the [branding guide](branding/README.md) for alternatives.

For dashboard sign-in, set the callback URL to `http://localhost:8000/auth/callback` for local development. Set `GITHUB_OAUTH_CLIENT_ID` and `GITHUB_OAUTH_CLIENT_SECRET` in your local `.env` using the app's OAuth credentials.

Configure the app with the required repository permissions and webhook events.

When PR-health scoring uses the CI signal, grant **Checks: Read** and
**Commit statuses: Read** and subscribe to **Check run**, **Check suite**,
and **Status** events in addition to pull request events. Keep the bot's
scheduler enabled to process deferred scores. Health scores wait for the
current head's outstanding checks, and the score omits the CI signal when
no checks appear during the initial one-minute detection window.

Then:

- Generate a private key (`.pem`)
- Copy the private key into `GITHUB_PRIVATE_KEY`
- Copy the App ID into `GITHUB_APP_ID`
- Generate a webhook secret and add it to `GITHUB_WEBHOOK_SECRET`
- Install the app on the repository where you want to test the bot

---

## 6. Configure the Repository

Copy [the example configuration](templates/hiero-bot.yml) to `.github/hiero-bot.yml` in the target repository. Edit the first two settings to match your project.

```yaml
repo: "your-org/your-repo"
branding:
  name: "Your project"
```

The display name appears in welcome messages. Keep the filename unchanged so Hydra can find it. Enable the workflows you want, then commit the file to the target repository's default branch.

---

## 7. Run the Bot

The application automatically runs pending Alembic migrations during startup.

Start the development server:

```bash
uvicorn app.main:app --reload
```

You can also apply migrations manually before starting the server:

```bash
alembic upgrade head
```

When changing SQLAlchemy models in `app/db/models.py`, generate a migration and verify that the models match the migration head:

```bash
alembic revision --autogenerate -m "describe change"
alembic upgrade head
alembic check
```

The application will be available at:

```text
http://localhost:8000
```

### Existing databases

Databases already tracked by Alembic are upgraded to the latest migration automatically during startup. The webhook delivery event migration preserves existing delivery IDs and timestamps; legacy deliveries have no recorded event.

For an existing database without an `alembic_version` table:

- If its schema matches the current SQLAlchemy models according to Alembic's schema comparison, startup stamps it at the current migration head.
- If its schema differs, startup stops with an error rather than assuming the database is safe to stamp.

#### Recovering an unversioned database

Do not stamp an unversioned database until you have established which migration revision its schema actually represents.

1. Stop application instances that use the database.
2. Back up the database before making any changes.
3. Inspect the existing schema and data. Compare them against the historical Alembic revisions to identify missing, extra, or partially applied changes.
4. Determine the exact Alembic revision represented by the existing database.

If the database schema exactly matches a known migration revision, record that revision and apply the remaining migrations:

```bash
alembic history --verbose
alembic stamp <verified_revision>
alembic upgrade head
alembic current
alembic check
```

Replace `<verified_revision>` with the revision you independently verified. Do not automatically substitute `head`.

If the database does not exactly match a known revision, do not stamp it. Reconcile the schema and data against the migration history using reviewed SQL or a dedicated migration, then verify the resulting schema before recording a revision.

**Important:** `alembic stamp` only records a revision in `alembic_version`; it does not execute migrations. Stamping an incorrect revision can cause required migrations to be skipped and leave the database inconsistent.

#### Concurrent application startup

Startup migrations are serialized for supported database backends:

- PostgreSQL uses a transaction-scoped advisory lock.
- SQLite acquires an immediate write transaction before inspecting or modifying the schema.

Application instances sharing the same database wait for the migration transaction to complete before proceeding.

## 8. Expose Your Local Server

GitHub must be able to reach your local server to deliver webhook events.

### Using ngrok

```bash
ngrok http 8000
```

You'll receive a public URL similar to:

```text
https://abcd1234.ngrok-free.app
```

Update your GitHub App webhook URL to:

```text
https://abcd1234.ngrok-free.app/webhook
```

You can also use Cloudflare Tunnel if you prefer.

---

## 9. Verify the Setup

Open the dashboard:

```text
http://localhost:8000
```

Verify the API is running:

```text
http://localhost:8000/api/v1/health
```

Create a test issue or pull request in your configured repository and confirm that webhook deliveries succeed in your GitHub App settings.

---

# Development Commands

### Start the development server

```bash
uvicorn app.main:app --reload
```

### Run all tests

```bash
pytest
```

### Run tests with coverage

```bash
python -m pytest tests/ --cov=app --cov-report=term-missing
```

### Run Ruff

```bash
ruff check .
```

### Automatically fix lint issues

```bash
ruff check . --fix
```

---

# Troubleshooting

### The bot does not respond

- Verify the GitHub App is installed on the repository.
- Ensure `.github/hiero-bot.yml` exists.
- Confirm the application is running.
- Check webhook delivery logs in the GitHub App settings.

### Authentication errors

Verify the following environment variables:

- `GITHUB_APP_ID`
- `GITHUB_PRIVATE_KEY`
- `GITHUB_WEBHOOK_SECRET`

### Webhook deliveries fail

- Ensure your ngrok or Cloudflare Tunnel is running.
- Verify the webhook URL is correct.
- Confirm the webhook secret matches the value in `.env`.

### Database issues

The default SQLite database is migrated to the latest Alembic head during application startup.

Existing databases with an Alembic revision are upgraded normally. Unversioned databases are stamped at head only when their schema matches the current SQLAlchemy models. Databases with schema differences fail startup and require manual reconciliation; see [Existing databases](#existing-databases).

If using PostgreSQL, verify that `DATABASE_URL` points to a running database and is correctly configured.
