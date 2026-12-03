# Testing plan

This document describes how SERA is tested, what exists today, and what is planned.

## Principles

- **Offline by default.** PR tests need no AWS credentials or network access. AWS calls go to [moto](https://docs.getmoto.org/), Redis to fakeredis, and Bedrock and MCP calls to fakes. The backend suite runs with `pytest-socket` (`--disable-socket`), so a test that accidentally reaches a real endpoint fails immediately.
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

# Frontend
cd frontend
npm ci
npm test                           # all tests, once
npm run test:watch                 # rerun on change
npm run coverage                   # with coverage

# End-to-end (from frontend/, after `uv sync --group dev` in backend/)
npx playwright install chromium    # once
npm run e2e                        # starts both servers, runs the browser journeys
```

```bash
# CloudFormation templates, deploy manifest and shell scripts (needs shellcheck installed)
uv run --project cloudformation/checks --locked python cloudformation/checks/check_infra.py
```

`frontend/package-lock.json` is committed. If you change dependencies, regenerate it on Linux (for example in a container) so it keeps the native packages Vite and Sass need on every platform.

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

## Frontend test setup

Frontend tests use [Vitest](https://vitest.dev/) with jsdom, [React Testing Library](https://testing-library.com/docs/react-testing-library/intro/) and [MSW](https://mswjs.io/). They sit next to the code as `*.test.js(x)`. Shared helpers are in `frontend/src/test/`:

| File | Purpose |
|------|---------|
| `setup.js` | Starts the MSW server. A request without a handler fails the test. Resets handlers and the cached CSRF token after each test. |
| `server.js` | The MSW server, `api(path)` (matches both the `apiClient` base URL and relative `/api` calls), and `record()` to capture requests. |
| `classification.js` | Serves the file classification config from `backend/config/config-template.json`, the same way `file_routes.py` does. |

Cloudscape components with portals, such as `Select`, are driven with `@cloudscape-design/components/test-utils/dom`.

## End-to-end test setup

`npm run e2e` (in `frontend/`) runs the Playwright journeys in `frontend/e2e/`. Playwright starts two servers on the local development ports:

- **Backend, `backend/tests/e2e_server.py` on port 5001:** the real Flask app with moto (versioned bucket, as in production), fakeredis and the test config from `conftest.py`. Three test-only parts sit around it:
  - a scripted model in place of Bedrock. By default it echoes the user's message;
  - a fake ALB that turns the `e2e_user` cookie into the `x-amzn-oidc-data` header, as the ALB does after Cognito sign-in;
  - a control API under `/__e2e__/` for model scripts, the requests the model received, support relationships, and reading objects from the bucket.
  CloudFront signing uses a throwaway key and the domain `cdn.e2e.test`.
- **Frontend on port 7001:** the production build served by `vite preview`, with `/api` proxied to the backend.

`frontend/e2e/fixtures.js` aborts every browser request that isn't to localhost, and answers presigned S3 and CloudFront URLs from the moto bucket. Each test uses its own users, so tests don't share chats. Model scripts are keyed by a phrase in the user's message.

## CI

All workflows live in `.github/workflows/`. They run on PRs and pushes to `main` when their paths change, use read-only permissions, and pin actions by commit SHA. A new push to a PR cancels that PR's older run; runs on `main` always finish.

| Workflow | What it runs |
|----------|--------------|
| `backend.yml` | `uv sync --locked`, then pytest with a coverage report |
| `mcp-servers.yml` | `uv sync --locked`, the tool-contract check, and pytest when a `tests/` folder exists. Runs only for servers whose files changed; changes to shared files (`mcp_servers/scripts/`, `tool_contract.json`, `backend/config/`, the workflow itself) or a manual run test all 9 servers. |
| `e2e.yml` | The Playwright journeys in Chromium, with the backend harness and the production frontend build. Runs when `frontend/` or `backend/` changes. Uploads the Playwright report when a test fails. |
| `infra.yml` | `cloudformation/checks/check_infra.py`: the manifest, parameter and export checks, cfn-lint, and shellcheck. Runs when `cloudformation/` or any `.sh` file changes. |
| `frontend.yml` | `npm ci`, the Vitest suite, and `npm run build`. Also runs when `backend/config/config-template.json` changes, because the tests use its classification rules. Lint runs but doesn't block yet. |

Because `uv sync --locked` runs against each lockfile, dependency bumps such as Dependabot PRs now get an install check, an import check and a tool-registration check.

## Phases

### Phase 1: Foundation (done)
- Moved pytest and the lint tools to dev dependency groups in the backend and the service-validation server.
- Added the backend fixtures and smoke tests for the app factory, security headers, CSP and CSRF.
- Added a first suite for the auth decorators (`login_required`, `role_required`, and the role matrix) and the first chat model tests.
- Replaced the two broken service-validation test files with a suite for the current `validate_aws_services` API.
- Added the MCP tool-contract check and the three CI workflows.

### Phase 2: Security and access control (done)
- **Every `/api` route, enumerated from Flask's route table:**
  - Anonymous requests get 401, and users without a SERA role get 403. Only the listed public endpoints are exempt.
  - State-changing routes reject requests without a CSRF token, except the documented exemptions.
  - Valid tokens are accepted, and tokens from another session are rejected.
- **Chat-scoped routes** (chat, documents, files and signed URLs, diagram code, SA review, Nova Act):
  - A seller with no relationship to the chat, and an SA who doesn't support its owner, are refused.
  - Refused writes leave the DynamoDB table byte-for-byte unchanged.
  - The owner and a supporting SA are allowed where the design says so.
- **SA review workflow:** only a supporting SA can start a review, and only the reviewing SA can act on its copy.
- **Support relationships:** sellers can only add or remove supporters on their own account. Member IDs and roles are validated.
- **Nova Act:** the localhost exemption can't be triggered with `X-Forwarded-For` or `X-Real-IP`. Job status needs access to the chat.
- **Login flow:**
  - `return_to` never redirects off-site (12 known payloads).
  - OAuth2 `state` is required, must match, expires after 10 minutes and is single-use.
  - Group mapping works. ALB native-Cognito groups come from the user pool, not the token.
  - Logout clears the ALB and session cookies.
- `_validate_version_id`.
- **Uploads**, through `DocumentProcessor.upload_file_objects_to_s3`, which handles files sent with chat messages:
  - Only allowed extensions are stored, with a case-insensitive check against the configured list. Double extensions and files without an extension are skipped.
  - Filenames are made safe and can't escape `<chat_id>/uploads/`.
  - Objects are encrypted and tagged, and their content type comes from the extension.
  - Files over the Bedrock limits aren't sent to Bedrock.
  - The `/upload` route rejects requests with no file, an empty filename or a blocked extension.

Each access check was mutation-tested: removing it makes a test fail, unless a second check still blocks the request.

Out of scope for phase 2:
- **SAML in the app** (`saml_provider.py`): SAML is supported through Cognito, which the ALB and OAuth2 tests cover. The in-app SAML provider isn't tested.
- **`sow_routes` and `admin_routes`**: both are disabled in `app.py`. `admin_routes` is a stub. `sow_routes` needs its own security review before it's re-enabled, and tests should come with that work.

### Phase 3: Backend coverage
Split into four PRs.

**3a: config and models (done)**
- **`app_config`:**
  - `load_config` with a missing file, invalid JSON or missing required keys.
  - `config-template.json` contains every required key.
  - Getter defaults, the run mode, and the extension allowlist.
- **Personas:**
  - Every persona is well-formed.
  - Group restrictions apply.
  - `/api/personas` lists only active, allowed personas and never returns system prompts.
- **`User`:** role helpers, names, dict round trip, and support-based access.
- **`chat`:**
  - save, get and list, with pagination and non-chat records skipped;
  - messages, including IDs, structured content and citations;
  - stage, name, feedback and pricing instructions;
  - the document lifecycle and review status;
  - the review queue;
  - delete, which removes only the chat's own S3 folder and its SA copy;
  - WAFR metadata.
- **Support relationships and chat variables:** add, remove and list. Variables merge, and the stage is kept separate.
- **SA review workflow, against versioned S3:**
  - The copy is created with its S3 files and rewritten references.
  - All four end actions, and the valid state transitions between them.
  - Approved documents, notifications, merge and dismiss.

Not covered: `chat_context.py`, which nothing calls.

**3b: services (done)**
- **`document_processor`:**
  - Bedrock content blocks for every supported type, filename cleanup, citations only when enabled, and notes for oversized or unsupported files.
  - S3 presigned URLs: always for the configured bucket, with the configured expiry.
  - CloudFront signed URLs, with the signature checked against a test RSA key pair.
  - Local uploads, including the delete-after-upload setting.
- **Message enhancers** for each persona: file links, inline images, the POC funding document list and the WAFR auto-fetch hint. The tool registry.
- **`chat_service` helpers:** response deduplication, classification mapping, system messages, extracting variables and diagram code from responses, and chat listing, including hiding finished SA copies.
- **Token usage logging** (S3 partition layout), **audit logging**, **notification emails** (recipients, subjects and links).
- **`db_service`:** CRUD, query order, scan pagination, coach config and the chat-to-user lookup.
- **`FileContentReader`.**
- **The ElastiCache IAM token,** compared field by field with botocore's `SigV4QueryAuth`.

Not covered: `chat_service.process_user_message_stream`, which moves to 3c, and two functions nothing calls: `chat_service.send_message` and `update_chat_with_bot_id`.

**3c: `bedrock_service` (done)**
- **Helpers:**
  - POC file type priority (UI classification, message text, default, keywords, extension) and POC parameter preparation.
  - Conversation truncation, per-chat token tracking, the throttling wait animation.
  - Tool result validation, including the critical WAFR tools, the friendly error messages, fabricated-WAFR-content detection and citation formatting.
  - `store_document_and_create_reference`.
- **Request building:** message conversion, system prompt rules, tools, guardrails, native and manual prompt variables, and truncation of long histories.
- **The streaming loop, against a scripted `converse_stream` fake (`tests/bedrock_fakes.py`):**
  - Text streaming and token logging.
  - Throttling retries with the configured delay, and the retry limit. Other API errors.
  - Tool calls: input assembled from fragments, the result sent back with the matching `toolUseId`, chained tools, and embedded tool errors.
  - Failed tools stop with a friendly message, and missing MCP is reported.
  - The 50-cycle limit, and the max-tokens retry and its limit.
  - Generated documents are stored and referenced, never shown as S3 URLs.
  - Diagram failures, the built-in stage tool, and service-definition replacement.

Not covered yet: the tool handlers tied to specific MCP servers (WAFR result compression, pricing calculator links, CloudFormation, WAFR report content). They're planned with the MCP servers in phase 4.

**3d: routes, including the chat message flow (done)**
- **The message flow:** `POST /api/chats/<id>/messages` runs `chat_service.process_user_message_stream` against the Bedrock fake. Tests cover the text round trip, variables saved from the reply, tool use shown compactly, uploaded files stored and sent to Bedrock, POC funding files kept out of Bedrock, and an SA working in a review copy.
- **Chats:** create (including camelCase input and option objects), list with pagination and stage filters, the SA review queue, recent chats, single-chat read, stage, rename, delete, the new-message poll, feedback and SA feedback, and the approval ZIP download.
- **Documents and files:** listing, download rules for approved, unapproved and uploaded documents, approval, CloudFront and S3 signed URLs (including version IDs, SA copy keys and `..` paths), diagram code, and the file classification config.
- **SA review, WAFR and Nova Act:** request, cancel, start, preview, actions, merge and dismiss; WAFR enhanced content and its access check; Nova Act job start and status.
- Request validation and status codes on each of these endpoints.

Not covered: `sow_routes` and `admin_routes` (out of scope, see phase 2).

### Phase 4: MCP servers (done)
Split into several PRs, one or two servers each. The tests call each server's own code the way the tool does, with moto for S3 and DynamoDB, botocore stubs for other AWS APIs, and no network (`pytest-socket`). Each server's `uv.lock` was regenerated with the test dependencies added to its dev group.

**4a: diagram, CloudFormation generation, cost analysis (done)**
- **Diagram:**
  - The code scanner: syntax errors with line numbers, each dangerous-call pattern, bandit findings and metrics.
  - `generate_diagram`: rendering with real Graphviz, one output file named `diagram.png`, a `filename=` inside the code can't redirect the output, unknown icons, timeouts, and the S3 upload with versioning and metadata.
  - The S3 helpers, the examples, the icon catalog and the request model.
  - CI installs Graphviz for this server only.
- **CloudFormation generation:**
  - The validator against a stubbed CloudFormation API: error codes, the suggestions for each known error message, summary and cost estimate.
  - The tools: input checks, the first error is returned and nothing is stored, valid templates go to S3 with metadata, list, download of a version, and the workflow instructions.
- **Cost analysis:**
  - Cost parsing and the totals table, base cost strategies, the 12-month projections, the markdown and CSV reports, the report stored in S3, and the report built from a scraped pricing page.
  - The Terraform and CDK analyzers on small projects on disk, the pricing helpers, and the pricing report S3 functions.
  - The tool wrappers and the Price List API error path.

**4b: SOW generator (done)**
- The models and `calculate_sow_costs`: hours, labor and additional costs, custom and configured rates.
- Template rendering for the standard migration and modernization templates (escaping, filters, appendices), the DOCX generator read back with python-docx (title, headings, tables, margins, the diagram image), and the PDF generator.
- `generate_sow_document` end to end against moto S3 and DynamoDB: every validation error, the stored DOCX, HTML and metadata, costs from the shipped `SOW_CONFIG`, appendices from existing chat documents, new versions, the metadata saved on the chat, and `read_sow_document` and `modify_sow_document`.

**4c: funding wizard and funding reviewer (done)**
- **Funding wizard:** ISV and SPI detection, the required-answer checks and the ISV clarification flow in `get_funding_eligibility`, and the generate, read and edit tools against moto S3 (key, metadata, versions, one document per chat).
- **Funding reviewer:** file types from content and extension, size and type validation, configuration parsing and validation, the Bedrock request content (documents, images, CSV, safe file names), response parsing and the narrative, retries against a scripted Bedrock, the URL analysis tool against moto S3 (metadata names are normalized, missing fields are passed on, a launched opportunity is flagged), the S3 manager and the health check.
- A stale `pytest.ini` in the funding reviewer server, which stopped pytest from reading `pyproject.toml`, was removed.

**4d: pricing calculator and service validation (done)**
- **Pricing calculator:** the service lookup against the shipped definitions (and small fake ones), the instruction generator against a scripted Bedrock (generation, validation, fallbacks and errors), the name replacement for the calculator page, and the tools.
- **Service validation:** the documentation search and read tools and the alternatives search, with the HTTP layer replaced by `httpx.MockTransport` (URL checks, truncation and offsets, HTTP and connection errors).

**4e: WAFR server (done)**
- The aggregation tool: the overall score, risk thresholds, score scale handling, the capability matrix, top recommendations, the accepted input forms and the errors for missing or malformed pillars.
- The pillar assessment against the real capability mapper and scorer (more security services give a higher score, risk levels, at most five recommendations, caching, cleaning of service names).
- Document analysis with a fake analysis engine (type detection, auto-fetch for a chat, graceful degradation) and the infrastructure-as-code evidence extractor for CloudFormation and Terraform.
- The report tool against moto S3, with the stored DOCX read back.
- The Well-Architected API client is replaced in these tests, because it retries for many seconds when the network is blocked.

**4f: backend side of MCP (done)**
- The MCP client and server manager run against a small fake MCP server over stdio (`backend/tests/fake_mcp_server.py`): tool listing and mapping, the Bedrock tool format, calls and errors, `${}` expansion in server env, a server that prints to stdout, a server that fails to start, chat ID injection and metadata for the document tools.
- The tool result handlers in the streaming loop (deferred from phase 3c): compression of the three WAFR results, pricing instructions and the pricing link call, SOW storage, CloudFormation file results and the WAFR report content call.

### Phase 5: Frontend (done)
- Vitest, React Testing Library and MSW, and a `package-lock.json` generated on Linux. CI uses `npm ci`.
- **Services:**
  - `apiClient`: the CSRF header on state-changing requests, uploads, response parsing, errors, the CSRF refresh and retry, the 401 retry, and the sign-in redirect.
  - `csrf.js` caching and `dateUtils`.
  - File classification: config caching and errors, rule matching by priority keyword, keyword and extension, when to ask the user, required-type validation, select options, extension checks, and signed-URL requests.
- **Components:**
  - `ProtectedRoute`: the spinner, the page for signed-in users, and the sign-in redirect.
  - `IsolatedChatInput`: sending with the button and Enter, Shift+Enter, blank input, attached files, locked states, placeholders.
  - `FileClassificationModal`: file list, POC requirements, missing required types, choosing a type, the summary.
  - `SANotification`: which statuses show, accept, dismiss, failures.
  - `ConversationStage`: stage and review labels and buttons for every review status, request and cancel with comments, polling, and the SA actions in a review copy, including the documents sent for approval and the customer cancelling.
  - `Approvals`: ordering, ZIP download, and the details dialog.

Not covered yet: the large pages (`ChatPage`, `HomePage`, `AllChatsPage`, the review pages) and `ChatToolbar`, `Documents` and `DocumentPreviewModal`. Overall frontend line coverage is about 20%. Phase 7 covers the main journeys end to end.

### Phase 6: Infrastructure (done)
`cloudformation/checks/check_infra.py` runs offline, in CI and locally:
- **Manifest and parameters,** the way `deploy-sera.sh` uses them:
  - every template in `deploy-manifest.json` exists;
  - the manifest passes only parameters the template declares, and every parameter without a default;
  - each value in `parameters.json` exists or has a template default, and matches `AllowedValues`, `AllowedPattern` and length limits. `Export:` values and the generated CloudFront keys are skipped.
- **Cross-stack references:** every `Fn::ImportValue` names an export from an earlier stack in the deployment order, and no export name is used twice.
- **cfn-lint** on every template in the manifest. Errors fail the check; warnings are printed. Per-template rule skips are listed in `CFN_LINT_IGNORES` with the reason.
- **shellcheck** at error severity on every tracked `.sh` file and on the EC2 UserData scripts, with CloudFormation substitutions filled in.

The script prints notes for templates that aren't in the manifest (`10-cognito.yaml`, `11-load-balancer.yaml`) and for `parameters.json` keys no stack uses.

### Phase 7: End-to-end and live
**Browser journeys (done):** Playwright in Chromium against the local stack described in [End-to-end test setup](#end-to-end-test-setup):
- **Sign in:** an anonymous visitor is sent to sign in; a seller sees the home page; a user without a SERA role is refused.
- **Chat:** start a chat, stream a reply, and find it again after a reload; the stage indicator follows the model.
- **Upload:** an attached file is stored, sent to the model, listed under Documents, and downloads through a signed CloudFront URL; POC funding files the rules are unsure about open the classification dialog, and the backend receives the user's choice.
- **SA review:** a seller requests a review, the SA takes it from the queue and approves it as-is, and the seller sees the result and downloads the approved documents as a ZIP.

Not planned yet: a nightly or manual `live` suite that runs golden conversations against real Bedrock and checks tool choice per stage and the output structure. It needs an AWS account with model access and credentials for CI.
