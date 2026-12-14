# LokaAI API

LokaAI API is a self-hosted FastAPI backend for chat over an organization's documentation, policies, products, and projects. It stores conversation history in PostgreSQL and uses an AI harness to search connected sources, ask clarifying questions, and return answers with source links.

OpenCode is the included harness. Administrators can configure the assistant, connect knowledge sources, choose a model, and manage access from the companion web application or the API.

## Contents

- [Quick start](#quick-start)
- [Deploy with Coolify](#deploy-with-coolify)
- [Architecture](#architecture)
- [First-time setup](#first-time-setup)
- [Knowledge connectors](#knowledge-connectors)
- [API walkthrough](#api-walkthrough)
- [Endpoint reference](#endpoint-reference)
- [Operations](#operations)
- [Development](#development)

## Quick start

Install Docker with the Compose plugin. Building the images requires access to the container and package registries and to the published OpenCode and Scalar assets.

For a new installation, copy the environment template from the backend directory.

```sh
cp .env.example .env
```

Fill in the five secret values in `.env`. You can generate independent values with the following command and copy its output into the corresponding fields. For an existing installation, keep the existing secrets and Compose project name.

```sh
python3 - <<'PY'
from base64 import urlsafe_b64encode
from secrets import token_bytes, token_urlsafe

for key in ("POSTGRES_PASSWORD", "OPENCODE_PASSWORD", "ADMIN_TOKEN", "KNOWLEDGE_CONFIG_TOKEN"):
    print(f"{key}={token_urlsafe(40)}")
print(f"ADMIN_SECRET_KEY={urlsafe_b64encode(token_bytes(32)).decode()}")
PY
```

| Variable | Purpose |
| --- | --- |
| `POSTGRES_PASSWORD` | Password for the Compose PostgreSQL database. |
| `OPENCODE_PASSWORD` | Password FastAPI uses to authenticate to OpenCode. |
| `ADMIN_TOKEN` | Sign-in credential for the single administrator. Use at least 32 characters. |
| `ADMIN_SECRET_KEY` | Fernet key for encrypted connector and router credentials. Keep the same key when restoring the database. |
| `KNOWLEDGE_CONFIG_TOKEN` | Internal authentication token for the connector processes. Use at least 32 characters and a different value from `ADMIN_TOKEN`. |
| `API_PORT` | Optional host port for FastAPI. Defaults to `8000`. |
| `POSTGRES_PORT` | Optional host port for PostgreSQL. Defaults to `5432`. |
| `COMPOSE_PROJECT_NAME` | Optional override for the Compose project name. Defaults to `product-knowledge`. Use the existing name when upgrading to retain the installed volumes. |

Start the services and check the backend.

```sh
docker compose up --build -d
docker compose ps
curl -fsS http://127.0.0.1:8000/health
```

- [Scalar API documentation](http://127.0.0.1:8000/docs)
- [OpenAPI schema](http://127.0.0.1:8000/openapi.json)
- [Backend health](http://127.0.0.1:8000/health)

The companion web application runs as its own Compose project. For local Docker, its Compose override joins this project's default network so Nginx can reach `http://api:8000`. If you set a custom backend `COMPOSE_PROJECT_NAME`, use `<backend-project>_default` as the dashboard's `BACKEND_DOCKER_NETWORK`. [Product Knowledge Dashboard](https://github.com/sirizqi/Product-Knowledge-Dashboard#run-with-docker)

## Deploy with Coolify

Choose the **Docker Compose** build pack and set the Compose file to `/docker-compose.yml`. Set the five required environment variables listed in the quick start. In **Domains**, assign the API domain to the `api` service with container port `8000`, for example `https://api.example.com:8000`. The public endpoint uses standard HTTPS, so clients can check `https://api.example.com/health`. [Coolify Compose domain configuration](https://coolify.io/docs/applications/builds/docker-compose#configure-domains)

The base Compose file uses Docker's internal network. Local Compose loads `docker-compose.override.yml` automatically and publishes the optional loopback ports for FastAPI and PostgreSQL.

Create a separate Coolify application for the dashboard and set its `CHAT_BACKEND_URL` to the API's public HTTPS origin, such as `https://api.example.com`. [Dashboard deployment guide](https://github.com/sirizqi/Product-Knowledge-Dashboard#deploy-with-coolify)

## Architecture

| Service | Responsibility |
| --- | --- |
| `api` | FastAPI authentication, administration, conversation storage, agent orchestration, Scalar documentation, and Server-Sent Events (SSE). |
| `db` | PostgreSQL 16 for users, sessions, conversations, configuration, activity, and indexed knowledge documents. |
| `opencode` | AI harness that runs the assistant and scope classifier, connects to model providers, and loads MCP tools. |
| `connector-verifier` | Separate process for administrator-initiated connection checks. It reads saved credentials through the internal API and runs independently of OpenCode. |

```mermaid
flowchart LR
    Browser["Web client or API client"] --> API["FastAPI"]
    API --> DB["PostgreSQL"]
    API --> Harness["AI harness · OpenCode"]
    API --> Verifier["Connector verifier"]
    Harness --> Models["Model provider or router"]
    Harness --> Sources["Connected knowledge sources"]
    Verifier --> Sources
```

Compose services communicate on the internal network using their service names. The local override binds FastAPI and PostgreSQL to the host loopback interface.

## First-time setup

1. **Sign in as administrator.** Open the web application's `/admin` route or call `POST /auth/admin/login` in Scalar. **Harness AI** shows the active runtime, version, and loaded MCP servers.
2. **Select a model.** Open **Model AI**, connect a provider if needed, select a tool-capable chat model, test it, and save. The deployment fallback is defined in the [OpenCode configuration](docker/opencode/opencode.jsonc).
3. **Connect knowledge sources.** Open **Konektor** (Connectors), choose a platform, enter its credentials and scope, and test the connection. Fresh installations show all supported platforms with zero connections.
4. **Set the assistant's policy.** Open **Agent** to define the assistant's name, persona, scope, answer language and style, source strategy, citation display, and escalation message.
5. **Create a user.** Open **Pengguna** (Users) to create an email and password account or issue a chat token. Users access their own conversations. Administrators can read users' conversation history and have a separate chat workspace.

### Model providers and routers

The available sign-in methods come from the running OpenCode installation. Follow the browser sign-in or device code flow when the provider offers it. If the admin dialog requests a callback URL after a localhost redirect, copy the full URL from the browser address bar. Use an API key for providers that expose that method.

Add a custom router using `openai-compatible` for Chat Completions or `anthropic-compatible` for Messages. A router profile contains a name, base URL, API key, and model IDs. The URL must be reachable from the OpenCode container. For a router running on the Docker Desktop host, use `host.docker.internal` and the router's port. A router model needs tool calling to use MCP knowledge sources. Select another active model before deleting a router that is in use.

### Assistant behavior

The assistant uses the latest question and recent conversation turns to determine scope. It asks one clarifying question when an additional detail would help it find evidence. When the material cannot verify an answer, the assistant uses the configured fallback and can direct the user to an escalation team.

| Strategy | Behavior |
| --- | --- |
| `tools` | Searches enabled tool connections. With both Outline and Azure DevOps configured, factual answers require evidence from both platforms in the same turn. A workspace with one platform can use evidence from that platform. |
| `context` | Uses stable text and a source URL supplied by the administrator. Configure a knowledge owner, update date, and maximum source age when needed. |
| `rag` | Splits administrator-provided documents into chunks, computes multilingual embeddings locally with FastEmbed, and retrieves relevant chunks from PostgreSQL. A maximum source age can exclude older documents. |

For real-time questions, configure an enabled external MCP connection as the agent's `live_connector`. It must return a matching record that the chat audience can access. The assistant uses the configured fallback when the live connector is unavailable or cannot verify the result.

Evidence verification still runs when citation display is disabled. The first RAG indexing operation downloads the embedding model into the `embedding-cache` volume. Chat inference uses the selected model provider.

LokaAI is the default application name, browser title, and assistant display name. **Branding** controls the application name, sidebar title and description, icon, browser title, and favicon. The browser title and favicon also apply to Scalar. To change the assistant's display name, use **Agent**.

## Knowledge connectors

The backend seeds the platform catalog in PostgreSQL. Each platform can have multiple connections. Workspace users share access to configured knowledge sources through the assistant, so use credentials and scopes that match the intended chat audience.

| Platform | Main configuration | Scope |
| --- | --- | --- |
| Outline | HTTPS MCP URL and API key | Documents available to the credential |
| Azure DevOps | Organization and personal access token (PAT) | Optional list of projects |
| Jira Cloud | Atlassian site URL, email, and API token | Optional project keys |
| Confluence Cloud | Atlassian site URL, email, and API token | Optional space keys |
| Trello | API key and token | Optional board IDs |
| Plane | API key and workspace | Optional project ID and self-hosted API and web URLs |
| Notion | Integration token | Pages shared with the integration |
| GitHub Issues | Token and repository list | Repositories in `owner/repo` format |
| Monday.com | API token and board IDs | One to eight numeric board IDs |
| Asana | Personal access token and project IDs | One to eight numeric project IDs |
| ClickUp | API token and list IDs | One to eight numeric list IDs |
| [Linear](https://linear.app/developers/graphql) | Personal API key | Issues in an optional team UUID |
| [Taiga](https://docs.taiga.io/api.html#searches) | Bearer token, web URL, API base ending in `/api/v1` | Stories, tasks, and issues across up to eight project IDs |
| [Wrike](https://developers.wrike.com/reference/getfolderssingletasks) | Bearer token and regional API base ending in `/api/v4` | Tasks in a folder or project and its descendants |
| [Teamwork.com](https://apidocs.teamwork.com/docs/teamwork/v3/tasks/get-projects-api-v3-projects-project-id-tasks-json) | Site URL and API key | Tasks across up to eight project IDs |
| [Slite](https://developers.slite.com/reference/searchnotes) | API key | Notes under an optional parent note ID |
| [Tettra](https://support.tettra.com/api-overview/api-endpoint-search) | API key and team ID | Pages visible to the credential |
| [GitBook](https://gitbook.com/docs/developers/gitbook-api/api-reference/spaces/space-content) | Personal access token and space ID | Pages in the specified space |
| [Docsio](https://docsio.co/features) | Published documentation site URL | Public pages listed in the site's `llms.txt` |
| [Zendesk](https://developer.zendesk.com/api-reference/help_center/help-center-api/help_center_search/) | Zendesk site URL, email, and API token | Published Help Center articles |
| [Helpjuice](https://help.helpjuice.com/API/performing-a-search) | Knowledge base URL and API key | Published articles visible to the credential |
| [Bloomfire](https://community.bloomfire.com/api/documentation/) | Community URL and bearer token | Posts, optionally scoped to a group ID |
| [Zoho Desk](https://desk.zoho.com/DeskAPIDocument) | Regional Desk URL, OAuth access token, organization ID, and department ID | Published knowledge-base articles. Renew the access token when it expires. |
| [AFFiNE](https://affine.pro/mcp) | Workspace MCP URL and bearer credential | Documents visible to the credential in one AFFiNE Cloud or self-hosted workspace |
| External MCP | HTTPS endpoint, search tool, query argument, and optional bearer token | Scope enforced by the MCP server |

Jira and Confluence are configured separately. Set `ATLASSIAN_CLOUD_ID` when the connection uses the centralized Atlassian API. Run a connection test after editing credentials or scope. The backend clears the previous test result when the configuration changes.

Built-in connectors run through the read-only MCP gateway. They query provider APIs or, for Docsio, read the published site index and its pages. For example, use `https://api.taiga.io/api/v1` and `https://tree.taiga.io` for Taiga Cloud. Use `https://www.wrike.com/api/v4` or your regional equivalent for Wrike. For Zoho Desk use the regional Desk origin, such as `https://desk.zoho.com`, and a token with `Desk.search.READ` and `Desk.articles.READ` scopes. If the Zoho article response omits the full link, set `ZOHO_DESK_HELP_URL` to the help center's article path prefix, such as `https://example.zohodesk.com/portal/en/kb/articles`. Wrike and Teamwork.com search across up to three pages of tasks per scope. Vendor plans and credential permissions determine which content is available.

### Configure connectors through the API

Use `GET /admin/connector-platforms` to discover platform IDs and form fields. Give each connection a unique ID. The following body creates a Notion connection with `PUT /admin/connectors/team-notion`.

```json
{
  "kind": "builtin",
  "provider": "notion",
  "settings": {"NOTION_TOKEN": "<notion-integration-token>"},
  "enabled": true
}
```

Use `PATCH /admin/connectors/{name}` for Outline and Azure DevOps. Use an `outline_` or `azure_devops_` prefix for new connection IDs. Outline takes `url` and `token`. Azure DevOps takes `organization`, `token`, and optionally `projects` as a JSON array. The PAT can be supplied directly or as base64-encoded `username:PAT`. To reuse a credential, send `credential_from` with an existing connection ID on the same platform. Outline credential sharing applies to connections on the same host.

For an external MCP source, use `PUT /admin/connectors/{name}` with the following kind and fields.

```json
{
  "kind": "mcp",
  "url": "https://mcp.example.com/mcp",
  "tool": "search_pages",
  "query_argument": "query",
  "enabled": true
}
```

The server must support Streamable HTTP, and the search tool must declare `readOnlyHint: true`. The result must contain records with `title`, `url`, and `content`. Use `bearer_token` when the server requires one. Leave it out to keep a saved token for the same host, or send `null` to remove it.

### Connect an AFFiNE workspace

In AFFiNE, open **Settings → Integrations → MCP Server** and create a read-only credential. In LokaAI, open **Konektor → AFFiNE**. Paste the workspace endpoint and the credential without the `Bearer` prefix, then save and test the connection. The cloud endpoint looks like `https://app.affine.pro/api/workspaces/<workspace-id>/mcp`. For a self-hosted installation, use the HTTPS endpoint shown by AFFiNE and enable its AI features.

The AFFiNE connector searches the workspace with `doc_search` and reads matching documents with `read_document`. Results include links to the original workspace pages. Each workspace can have its own connection and credential. [AFFiNE workspace MCP setup](https://affine.pro/mcp)

## API walkthrough

These examples use `curl` and `jq`. Run them in the same shell and use the API port configured for your installation.

```sh
API_URL=http://127.0.0.1:8000
```

### 1. Sign in as administrator and create a user

Set `ADMIN_TOKEN` in your shell to the value from the local backend configuration. Exchange it for an admin session and create a user with a unique email address.

```sh
ADMIN_SESSION=$(jq -n --arg token "${ADMIN_TOKEN:?Set ADMIN_TOKEN first}" '{token: $token}' |
  curl -fsS -H 'Content-Type: application/json' --data-binary @- "$API_URL/auth/admin/login" |
  jq -er '.access_token')

USER_EMAIL='reader@example.com'
USER_PASSWORD='replace-with-a-strong-password'

jq -n --arg email "$USER_EMAIL" --arg password "$USER_PASSWORD" \
  '{name: "Workspace Reader", email: $email, password: $password}' |
  curl -fsS -H "Authorization: Bearer $ADMIN_SESSION" \
    -H 'Content-Type: application/json' --data-binary @- "$API_URL/admin/users"
```

Replace the example email and password with the account details you intend to use.

### 2. Get a user session

```sh
USER_SESSION=$(jq -n --arg email "$USER_EMAIL" --arg password "$USER_PASSWORD" \
  '{email: $email, password: $password}' |
  curl -fsS -H 'Content-Type: application/json' --data-binary @- "$API_URL/auth/login" |
  jq -er '.access_token')
```

Users with a chat token can exchange it through `POST /auth/token/login` by sending the issued token in the `Authorization: Bearer` header. The response includes an `access_token` and `expires_at`. Use the session token for the following chat requests.

### 3. Create a conversation and submit a question

```sh
CONVERSATION_ID=$(curl -fsS -H "Authorization: Bearer $USER_SESSION" \
  -H 'Content-Type: application/json' --data '{"title":"Onboarding"}' \
  "$API_URL/conversations" | jq -er '.id')

TURN=$(curl -fsS -H "Authorization: Bearer $USER_SESSION" \
  -H 'Content-Type: application/json' --data '{"question":"Where is the onboarding guide?"}' \
  "$API_URL/conversations/$CONVERSATION_ID/turns")
EVENTS_URL=$(printf '%s\n' "$TURN" | jq -er '.events_url')
```

Turn submission returns `202 Accepted` with the turn ID and a relative `events_url`. Supply a client-generated UUID as `request_id` to make a request idempotent. Omit it to have the server generate the ID. Reuse the UUID only when retrying the same question in the same conversation. Use a new UUID for a new question or a fresh attempt after a failed turn.

### 4. Read the answer stream and history

```sh
curl -fsS -N -H "Authorization: Bearer $USER_SESSION" \
  -H 'Accept: text/event-stream' "$API_URL$EVENTS_URL"

curl -fsS -H "Authorization: Bearer $USER_SESSION" \
  "$API_URL/conversations/$CONVERSATION_ID/turns?limit=30&offset=0" | jq
```

Use streaming `fetch()` in a browser client so you can send the bearer token in the request header. The stream sends keepalive comments while processing, then one terminal event.

| Event | Payload |
| --- | --- |
| `done` | `status`, `answer`, `sources`, `model`, and `reply_type`. A completed turn can contain a clarification or fallback. |
| `failed` | `code`, `message`, and optional UTC `retry_at`. A rate-limited model returns `model_rate_limited`. |

Display the model as `provider/model` or `provider/model#variant` when metadata is available. `reply_type` can be `answer`, `clarification`, `unverified`, `greeting`, or `out_of_scope`. Older turns can have a null type or model. A new conversation has an empty turn list. The `answer` field is null while a turn is running or after failure.

A conversation permits one running turn at a time. Disconnecting from SSE leaves the turn running. Reopen the same `events_url` to retrieve its final event. After a dependency failure or rate limit clears, submit a fresh turn to run the question again.

## Endpoint reference

See [Scalar](http://127.0.0.1:8000/docs) for request and response schemas. Send protected requests with `Authorization: Bearer <access_token>`. In Scalar, choose **AdminBearer** for administration and **ChatBearer** for conversations.

### Public, authentication, and chat

| Method and path | Purpose |
| --- | --- |
| `GET /health` | Check PostgreSQL and the active AI harness. |
| `GET /settings` | Read branding and the assistant display name. |
| `POST /auth/login` | Sign in with email and password. |
| `POST /auth/token/login` | Exchange an issued chat token for a user session. |
| `DELETE /auth/session` | Revoke the current user session. |
| `POST /auth/admin/login` | Exchange `ADMIN_TOKEN` for an admin session. |
| `DELETE /auth/admin/session` | Revoke the current admin session. |
| `GET /me` | Read the signed-in user's account profile. |
| `GET /conversations` | List the caller's active conversations, with pinned conversations first. |
| `POST /conversations` | Create a conversation. |
| `PATCH /conversations/{conversation_id}` | Rename or pin an owned conversation. Send `title`, `pinned`, or both. |
| `DELETE /conversations/{conversation_id}` | Hide an owned conversation as a user, or permanently delete it as an admin. |
| `GET /conversations/{conversation_id}/turns` | List visible turns, newest first. Use `pinned_only=true` for pinned turns. |
| `POST /conversations/{conversation_id}/turns` | Submit a question and get the event stream URL. |
| `PATCH /conversations/{conversation_id}/turns/{turn_id}` | Pin or unpin a question and its answer with `{"pinned": true}` or `{"pinned": false}`. |
| `DELETE /conversations/{conversation_id}/turns/{turn_id}` | Hide a turn as a user, or permanently delete it as an admin. |
| `GET /conversations/{conversation_id}/turns/{turn_id}/events` | Read the turn's SSE stream. |

User sessions expire after seven days and admin sessions expire after 24 hours. A chat token used directly as a bearer token has a seven-day window from issuance. It can still be exchanged for a user session after that window unless revoked. For legacy API integrations, `ADMIN_TOKEN` can authenticate admin endpoints directly. Rotating it invalidates existing admin sessions.

Lists of conversations, turns, and activity support `limit` and `offset`. Conversation and turn objects include `pinned_at` and `deleted_at`. Owner history and the assistant's subsequent chat context exclude soft-deleted content. The admin history includes it by default and accepts `include_deleted=false`.

A successful deletion returns `204`. If a turn is running, deletion returns `409`. Permanent deletion removes chat records and associated harness sessions that the application tracks. A harness cleanup failure returns `503` and keeps the database records for a retry. Activity metadata such as event type, time, and IDs remains available to administrators.

### Administration

| Method and path | Purpose |
| --- | --- |
| `PUT /admin/branding` | Update the application name, icon, browser title, favicon, `sidebar_title`, and `sidebar_description`. Use `null` to reset either sidebar field to its default. Omit a sidebar field to preserve its saved value. |
| `GET /admin/users`, `POST /admin/users` | List or create users. Add `include_deleted=true` to include deleted accounts. |
| `PATCH /admin/users/{user_id}`, `DELETE /admin/users/{user_id}` | Edit or delete a user. |
| `POST /admin/users/{user_id}/token`, `DELETE /admin/users/{user_id}/token` | Issue, rotate, or revoke a chat token. A newly issued token is returned once. |
| `GET /admin/users/{user_id}/conversations` | Read a user's conversations. |
| `GET /admin/users/{user_id}/conversations/{conversation_id}/turns` | Read a user's turn history. |
| `DELETE /admin/users/{user_id}/conversations/{conversation_id}` | Permanently delete a user's conversation, including a soft-deleted conversation. |
| `DELETE /admin/users/{user_id}/conversations/{conversation_id}/turns/{turn_id}` | Permanently delete a user's question and its answer. |
| `GET /admin/activity` | Read activity events. Filters include `user_id`, `role`, and `action`. `X-Total-Count` gives the number of matching events. |
| `GET /admin/analytics` | Read activity, response latency, answer outcomes, and model usage. `days` accepts 1–90 UTC calendar days and defaults to 30. |
| `GET /admin/harness` | Inspect the active harness, version, and runtime MCP servers. |
| `GET /admin/connector-platforms` | Read the platform catalog, setup fields, and connections grouped by platform. |
| `GET /admin/connectors` | Read saved connector records and their check status. |
| `PATCH /admin/connectors/{name}`, `DELETE /admin/connectors/{name}/override` | Configure or remove an Outline or Azure DevOps connection. |
| `PUT /admin/connectors/{name}`, `DELETE /admin/connectors/{name}` | Save or remove a built-in connector or external MCP connection. |
| `POST /admin/connectors/{name}/test` | Test read access to a connection and record the outcome. |
| `GET /admin/agents`, `PUT /admin/agents/{agent_id}` | Read or update the assistant and scope classifier. Send `instructions` and optionally `policy` for `product-knowledge`. |
| `DELETE /admin/agents/{agent_id}/override` | Restore the agent's built-in instructions. |
| `GET /admin/agents/product-knowledge/documents`, `POST /admin/agents/product-knowledge/documents` | List or index RAG documents. |
| `GET /admin/agents/product-knowledge/documents/{document_id}`, `PUT /admin/agents/product-knowledge/documents/{document_id}`, `DELETE /admin/agents/product-knowledge/documents/{document_id}` | Read, replace, or delete an indexed document. |
| `GET /admin/ai` | Read the active model and available providers and models. |
| `POST /admin/ai/model/test`, `PUT /admin/ai/model`, `DELETE /admin/ai/model` | Test a model, select it for future turns, or restore the deployment default. |
| `POST /admin/ai/providers/{integration_id}/key` | Connect a provider using an API key. |
| `POST /admin/ai/providers/{integration_id}/oauth` | Start OAuth using the selected method ID. |
| `GET /admin/ai/providers/{integration_id}/oauth/{attempt_id}` | Read the OAuth attempt status. |
| `POST /admin/ai/providers/{integration_id}/oauth/{attempt_id}/complete` | Submit the authorization code or callback URL requested by OpenCode. |
| `DELETE /admin/ai/providers/{integration_id}/oauth/{attempt_id}` | Cancel an OAuth attempt. |
| `GET /admin/ai/routers`, `PUT /admin/ai/routers/{slug}`, `DELETE /admin/ai/routers/{slug}` | List, save, or delete custom model router profiles. |

Account deletion revokes user access and retains history for administrators. A deleted account's email can be used to create a new account with a different ID. Activity events store metadata about login, conversation, and turn events. Read the question and answer text through the conversation history endpoints.

## Operations

Keep `.env` out of source control. The backend hashes account passwords with Argon2id and stores hashes of issued tokens. Connector and router credentials are encrypted with `ADMIN_SECRET_KEY`. The selected model receives the question, recent conversation context, and relevant source material to generate a response.

### Persistence and backups

| Volume | Data |
| --- | --- |
| `postgres-data` | Accounts, chat history, agent settings, encrypted connector and router credentials, activity, documents, and embeddings. |
| `opencode-data` | OpenCode sessions and provider sign-in credentials. |
| `embedding-cache` | Local embedding model files. |
| `opencode-router-config` | In-memory runtime configuration regenerated by FastAPI from PostgreSQL. |

Back up PostgreSQL and the OpenCode data volume. Store `ADMIN_SECRET_KEY` securely with the deployment configuration so restored connector and router credentials can be decrypted. The following command uses the database container's local client to create a PostgreSQL backup.

```sh
backup="product-knowledge-$(date +%Y%m%d-%H%M%S).dump"
docker compose exec -T db pg_dump -U product_knowledge -d product_knowledge -Fc > "$backup"
```

`docker compose down` stops the stack and retains its named volumes. `docker compose down -v` removes the volumes and their data. To connect a local PostgreSQL client, use host `127.0.0.1`, the configured `POSTGRES_PORT`, database and username `product_knowledge`, and `POSTGRES_PASSWORD`.

Run one FastAPI replica with the bundled Compose setup. API startup marks interrupted turns as failed. The next turn can rebuild recent conversation context from PostgreSQL.

### Troubleshooting

| Symptom | What to check |
| --- | --- |
| Health returns `503` | Check `docker compose ps` and `docker compose logs --tail 100 api db opencode`. Health depends on PostgreSQL and the harness. |
| PostgreSQL connection refused | Check that the database service is running, the configured host port is free, and the client uses `127.0.0.1` from the host. |
| Turn history is empty or the answer is null | Submit a question if the conversation has no turns. Open the turn's event stream to see whether it completed or failed. |
| Turn submission returns `409` | Wait for the active turn to finish or check whether the request ID already belongs to another question or conversation. |
| Stream returns `model_rate_limited` | Check the selected provider and model in **Model AI**. Retry after `retry_at` if supplied. |
| Connector test fails | Check the token's read permissions, organization or project scope, and endpoint reachability. Review `docker compose logs --tail 100 connector-verifier`. |
| The assistant cannot verify an answer | Check the selected strategy, source coverage, and freshness limits. Tool mode with both Outline and Azure DevOps configured requires relevant evidence from both. |
| Browser stream stalls behind a proxy | Disable buffering for SSE and allow the turn to finish before the proxy closes the response. |

## Development

The API container uses Python 3.13. Run the test suite from the backend checkout with dependencies installed.

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
node --test tests/*.test.mjs
```

For the PostgreSQL integration tests, use the running Compose database. The tests create and clean up their own schema.

```sh
docker compose run --rm --no-deps -e CHAT_TEST_POSTGRES_HOST=db \
  -v "$PWD:/src:ro" --workdir /src --entrypoint python api -m unittest discover -s tests -v
```

| Path | Responsibility |
| --- | --- |
| [`app/main.py`](app/main.py) | Application lifecycle, conversations, agent turns, and SSE. |
| [`app/harness.py`](app/harness.py) | Shared AI harness contract. |
| [`app/harnesses.py`](app/harnesses.py) | Runtime registration and harness diagnostics. |
| [`app/opencode.py`](app/opencode.py) | OpenCode adapter, prompt execution, and evidence verification. |
| [`app/connector_catalog.py`](app/connector_catalog.py) | Catalog seed definitions and connector setup fields. |
| [`app/schema.sql`](app/schema.sql) | PostgreSQL schema and startup migrations. |
| [`docker/opencode`](docker/opencode) | OpenCode image, default agent configuration, MCP tools, and verifier build target. |
| [`tests`](tests) | Coverage for agent policy, source verification, and platform catalog separation. |

To extend the harness layer, implement the `AIHarness` contract and register the runtime adapter in `app/harnesses.py`. Provider OAuth and model management currently use OpenCode-specific APIs. To add a built-in knowledge platform, extend the catalog and its read-only adapter in [`connectors.mjs`](docker/opencode/knowledge/connectors.mjs).
