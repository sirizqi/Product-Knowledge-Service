const verifiedTools = ["doc_search", "read_document"];
const options = { timeout: 10000 };

function toolText(result) {
  return result.content?.filter(item => item.type === "text").map(item => item.text).join("\n") ?? "";
}

export function makeAffineSearch(settings, withClient) {
  const url = new URL(settings.AFFINE_MCP_URL);
  const workspace = /^\/api\/workspaces\/([A-Za-z0-9_-]{1,128})\/mcp\/?$/.exec(url.pathname)?.[1];
  const token = settings.AFFINE_MCP_TOKEN;
  if (!workspace || url.protocol !== "https:" || url.username || url.password || url.search || url.hash ||
      !/^aff_mcp_v1\.[A-Za-z0-9_.-]+$/.test(token)) {
    throw new Error("Invalid AFFiNE workspace MCP configuration");
  }

  const search = (query, limit) => withClient({ url, bearer_token: token }, async (client) => {
    const { tools } = await client.listTools(undefined, options);
    // AFFiNE omits annotations from tools/list. Restrict calls to its documented search and read tools.
    if (!verifiedTools.every(name => tools.some(tool => tool.name === name && tool.annotations?.readOnlyHint !== false))) {
      throw new Error("This AFFiNE workspace does not expose its read tools");
    }
    const matches = await client.callTool({
      name: "doc_search", arguments: { query, limit: Math.min(limit * 3, 20) },
    }, undefined, options);
    if (matches.isError) throw new Error("AFFiNE document search failed");
    const { hits } = matches.structuredContent ?? JSON.parse(toolText(matches));
    if (!Array.isArray(hits)) throw new Error("Unsupported AFFiNE search response");

    const documents = new Map();
    for (const hit of hits) {
      if (typeof hit?.doc_id === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(hit.doc_id) && !documents.has(hit.doc_id)) {
        documents.set(hit.doc_id, hit);
      }
      if (documents.size >= limit) break;
    }
    const records = await Promise.all([...documents].map(async ([docId, hit]) => {
      const document = await client.callTool({ name: "read_document", arguments: { docId } }, undefined, options);
      if (document.isError) return null;
      const markdown = toolText(document).trim();
      if (!markdown) return null;
      const excerptAt = hit.excerpt?.trim() ? markdown.indexOf(hit.excerpt.trim()) : -1;
      const start = excerptAt < 3000 ? 0 : excerptAt - 1000;
      return {
        title: (hit.title?.trim() || "AFFiNE document").slice(0, 300),
        url: `${url.origin}/workspace/${workspace}/${docId}`,
        content: markdown.slice(start, start + 6000),
      };
    }));
    return records.filter(Boolean);
  });
  search.verify = async () => { await search("connection verification", 1); };
  return search;
}
