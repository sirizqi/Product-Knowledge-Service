import assert from "node:assert/strict";
import test from "node:test";
import { makeConnectors } from "../docker/opencode/knowledge/connectors.mjs";

const apiKey = "fixture-key";
const body = "Testing returns a source document.";
const web = "https://workspace.example.com";

const fixtures = [
  ["linear", { LINEAR_API_KEY: apiKey, LINEAR_TEAM_ID: "team-id" }, {
    "api.linear.app/graphql": (options) => {
      assert.equal(options.method, "POST");
      assert.equal(options.headers.Authorization, apiKey);
      const { query, variables } = JSON.parse(options.body);
      assert.match(query, /searchIssues\(/);
      assert.equal(variables.team, "team-id");
      return { data: { searchIssues: { nodes: [{ title: "Linear issue", url: "https://linear.app/fixture/issue/TEST-1", description: body }] } } };
    },
  }],
  ["taiga", {
    TAIGA_API_URL: "https://api.taiga.io/api/v1", TAIGA_WEB_URL: "https://tree.taiga.io", TAIGA_TOKEN: apiKey, TAIGA_PROJECT_IDS: "1",
  }, {
    "api.taiga.io/api/v1/projects/1": { slug: "fixture" },
    "api.taiga.io/api/v1/search": { tasks: [{ id: 1 }] },
    "api.taiga.io/api/v1/tasks/1": { subject: "Taiga task", ref: 2, description: body },
  }],
  ["wrike", {
    WRIKE_API_URL: "https://www.wrike.com/api/v4", WRIKE_TOKEN: apiKey, WRIKE_FOLDER_ID: "fixture-folder",
  }, {
    "www.wrike.com/api/v4/folders/fixture-folder/tasks": { data: [{ title: "Wrike task", permalink: web + "/task/1", description: body }] },
  }],
  ["teamwork", { TEAMWORK_URL: web, TEAMWORK_API_KEY: apiKey, TEAMWORK_PROJECT_IDS: "1" }, {
    "workspace.example.com/projects/api/v3/projects/1/tasks.json": { tasks: [{ id: 1, name: "Teamwork task", description: body }] },
  }],
  ["slite", { SLITE_API_KEY: apiKey }, {
    "api.slite.com/v1/search-notes": { hits: [{ id: "a" }] },
    "api.slite.com/v1/notes/a": { title: "Slite note", url: web + "/note/a", content: body },
  }],
  ["tettra", { TETTRA_API_KEY: apiKey, TETTRA_TEAM_ID: "1" }, {
    "app.tettra.co/api/teams/1/search": (_options, url) => {
      assert.equal(url.searchParams.get("api_key"), apiKey);
      return { success: true, pages: [{ title: "Tettra page", url: web + "/page/1", content: JSON.stringify({ blocks: [{ text: body }] }) }] };
    },
  }],
  ["gitbook", { GITBOOK_TOKEN: apiKey, GITBOOK_SPACE_ID: "fixture" }, {
    "api.gitbook.com/v1/spaces/fixture/search": { items: [{ id: "p", title: "GitBook page", urls: { app: web + "/page/p" } }] },
    "api.gitbook.com/v1/spaces/fixture/content/page/p": (_options, url) => {
      assert.equal(url.searchParams.get("format"), "markdown");
      return { markdown: body };
    },
  }],
  ["docsio", { DOCSIO_URL: web }, {
    "workspace.example.com/llms.txt": new Response("# Docs\n- [Testing](https://outside.example.com/example)\n- [Testing](./guide)"),
    "workspace.example.com/guide": new Response(`<main><script>ignored</script><p>${body}</p></main>`),
  }],
  ["zendesk", { ZENDESK_URL: web, ZENDESK_EMAIL: "test@example.com", ZENDESK_API_TOKEN: apiKey }, {
    "workspace.example.com/api/v2/help_center/articles/search.json": {
      results: [{ title: "Zendesk article", html_url: web + "/hc/articles/1", body }, { draft: true }],
    },
  }],
  ["helpjuice", { HELPJUICE_URL: web, HELPJUICE_API_KEY: apiKey }, {
    "workspace.example.com/api/v3/search": { searches: [{ id: 1, is_published: true }, { id: 2, is_published: false }] },
    "workspace.example.com/api/v3/articles": { articles: [] },
    "workspace.example.com/api/v3/articles/1": { article: { name: "Helpjuice article", url: "/guide", answer: [{ body_txt: body }] } },
  }],
  ["bloomfire", { BLOOMFIRE_URL: web, BLOOMFIRE_TOKEN: apiKey, BLOOMFIRE_GROUP_ID: "10" }, {
    "workspace.example.com/api/v2/semantic-search/content": [
      { type: "post", group_id: 10, name: "Bloomfire post", url: web + "/posts/1", post_body: `<p>${body}</p>` },
      { type: "post", group_id: 20 },
    ],
  }],
  ["zoho_desk", {
    ZOHO_DESK_URL: web, ZOHO_DESK_TOKEN: apiKey, ZOHO_DESK_ORG_ID: "2", ZOHO_DESK_DEPARTMENT_ID: "1",
  }, {
    "workspace.example.com/api/v1/articles/search": { data: [{ id: "a", departmentId: "1", status: "Published" }, { id: "b", departmentId: "2" }] },
    "workspace.example.com/api/v1/articles/a": { title: "Zoho article", departmentId: "1", status: "Published", webUrl: web + "/kb/a", answer: body },
  }],
];

for (const [name, env, responses] of fixtures) {
  test(`${name} reads a search result with content and a citation URL`, async () => {
    const fetcher = async (input, options) => {
      const url = new URL(input);
      const caller = responses[url.host + url.pathname];
      assert.ok(caller, `Unexpected request to ${url.host}${url.pathname}`);
      assert.equal(options.redirect, "error");
      if (name !== "linear") assert.equal(options.method ?? "GET", "GET");
      const data = typeof caller === "function" ? caller(options, url) : caller;
      return data instanceof Response ? data.clone() : Response.json(data);
    };

    const search = makeConnectors(env, fetcher)[name];
    await (search.verify ? search.verify() : search("connection verification", 1));
    const matches = await search("Testing", 2);
    assert.equal(matches.length, 1);
    const [match] = matches;
    assert.ok(match.title);
    assert.match(match.url, /^https:\/\//);
    assert.equal(match.content, body);
  });
}
