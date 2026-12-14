import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { CallToolRequestSchema, ListToolsRequestSchema } from "@modelcontextprotocol/sdk/types.js";

import { corePlatform, CoreMcpUnconfigured, withCoreClient } from "./core-client.mjs";

const env = process.env;
const name = process.argv[2];
const outline = corePlatform(name) === "outline";
const tools = new Set(outline
  ? ["list_documents", "fetch"]
  : ["search_workitem", "search_wiki", "wiki", "wit_work_item"]);

const upstream = (action) => withCoreClient(env, name, action);

function wikiScope(args, settings) {
  if (!args.url) return args.project;
  const url = new URL(args.url);
  const [organization, project] = url.pathname.split("/").slice(1).map(decodeURIComponent);
  if (url.origin !== "https://dev.azure.com" || url.username || url.password ||
      organization.toLowerCase() !== settings.organization.toLowerCase()) {
    throw new Error("Wiki URL is outside the connection organization");
  }
  return project;
}

function includesProject(projects, value) {
  return typeof value === "string" && projects.some(project => project.toLowerCase() === value.toLowerCase());
}

function azureArguments(tool, args, settings) {
  const projects = settings.projects ?? [];
  const project = tool === "wiki" ? wikiScope(args, settings) : args.project;
  if (!projects.length) return args;
  if (tool === "search_workitem" || tool === "search_wiki") {
    if (args.project?.some(value => !includesProject(projects, value))) throw new Error("Project is outside the connection scope");
    return { ...args, project: args.project?.length ? args.project : projects };
  }
  if (project && !includesProject(projects, project)) throw new Error("Project is outside the connection scope");
  if (tool === "wiki") {
    if (args.url || project) return args;
    if (projects.length === 1) return { ...args, project: projects[0] };
    throw new Error("Specify a project for this wiki request");
  }
  if (args.action !== "get") throw new Error("Use get for work items scoped to projects");
  return args.fields ? { ...args, fields: [...new Set([...args.fields, "System.TeamProject"])] } : args;
}

function verifyWorkItemScope(result, projects) {
  const text = result.content?.find(item => item.type === "text")?.text;
  const record = result.structuredContent ?? (text ? JSON.parse(text) : null);
  if (!includesProject(projects, record?.fields?.["System.TeamProject"])) {
    throw new Error("Work item is outside the connection scope");
  }
}

const server = new Server({ name, version: "1.0.0" }, { capabilities: { tools: {} } });
server.setRequestHandler(ListToolsRequestSchema, async () => {
  try {
    return await upstream(async (client, settings) => {
      const catalog = await client.listTools(undefined, { timeout: 12000 });
      const scope = settings.projects?.length ? ` · Projects: ${settings.projects.join(", ")}` : "";
      const label = settings.label || settings.organization || new URL(settings.url).hostname;
      return { tools: catalog.tools.filter(tool => tools.has(tool.name)).map(tool => ({
        ...tool, description: `${label}${scope}. ${tool.description ?? ""}`,
      })) };
    });
  } catch (error) {
    if (error instanceof CoreMcpUnconfigured) return { tools: [] };
    throw error;
  }
});
server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
  if (!tools.has(params.name)) {
    return { isError: true, content: [{ type: "text", text: "Tool unavailable." }] };
  }
  try {
    return await upstream(async (client, settings) => {
      const args = params.arguments ?? {};
      const scoped = outline ? args : azureArguments(params.name, args, settings);
      const result = await client.callTool({ ...params, arguments: scoped }, undefined, { timeout: 30000 });
      if (params.name === "wit_work_item" && settings.projects?.length && !result.isError) {
        verifyWorkItemScope(result, settings.projects);
      }
      return result;
    });
  } catch {
    return { isError: true, content: [{ type: "text", text: "Knowledge source unavailable." }] };
  }
});
await server.connect(new StdioServerTransport());
