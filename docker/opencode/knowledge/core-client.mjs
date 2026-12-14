import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

export class CoreMcpUnconfigured extends Error {}

export function corePlatform(name) {
  if (name === "outline" || name.startsWith("outline_")) return "outline";
  if (name.startsWith("azure_devops_")) return "azure_devops";
}

async function override(env, name) {
  if (!env.KNOWLEDGE_CONFIG_URL || !env.KNOWLEDGE_CONFIG_TOKEN) return {};
  const url = new URL("core-mcp/" + encodeURIComponent(name), env.KNOWLEDGE_CONFIG_URL);
  const response = await fetch(url, {
    headers: { Authorization: "Bearer " + env.KNOWLEDGE_CONFIG_TOKEN },
    redirect: "error",
    signal: AbortSignal.timeout(4000),
  });
  if (!response.ok) throw new Error("Core MCP configuration unavailable");
  return response.json();
}

export async function withCoreClient(env, name, action) {
  const outline = corePlatform(name) === "outline";
  const settings = await override(env, name);
  const endpoint = outline ? settings.url : settings.organization;
  const token = settings.token;
  if (!endpoint || !token) throw new CoreMcpUnconfigured("Knowledge source is not configured");
  const transport = outline
    ? new StreamableHTTPClientTransport(new URL(endpoint), {
      requestInit: {
        redirect: "error",
        headers: { Authorization: "Bearer " + token },
      },
      fetch: (url, init) => fetch(url, {
        ...init, redirect: "error",
        signal: init?.signal
          ? AbortSignal.any([init.signal, AbortSignal.timeout(20000)])
          : AbortSignal.timeout(20000),
      }),
    })
    : new StdioClientTransport({
      command: "knowledge-azure-devops-mcp",
      args: [endpoint],
      env: { PERSONAL_ACCESS_TOKEN: token },
    });
  const client = new Client({ name: "workspace-core-mcp", version: "1.0.0" });
  try {
    await client.connect(transport, { timeout: 12000 });
    return await action(client, settings);
  } finally {
    await client.close();
  }
}

