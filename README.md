 <div align="center">
  <img src="./.github/assets/mark2_orbit_ring.jpg" width="120" height="120" alt="hydra-maintainer logo" />

  # hydra-maintainer

  **A self-hostable, open-source GitHub automation platform for maintainers.**

  PR health scoring · Reviewer workflows · Contributor progression · AI-assisted reviews · Issue management · Audit trail

  [![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://python.org)
  [![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
  [![CI](https://github.com/AnthropicBots/hiero-bot-py/actions/workflows/ci.yml/badge.svg)](https://github.com/AnthropicBots/hiero-bot-py/actions/workflows/ci.yml)
  [![FastAPI](https://img.shields.io/badge/framework-FastAPI-009688)](https://fastapi.tiangolo.com/)
  [![GitHub Marketplace](https://img.shields.io/badge/GitHub-Marketplace-24292e?logo=github)](https://github.com/marketplace/hydra-maintainer)

  [Project website](https://website-iota-liard-16.vercel.app/) · [GitHub Marketplace](https://github.com/marketplace/hydra-maintainer)
</div>

---

## Overview

**hydra-maintainer** is a GitHub App built to simplify repository maintenance and contributor management. It automates repetitive maintainer tasks, provides insight into pull request quality, tracks contributor progression, and brings important repository workflows together in one self-hostable platform.

Built with **FastAPI**, **SQLAlchemy**, and GitHub App integrations, it supports PostgreSQL and SQLite and can be configured for different GitHub repositories through YAML.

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

PR health scores use relative weights for tests, passing CI, DCO sign-off, and a linked issue. Disabled signals are hidden and omitted from scoring. A docs-only PR shows tests as N/A, and unavailable CI evidence is also omitted. A PR with no applicable positive weights receives no score. CI event collection and waiting are handled separately in [#239](https://github.com/AnthropicBots/hiero-bot-py/issues/239).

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
│   ├── assets/              # Project branding and logo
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
└── README.md
```

## Development

Run the test suite:

```bash
pytest
```

Run lint checks:

```bash
ruff check .
```

For local development instructions and troubleshooting, see [SETUP.md](SETUP.md).

### PR size labels

Set `workflows.pr_size.enabled: true` to label non-draft PRs when they open, reopen, become ready for review, or receive new commits. Size is additions plus deletions. The default ranges are S (0–49 lines), M (50–199), L (200–499), and XL (500 or more). Set the inclusive upper bounds under `workflows.pr_size.buckets` and use `ignore_paths` for case-sensitive globs against repository-relative paths.

`docs/*.md` matches Markdown files directly in `docs/`. Use `docs/**/*.md` to include subdirectories or `docs/**` to ignore all files under `docs/`.

The bot uses the four `labels.size_*` names. Create them in GitHub before enabling the workflow. If the target label is missing, the bot logs that and preserves the existing labels.

## Documentation

### Issue lifecycle

| Document | Purpose |
|---|---|
| [SETUP.md](SETUP.md) | Installation, GitHub App setup, and troubleshooting |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution guidelines |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Community standards |
| [SECURITY.md](SECURITY.md) | Security policy and vulnerability reporting |
| [PRIVACY.md](PRIVACY.md) | Privacy information |
| [LICENSE](LICENSE) | MIT License |
| [Configuration template](templates/hiero-bot.yml) | Repository configuration reference |

## Contributing

Contributions, bug reports, and feature suggestions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

Distributed under the [MIT License](LICENSE).
