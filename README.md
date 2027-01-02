<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="branding/serpent-brand-kit/06-github/readme-white.svg">
    <img src="branding/serpent-brand-kit/06-github/readme-black.svg" alt="Hydra Maintainer" width="360">
  </picture>
</h1>

<p align="center">
  A self-hostable GitHub App for pull request reviews, issue triage and contributor onboarding.
</p>

<p align="center">
  <a href="SETUP.md">Set up the app</a> ·
  <a href="templates/hiero-bot.yml">Configure workflows</a> ·
  <a href="CONTRIBUTING.md">Contribute</a> ·
  <a href="branding/README.md">Brand assets</a>
</p>

<p align="center">
  <a href="https://github.com/AnthropicBots/hiero-bot-py/actions/workflows/ci.yml"><img src="https://github.com/AnthropicBots/hiero-bot-py/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.11%2B-24292f" alt="Python 3.11+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-24292f" alt="MIT license"></a>
  <a href="https://github.com/marketplace/hydra-maintainer"><img src="https://img.shields.io/badge/GitHub-Marketplace-24292f?logo=github" alt="GitHub Marketplace"></a>
</p>

## How it works

Hydra Maintainer listens for GitHub events and applies the workflows you enable for each repository. When a pull request opens, Hydra can check the linked issue, tests and CI status, recommend reviewers and explain what needs attention. The dashboard shows PR scores, contributor milestones and a log of automated actions.

## Get started

1. **Install the app.** Visit [GitHub Marketplace](https://github.com/marketplace/hydra-maintainer) or follow the [self-hosting guide](SETUP.md) to run Hydra with FastAPI and SQLite or PostgreSQL.
2. **Enable a repository.** Copy the [configuration template](templates/hiero-bot.yml) to `.github/hiero-bot.yml` in the target repository. Set `repo` to `owner/repository` and `branding.name` to your project's display name.
3. **Try a workflow.** Enable a workflow, create the labels it uses and open a test issue or pull request. Check the GitHub App's webhook deliveries and the dashboard audit log.

The repository is still named `hiero-bot-py`. Existing installations can keep their configuration paths and database settings.

## Features

| Feature | Description |
|---|---|
| **Contributor onboarding** | Welcome first-time contributors, check assignment eligibility, and assign mentors. |
| **PR quality gates** | Validate DCO, signatures, linked issues, tests, branch names, and other configurable requirements. |
| **PR health scoring** | Score pull requests using weighted quality signals and provide actionable feedback. |
| **Reviewer assignment** | Automatically request reviewers using repository availability and selection strategies. |
| **Reviewer recommendations** | Recommend reviewers using file-history and contribution context. |
| **AI-assisted reviews** | Generate structured pull request reviews using configurable AI backends. |
| **Contributor progression** | Track merged PRs, reviews, activity, milestones, and role eligibility. |
| **Issue management** | Automate stale issue handling, inactivity-based unassignment, and label-based escalation. |
| **Dashboard and REST API** | Explore repository metrics, contributor information, PR health, and audit history. |
| **Persistent audit trail** | Record automated actions and their reasons for later inspection. |

Some advanced automation features, including automatic reviewer assignment, reviewer recommendations, and AI reviews, are subject to account plan eligibility.

## Supported AI Backends

AI reviews can use the following providers:

- **Anthropic**
- **OpenAI-compatible APIs**
- **Ollama** for locally hosted models

AI functionality is optional and can be configured independently of the core automation workflows.

## Slash Commands

| Command | Access | Description |
|---|---|---|
| `/assign` | Everyone | Request self-assignment to an issue, subject to eligibility checks. |
| `/unassign` | Everyone | Remove yourself from an issue. |
| `/check-eligibility` | Contributors | View contributor progression and role eligibility. |
| `/label <name>` | Committers and above | Apply a label subject to role authorization. |
| `/help` | Everyone | Display available commands. |

## REST API

The API is available under `/api/v1`.

| Endpoint | Description |
|---|---|
| `GET /health` | API health check. |
| `GET /audit` | Query the audit log. |
| `GET /pr-health` | Retrieve pull request health records. |
| `GET /pr-health/stats` | View pull request health statistics. |
| `GET /contributors` | Retrieve contributor snapshots. |
| `GET /repos/stats` | Retrieve repository statistics. |
| `GET /stale-log` | View issue-management action history. |

The dashboard and protected API endpoints use GitHub OAuth authentication and repository access controls.

## Configuration

Repository-specific settings are defined in `.github/hiero-bot.yml`.

Start with the [configuration template](templates/hiero-bot.yml). The bot remains inactive for a repository until its configuration file is present.

For every configurable option — including ones the template leaves at their default and doesn't mention — see [`hiero-bot.reference.yml`](hiero-bot.reference.yml), a fully commented reference generated from the configuration schema, and [`hiero-bot.schema.json`](hiero-bot.schema.json) for editor autocomplete/validation. Both are generated by `scripts/gen_config_reference.py`; re-run it after changing `app/config/schema.py` (CI fails if they drift).

PR health scores use relative weights for tests, passing CI, DCO sign-off, and a linked issue. Disabled signals are hidden and omitted from scoring. A docs-only PR shows tests as N/A, and unavailable CI evidence is also omitted. A PR with no applicable positive weights receives no score. Editing the title or description does not trigger a new score; a linked issue added later counts the next time the PR is scored, usually on the next commit. CI event collection and waiting are handled separately in [#239](https://github.com/AnthropicBots/hiero-bot-py/issues/239).

Existing configurations can still use `score_weights` with `has_tests`, `dco_signed`, and `has_linked_issue`. The retired description, review, and diff-size weights are ignored. The canonical `signals` block takes precedence when both forms are present. `comment_threshold` and `label_healthy_above` remain aliases for `comment_below` and `healthy_at_or_above`.

Reviewer availability can be configured separately using `.github/reviewers.yml`.

For installation, GitHub App creation, environment variables, and local setup, see **[SETUP.md](SETUP.md)**.

### Customizing workflow comments

Add a top-level `messages` block to `.github/hiero-bot.yml`. Omitted keys use the built-in wording.

```yaml
messages:
  quality_max_files_failed: "Please split this PR ({{ changed_files }} files, limit {{ max_files_changed }})."
  health_cleared: "Score {{ score }}/100 meets the {{ comment_threshold }}/100 comment threshold."
  health_no_signals: "No checks apply to this PR."
```

| Message key | Available placeholders |
| --- | --- |
| `quality_linked_issue_failed` | None |
| `quality_tests_failed` | None |
| `quality_dco_failed` | None |
| `quality_gpg_failed` | None |
| `quality_max_files_failed` | `changed_files`, `max_files_changed` |
| `quality_branch_failed` | `branch`, `allowed_branch_pattern` |
| `quality_changelog_failed` | None |
| `pr_health` | `score`, `grade`, `healthy`, `signals_table`, `comment_threshold`, `emoji` |
| `health_cleared` | `score`, `comment_threshold`, `healthy` |
| `health_no_signals` | None |

Quality failure text appears in the `checks_table` of `quality_report`. Keep that placeholder in a custom report to show individual check details. The bot updates an existing health warning with `health_cleared` when the score reaches `comment_below`, or with `health_no_signals` when no signal applies. The independent `healthy_at_or_above` setting determines `healthy` and `grade` (`healthy` or `needs_work`).

Templates support sandboxed Jinja variables and simple conditionals. Filters, calls, loops and attribute access are disabled. Invalid templates and undefined variables encountered during rendering fall back to the built-in message. Templates and individual text placeholders are limited to 16,384 characters each, and rendered bodies to 65,536. The bot shortens oversized welcome text and quality details before rendering and manages tracking markers separately.

## Project Structure

```text
hiero-bot-py/
├── .github/
│   ├── workflows/           # CI workflows
│   ├── hiero-bot.yml        # Example repository configuration
│   └── reviewers.yml        # Reviewer availability example
├── app/
│   ├── ai/                  # AI review and provider backends
│   ├── api/                 # REST API routes
│   ├── auth/                # OAuth and session authentication
│   ├── billing/             # Subscription and entitlement handling
│   ├── config/               # Configuration schema and loader
│   ├── db/                  # Database models and operations
│   ├── github/              # GitHub client and webhook handling
│   ├── scheduler/           # Scheduled jobs
│   ├── utils/               # Shared utilities
│   ├── workflows/           # Automation workflows
│   └── main.py              # FastAPI application
├── branding/                # Serpent logos, brand guide and platform assets
├── dashboard/
│   └── templates/           # Dashboard interface
├── docs/
│   └── adr/                 # Architecture decision records
├── infra/                   # Infrastructure configuration
├── scripts/                 # Maintenance and utility scripts
├── templates/               # Configuration templates
├── tests/
│   ├── integration/         # Integration tests
│   ├── security/            # Security tests
│   └── unit/                # Unit tests
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-dev.txt
├── hiero-bot.reference.yml  # Generated: every config option, fully commented
├── hiero-bot.schema.json    # Generated: JSON Schema for hiero-bot.yml
└── README.md
```

## Development

[Install the development dependencies](SETUP.md#3-install-dependencies) and run the tests.

```bash
pytest
```

Check style and types.

```bash
ruff check .
mypy app/ --ignore-missing-imports --no-strict-optional
```

For local development instructions and troubleshooting, see [SETUP.md](SETUP.md).

### PR size labels

Set `workflows.pr_size.enabled: true` to label non-draft PRs when they open, reopen, become ready for review, or receive new commits. Size is additions plus deletions. The default ranges are S (0–49 lines), M (50–199), L (200–499), and XL (500 or more). Set the inclusive upper bounds under `workflows.pr_size.buckets` and use `ignore_paths` for case-sensitive globs against repository-relative paths.

`docs/*.md` matches Markdown files directly in `docs/`. Use `docs/**/*.md` to include subdirectories or `docs/**` to ignore all files under `docs/`.

The bot uses the four `labels.size_*` names. Create them in GitHub before enabling the workflow. If the target label is missing, the bot logs that and preserves the existing labels.

## Documentation

| Document | Purpose |
|---|---|
| [SETUP.md](SETUP.md) | Installation, GitHub App setup, and troubleshooting |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution guidelines |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Community standards |
| [SECURITY.md](SECURITY.md) | Security policy and vulnerability reporting |
| [PRIVACY.md](PRIVACY.md) | Privacy information |
| [LICENSE](LICENSE) | MIT License |
| [Configuration template](templates/hiero-bot.yml) | Minimal repository configuration to copy and customize |
| [hiero-bot.reference.yml](hiero-bot.reference.yml) | Complete, fully commented configuration reference (every option, at its default) |
| [hiero-bot.schema.json](hiero-bot.schema.json) | JSON Schema for `.github/hiero-bot.yml`, for editor autocomplete/validation |
| [Brand assets](branding/README.md) | Logos, app badges and artwork for light and dark backgrounds |
| [Project website](https://website-iota-liard-16.vercel.app/) | Product overview |

## Contributing

Contributions, bug reports, and feature suggestions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

Distributed under the [MIT License](LICENSE).
