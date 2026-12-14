import { list, webBase, record, plainHtml, scopedTasks, numericScopes, request } from "./adapter-utils.mjs";
import { makeAdditionalConnectors } from "./additional-connectors.mjs";

const encode = encodeURIComponent;

function richText(nodes) {
  return (nodes ?? []).flatMap(node =>
    node.plain_text ?? node.text ?? richText(node.content)
  ).join(" ");
}

export function makeConnectors(env, fetcher = fetch) {
  const connectors = makeAdditionalConnectors(env, fetcher);
  const get = (url, headers, query) => request(fetcher, url, headers, undefined, query);
  const post = (url, headers, body) => request(fetcher, url, headers, body);

  if (env.ATLASSIAN_SITE_URL && env.ATLASSIAN_EMAIL && env.ATLASSIAN_API_TOKEN) {
    const site = webBase(env.ATLASSIAN_SITE_URL);
    const headers = { Authorization: "Basic " + Buffer.from(env.ATLASSIAN_EMAIL + ":" + env.ATLASSIAN_API_TOKEN).toString("base64") };
    const products = list(env.ATLASSIAN_PRODUCTS || "jira,confluence");
    if (products.includes("jira")) {
      const base = env.ATLASSIAN_CLOUD_ID ? "https://api.atlassian.com/ex/jira/" + encode(env.ATLASSIAN_CLOUD_ID) : site;
      const projects = list(env.JIRA_PROJECTS);
      connectors.jira = async (query, limit) => {
        const search = /^[a-z][a-z0-9]*-\d+$/i.test(query)
          ? "key = " + JSON.stringify(query.toUpperCase())
          : "text ~ " + JSON.stringify(query);
        const scope = projects.length ? " AND project in (" + projects.map(v => JSON.stringify(v)).join(", ") + ")" : "";
        const data = await post(base + "/rest/api/3/search/jql", headers, {
          jql: search + scope, maxResults: limit, fields: ["summary", "description", "status"],
        });
        return data.issues.map(issue => record(
          issue.fields.summary, site + "/browse/" + encode(issue.key),
          richText(issue.fields.description?.content), issue.fields.status?.name,
        ));
      };
    }
    if (products.includes("confluence")) {
      const base = env.ATLASSIAN_CLOUD_ID ? "https://api.atlassian.com/ex/confluence/" + encode(env.ATLASSIAN_CLOUD_ID) : site;
      const spaces = list(env.CONFLUENCE_SPACES);
      connectors.confluence = async (query, limit) => {
        const scope = spaces.length ? " AND space in (" + spaces.map(v => JSON.stringify(v)).join(", ") + ")" : "";
        const data = await get(base + "/wiki/rest/api/search", headers, {
          cql: "type = page AND text ~ " + JSON.stringify(query) + scope, limit,
        });
        return data.results.map(page => {
          const path = page.url.startsWith("/spaces/") ? "/wiki" + page.url : page.url;
          const url = new URL(path, site);
          if (url.origin !== new URL(site).origin) return null;
          return record(page.title, url.href, plainHtml(page.excerpt));
        }).filter(Boolean);
      };
    }
  }

  if (env.TRELLO_API_KEY && env.TRELLO_TOKEN) {
    const boards = list(env.TRELLO_BOARD_IDS);
    const headers = {
      Authorization: "OAuth oauth_consumer_key=" + JSON.stringify(env.TRELLO_API_KEY)
        + ", oauth_token=" + JSON.stringify(env.TRELLO_TOKEN),
    };
    connectors.trello = async (query, limit) => {
      const data = await get("https://api.trello.com/1/search", headers, {
        query, modelTypes: "cards", card_fields: "name,desc,shortUrl,idBoard",
        cards_limit: limit, ...(boards.length && { idBoards: boards.join(",") }),
      });
      return data.cards.filter(card => !boards.length || boards.includes(card.idBoard))
        .map(card => record(card.name, card.shortUrl, card.desc));
    };
  }

  if (env.PLANE_API_KEY && env.PLANE_WORKSPACE) {
    const api = webBase(env.PLANE_API_URL || "https://api.plane.so");
    const site = webBase(env.PLANE_WEB_URL || (api === "https://api.plane.so" ? "https://app.plane.so" : api));
    const workspace = encode(env.PLANE_WORKSPACE);
    const base = api + "/api/v1/workspaces/" + workspace;
    const headers = { "X-API-Key": env.PLANE_API_KEY };
    connectors.plane = async (query, limit) => {
      const project = env.PLANE_PROJECT_ID;
      const data = await get(base + "/work-items/search/", headers, {
        search: query, limit, ...(project ? { project_id: project } : { workspace_search: "true" }),
      });
      const found = data.issues.filter(item => !project || item.project_id === project).slice(0, limit);
      return Promise.all(found.map(async item => {
        const detail = await get(base + "/projects/" + encode(item.project_id) + "/work-items/" + encode(item.id) + "/", headers);
        const identifier = item.project__identifier + "-" + item.sequence_id;
        return record(item.name, site + "/" + workspace + "/browse/" + encode(identifier),
          detail.description_stripped || plainHtml(detail.description_html));
      }));
    };
  }

  if (env.NOTION_TOKEN) {
    const base = "https://api.notion.com/v1";
    const headers = { Authorization: "Bearer " + env.NOTION_TOKEN, "Notion-Version": "2025-09-03" };
    connectors.notion = async (query, limit) => {
      const data = await post(base + "/search", headers, { query, page_size: limit, filter: { property: "object", value: "page" } });
      return Promise.all(data.results.map(async page => {
        const title = Object.values(page.properties ?? {}).find(property => property.type === "title")?.title;
        const blocks = await get(base + "/blocks/" + encode(page.id) + "/children", headers, { page_size: 50 });
        const body = blocks.results.map(block => richText(block[block.type]?.rich_text)).filter(Boolean).join("\n");
        return record(richText(title) || "Notion page", page.url, body);
      }));
    };
  }

  const repos = list(env.GITHUB_ISSUE_REPOS).filter(repo => /^[\w.-]+\/[\w.-]+$/.test(repo));
  if (env.GITHUB_ISSUE_TOKEN && repos.length) {
    const headers = { Authorization: "Bearer " + env.GITHUB_ISSUE_TOKEN, "X-GitHub-Api-Version": "2022-11-28" };
    connectors.github = async (query, limit) => {
      const repoFilters = repos.map(repo => "repo:" + repo).join(" ");
      const terms = query.replace(/["\\]/g, " ");
      const data = await get("https://api.github.com/search/issues", headers, {
        q: '"' + terms + '" is:issue ' + repoFilters, per_page: limit,
      });
      return data.items.filter(issue =>
        repos.some(repo => issue.html_url.toLowerCase().startsWith("https://github.com/" + repo.toLowerCase() + "/issues/"))
      ).map(issue => record(issue.title, issue.html_url, issue.body, issue.state));
    };
  }

  const boards = numericScopes(env.MONDAY_BOARD_IDS);
  if (env.MONDAY_API_TOKEN && boards.length) {
    const headers = { Authorization: env.MONDAY_API_TOKEN };
    const fields = "cursor items { id name url column_values { text } }";
    connectors.monday = scopedTasks(boards, async (board, cursor, limit) => {
      const body = cursor
        ? { query: `query ($cursor: String!, $limit: Int!) { next_items_page(cursor: $cursor, limit: $limit) { ${fields} } }`,
            variables: { cursor, limit } }
        : { query: `query ($ids: [ID!]!, $limit: Int!) { boards(ids: $ids) { id items_page(limit: $limit) { ${fields} } } }`,
            variables: { ids: [board], limit } };
      const response = await post("https://api.monday.com/v2", headers, body);
      const page = cursor ? response.data?.next_items_page : response.data?.boards?.[0]?.items_page;
      if (response.errors?.length || !Array.isArray(page?.items)) throw new Error("Monday board unavailable");
      return { items: page.items, next: page.cursor };
    }, item => record(item.name, item.url, (item.column_values ?? []).map(column => column.text).filter(Boolean).join(" · ")));
  }

  const projects = numericScopes(env.ASANA_PROJECT_IDS);
  if (env.ASANA_TOKEN && projects.length) {
    const headers = { Authorization: "Bearer " + env.ASANA_TOKEN };
    connectors.asana = scopedTasks(projects, async (project, offset, limit) => {
      const response = await get("https://app.asana.com/api/1.0/projects/" + encode(project) + "/tasks", headers, {
        opt_fields: "name,notes,permalink_url,completed", limit, ...(offset && { offset }),
      });
      if (!Array.isArray(response.data)) throw new Error("Asana tasks unavailable");
      return { items: response.data, next: response.next_page?.offset };
    }, item => record(item.name, item.permalink_url, item.notes, item.completed ? "completed" : "open"));
  }

  const lists = numericScopes(env.CLICKUP_LIST_IDS);
  if (env.CLICKUP_API_TOKEN && lists.length) {
    const headers = { Authorization: env.CLICKUP_API_TOKEN };
    connectors.clickup = scopedTasks(lists, async (id, page = 0) => {
      const response = await get("https://api.clickup.com/api/v2/list/" + encode(id) + "/task", headers, {
        page, include_closed: true, subtasks: true,
      });
      if (!Array.isArray(response.tasks)) throw new Error("ClickUp tasks unavailable");
      return { items: response.tasks, next: response.last_page === false && response.tasks.length ? page + 1 : null };
    }, item => record(item.name, item.url, item.text_content ?? item.description, item.status?.status));
  }

  return connectors;
}
