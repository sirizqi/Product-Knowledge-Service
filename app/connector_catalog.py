from typing import Literal

from pydantic import BaseModel, Field


class ConnectorField(BaseModel):
    key: str
    label: str
    type: Literal["text", "url", "email", "password"] = "text"
    optional: bool = False


class ConnectorPlatform(BaseModel):
    id: str
    label: str
    kind: Literal["core", "builtin", "mcp"]
    fields: list[ConnectorField] = Field(default_factory=list)
    numeric_scope: str | None = None
    api_host_field: str | None = Field(default=None, exclude=True)


def builtin(platform_id: str, label: str, fields: list[ConnectorField], numeric_scope: str | None = None,
            api_host_field: str | None = None):
    return ConnectorPlatform(id=platform_id, label=label, kind="builtin", fields=fields, numeric_scope=numeric_scope,
                             api_host_field=api_host_field)


ATLASSIAN_FIELDS = [
    ConnectorField(key="ATLASSIAN_SITE_URL", label="URL situs", type="url"),
    ConnectorField(key="ATLASSIAN_EMAIL", label="Email Atlassian", type="email"),
    ConnectorField(key="ATLASSIAN_API_TOKEN", label="Token API", type="password"),
    ConnectorField(key="ATLASSIAN_CLOUD_ID", label="Cloud ID", optional=True),
]

PLATFORMS = [
    ConnectorPlatform(id="outline", label="Outline", kind="core", fields=[
        ConnectorField(key="url", label="URL Outline MCP", type="url"),
        ConnectorField(key="token", label="API key Outline", type="password", optional=True),
        ConnectorField(key="credential_from", label="Koneksi untuk berbagi kredensial", optional=True),
    ]),
    ConnectorPlatform(id="azure_devops", label="Azure DevOps", kind="core", fields=[
        ConnectorField(key="organization", label="Organisasi Azure DevOps"),
        ConnectorField(key="projects", label="Proyek Azure DevOps", optional=True),
        ConnectorField(key="token", label="Personal access token", type="password", optional=True),
        ConnectorField(key="credential_from", label="Koneksi untuk berbagi kredensial", optional=True),
    ]),
    builtin("jira", "Jira Cloud", [
        *ATLASSIAN_FIELDS, ConnectorField(key="JIRA_PROJECTS", label="Project key (pisahkan dengan koma)", optional=True),
    ]),
    builtin("confluence", "Confluence Cloud", [
        *ATLASSIAN_FIELDS, ConnectorField(key="CONFLUENCE_SPACES", label="Space key (pisahkan dengan koma)", optional=True),
    ]),
    builtin("trello", "Trello", [
        ConnectorField(key="TRELLO_API_KEY", label="API key", type="password"),
        ConnectorField(key="TRELLO_TOKEN", label="Token Trello", type="password"),
        ConnectorField(key="TRELLO_BOARD_IDS", label="ID board (pisahkan dengan koma)", optional=True),
    ]),
    builtin("plane", "Plane", [
        ConnectorField(key="PLANE_API_KEY", label="API key", type="password"),
        ConnectorField(key="PLANE_WORKSPACE", label="Workspace"),
        ConnectorField(key="PLANE_PROJECT_ID", label="ID proyek", optional=True),
        ConnectorField(key="PLANE_API_URL", label="URL API", type="url", optional=True),
        ConnectorField(key="PLANE_WEB_URL", label="URL web", type="url", optional=True),
    ]),
    builtin("notion", "Notion", [ConnectorField(key="NOTION_TOKEN", label="Token integrasi", type="password")]),
    builtin("github", "GitHub Issues", [
        ConnectorField(key="GITHUB_ISSUE_TOKEN", label="Token GitHub", type="password"),
        ConnectorField(key="GITHUB_ISSUE_REPOS", label="Repositori (owner/repo, pisahkan dengan koma)"),
    ]),
    builtin("monday", "Monday.com", [
        ConnectorField(key="MONDAY_API_TOKEN", label="Token API Monday.com", type="password"),
        ConnectorField(key="MONDAY_BOARD_IDS", label="ID board (pisahkan dengan koma)"),
    ], numeric_scope="MONDAY_BOARD_IDS"),
    builtin("asana", "Asana", [
        ConnectorField(key="ASANA_TOKEN", label="Personal access token Asana", type="password"),
        ConnectorField(key="ASANA_PROJECT_IDS", label="ID proyek (pisahkan dengan koma)"),
    ], numeric_scope="ASANA_PROJECT_IDS"),
    builtin("clickup", "ClickUp", [
        ConnectorField(key="CLICKUP_API_TOKEN", label="Token API ClickUp", type="password"),
        ConnectorField(key="CLICKUP_LIST_IDS", label="ID list (pisahkan dengan koma)"),
    ], numeric_scope="CLICKUP_LIST_IDS"),
    builtin("linear", "Linear", [
        ConnectorField(key="LINEAR_API_KEY", label="API key", type="password"),
        ConnectorField(key="LINEAR_TEAM_ID", label="ID tim (UUID)", optional=True),
    ]),
    builtin("taiga", "Taiga", [
        ConnectorField(key="TAIGA_API_URL", label="URL API", type="url"),
        ConnectorField(key="TAIGA_WEB_URL", label="URL web", type="url"),
        ConnectorField(key="TAIGA_TOKEN", label="Bearer token", type="password"),
        ConnectorField(key="TAIGA_PROJECT_IDS", label="ID proyek (pisahkan dengan koma)"),
    ], numeric_scope="TAIGA_PROJECT_IDS", api_host_field="TAIGA_API_URL"),
    builtin("wrike", "Wrike", [
        ConnectorField(key="WRIKE_API_URL", label="URL API", type="url"),
        ConnectorField(key="WRIKE_TOKEN", label="Bearer token", type="password"),
        ConnectorField(key="WRIKE_FOLDER_ID", label="ID folder atau proyek"),
    ], api_host_field="WRIKE_API_URL"),
    builtin("teamwork", "Teamwork.com", [
        ConnectorField(key="TEAMWORK_URL", label="URL situs", type="url"),
        ConnectorField(key="TEAMWORK_API_KEY", label="API key", type="password"),
        ConnectorField(key="TEAMWORK_PROJECT_IDS", label="ID proyek (pisahkan dengan koma)"),
    ], numeric_scope="TEAMWORK_PROJECT_IDS", api_host_field="TEAMWORK_URL"),
    builtin("slite", "Slite", [
        ConnectorField(key="SLITE_API_KEY", label="API key", type="password"),
        ConnectorField(key="SLITE_PARENT_NOTE_ID", label="ID dokumen induk", optional=True),
    ]),
    builtin("tettra", "Tettra", [
        ConnectorField(key="TETTRA_API_KEY", label="API key", type="password"),
        ConnectorField(key="TETTRA_TEAM_ID", label="ID tim"),
    ]),
    builtin("gitbook", "GitBook", [
        ConnectorField(key="GITBOOK_TOKEN", label="Personal access token", type="password"),
        ConnectorField(key="GITBOOK_SPACE_ID", label="ID space"),
    ]),
    builtin("docsio", "Docsio", [ConnectorField(key="DOCSIO_URL", label="URL dokumentasi terbit", type="url")]),
    builtin("zendesk", "Zendesk", [
        ConnectorField(key="ZENDESK_URL", label="URL situs", type="url"),
        ConnectorField(key="ZENDESK_EMAIL", label="Email Zendesk", type="email"),
        ConnectorField(key="ZENDESK_API_TOKEN", label="Token API", type="password"),
    ], api_host_field="ZENDESK_URL"),
    builtin("helpjuice", "Helpjuice", [
        ConnectorField(key="HELPJUICE_URL", label="URL situs", type="url"),
        ConnectorField(key="HELPJUICE_API_KEY", label="API key", type="password"),
    ], api_host_field="HELPJUICE_URL"),
    builtin("bloomfire", "Bloomfire", [
        ConnectorField(key="BLOOMFIRE_URL", label="URL situs", type="url"),
        ConnectorField(key="BLOOMFIRE_TOKEN", label="Bearer token", type="password"),
        ConnectorField(key="BLOOMFIRE_GROUP_ID", label="ID grup", optional=True),
    ], api_host_field="BLOOMFIRE_URL"),
    builtin("zoho_desk", "Zoho Desk", [
        ConnectorField(key="ZOHO_DESK_URL", label="URL API", type="url"),
        ConnectorField(key="ZOHO_DESK_TOKEN", label="OAuth access token", type="password"),
        ConnectorField(key="ZOHO_DESK_ORG_ID", label="ID organisasi"),
        ConnectorField(key="ZOHO_DESK_DEPARTMENT_ID", label="ID departemen"),
        ConnectorField(key="ZOHO_DESK_HELP_URL", label="URL daftar artikel pusat bantuan", type="url", optional=True),
    ], api_host_field="ZOHO_DESK_URL"),
    builtin("affine", "AFFiNE", [
        ConnectorField(key="AFFINE_MCP_URL", label="URL MCP", type="url"),
        ConnectorField(key="AFFINE_MCP_TOKEN", label="Bearer token", type="password"),
    ], api_host_field="AFFINE_MCP_URL"),
    ConnectorPlatform(id="mcp", label="MCP eksternal", kind="mcp", fields=[
        ConnectorField(key="url", label="URL MCP", type="url"),
        ConnectorField(key="tool", label="Tool pencarian"),
        ConnectorField(key="query_argument", label="Nama argumen pencarian", optional=True),
        ConnectorField(key="bearer_token", label="Bearer token", type="password", optional=True),
    ]),
]
BUILTINS = {platform.id: platform for platform in PLATFORMS if platform.kind == "builtin"}


async def seed_connector_platforms(conn):
    await conn.executemany(
        """INSERT INTO connector_platforms (id, position, definition) VALUES ($1, $2, $3)
           ON CONFLICT (id) DO UPDATE SET position = excluded.position, definition = excluded.definition""",
        [(platform.id, order, platform.model_dump_json()) for order, platform in enumerate(PLATFORMS)],
    )
