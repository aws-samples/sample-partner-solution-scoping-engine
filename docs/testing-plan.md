# Testing plan

This document describes how SERA is tested, what exists today, and what is planned.

## Principles

- **Offline by default.** PR tests need no AWS credentials or network access. AWS calls go to [moto](https://docs.getmoto.org/), Redis to fakeredis, and Bedrock and MCP calls to fakes.
- **Live tests are opt-in.** Tests that call real AWS are marked `@pytest.mark.live`. CI runs `pytest -m "not live"`.
- **Bug fixes come with tests.** A change that fixes a bug includes a test that would have caught it. Report security issues through the process in [CONTRIBUTING.md](../CONTRIBUTING.md#security-issue-notifications), not in tests, docs or public issues.
- **Coverage targets:** 70% overall for the backend, and 90% for `backend/middleware/` and `backend/services/auth_service.py`. Coverage is reported in CI but doesn't block merges until the baseline is in place.

## Running tests

```bash
# Backend
cd backend
uv sync --group dev
uv run pytest                      # all offline tests
uv run pytest --cov                # with coverage

# One MCP server
cd mcp_servers/src/aws-service-validation-mcp-server
uv sync --all-groups
uv run pytest

# Check that an MCP server still exposes the tools the backend calls
cd mcp_servers/src/<server>
uv run python ../../scripts/check_tool_contract.py <server>
```

## Backend test fixtures

`backend/tests/conftest.py` provides:

| Fixture | Purpose |
|---------|---------|
| `test_config` (autouse) | Loads `config-template.json` plus test overrides into `CustomerConfig`. The git-ignored `config.json` is never read. Tests may change the returned dict. |
| `fake_aws_credentials` (autouse) | Fake credentials, with profile and config files disabled. |
| `reset_module_singletons` (autouse) | Clears cached DynamoDB clients and the auth service between tests. |
| `aws` | moto with the chats and support-relationship tables (schemas from `cloudformation/07-dynamodb.yaml`), the upload bucket, and the Flask secret. |
| `fake_mcp` | Stubs `MCPServerManager.initialize` and `execute_tool`, so no MCP server process starts. |
| `app`, `client` | `create_app()` with all of the above and CSRF disabled. |
| `csrf_app` | The same app with CSRF enforced. |
| `as_user` | `as_user(email, groups)` returns the ALB `x-amzn-oidc-data` header for that user. |

## CI

All workflows live in `.github/workflows/`. They run on PRs and pushes to `main` when their paths change, use read-only permissions, and pin actions by commit SHA. A new push to a PR cancels that PR's older run; runs on `main` always finish.

| Workflow | What it runs |
|----------|--------------|
| `backend.yml` | `uv sync --locked`, then pytest with a coverage report |
| `mcp-servers.yml` | `uv sync --locked`, the tool-contract check, and pytest when a `tests/` folder exists. Runs only for servers whose files changed; changes to shared files (`mcp_servers/scripts/`, `tool_contract.json`, `backend/config/`, the workflow itself) or a manual run test all 9 servers. |
| `frontend.yml` | `npm install` and `npm run build`. Lint runs but doesn't block yet. |

Because `uv sync --locked` runs against each lockfile, dependency bumps such as Dependabot PRs now get an install check, an import check and a tool-registration check.

## Phases

### Phase 1: Foundation (done)
- Moved pytest and the lint tools to dev dependency groups in the backend and the service-validation server.
- Added the backend fixtures and smoke tests for the app factory, security headers, CSP and CSRF.
- Added a first suite for the auth decorators (`login_required`, `role_required`, and the role matrix) and the first chat model tests.
- Replaced the two broken service-validation test files with a suite for the current `validate_aws_services` API.
- Added the MCP tool-contract check and the three CI workflows.

### Phase 2: Security and access control
- Ownership checks on every chat, file, document and SA review route: user A must not reach user B's data, and SAs only reach sellers they support (`support_relationship`).
- `file_routes._validate_version_id`, signed URL scoping, and upload validation (extensions, size, filenames).
- `nova_act_routes._localhost_or_login_required`, including attempts to spoof it with `X-Forwarded-For`.
- `oauth2_provider` and `saml_provider`: callback handling, rejection of bad, expired or wrong-audience tokens, and group mapping.
- CSRF on every state-changing endpoint, with the documented exemptions only.
- The acceptance criteria for re-enabling `sow_routes` and `admin_routes`.

### Phase 3: Backend coverage
- **Config:** `app_config` loading, required keys, and defaults. `PersonaManager` access rules.
- **Models, using moto:** `chat`, `chat_variables`, `chat_context`, `sa_review` (including the versioned S3 copy), and `support_relationship`.
- **Services:** `document_processor`, `message_processor` enhancers, `tool_registry`, `chat_service` (deduplication and variable extraction), `token_usage_logger`, `audit_service`, and `notification_service`.
- **`bedrock_service`:** the pure helpers first (truncation, token tracking, tool validation, citations, WAFR fabrication check). Then `send_message_stream` with a scripted `converse_stream` event sequence, including tool-use round trips and throttling retries.
- **Routes:** request validation, status codes and response shapes for every blueprint.

### Phase 4: MCP servers
- Logic tests per server:
  - SOW cost and model totals, and template rendering.
  - Funding eligibility and ISV/SPI detection.
  - Pricing service lookup.
  - The Terraform and CDK analyzers.
  - WAFR data processing and risk scoring.
  - The diagram code scanner.
  - CloudFormation validation.
- Document generation (SOW and WAFR DOCX/PDF), with structural checks on headings and tables and odd-HTML inputs.
- `MCPClient` and `MCPServerManager` against one or two real servers over stdio: connecting, tool mapping, cleanup timers, and crash recovery.

### Phase 5: Frontend
- Vitest, React Testing Library and MSW.
- **Services:** `apiClient` (errors and the CSRF header), `fileService` classification rules, `csrf.js`, and `dateUtils`.
- **Components:** `ProtectedRoute`, `FileClassificationModal`, `IsolatedChatInput`, `ConversationStage`, `SANotification`, and the approval flow.
- Prerequisite: commit a `package-lock.json` generated on Linux.

### Phase 6: Infrastructure
- `cfn-lint` and `checkov` (or `cfn-guard`) on `cloudformation/*.yaml`.
- `shellcheck` on the deploy scripts.
- A consistency check between `deploy-manifest.json`, `parameters.json` and the template parameters.

### Phase 7: End-to-end and live
- Playwright journeys against a local stack with a fake LLM: sign in, chat and stream a reply, upload and classify a file, request and approve an SA review, and download a document.
- A nightly, manual `live` suite that runs golden conversations against real Bedrock and checks tool choice per stage and the output structure.
