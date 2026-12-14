import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { makeAffineSearch } from "./affine.mjs";
import { makeConnectors } from "./connectors.mjs";

export function resolveConnector(config) {
  if (config?.enabled === false) throw new Error("Connector is disabled");
  if (config?.kind === "mcp") return (query, limit) => searchRemote(config, query, limit);
  if (config?.kind !== "builtin") throw new Error("Connector is not configured");
  if (config.provider === "affine") return makeAffineSearch(config.settings, withRemoteClient);
  const connectors = makeConnectors({ ...config.settings, ATLASSIAN_PRODUCTS: config.provider });
  if (!Object.hasOwn(connectors, config.provider)) throw new Error("Connector is not configured");
  return connectors[config.provider];
}

export function managedConnectors(env) {
  const base = env.KNOWLEDGE_CONFIG_URL;
  const token = env.KNOWLEDGE_CONFIG_TOKEN;
  if (!base || !token) return null;

  return async (name) => {
    const response = await fetch(name ? base + "/" + encodeURIComponent(name) : base, {
      headers: { Authorization: "Bearer " + token },
      redirect: "error",
      signal: AbortSignal.timeout(4000),
    });
    if (response.status === 404 && name) return null;
    if (!response.ok) throw new Error("Connector configuration unavailable");
    return response.json();
  };
}

async function withRemoteClient(config, read) {
  const headers = config.bearer_token ? { Authorization: "Bearer " + config.bearer_token } : {};
  const transport = new StreamableHTTPClientTransport(new URL(config.url), {
    requestInit: { headers, redirect: "error" },
    fetch: (input, init) => fetch(input, {
      ...init, redirect: "error",
      signal: init?.signal
        ? AbortSignal.any([init.signal, AbortSignal.timeout(15000)])
        : AbortSignal.timeout(15000),
    }),
  });
  const client = new Client({ name: "workspace-knowledge", version: "1.0.0" });
  try {
    await client.connect(transport);
    return await read(client);
  } finally {
    await client.close();
  }
}

export async function searchRemote(config, query, limit) {
  return withRemoteClient(config, async (client) => {
    const { tools } = await client.listTools(undefined, { timeout: 15000 });
    const tool = tools.find(item => item.name === config.tool);
    if (tool?.annotations?.readOnlyHint !== true) {
      throw new Error("The configured tool must advertise read-only access");
    }
    const result = await client.callTool({
      name: config.tool, arguments: { [config.query_argument]: query },
    }, undefined, { timeout: 15000 });
    if (result.isError) throw new Error("Remote search failed");

    const text = result.content?.find(item => item.type === "text")?.text;
    const data = result.structuredContent ?? (text ? JSON.parse(text) : null);
    const records = Array.isArray(data) ? data : data?.results;
    if (!Array.isArray(records)) throw new Error("Unsupported remote search response");
    return records.filter(item =>
      typeof item?.title === "string" && typeof item.url === "string" && typeof item.content === "string"
    ).slice(0, limit).map(item => ({
      title: item.title.slice(0, 300), url: item.url, content: item.content.slice(0, 6000),
    }));
  });
}
