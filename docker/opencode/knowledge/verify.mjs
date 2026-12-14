import { timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { corePlatform, withCoreClient } from "./core-client.mjs";
import { managedConnectors, resolveConnector } from "./management.mjs";

const env = process.env;
const credential = Buffer.from("Bearer " + env.KNOWLEDGE_CONFIG_TOKEN);
const readManaged = managedConnectors(env);

async function verify(name) {
  const platform = corePlatform(name);
  if (platform) {
    const outline = platform === "outline";
    return withCoreClient(env, name, async (client, settings) => {
      if (!outline && settings.projects?.length) {
        for (const project of settings.projects) {
          const organization = encodeURIComponent(settings.organization);
          const url = `https://dev.azure.com/${organization}/_apis/projects/${encodeURIComponent(project)}?api-version=7.1`;
          const response = await fetch(url, {
            headers: { Authorization: "Basic " + settings.token },
            redirect: "manual",
            signal: AbortSignal.timeout(5000),
          });
          if (!response.ok || !response.headers.get("content-type")?.includes("application/json")) {
            throw new Error("HTTP " + response.status);
          }
          await response.body?.cancel();
        }
      }
      const result = await client.callTool({
        name: outline ? "list_documents" : "search_workitem",
        arguments: outline ? { limit: 1 } : { searchText: "connection verification", top: 1, project: settings.projects },
      }, undefined, { timeout: 12000 });
      if (result.isError) throw new Error("MCP tool returned an error");
    });
  }
  const search = resolveConnector(await readManaged(name));
  if (search.verify) await search.verify();
  else await search("connection verification", 1);
}

createServer(async (request, response) => {
  const value = Buffer.from(request.headers.authorization ?? "");
  if (value.length !== credential.length || !timingSafeEqual(value, credential)) {
    response.writeHead(404).end();
    return;
  }
  const name = /^\/verify\/([a-z][a-z0-9_-]{1,48})$/.exec(request.url)?.[1];
  if (request.method !== "POST" || !name) {
    response.writeHead(404).end();
    return;
  }
  try {
    await verify(name);
    response.writeHead(204).end();
  } catch (error) {
    const status = /^HTTP (\d{3})$/.exec(error.message)?.[1];
    response.writeHead(422, { "Content-Type": "application/json" }).end(JSON.stringify({
      detail: status ? `Platform HTTP ${status}` : "Platform or MCP verification failed",
    }));
  }
}).listen(4097, "0.0.0.0");
