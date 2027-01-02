# VCS Architecture

## 1. Purpose

Hiero Bot's Version Control System (VCS) layer provides a provider-neutral
interface for interacting with source-control hosting platforms.

The architecture uses GitHub as the initial provider while establishing
contracts that can support GitLab, Gitea, Forgejo, and other compatible
forges in the future.

Application workflows should depend on normalized VCS contracts rather than
provider-specific API clients or response structures.

This document describes the Phase 1 architecture foundation. It does not
claim that the application has completed its migration to provider-neutral
workflows or that additional forge adapters are operational.

## 2. Architectural principles

The VCS layer follows these principles:

- **Provider neutrality:** Common application operations use normalized
  interfaces and domain models.
- **Canonical repository identity:** A repository is identified by its forge,
  owner namespace, and repository name.
- **Composable capabilities:** Providers expose only the operations they
  support.
- **Explicit capability checks:** Unsupported operations fail with typed VCS
  exceptions instead of silently falling back to provider-specific behavior.
- **Authentication isolation:** Credentials and provider-account identities
  remain scoped to their respective provider.
- **Normalized domain models:** Common repository, issue, pull request,
  review, commit, contributor, and CI data has provider-independent shapes.
- **Incremental migration:** Existing GitHub behavior must remain available
  while application consumers are migrated.

## 3. Package structure

The VCS foundation is organized under `app/vcs/`.

| Module | Responsibility |
| --- | --- |
| `types.py` | Canonical repository and team references, forge normalization |
| `models.py` | Normalized domain and CI models |
| `protocols.py` | Unified client lifecycle and common capability contracts |
| `provider_protocols.py` | Provider-specific installation, pagination, and raw API contracts |
| `capabilities.py` | Canonical operation-level capability identifiers |
| `errors.py` | Typed VCS errors and capability/forge validation helpers |
| `auth.py` | Authentication context and contributor identity boundaries |
| `registry.py` | Provider factory registration, client creation, and lifecycle |
| `github/` | GitHub transport client, payload mapping and adapter |

Provider-specific operations belong behind provider adapters. Common workflows
should not depend on raw provider API payloads.

## 4. Canonical identity

### RepositoryRef

`RepositoryRef` is the canonical identity of a repository:

```python
from app.vcs.types import RepositoryRef

repository = RepositoryRef(
    forge="github.com",
    owner="AnthropicBots",
    name="hiero-bot-py",
)
```

Its identity consists of:

- `forge`: normalized forge instance identifier.
- `owner`: complete owner or namespace path.
- `name`: repository name.

The `full_name` property returns the owner and repository path.
The `canonical_key` property returns a forge-qualified identity.

For example:

```text
github.com:AnthropicBots/hiero-bot-py
```

The forge identifier is normalized to lowercase. Owner and repository names
are preserved as supplied; provider-specific case-sensitivity rules must be
handled by adapters.

Nested owner namespaces are supported so that providers with nested groups
can be represented without changing the identity model.

### TeamRef

`TeamRef` represents a forge-qualified organization team. It follows the same
forge normalization and identity-boundary principles.

Repository and team references must be validated against the forge served by
a client before provider requests are made.

## 5. Client lifecycle and capabilities

### VCSClient

`VCSClient` defines the minimum lifecycle contract shared by VCS clients:

- Expose the normalized forge identity through `forge`.
- Provide asynchronous resource cleanup through `close()`.

The lifecycle protocol intentionally does not require every provider to
implement every operation.

### CapabilityProvider

A client that exposes optional common operations advertises its supported
capabilities through a `frozenset` of canonical identifiers.

Capability identifiers follow the `resource.operation` convention.

Examples:

```text
issues.read
issues.write
pull_requests.read
pull_requests.write
reviews.read
reviews.write
commits.read
contributors.read
repository_permissions.read
teams.read
checks.read
repository_files.read
```

### Composable capability protocols

The common operation contracts are defined independently:

- `IssuesCapability`
- `PullRequestsCapability`
- `ReviewsCapability`
- `CommitsContributorsCapability`
- `ChecksCapability`
- `RepositoryFilesCapability`

Consumers should depend on the smallest capability contract they require,
rather than assuming that every VCS client implements every operation.

Before issuing a provider request, an implementation must:

1. Verify that the required operation-level capability is advertised.
2. Validate that the repository or team belongs to the client's forge.
3. Translate provider responses into normalized domain models.
4. Translate provider failures into appropriate VCS errors where applicable.

A missing capability must not be interpreted as a successful empty result.

## 6. Normalized domain models

`app/vcs/models.py` defines provider-independent data structures for common
VCS entities.

The current model foundation includes:

- `Repository`
- `Contributor`
- `Issue`
- `IssueComment`
- `TimelineEvent`
- `PullRequest`
- `PullRequestFile`
- `Review`
- `Commit`
- `Label`
- `RepositoryPermission`
- `CiCheck`
- `CiCheckSuite`
- `CiStatus`
- `CombinedCiStatus`

Provider-specific information should not become a required dependency of
common application workflows.

Where provider-specific metadata is retained, it should remain clearly
separated from normalized fields.

The current CI foundation models checks, check suites, and combined statuses.
Additional normalized pipeline and job models can be introduced when their
contracts are required by the application migration.

## 7. Webhook event boundary

Webhook payloads originate from provider-specific event formats.

Provider adapters are responsible for verifying provider-specific webhook
authentication and translating incoming payloads into normalized event
representations before common workflow dispatch.

The normalized event boundary currently represents:

- Event type and action.
- Repository identity, when the event is repository-scoped.
- Actor identity, when available.
- Event occurrence time, when available.

Future webhook integration must also account for:

- Provider delivery identity and replay/deduplication context.
- Provider-specific payload information needed by adapter-owned handling.

Events without a repository, such as provider installation lifecycle events,
must remain representable.

Until a normalized installation entity model is introduced, repository-less
installation events may be represented with `entity=None`, while retaining
their event type, action, actor, and occurrence time when available.

Provider-specific installation payloads and identifiers remain the
responsibility of provider adapters. They must not leak into
provider-neutral workflow logic.

A future normalized installation model may be introduced when common
application workflows require typed installation event payloads.

The event model is an architectural boundary; it does not imply that all
existing webhook handlers have already migrated to normalized dispatch.

## 8. Authentication and contributor identity

### AuthContext

`AuthContext` provides an immutable context for constructing a VCS client.

It carries opaque credentials, an optional principal, and an optional
timezone-aware expiration timestamp.

Credential values are kept separate from their representation and are not
included in the context's generated representation.

Provider adapters are responsible for interpreting credentials according to
their authentication mechanism.

### ContributorIdentity

`ContributorIdentity` identifies a contributor account within a particular
forge.

Its canonical key is forge-qualified:

```text
github.com:provider-account-id
```

Accounts from different forges must not be automatically merged merely
because their usernames or email addresses match.

Cross-forge account linking and verification are outside the scope of this
architecture foundation.

## 9. Provider registry and lifecycle

`VCSClientRegistry` maps normalized forge identifiers to client factories.

A factory receives an `AuthContext` and creates a client implementing the
minimum `VCSClient` lifecycle contract.

The registry is responsible for:

1. Registering a factory for a forge.
2. Resolving a factory by normalized forge identity.
3. Creating a client using the supplied authentication context.
4. Verifying that the created client's forge matches the requested forge.
5. Retaining ownership of created clients.
6. Closing owned clients during asynchronous disposal.

A provider factory must not return a client for a different forge.

Provider registration should be explicit. A forge must not be advertised as
supported merely because the registry can represent its identifier.

## 10. Provider-specific contracts

Some operations are inherently provider-specific and cannot yet be expressed
as portable domain operations.

The separate provider protocols currently cover:

- Installation management.
- Low-level pagination.
- Raw API access.

These interfaces are intended for adapter and infrastructure boundaries.
Common workflows should prefer normalized capability protocols.

Raw API access must not become the default integration path for new
provider-neutral application functionality.

## 11. Error handling

The VCS error hierarchy provides a common error boundary.

Capability validation uses `require_capability()`. Forge validation uses
`require_forge_match()`.

Implementations should distinguish between:

- Unsupported capabilities.
- Forge identity mismatches.
- Provider authentication failures.
- Provider transport or API failures.
- Missing resources.

Callers should not need to inspect provider-specific exception classes to
understand common VCS contract failures.

## 12. Migration boundaries

The VCS architecture is being introduced incrementally.

### Phase 1 — Architecture foundation

Establish canonical identity, capability protocols, normalized models,
authentication boundaries, typed errors, registry contracts, tests, and
architecture documentation.

### Phase 2 — GitHub adapter

Move the existing GitHub implementation behind the provider contracts.
Preserve GitHub App authentication, OAuth, token handling, pagination,
retries, rate limits, and existing API behavior.

#### Phase 2 implementation notes

- `GitHubClient` is the GitHub transport and keeps the existing behavior.
  `app/github/client.py` re-exports it until Phase 4.
- `GitHubAdapter` implements the capability and provider-specific protocols
  on top of the transport and is what the registry creates. Application
  startup creates it through the registry, which also closes it. Workflows
  still use the adapter's transport.
- A config's `repo` accepts an optional `github:` prefix. `ConfigLoader`
  takes a forge when loading or invalidating, and caches each forge
  separately.
- The running application is GitHub only. Webhooks, the scheduler and PR
  health load configuration with the default forge. A load's forge comes from
  where the event came from, not from the config file, which is read from that
  forge. Adding a second adapter includes passing it through those callers.
- A config provider may report a missing file as `None` or
  `VcsNotFoundError`. `RepoConfig.repo` accepts one namespace level; nested
  namespaces come with the first forge that has them.
- A looked-up installation is cached for five minutes and dropped when GitHub
  refuses a request. Files over 1 MB are read through the Git blob API.
- List operations return complete results or raise, including at GitHub's
  limits of 3000 files and 250 commits per pull request.
- Protocol methods take no installation identifier. The adapter uses the
  `github_installation_id` credential if present, and otherwise looks the
  installation up from the repository or team, with the transport's retry
  policy and one lookup per scope. `get_user` has no scope, so the adapter
  advertises `contributors.read` only when the credential is present. It does
  not borrow another repository's installation.
- `get_file_content` returns base64 for every forge.
- Normalized operations raise `VcsError` subclasses. Provider-specific
  installation, pagination and raw API methods raise transport errors.
- OAuth sign-in and account sync (`app/auth/`) keep calling GitHub directly.
  They authenticate users rather than the App, so moving them is deferred.

Phase 3 must resolve these differences before migrating workflows:

- `Contributor` has no account type; `PullRequest` has no mergeability fields.
- `list_issues` has no sort order and excludes pull requests.
- Webhook dispatch does not yet identify the sending forge.

### Phase 3 — Application and data migration

Migrate application consumers to provider-neutral interfaces, introduce
canonical repository persistence, normalize webhook dispatch, and preserve
existing GitHub workflow behavior.

### Phase 4 — Validation and stabilization

Run provider contract tests, migration and regression tests, validate
backward compatibility, and remove temporary compatibility paths after
migration is verified.

These phases are deliberately separate. The presence of Phase 1 contracts
does not mean that Phase 2, Phase 3, or Phase 4 is complete.

## 13. Adding a future provider

A future provider adapter should:

1. Normalize its forge instance identifier.
2. Implement the minimum `VCSClient` lifecycle contract.
3. Advertise only capabilities it actually supports.
4. Implement the relevant composable capability protocols.
5. Validate repository and team forge identity before requests.
6. Map provider responses into normalized models.
7. Keep authentication and webhook verification provider-specific.
8. Register a factory with `VCSClientRegistry`.
9. Pass the reusable provider contract tests.
10. Document unsupported capabilities and provider-specific limitations.

A provider must not be described as supported until its adapter and
applicable integration tests are implemented.

## 14. Scope limitations

This foundation does not itself deliver:

- A functioning GitLab, Gitea, or Forgejo adapter.
- Full migration of all application workflows.
- A central canonical repositories database table.
- Migration of all repository-scoped records to repository foreign keys.
- Complete normalized webhook dispatch across all event types.
- Cross-forge contributor account linking.
- Removal of all existing GitHub compatibility paths.

Those items belong to the subsequent migration and stabilization work
described in the VCS architecture issue.
