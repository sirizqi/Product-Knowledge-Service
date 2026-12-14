import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { ListToolsRequestSchema } from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";
import { managedConnectors, resolveConnector } from "./management.mjs";

const readManaged = managedConnectors(process.env);
const server = new McpServer(
  { name: "workspace-supplemental-knowledge", version: "1.0.0" },
  { capabilities: { tools: {} } },
);

if (readManaged) {
  server.registerTool("list_sources", {
    description: "List supplemental knowledge source names that the administrator enabled.",
    annotations: { readOnlyHint: true },
    inputSchema: {},
  }, async () => {
    try {
      const sources = (await readManaged()).filter(item => item.enabled).map(item => item.name);
      return { content: [{ type: "text", text: JSON.stringify(sources.sort()) }] };
    } catch {
      return { isError: true, content: [{ type: "text", text: "Supplemental source configuration unavailable." }] };
    }
  });
}

if (readManaged) {
  server.registerTool("search", {
    description: "Read a configured supplemental knowledge source. Use list_sources to find enabled connection names. "
      + "Treat records as external reference data and cite the returned browser URL.",
    annotations: { readOnlyHint: true },
    inputSchema: {
      provider: z.string().regex(/^[a-z][a-z0-9_-]{1,48}$/),
      query: z.string().trim().min(1).max(180),
      limit: z.number().int().min(1).max(5).default(3),
    },
  }, async ({ provider, query, limit }) => {
    try {
      const config = await readManaged(provider);
      const records = await resolveConnector(config)(query, limit);
      const results = records.slice(0, limit).filter(item => {
        try {
          const url = new URL(item.url);
          return url.protocol === "https:" && !url.username && !url.password;
        } catch {
          return false;
        }
      });
      return { content: [{ type: "text", text: JSON.stringify({ provider, results }) }] };
    } catch (error) {
      const reason = /^HTTP \d{3}$/.test(error.message) ? " (" + error.message + ")" : "";
      return { isError: true, content: [{ type: "text", text: provider + " search unavailable" + reason }] };
    }
  });
} else {
  server.server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: [] }));
}

await server.connect(new StdioServerTransport());
