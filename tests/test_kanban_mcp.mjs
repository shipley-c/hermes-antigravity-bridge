import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import net from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import {
  createMcpHandler,
  formatErrorPayload,
  mintNativeHttpTicket,
  resolveApiDocsPath,
  resolveGatewaySocketPath,
  validateAllowedFilePath,
  validateLoopbackKanbanUrl,
  validateRelativeKanbanPath,
} from "../mcp/hermes-kanban-mcp.mjs";

function startMockGatewaySock(sockPath, { apiOrigin = "http://127.0.0.1:9199", hermesHome = "/home/user/.hermes" } = {}) {
  let seq = 0;
  const requests = [];
  const server = net.createServer((conn) => {
    let buf = "";
    conn.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      const nl = buf.indexOf("\n");
      if (nl === -1) return;
      const req = JSON.parse(buf.slice(0, nl));
      requests.push(req);
      if (req.verb === "identify") {
        conn.end(
          `${JSON.stringify({
            ok: true,
            protocol: 1,
            result: {
              state: "ready",
              instance_id: "inst-abc",
              api_origin: apiOrigin,
              served_profiles: [{ profile_id: hermesHome, home: hermesHome }],
            },
          })}\n`,
        );
        return;
      }
      if (req.verb === "session-ticket") {
        seq += 1;
        conn.end(
          `${JSON.stringify({
            ok: true,
            protocol: 1,
            result: {
              ticket: `ticket-${seq}`,
              expires_in_seconds: 30,
              instance_id: "inst-abc",
              profile_id: req.params?.profile_id,
            },
          })}\n`,
        );
        return;
      }
      conn.end(`${JSON.stringify({ ok: false, error: "unknown verb" })}\n`);
    });
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(sockPath, () => resolve({ server, requests }));
  });
}

test("validateRelativeKanbanPath accepts valid paths and blocks traversal/controls/urls", () => {
  assert.equal(validateRelativeKanbanPath("board"), "board");
  assert.equal(validateRelativeKanbanPath("/api/plugins/kanban/tasks/123"), "tasks/123");
  assert.throws(() => validateRelativeKanbanPath("../env"));
  assert.throws(() => validateRelativeKanbanPath("tasks/%2e%2e/env"));
  assert.throws(() => validateRelativeKanbanPath("tasks/%252e%252e/env"));
  assert.throws(() => validateRelativeKanbanPath(".\t./.\t./api/other"));
  assert.throws(() => validateRelativeKanbanPath(".\n./.\n./api/other"));
  assert.throws(() => validateRelativeKanbanPath(".\r./.\r./api/other"));
  assert.throws(() => validateRelativeKanbanPath("https://evil.test/x"));
  assert.throws(() => validateRelativeKanbanPath("board?foo=1"));
});

test("validateLoopbackKanbanUrl accepts loopback origins and rejects remote hosts", () => {
  assert.equal(validateLoopbackKanbanUrl("http://127.0.0.1:9120/"), "http://127.0.0.1:9120");
  assert.equal(validateLoopbackKanbanUrl("http://localhost:9120"), "http://localhost:9120");
  assert.throws(() => validateLoopbackKanbanUrl("https://evil.example:9120"));
  assert.throws(() => validateLoopbackKanbanUrl("http://user:pass@127.0.0.1:9120"));
});

test("validateAllowedFilePath enforces canonical roots, rejects symlinks, and blocks sensitive files", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "agy-file-"));
  try {
    const root = path.join(dir, "projects");
    const outside = path.join(dir, "outside.env");
    const link = path.join(root, "link-to-outside");
    mkdirSync(root);
    writeFileSync(outside, "SECRET=1\n");
    symlinkSync(outside, link);

    assert.equal(validateAllowedFilePath(path.join(root, "a/b.png"), [root]), path.join(root, "a/b.png"));
    assert.throws(() => validateAllowedFilePath("/etc/passwd", [root]));
    assert.throws(() => validateAllowedFilePath(link, [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, "../etc/passwd"), [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, ".env"), [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, ".env.local"), [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, ".hermes/config.yaml"), [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, "hub-token"), [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, ".SSH/id_rsa"), [root]));
    assert.throws(() => validateAllowedFilePath(path.join(root, "AUTH.JSON"), [root]));
    assert.equal(resolveApiDocsPath({ HERMES_KANBAN_API_DOCS: outside }).endsWith("api.md"), true);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("formatErrorPayload redacts raw and encoded ticket values", () => {
  const tok = "secret+tok/123";
  const out = formatErrorPayload(401, `bad ticket ${tok} and ${encodeURIComponent(tok)}`, tok);
  assert.ok(!out.includes(tok));
  assert.ok(!out.includes(encodeURIComponent(tok)));
  assert.ok(out.includes("<REDACTED>"));
});

test("resolveGatewaySocketPath respects HERMES_GATEWAY_SOCK and gateway.sock.path pointer", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "agy-sockp-"));
  try {
    assert.equal(
      resolveGatewaySocketPath({ env: { HERMES_GATEWAY_SOCK: "/tmp/custom.sock" }, hermesHome: dir }),
      "/tmp/custom.sock",
    );
    assert.equal(resolveGatewaySocketPath({ env: {}, hermesHome: dir }), path.join(dir, "gateway.sock"));

    writeFileSync(path.join(dir, "gateway.sock.path"), "/tmp/pointed-gw.sock\n");
    assert.equal(resolveGatewaySocketPath({ env: {}, hermesHome: dir }), "/tmp/pointed-gw.sock");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("mintNativeHttpTicket fails closed on profile mismatch and MCP handler enforces redirect:error", async () => {
  const dir = mkdtempSync(path.join(tmpdir(), "agy-mcp-"));
  const sockPath = path.join(dir, "gw.sock");
  const { server, requests } = await startMockGatewaySock(sockPath, {
    apiOrigin: "http://127.0.0.1:9199",
    hermesHome: dir,
  });

  const calls = [];
  let nextResponse = () => Response.json({ boards: [] });
  const mockFetch = async (url, init) => {
    calls.push({
      url: String(url),
      method: init?.method || "GET",
      headers: init?.headers || {},
      body: init?.body,
      redirect: init?.redirect,
    });
    return nextResponse();
  };

  try {
    await assert.rejects(
      () => mintNativeHttpTicket({ sockPath, hermesHome: path.join(dir, "wrong-profile") }),
      /matches HERMES_HOME/,
    );

    const minted = await mintNativeHttpTicket({ sockPath, hermesHome: dir });
    assert.equal(minted.ticket, "ticket-1");
    assert.equal(minted.apiOrigin, "http://127.0.0.1:9199");

    const handle = createMcpHandler({
      fetchImpl: mockFetch,
      gatewaySockPath: sockPath,
      hermesHome: dir,
      allowedFileRoots: [dir],
    });

    const init = await handle({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} });
    assert.equal(init.result.serverInfo.name, "hermes-kanban");

    const tools = await handle({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} });
    assert.deepEqual(
      tools.result.tools.map((t) => t.name),
      ["kanban_read", "kanban_write", "kanban_file"],
    );

    const readRes = await handle({
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: { name: "kanban_read", arguments: { path: "board", query: { board: "main" } } },
    });
    assert.equal(readRes.result.isError, undefined);
    assert.equal(calls[0].url, "http://127.0.0.1:9199/api/plugins/kanban/board?board=main");
    assert.equal(calls[0].headers["X-Hermes-Gateway-Ticket"], "ticket-2");
    assert.equal(calls[0].redirect, "error");
    assert.equal(calls[0].headers.authorization, undefined);

    nextResponse = () => Response.json({ id: "t1" });
    const writeRes = await handle({
      jsonrpc: "2.0",
      id: 4,
      method: "tools/call",
      params: {
        name: "kanban_write",
        arguments: { method: "POST", path: "tasks", body: { title: "Hello" } },
      },
    });
    assert.equal(writeRes.result.isError, undefined);
    assert.equal(calls[1].method, "POST");
    assert.equal(calls[1].headers["X-Hermes-Gateway-Ticket"], "ticket-3");
    assert.equal(calls[1].body, JSON.stringify({ title: "Hello" }));

    const uploadPath = path.join(dir, "note.txt");
    writeFileSync(uploadPath, "hello kanban");
    nextResponse = () => Response.json({ id: 7 });
    const upRes = await handle({
      jsonrpc: "2.0",
      id: 5,
      method: "tools/call",
      params: { name: "kanban_file", arguments: { action: "upload_attachment", task_id: "t1", file_path: uploadPath } },
    });
    assert.equal(upRes.result.isError, undefined);
    assert.equal(calls[2].url, "http://127.0.0.1:9199/api/plugins/kanban/tasks/t1/attachments");
    assert.equal(calls[2].headers["X-Hermes-Gateway-Ticket"], "ticket-4");

    const dlPath = path.join(dir, "out.bin");
    nextResponse = () => new Response(Buffer.from("downloaded-bytes"), { status: 200 });
    const dlRes = await handle({
      jsonrpc: "2.0",
      id: 6,
      method: "tools/call",
      params: {
        name: "kanban_file",
        arguments: { action: "download_attachment", attachment_id: 7, file_path: dlPath },
      },
    });
    assert.equal(dlRes.result.isError, undefined);
    assert.equal(readFileSync(dlPath, "utf8"), "downloaded-bytes");

    const docRes = await handle({
      jsonrpc: "2.0",
      id: 7,
      method: "resources/read",
      params: { uri: "kanban://api-reference" },
    });
    assert.ok(docRes.result.contents[0].text.includes("Hermes Kanban API Reference"));

    assert.ok(requests.some((r) => r.verb === "session-ticket" && r.params?.purpose === "native-http"));
  } finally {
    await new Promise((resolve) => server.close(() => resolve()));
    rmSync(dir, { recursive: true, force: true });
  }
});
