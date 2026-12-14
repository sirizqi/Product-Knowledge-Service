export const list = (value = "") => value.split(",").map(item => item.trim()).filter(Boolean);

export function webBase(value) {
  const url = new URL(value);
  if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash) {
    throw new Error("Connector URLs must be HTTPS without credentials or query parameters");
  }
  return url.href.replace(/\/$/, "");
}

export function record(title, url, content, status) {
  return { title, url, content: typeof content === "string" ? content.slice(0, 6000) : "", ...(status && { status }) };
}

export const plainHtml = (text) => typeof text === "string" ? text.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim() : "";

export function scopedTasks(scopes, loadPage, toRecord) {
  const search = async (query, limit) => {
    const terms = query.toLowerCase().split(/\s+/);
    const matches = await Promise.all(scopes.map(async scope => {
      const records = [];
      let cursor;
      for (let page = 0; page < 3 && records.length < limit; page++) {
        const result = await loadPage(scope, cursor, 50);
        for (const task of result.items) {
          const item = toRecord(task);
          const searchable = `${item.title} ${item.content}`.toLowerCase();
          if (item.url && terms.every(term => searchable.includes(term))) records.push(item);
        }
        if (result.next == null) break;
        cursor = result.next;
      }
      return records;
    }));
    const unique = new Map(matches.flat().map(item => [item.url, item]));
    return [...unique.values()].slice(0, limit);
  };
  search.verify = async () => {
    await Promise.all(scopes.map(scope => loadPage(scope, undefined, 1)));
  };
  return search;
}

export function numericScopes(value) {
  const ids = [...new Set(list(value))];
  if (ids.length > 8 || ids.some(id => !/^\d{1,32}$/.test(id))) throw new Error("Invalid source scope");
  return ids;
}

export async function request(fetcher, url, headers, body, query) {
  const endpoint = new URL(url);
  for (const [key, value] of Object.entries(query ?? {})) {
    endpoint.searchParams.set(key, String(value));
  }
  const response = await fetcher(endpoint, {
    method: body ? "POST" : "GET",
    headers: { Accept: "application/json", ...(body && { "Content-Type": "application/json" }), ...headers },
    body: body ? JSON.stringify(body) : undefined,
    redirect: "error",
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error("HTTP " + response.status);
  return response.status === 204 ? null : response.json();
}

