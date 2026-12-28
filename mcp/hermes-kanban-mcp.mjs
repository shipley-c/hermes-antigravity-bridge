#!/usr/bin/env node
/**
 * Zero-dependency thin stdio MCP server for local Hermes Kanban.
 *
 * Exposes 3 compact tools covering all routes under `/api/plugins/kanban/*`
 * on the local Hermes Agent HTTP listener:
 *   - kanban_read(path, query?)
 *   - kanban_write(method, path, query?, body?)
 *   - kanban_file(action, file_path, task_id?, attachment_id?, board?)
 * Plus 1 on-demand MCP Resource: `kanban://api-reference`.
 *
 * Authenticates every request via Hermes's local AF_UNIX control socket
 * (`$HERMES_HOME/gateway.sock`, `0600` same-user peer-credential boundary) by
 * minting a single-use 30s `native-http` ticket and auto-discovering `api_origin`.
 * Zero static tokens or `.env` secrets are read or stored.
 */
import {
  closeSync,
  constants,
  existsSync,
  fstatSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeSync,
} from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const BUNDLED_API_DOCS = path.resolve(__dirname, "..", "skills", "hermes-kanban", "references", "api.md");
const PLUGIN_ROOT = path.resolve(__dirname, "..");
const INSTALLED_SKILL_DIR = path.join(os.homedir(), ".gemini", "config", "skills", "hermes-kanban");
const WRITE_METHODS = new Set(["POST", "PATCH", "PUT", "DELETE"]);
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
const MAX_FILE_BYTES = 25 * 1024 * 1024;
const MAX_TEXT_BYTES = 5 * 1024 * 1024;
const MAX_API_DOCS_BYTES = 256 * 1024;
const MAX_ERROR_BYTES = 8192;
const MAX_SOCKET_BYTES = 65536;
const MAX_STDIN_LINE_BYTES = 4 * 1024 * 1024;
const FETCH_TIMEOUT_MS = 30_000;
const SOCKET_TIMEOUT_MS = 3000;
const SENSITIVE_PATH_SEGMENTS = new Set([
  ".ssh",
  ".gnupg",
  ".aws",
  ".kube",
  ".hermes",
  ".gemini",
  ".docker",
  ".netrc",
  ".npmrc",
  ".pypirc",
  ".git-credentials",
  "auth.json",
  "hub-token",
  "mcp_config.json",
  "gateway.sock",
  "credentials.json",
]);

function isSensitiveSegment(seg) {
  const lower = String(seg || "").toLowerCase();
  if (SENSITIVE_PATH_SEGMENTS.has(lower)) return true;
  if (
    lower === ".env" ||
    lower.startsWith(".env.") ||
    lower.endsWith(".pem") ||
    lower.endsWith(".key") ||
    lower === "id_rsa" ||
    lower.startsWith("id_rsa.") ||
    lower === "id_ed25519" ||
    lower.startsWith("id_ed25519.")
  ) {
    return true;
  }
  return false;
}

function safeRealpath(target) {
  try {
    return realpathSync(target);
  } catch {
    return path.resolve(target);
  }
}

function canonicalizeWithMissingTail(target) {
  const resolved = path.resolve(target);
  let cur = resolved;
  while (true) {
    try {
      const canonicalCur = realpathSync(cur);
      const tail = path.relative(cur, resolved);
      return tail ? path.resolve(canonicalCur, tail) : canonicalCur;
    } catch {
      const parent = path.dirname(cur);
      if (parent === cur) return resolved;
      cur = parent;
    }
  }
}

export const TOOL_DEFINITIONS = [
  {
    name: "kanban_read",
    description:
      "Send a GET request to the local Hermes Kanban API (/api/plugins/kanban/<path>). Load the hermes-kanban skill or read resource kanban://api-reference for endpoint paths and query parameters.",
    inputSchema: {
      type: "object",
      properties: {
        path: {
          type: "string",
          description: "Relative path under /api/plugins/kanban/, e.g. 'board', 'tasks/123', 'boards', 'workers/active'.",
        },
        query: {
          type: "object",
          description: "Optional query parameters (e.g. { board: 'main', include_archived: true }).",
          additionalProperties: { type: ["string", "number", "boolean"] },
        },
      },
      required: ["path"],
      additionalProperties: false,
    },
  },
  {
    name: "kanban_write",
    description:
      "Send a POST, PATCH, PUT, or DELETE request to the local Hermes Kanban API (/api/plugins/kanban/<path>). Covers all task, comment, bulk, dispatch, run, link, board, profile, and orchestration mutations.",
    inputSchema: {
      type: "object",
      properties: {
        method: {
          type: "string",
          enum: ["POST", "PATCH", "PUT", "DELETE"],
          description: "HTTP mutation method.",
        },
        path: {
          type: "string",
          description: "Relative path under /api/plugins/kanban/, e.g. 'tasks', 'tasks/123', 'dispatch', 'boards/slug/switch'.",
        },
        query: {
          type: "object",
          description: "Optional query parameters (e.g. { board: 'main', delete: true }).",
          additionalProperties: { type: ["string", "number", "boolean"] },
        },
        body: {
          description: "Optional JSON request body matching the endpoint schema.",
        },
      },
      required: ["method", "path"],
      additionalProperties: false,
    },
  },
  {
    name: "kanban_file",
    description:
      "Upload a file from an allowed workspace or temp directory as a Kanban task attachment, or download an attachment directly to disk.",
    inputSchema: {
      type: "object",
      properties: {
        action: {
          type: "string",
          enum: ["upload_attachment", "download_attachment"],
        },
        file_path: {
          type: "string",
          description: "Absolute path inside an allowed workspace or temp root.",
        },
        task_id: {
          type: "string",
          description: "Required for upload_attachment.",
        },
        attachment_id: {
          type: "number",
          description: "Required for download_attachment.",
        },
        board: {
          type: "string",
          description: "Optional board slug.",
        },
      },
      required: ["action", "file_path"],
      additionalProperties: false,
    },
  },
];

export function resolveHermesHome({ env = process.env, hermesHome } = {}) {
  return hermesHome || env.HERMES_HOME || path.join(os.homedir(), ".hermes");
}

export function resolveGatewaySocketPath({ env = process.env, hermesHome } = {}) {
  const explicit = String(env.HERMES_GATEWAY_SOCK || "").trim();
  if (explicit) return explicit;
  const homeDir = resolveHermesHome({ env, hermesHome });
  const pointerFile = path.join(homeDir, "gateway.sock.path");
  if (existsSync(pointerFile)) {
    try {
      const lst = lstatSync(pointerFile);
      if (lst.isSymbolicLink()) {
        throw new Error(`Refusing symlinked gateway.sock.path at ${pointerFile}`);
      }
      if (typeof process.getuid === "function" && lst.uid !== process.getuid()) {
        throw new Error(`Refusing gateway.sock.path owned by unexpected UID at ${pointerFile}`);
      }
      const target = readFileSync(pointerFile, "utf8").trim();
      if (target) return target;
    } catch (err) {
      if (err instanceof Error && err.message.startsWith("Refusing ")) {
        throw err;
      }
    }
  }
  return path.join(homeDir, "gateway.sock");
}

export function validateLoopbackKanbanUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    throw new Error("Kanban URL must be a non-empty string");
  }
  const parsed = new URL(rawUrl.trim());
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Kanban URL scheme must be http: or https:, got ${parsed.protocol}`);
  }
  if (parsed.username || parsed.password) {
    throw new Error("Kanban URL must not contain embedded credentials");
  }
  if (parsed.search || parsed.hash) {
    throw new Error("Kanban URL must not contain query parameters or fragments");
  }
  const host = parsed.hostname.toLowerCase();
  if (!LOOPBACK_HOSTS.has(host)) {
    throw new Error(`Kanban URL host must be loopback (127.0.0.1, localhost, or ::1), got ${parsed.hostname}`);
  }
  return parsed.toString().replace(/\/+$/, "");
}

function assertSafeGatewaySocket(sockPath) {
  const lst = lstatSync(sockPath);
  if (!lst.isSocket()) {
    throw new Error(`Hermes gateway path is not a Unix domain socket: ${sockPath}`);
  }
  if (typeof process.getuid === "function" && lst.uid !== process.getuid()) {
    throw new Error(`Refusing Hermes gateway socket owned by unexpected UID: ${sockPath}`);
  }
  if ((lst.mode & 0o002) !== 0) {
    throw new Error(`Refusing world-writable Hermes gateway socket: ${sockPath}`);
  }
}

export function queryGatewaySocket(sockPath, payload, timeoutMs = SOCKET_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    try {
      assertSafeGatewaySocket(sockPath);
    } catch (err) {
      reject(err);
      return;
    }

    let settled = false;
    let buf = "";
    const deadlineTimer = setTimeout(() => {
      finish(new Error(`Timed out querying Hermes gateway socket at ${sockPath}`));
    }, timeoutMs);

    const socket = net.createConnection(sockPath, () => {
      socket.write(`${JSON.stringify(payload)}\n`);
    });

    const finish = (err, val) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadlineTimer);
      try {
        socket.destroy();
      } catch {}
      if (err) reject(err);
      else resolve(val);
    };

    socket.setTimeout(timeoutMs, () => {
      finish(new Error(`Timed out querying Hermes gateway socket at ${sockPath}`));
    });
    socket.on("data", (chunk) => {
      const prevLen = buf.length;
      if (prevLen + chunk.length > MAX_SOCKET_BYTES) {
        finish(new Error(`Hermes gateway socket reply exceeded ${MAX_SOCKET_BYTES} bytes`));
        return;
      }
      const str = chunk.toString("utf8");
      const relNl = str.indexOf("\n");
      buf += str;
      if (relNl !== -1) {
        const line = buf.slice(0, prevLen + relNl).trim();
        try {
          finish(null, JSON.parse(line));
        } catch (err) {
          finish(new Error(`Invalid JSON from Hermes gateway socket: ${err.message}`));
        }
      }
    });
    socket.on("end", () => {
      if (settled) return;
      const trimmed = buf.trim();
      if (!trimmed) {
        finish(new Error(`Empty response from Hermes gateway socket at ${sockPath}`));
        return;
      }
      try {
        finish(null, JSON.parse(trimmed));
      } catch (err) {
        finish(new Error(`Invalid JSON from Hermes gateway socket: ${err.message}`));
      }
    });
    socket.on("error", (err) => {
      finish(
        new Error(
          `Hermes gateway socket not reachable at ${sockPath} (${err.code || err.message}). Ensure \`hermes gateway\` is running on this host.`,
        ),
      );
    });
  });
}

export async function mintNativeHttpTicket({ sockPath, hermesHome, profileId, env = process.env } = {}) {
  const resolvedSock = sockPath || resolveGatewaySocketPath({ env, hermesHome });
  const ident = await queryGatewaySocket(resolvedSock, { protocol: 1, verb: "identify" });
  if (!ident?.ok || !ident.result) {
    throw new Error(ident?.error || `Gateway identify failed at ${resolvedSock}`);
  }
  if (ident.protocol !== 1) {
    throw new Error(`Unexpected Hermes gateway identify protocol: ${ident.protocol}`);
  }
  const info = ident.result;
  if (info.state !== "ready") {
    throw new Error(`Hermes gateway at ${resolvedSock} is not ready (state=${info.state})`);
  }
  const instanceId = String(info.instance_id || "").trim();
  const served = Array.isArray(info.served_profiles) ? info.served_profiles : [];
  if (!instanceId || served.length === 0) {
    throw new Error(`Hermes gateway at ${resolvedSock} did not report an active served profile`);
  }

  let selectedProfile = profileId ? String(profileId).trim() : "";
  if (!selectedProfile) {
    const targetHome = safeRealpath(resolveHermesHome({ env, hermesHome }));
    const match = served.find((entry) => {
      if (!entry || typeof entry !== "object") return false;
      const pHome = entry.home ? safeRealpath(String(entry.home)) : "";
      const pId = entry.profile_id ? String(entry.profile_id) : "";
      const pIdPath = pId ? safeRealpath(pId) : "";
      return pHome === targetHome || pId === targetHome || pIdPath === targetHome;
    });
    if (!match || !match.profile_id) {
      throw new Error(
        `No served profile in Hermes gateway at ${resolvedSock} matches HERMES_HOME=${targetHome}`,
      );
    }
    selectedProfile = String(match.profile_id).trim();
  }
  if (!selectedProfile) {
    throw new Error(`No served profile_id returned by Hermes gateway at ${resolvedSock}`);
  }

  const reply = await queryGatewaySocket(resolvedSock, {
    protocol: 1,
    verb: "session-ticket",
    params: {
      profile_id: selectedProfile,
      instance_id: instanceId,
      purpose: "native-http",
    },
  });
  if (!reply?.ok || !reply.result?.ticket) {
    throw new Error(reply?.error || `Failed to mint native-http ticket from ${resolvedSock}`);
  }
  if (reply.protocol !== 1) {
    throw new Error(`Unexpected Hermes gateway ticket protocol: ${reply.protocol}`);
  }
  if (reply.result.instance_id !== undefined && String(reply.result.instance_id) !== instanceId) {
    throw new Error("Hermes gateway ticket instance_id mismatch");
  }
  if (reply.result.profile_id !== undefined && String(reply.result.profile_id) !== selectedProfile) {
    throw new Error("Hermes gateway ticket profile_id mismatch");
  }

  return {
    ticket: String(reply.result.ticket),
    apiOrigin: String(info.api_origin || "").trim(),
  };
}

export function defaultAllowedFileRoots(env = process.env) {
  if (env.HERMES_KANBAN_FILE_ROOTS) {
    return env.HERMES_KANBAN_FILE_ROOTS.split(":")
      .map((p) => p.trim())
      .filter(Boolean)
      .map((p) => path.resolve(p));
  }
  const roots = [];
  const projectsDir = path.join(os.homedir(), "projects");
  if (env.HERMES_KANBAN_WORKSPACE) {
    roots.push(path.resolve(env.HERMES_KANBAN_WORKSPACE));
  } else if (existsSync(projectsDir)) {
    roots.push(projectsDir);
  }
  roots.push(path.resolve(os.tmpdir()));
  return Array.from(new Set(roots));
}

function isWithinRoot(candidate, root) {
  return candidate === root || candidate.startsWith(`${root}${path.sep}`);
}

export function resolveApiDocsPath(env = process.env) {
  if (env.HERMES_KANBAN_API_DOCS) {
    try {
      const candidate = realpathSync(env.HERMES_KANBAN_API_DOCS);
      const allowedDocsRoots = [safeRealpath(PLUGIN_ROOT), safeRealpath(INSTALLED_SKILL_DIR)];
      const st = lstatSync(candidate);
      if (st.isFile() && st.size <= MAX_API_DOCS_BYTES && allowedDocsRoots.some((r) => isWithinRoot(candidate, r))) {
        return candidate;
      }
    } catch {}
  }
  if (existsSync(BUNDLED_API_DOCS)) return BUNDLED_API_DOCS;
  return path.join(INSTALLED_SKILL_DIR, "references", "api.md");
}

export function validateRelativeKanbanPath(rawPath) {
  if (typeof rawPath !== "string") throw new Error("path must be a string");
  let cleaned = rawPath.trim();
  if (cleaned.startsWith("/api/plugins/kanban/")) {
    cleaned = cleaned.slice("/api/plugins/kanban/".length);
  }
  cleaned = cleaned.replace(/^\/+/, "");
  if (!cleaned) throw new Error("path must not be empty");
  if (/[\x00-\x1f\x7f]/.test(cleaned)) {
    throw new Error("path contains disallowed control characters");
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(cleaned)) throw new Error("path must be relative, not a URL");
  if (cleaned.includes("\\") || cleaned.includes("?") || cleaned.includes("#")) {
    throw new Error("path contains invalid characters (pass query params via 'query' object)");
  }
  if (/%2e|%2f|%5c|%00|%09|%0a|%0d|%23|%3f|%25(?:2e|2f|5c|00|09|0a|0d|23|3f)/i.test(cleaned) || cleaned.includes("//")) {
    throw new Error("path contains disallowed traversal or encoded separator");
  }
  const segments = cleaned.split("/");
  if (segments.some((s) => s === "." || s === "..")) {
    throw new Error("path traversal is not allowed");
  }
  return cleaned;
}

export function validateAllowedFilePath(filePath, allowedRoots = defaultAllowedFileRoots()) {
  if (typeof filePath !== "string" || !filePath.trim()) {
    throw new Error("file_path must be a non-empty string");
  }
  if (filePath.includes("\0")) {
    throw new Error("file_path contains invalid NUL byte");
  }
  const resolved = path.resolve(filePath);
  const checkSensitiveRelative = (candidate, root) => {
    const rel = path.relative(root, candidate);
    if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) return;
    if (rel.split(path.sep).some((seg) => isSensitiveSegment(seg))) {
      throw new Error("file_path points to a restricted sensitive path");
    }
  };

  try {
    if (lstatSync(resolved).isSymbolicLink()) {
      throw new Error("file_path must not be a symbolic link");
    }
  } catch (err) {
    if (err instanceof Error && err.message.includes("symbolic link")) throw err;
  }

  const canonicalRoots = allowedRoots.map((r) => safeRealpath(r));
  const canonicalTarget = canonicalizeWithMissingTail(resolved);

  const lexicalRoot = allowedRoots
    .map((r) => path.resolve(r))
    .find((r) => isWithinRoot(resolved, r));
  const canonicalRoot = canonicalRoots.find((r) => isWithinRoot(canonicalTarget, r));
  if (!lexicalRoot || !canonicalRoot) {
    throw new Error(`file_path must be under allowed roots: ${allowedRoots.join(", ")}`);
  }
  checkSensitiveRelative(resolved, lexicalRoot);
  checkSensitiveRelative(canonicalTarget, canonicalRoot);
  return canonicalTarget;
}

function buildUrl(baseUrl, relPath, query) {
  const safeBase = validateLoopbackKanbanUrl(baseUrl);
  const base = new URL(safeBase);
  const safe = validateRelativeKanbanPath(relPath);
  const expectedPrefix = `${base.pathname.replace(/\/+$/, "")}/api/plugins/kanban/`;
  const url = new URL(`${safeBase}/api/plugins/kanban/${safe}`);
  if (url.origin !== base.origin || !url.pathname.startsWith(expectedPrefix) || url.hash) {
    throw new Error("Resolved Kanban URL escaped /api/plugins/kanban/ boundary");
  }
  if (query !== undefined && query !== null) {
    if (typeof query !== "object" || Array.isArray(query)) {
      throw new Error("query must be a plain object");
    }
    for (const [k, v] of Object.entries(query)) {
      if (v === undefined || v === null) continue;
      if (typeof v !== "string" && typeof v !== "number" && typeof v !== "boolean") {
        throw new Error(`query parameter '${k}' must be a string, number, or boolean`);
      }
      url.searchParams.set(k, String(v));
    }
  }
  return url;
}

export function formatErrorPayload(status, text, ticket = "") {
  let msg = text || "request failed";
  try {
    const parsed = JSON.parse(text);
    const extracted = parsed?.error || parsed?.detail;
    if (extracted !== undefined) {
      msg = typeof extracted === "string" ? extracted : JSON.stringify(extracted);
    }
  } catch {}
  if (ticket) {
    const encoded = encodeURIComponent(ticket);
    msg = msg.split(ticket).join("<REDACTED>");
    if (encoded !== ticket) {
      msg = msg.split(encoded).join("<REDACTED>");
    }
  }
  if (msg.length > MAX_ERROR_BYTES) {
    msg = `${msg.slice(0, MAX_ERROR_BYTES)}... [truncated]`;
  }
  if (status === 401) {
    return `HTTP 401: ${msg} (native-http gateway ticket was rejected; verify hermes gateway is running on this host)`;
  }
  return `HTTP ${status}: ${msg}`;
}

async function readBoundedBytes(res, maxBytes) {
  const cl = Number(res.headers?.get?.("content-length") || "0");
  if (Number.isFinite(cl) && cl > maxBytes) {
    throw new Error(`Response exceeded ${maxBytes} byte limit`);
  }
  if (!res.body || typeof res.body.getReader !== "function") {
    const buf = Buffer.from(await res.arrayBuffer());
    if (buf.length > maxBytes) throw new Error(`Response exceeded ${maxBytes} byte limit`);
    return buf;
  }
  const reader = res.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        try {
          await reader.cancel();
        } catch {}
        throw new Error(`Response exceeded ${maxBytes} byte limit`);
      }
      chunks.push(Buffer.from(value));
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {}
  }
  return Buffer.concat(chunks, total);
}

async function readBoundedText(res, maxBytes = MAX_TEXT_BYTES) {
  const buf = await readBoundedBytes(res, maxBytes);
  return buf.toString("utf8");
}

function writeFileAtomicNoFollow(targetPath, buf) {
  const dir = path.dirname(targetPath);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmpPath = path.join(dir, `.kanban-dl-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`);
  let fd = -1;
  try {
    fd = openSync(tmpPath, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | constants.O_NOFOLLOW, 0o600);
    let offset = 0;
    while (offset < buf.length) {
      const written = writeSync(fd, buf, offset, buf.length - offset);
      offset += written;
    }
    closeSync(fd);
    fd = -1;
    try {
      if (lstatSync(targetPath).isSymbolicLink()) {
        throw new Error("Refusing to overwrite symbolic link destination");
      }
    } catch (err) {
      if (err instanceof Error && err.message.includes("symbolic link")) throw err;
    }
    renameSync(tmpPath, targetPath);
  } catch (err) {
    if (fd !== -1) {
      try {
        closeSync(fd);
      } catch {}
    }
    try {
      unlinkSync(tmpPath);
    } catch {}
    throw err;
  }
}

export function createMcpHandler({
  baseUrl = undefined,
  fetchImpl = globalThis.fetch,
  apiDocsPath = resolveApiDocsPath(),
  gatewaySockPath = undefined,
  hermesHome = undefined,
  profileId = undefined,
  ticketMinter = undefined,
  allowedFileRoots = defaultAllowedFileRoots(),
} = {}) {
  const mintTicket =
    ticketMinter ||
    (() =>
      mintNativeHttpTicket({
        sockPath: gatewaySockPath,
        hermesHome,
        profileId,
      }));

  async function requestWithTicket(relPath, query, init = {}) {
    const { ticket, apiOrigin } = await mintTicket();
    const targetBase = baseUrl || process.env.HERMES_KANBAN_URL || apiOrigin || "http://127.0.0.1:9120";
    const url = buildUrl(targetBase, relPath, query);
    const headers = {
      ...(init.headers || {}),
      "X-Hermes-Gateway-Ticket": ticket,
    };
    const signal = init.signal || (typeof AbortSignal?.timeout === "function" ? AbortSignal.timeout(FETCH_TIMEOUT_MS) : undefined);
    const res = await fetchImpl(url, { ...init, headers, redirect: "error", signal });
    return { res, ticket };
  }

  async function handleToolCall(name, args) {
    if (args === undefined) args = {};
    if (!args || typeof args !== "object" || Array.isArray(args)) {
      throw new Error("arguments must be a plain object");
    }

    if (name === "kanban_read") {
      const { res, ticket } = await requestWithTicket(args.path, args.query, { method: "GET" });
      const text = await readBoundedText(res, MAX_TEXT_BYTES);
      if (!res.ok) {
        return { isError: true, content: [{ type: "text", text: formatErrorPayload(res.status, text, ticket) }] };
      }
      return { content: [{ type: "text", text }] };
    }

    if (name === "kanban_write") {
      const method = String(args.method || "").toUpperCase();
      if (!WRITE_METHODS.has(method)) {
        throw new Error("method must be POST, PATCH, PUT, or DELETE");
      }
      const headers = {};
      let body;
      if (args.body !== undefined) {
        headers["content-type"] = "application/json";
        body = JSON.stringify(args.body);
      }
      const { res, ticket } = await requestWithTicket(args.path, args.query, { method, headers, body });
      const text = await readBoundedText(res, MAX_TEXT_BYTES);
      if (!res.ok) {
        return { isError: true, content: [{ type: "text", text: formatErrorPayload(res.status, text, ticket) }] };
      }
      return { content: [{ type: "text", text }] };
    }

    if (name === "kanban_file") {
      const resolvedPath = validateAllowedFilePath(args.file_path, allowedFileRoots);
      if (args.board !== undefined && typeof args.board !== "string") {
        throw new Error("board must be a string");
      }
      const query = args.board ? { board: args.board } : undefined;
      if (args.action === "upload_attachment") {
        if (typeof args.task_id !== "string" || !args.task_id.trim()) {
          throw new Error("task_id is required and must be a non-empty string for upload_attachment");
        }
        let bytes;
        let fd = -1;
        try {
          fd = openSync(resolvedPath, constants.O_RDONLY | constants.O_NOFOLLOW);
          const st = fstatSync(fd);
          if (!st.isFile()) throw new Error("file_path must refer to a regular file");
          if (st.size > MAX_FILE_BYTES) throw new Error(`file_path exceeds ${MAX_FILE_BYTES} byte upload limit`);
          bytes = readFileSync(fd);
        } finally {
          if (fd !== -1) {
            try {
              closeSync(fd);
            } catch {}
          }
        }
        const form = new FormData();
        form.append("file", new Blob([bytes]), path.basename(resolvedPath));
        const { res, ticket } = await requestWithTicket(
          `tasks/${encodeURIComponent(args.task_id)}/attachments`,
          query,
          { method: "POST", body: form },
        );
        const text = await readBoundedText(res, MAX_TEXT_BYTES);
        if (!res.ok) {
          return { isError: true, content: [{ type: "text", text: formatErrorPayload(res.status, text, ticket) }] };
        }
        return { content: [{ type: "text", text }] };
      }
      if (args.action === "download_attachment") {
        if (
          args.attachment_id === undefined ||
          args.attachment_id === null ||
          !Number.isFinite(Number(args.attachment_id))
        ) {
          throw new Error("attachment_id is required and must be a finite number for download_attachment");
        }
        const { res, ticket } = await requestWithTicket(
          `attachments/${encodeURIComponent(String(args.attachment_id))}`,
          query,
          { method: "GET" },
        );
        if (!res.ok) {
          const text = await readBoundedText(res, MAX_ERROR_BYTES);
          return { isError: true, content: [{ type: "text", text: formatErrorPayload(res.status, text, ticket) }] };
        }
        const buf = await readBoundedBytes(res, MAX_FILE_BYTES);
        // Re-validate parent dir right before write.
        const finalTarget = validateAllowedFilePath(resolvedPath, allowedFileRoots);
        writeFileAtomicNoFollow(finalTarget, buf);
        return {
          content: [
            {
              type: "text",
              text: JSON.stringify({
                ok: true,
                saved_to: finalTarget,
                bytes: buf.length,
                content_type: res.headers.get("content-type") || "application/octet-stream",
              }),
            },
          ],
        };
      }
      throw new Error("action must be upload_attachment or download_attachment");
    }

    throw new Error(`Unknown tool: ${name}`);
  }

  return async function handleMessage(msg) {
    if (!msg || typeof msg !== "object") return null;
    const { id, method, params } = msg;
    const hasId = id !== undefined && id !== null;
    try {
      if (method === "initialize") {
        return {
          jsonrpc: "2.0",
          id,
          result: {
            protocolVersion: params?.protocolVersion === "2025-03-26" ? "2025-03-26" : "2024-11-05",
            capabilities: {
              tools: {},
              resources: {},
            },
            serverInfo: {
              name: "hermes-kanban",
              version: "1.0.0",
            },
          },
        };
      }
      if (method === "notifications/initialized" || method === "notifications/cancelled") {
        return null;
      }
      if (method === "ping") {
        return { jsonrpc: "2.0", id, result: {} };
      }
      if (method === "tools/list") {
        return { jsonrpc: "2.0", id, result: { tools: TOOL_DEFINITIONS } };
      }
      if (method === "tools/call") {
        const result = await handleToolCall(params?.name, params?.arguments);
        return { jsonrpc: "2.0", id, result };
      }
      if (method === "resources/list") {
        return {
          jsonrpc: "2.0",
          id,
          result: {
            resources: [
              {
                uri: "kanban://api-reference",
                name: "Hermes Kanban API Reference",
                description: "Complete endpoint and payload reference for Hermes Kanban HTTP routes.",
                mimeType: "text/markdown",
              },
            ],
          },
        };
      }
      if (method === "resources/read") {
        if (params?.uri !== "kanban://api-reference") {
          return {
            jsonrpc: "2.0",
            id,
            error: { code: -32002, message: `Unknown resource: ${params?.uri}` },
          };
        }
        let fd = -1;
        let text = "";
        try {
          fd = openSync(apiDocsPath, constants.O_RDONLY | constants.O_NOFOLLOW);
          const st = fstatSync(fd);
          if (!st.isFile() || st.size > MAX_API_DOCS_BYTES) {
            throw new Error("API reference file is invalid or exceeds size limit");
          }
          text = readFileSync(fd, "utf8");
        } finally {
          if (fd !== -1) {
            try {
              closeSync(fd);
            } catch {}
          }
        }
        return {
          jsonrpc: "2.0",
          id,
          result: {
            contents: [{ uri: "kanban://api-reference", mimeType: "text/markdown", text }],
          },
        };
      }
      if (!hasId) return null;
      return { jsonrpc: "2.0", id, error: { code: -32601, message: `Method not found: ${method}` } };
    } catch (err) {
      if (!hasId) return null;
      return {
        jsonrpc: "2.0",
        id,
        result: {
          isError: true,
          content: [{ type: "text", text: err instanceof Error ? err.message : String(err) }],
        },
      };
    }
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  const handleMessage = createMcpHandler();
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on("line", async (line) => {
    if (line.length > MAX_STDIN_LINE_BYTES) {
      process.stdout.write(
        `${JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "Request too large" } })}\n`,
      );
      return;
    }
    const trimmed = line.trim();
    if (!trimmed) return;
    let msg;
    try {
      msg = JSON.parse(trimmed);
    } catch {
      process.stdout.write(
        `${JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } })}\n`,
      );
      return;
    }
    const resp = await handleMessage(msg);
    if (resp) {
      process.stdout.write(`${JSON.stringify(resp)}\n`);
    }
  });
}
