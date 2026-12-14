import { numericScopes, plainHtml, record, request, scopedTasks, webBase } from "./adapter-utils.mjs";

const encode = encodeURIComponent;
const bearer = (token) => ({ Authorization: "Bearer " + token });
const basic = (username, password) => ({
  Authorization: "Basic " + Buffer.from(`${username}:${password}`).toString("base64"),
});

function rows(value) {
  if (!Array.isArray(value)) throw new Error("Unexpected platform response");
  return value;
}

function sameOriginLink(value, base) {
  if (typeof value !== "string" || !value || !URL.canParse(value, base + "/")) return null;
  const url = new URL(value, base + "/");
  if (url.origin !== new URL(base).origin || url.username || url.password) return null;
  url.search = "";
  url.hash = "";
  return url.href;
}

async function documentationText(fetcher, url, maximumBytes) {
  const response = await fetcher(url, { redirect: "error", signal: AbortSignal.timeout(10000) });
  if (!response.ok) throw new Error("HTTP " + response.status);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let size = 0;
  let content = "";
  try {
    while (size < maximumBytes) {
      const { value, done } = await reader.read();
      if (done) break;
      content += decoder.decode(value.subarray(0, maximumBytes - size), { stream: true });
      size += value.length;
    }
    return content + decoder.decode();
  } finally {
    await reader.cancel();
  }
}

function publishedDocs(env, fetcher) {
  const site = webBase(env.DOCSIO_URL);
  const readIndex = async () => {
    const index = await documentationText(fetcher, site + "/llms.txt", 256000);
    const links = [...index.matchAll(/^\s*-\s+\[([^\]\n]+)\]\(([^)\s]+)\)([^\n]*)/gm)];
    const pages = links.flatMap(([, title, href, description]) => {
      const url = sameOriginLink(href, site);
      return url ? [{ title, url, description }] : [];
    });
    if (!pages.length) throw new Error("No same-site documentation links in llms.txt");
    return [...new Map(pages.map(page => [page.url, page])).values()];
  };
  const search = async (query, limit) => {
    const terms = query.toLowerCase().match(/[\p{L}\p{N}]{2,}/gu) ?? [query];
    const matches = (await readIndex()).map(page => {
      const heading = `${page.title} ${page.description} ${page.url}`.toLowerCase();
      return { ...page, score: terms.filter(term => heading.includes(term)).length };
    }).filter(page => page.score > 0).sort((a, b) => b.score - a.score);
    return Promise.all(matches.slice(0, limit).map(async page => {
      const body = await documentationText(fetcher, page.url, 256000);
      const main = body.match(/<(?:article|main)(?:\s[^>]*)?>([\s\S]+?)<\/(?:article|main)>/i)?.[1] ?? body;
      const text = /^\s*</.test(body) ? plainHtml(main.replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1>/gi, "")) : body;
      return record(page.title, page.url, text);
    }));
  };
  search.verify = async () => {
    const [page] = await readIndex();
    await documentationText(fetcher, page.url, 4000);
  };
  return search;
}

export function makeAdditionalConnectors(env, fetcher = fetch) {
  const connectors = {};
  const get = (url, headers, query) => request(fetcher, url, headers, undefined, query);
  const post = (url, headers, body) => request(fetcher, url, headers, body);

  if (env.LINEAR_API_KEY) {
    const query = `query ($term: String!, $limit: Int!, $team: String) {
      searchIssues(term: $term, first: $limit, teamId: $team) { nodes { title url description state { name } } }
    }`;
    connectors.linear = async (term, limit) => {
      const response = await post("https://api.linear.app/graphql", { Authorization: env.LINEAR_API_KEY }, {
        query, variables: { term: term.slice(0, 1024), limit, team: env.LINEAR_TEAM_ID || null },
      });
      if (response.errors?.length) throw new Error("Linear search failed");
      return rows(response.data?.searchIssues?.nodes).map(item => record(item.title, item.url, item.description, item.state?.name));
    };
  }

  if (env.TAIGA_API_URL && env.TAIGA_WEB_URL && env.TAIGA_TOKEN) {
    const api = webBase(env.TAIGA_API_URL);
    const site = webBase(env.TAIGA_WEB_URL);
    const projects = numericScopes(env.TAIGA_PROJECT_IDS);
    const headers = bearer(env.TAIGA_TOKEN);
    const project = id => get(`${api}/projects/${id}`, headers);
    const types = [["userstories", "us"], ["tasks", "task"], ["issues", "issue"]];
    connectors.taiga = async (text, limit) => {
      const results = await Promise.all(projects.map(async id => {
        const [data, scope] = await Promise.all([get(`${api}/search`, headers, { project: id, text }), project(id)]);
        const matches = types.flatMap(([endpoint, route]) => rows(data[endpoint] ?? []).map(item => ({ item, endpoint, route })));
        return Promise.all(matches.slice(0, limit).map(async ({ item, endpoint, route }) => {
          const detail = await get(`${api}/${endpoint}/${encode(item.id)}`, headers);
          const url = `${site}/project/${encode(scope.slug)}/${route}/${encode(detail.ref)}`;
          return record(detail.subject, url, detail.description, detail.status_extra_info?.name);
        }));
      }));
      return results.flat().slice(0, limit);
    };
    connectors.taiga.verify = async () => { await Promise.all(projects.map(project)); };
  }

  if (env.WRIKE_API_URL && env.WRIKE_TOKEN && env.WRIKE_FOLDER_ID) {
    const base = webBase(env.WRIKE_API_URL);
    const headers = bearer(env.WRIKE_TOKEN);
    const tasks = `${base}/folders/${encode(env.WRIKE_FOLDER_ID)}/tasks`;
    connectors.wrike = scopedTasks([tasks], async (url, nextPageToken, pageSize) => {
      const result = await get(url, headers, {
        descendants: true, pageSize, fields: '["description"]', ...(nextPageToken && { nextPageToken }),
      });
      return { items: rows(result.data), next: result.nextPageToken || null };
    }, item => record(item.title, item.permalink, plainHtml(item.description), item.status));
  }

  if (env.TEAMWORK_URL && env.TEAMWORK_API_KEY) {
    const base = webBase(env.TEAMWORK_URL);
    const headers = basic(env.TEAMWORK_API_KEY, "x");
    connectors.teamwork = scopedTasks(numericScopes(env.TEAMWORK_PROJECT_IDS), async (project, page = 1, pageSize) => {
      const result = await get(`${base}/projects/api/v3/projects/${project}/tasks.json`, headers, {
        page, pageSize, includeCompletedTasks: true,
      });
      const items = rows(result.tasks);
      return { items, next: (result.meta?.page?.hasMore ?? items.length === pageSize) ? page + 1 : null };
    }, item => record(item.name, `${base}/app/tasks/${encode(item.id)}`, plainHtml(item.description), item.status));
  }

  if (env.SLITE_API_KEY) {
    const base = "https://api.slite.com/v1";
    const headers = bearer(env.SLITE_API_KEY);
    const search = (query, hitsPerPage) => get(`${base}/search-notes`, headers, {
      query, hitsPerPage, ...(env.SLITE_PARENT_NOTE_ID && { parentNoteId: env.SLITE_PARENT_NOTE_ID }),
    });
    connectors.slite = async (query, limit) => {
      const { hits } = await search(query, limit);
      return Promise.all(rows(hits).map(async hit => {
        const note = await get(`${base}/notes/${encode(hit.id)}`, headers, { format: "md" });
        return record(note.title, note.url, note.content);
      }));
    };
    connectors.slite.verify = async () => { rows((await search("", 1)).hits); };
  }

  if (env.TETTRA_API_KEY && env.TETTRA_TEAM_ID) {
    const url = `https://app.tettra.co/api/teams/${encode(env.TETTRA_TEAM_ID)}/search`;
    connectors.tettra = async (query, limit) => {
      const data = await get(url, {}, { api_key: env.TETTRA_API_KEY, query });
      if (data.success !== true) throw new Error("Tettra search failed");
      return rows(data.pages).slice(0, limit).map(page => {
        const content = typeof page.content === "string" ? JSON.parse(page.content) : page.content;
        return record(page.title, page.url, rows(content?.blocks).map(block => block.text).join("\n"));
      });
    };
  }

  if (env.GITBOOK_TOKEN && env.GITBOOK_SPACE_ID) {
    const base = `https://api.gitbook.com/v1/spaces/${encode(env.GITBOOK_SPACE_ID)}`;
    const headers = bearer(env.GITBOOK_TOKEN);
    connectors.gitbook = async (query, limit) => {
      const data = await get(`${base}/search`, headers, { query: query.slice(0, 512), limit });
      return Promise.all(rows(data.items).slice(0, limit).map(async item => {
        const page = await get(`${base}/content/page/${encode(item.id)}`, headers, { format: "markdown" });
        return record(item.title, item.urls?.app, page.markdown);
      }));
    };
  }

  if (env.DOCSIO_URL) connectors.docsio = publishedDocs(env, fetcher);

  if (env.ZENDESK_URL && env.ZENDESK_EMAIL && env.ZENDESK_API_TOKEN) {
    const base = webBase(env.ZENDESK_URL);
    const headers = basic(env.ZENDESK_EMAIL + "/token", env.ZENDESK_API_TOKEN);
    connectors.zendesk = async (query, limit) => {
      const result = await get(`${base}/api/v2/help_center/articles/search.json`, headers, { query, per_page: limit });
      return rows(result.results).slice(0, limit).filter(item => !item.draft)
        .map(item => record(item.title, item.html_url, plainHtml(item.body)));
    };
  }

  if (env.HELPJUICE_URL && env.HELPJUICE_API_KEY) {
    const site = webBase(env.HELPJUICE_URL);
    const api = `${site}/api/v3`;
    const headers = { Authorization: env.HELPJUICE_API_KEY };
    connectors.helpjuice = async (query, limit) => {
      const results = await get(`${api}/search`, headers, { query });
      const articles = rows(results.searches).filter(item => item.is_published);
      return Promise.all(articles.slice(0, limit).map(async item => {
        const result = await get(`${api}/articles/${encode(item.id)}`, headers);
        const page = result.article;
        const body = rows(page.answer ?? []).map(answer => answer.body_txt || plainHtml(answer.body)).join("\n");
        return record(page.name, page.published === false ? null : sameOriginLink(page.url ?? item.url, site), body);
      }));
    };
    connectors.helpjuice.verify = async () => { rows((await get(`${api}/articles`, headers, { page: 1, limit: 1 })).articles); };
  }

  if (env.BLOOMFIRE_URL && env.BLOOMFIRE_TOKEN) {
    const base = webBase(env.BLOOMFIRE_URL);
    const headers = bearer(env.BLOOMFIRE_TOKEN);
    connectors.bloomfire = async (query, limit) => {
      const data = await get(`${base}/api/v2/semantic-search/content`, headers, { query, types: "post" });
      return rows(data).filter(item => item.type === "post" &&
        (!env.BLOOMFIRE_GROUP_ID || String(item.group_id) === env.BLOOMFIRE_GROUP_ID)).slice(0, limit)
        .map(item => record(item.name, sameOriginLink(item.url, base), plainHtml(item.post_body || item.description)));
    };
  }

  if (env.ZOHO_DESK_URL && env.ZOHO_DESK_TOKEN && env.ZOHO_DESK_ORG_ID && env.ZOHO_DESK_DEPARTMENT_ID) {
    const api = `${webBase(env.ZOHO_DESK_URL)}/api/v1/articles`;
    const help = env.ZOHO_DESK_HELP_URL ? webBase(env.ZOHO_DESK_HELP_URL) : null;
    const headers = { Authorization: "Zoho-oauthtoken " + env.ZOHO_DESK_TOKEN, orgId: env.ZOHO_DESK_ORG_ID };
    const departmentId = env.ZOHO_DESK_DEPARTMENT_ID;
    connectors.zoho_desk = async (query, limit) => {
      const result = await get(`${api}/search`, headers, {
        _all: `*${query.replace(/[*%,]/g, " ")}*`, departmentId, limit: 10, sortBy: "relevance",
      });
      const matches = (result === null ? [] : rows(result.data)).filter(item => item.status === "Published");
      const articles = await Promise.all(matches.map(async item => {
        const article = await get(`${api}/${encode(item.id)}`, headers);
        if (String(article.departmentId) !== departmentId || article.status !== "Published") return null;
        const url = article.webUrl || item.webUrl || (help && article.permalink ? `${help}/${encode(article.permalink)}` : null);
        if (!url) return null;
        return record(article.title, url, plainHtml(article.answer));
      }));
      return articles.filter(Boolean).slice(0, limit);
    };
  }

  return connectors;
}
