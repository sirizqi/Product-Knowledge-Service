import assert from "node:assert/strict";
import test from "node:test";
import { makeAffineSearch } from "../docker/opencode/knowledge/affine.mjs";

const settings = {
  AFFINE_MCP_URL: "https://docs.example.com/api/workspaces/demo-workspace/mcp",
  AFFINE_MCP_TOKEN: "aff_mcp_v1.fixture-token",
};
const markdown = (text) => ({ content: [{ type: "text", text }] });
const tools = [{ name: "doc_search" }, { name: "read_document" }, { name: "create_document" }];

test("AFFiNE searches documents, reads markdown, and builds citation links on the workspace host", async () => {
  const calls = [];
  const contents = "# Rollout\n" + "a".repeat(8500) + "\nThe rollout starts on Tuesday.";
  const search = makeAffineSearch(settings, async (config, read) => {
    assert.equal(config.url.href, settings.AFFINE_MCP_URL);
    assert.equal(config.bearer_token, settings.AFFINE_MCP_TOKEN);
    return read({
      listTools: async () => ({ tools }),
      callTool: async ({ name, arguments: args }) => {
        calls.push({ name, args });
        if (name === "doc_search") return markdown(JSON.stringify({ hits: [
          { doc_id: "rollout-note", title: "Rollout", excerpt: "The rollout starts on Tuesday." },
          { doc_id: "rollout-note", title: "Duplicate result" },
          { doc_id: "changed-permissions", title: "Restricted", excerpt: "Should not be returned" },
          { doc_id: "../outside", title: "Invalid ID" },
        ] }));
        if (args.docId === "rollout-note") return markdown(contents);
        return { ...markdown("Restricted"), isError: true };
      },
    });
  });
  const results = await search("When is rollout?", 3);
  assert.deepEqual(calls, [
    { name: "doc_search", args: { query: "When is rollout?", limit: 9 } },
    { name: "read_document", args: { docId: "rollout-note" } },
    { name: "read_document", args: { docId: "changed-permissions" } },
  ]);
  assert.equal(results.length, 1);
  assert.equal(results[0].url, "https://docs.example.com/workspace/demo-workspace/rollout-note");
  assert.equal(results[0].title, "Rollout");
  assert.ok(results[0].content.endsWith("The rollout starts on Tuesday."));
});

test("AFFiNE verification accepts a valid empty workspace and requires the read tools", async () => {
  const connect = (toolList) => (_config, read) => read({
    listTools: async () => ({ tools: toolList }),
    callTool: async ({ name }) => {
      assert.equal(name, "doc_search");
      return markdown('{"hits":[]}');
    },
  });
  await makeAffineSearch(settings, connect(tools)).verify();
  const writeTool = { name: "read_document", annotations: { readOnlyHint: false } };
  await assert.rejects(makeAffineSearch(settings, connect([tools[0], writeTool])).verify(), /read tools/);
});

test("AFFiNE workspace credentials cannot be configured on the public content endpoint", () => {
  const publicEndpoint = { ...settings, AFFINE_MCP_URL: "https://affine.pro/api/public/mcp" };
  assert.throws(() => makeAffineSearch(publicEndpoint, assert.fail), /workspace MCP configuration/);
});
