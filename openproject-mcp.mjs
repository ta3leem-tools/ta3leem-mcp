#!/usr/bin/env node
/**
 * OpenProject MCP server: READ-ONLY, zero npm dependencies.
 *
 * Exposes 7 tools over MCP stdio for Claude Code (and any MCP client):
 *   - find_user
 *   - list_projects
 *   - search_work_packages
 *   - get_work_package
 *   - get_work_package_activities      (comments + journal)
 *   - get_work_package_attachments     (list files/images with download URLs)
 *   - download_attachment              (fetch binary → <tmpdir>/op-attachment-XXXXXX/{id}.ext)
 *
 * Every request is HTTP GET. There is no code path that can create, update,
 * comment, or mark anything read in OpenProject.
 *
 * Auth:
 *   OPENPROJECT_URL      e.g. https://pm.ta3leem.dev
 *   OPENPROJECT_API_KEY  My Account -> Access tokens -> API
 *
 * Cloudflare Access (pm.ta3leem.dev sits behind CF Zero Trust):
 *   CF_USE_CLOUDFLARED=1  -> fetches a session JWT via `cloudflared access token`
 *                            (requires one-time `cloudflared access login <url>`,
 *                            session lasts ~24h). Token cached 5 min in-process.
 */

import { execFileSync } from "node:child_process";
import { createInterface } from "node:readline";
import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const OP_URL = (process.env.OPENPROJECT_URL || "").replace(/\/$/, "");
const API_KEY = process.env.OPENPROJECT_API_KEY || "";
if (!OP_URL || !API_KEY) {
  console.error("OPENPROJECT_URL and OPENPROJECT_API_KEY are required");
  process.exit(1);
}

let cfToken = null;
let cfTokenAt = 0;
function cfHeaders() {
  if (process.env.CF_ACCESS_CLIENT_ID && process.env.CF_ACCESS_CLIENT_SECRET) {
    return {
      "CF-Access-Client-Id": process.env.CF_ACCESS_CLIENT_ID,
      "CF-Access-Client-Secret": process.env.CF_ACCESS_CLIENT_SECRET,
    };
  }
  if (process.env.CF_USE_CLOUDFLARED === "1") {
    const now = Date.now();
    if (!cfToken || now - cfTokenAt > 5 * 60 * 1000) {
      try {
        cfToken = execFileSync("cloudflared", ["access", "token", `--app=${OP_URL}`], {
          encoding: "utf8", timeout: 15000,
        }).trim();
        cfTokenAt = now;
      } catch {
        throw new Error(
          `Cloudflare Access session expired. Run: cloudflared access login ${OP_URL}`
        );
      }
    }
    return { "cf-access-token": cfToken };
  }
  return {};
}

async function opGet(path, params = {}) {
  const url = new URL(OP_URL + path);
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  const headers = {
    Authorization: "Basic " + Buffer.from("apikey:" + API_KEY).toString("base64"),
    Accept: "application/json",
    ...cfHeaders(),
  };
  const get = (u) => fetch(u, {
    method: "GET", // read-only by construction
    headers,
    redirect: "manual",
    signal: AbortSignal.timeout(30000),
  });
  let res = await get(url);
  const next = redirectTarget(res, url);
  if (next) {
    // Credentials must never leave the OpenProject origin.
    if (originOf(next) !== originOf(OP_URL)) {
      throw new Error(`Refused redirect to ${new URL(next).host}: not the OpenProject host`);
    }
    await res.body?.cancel();
    res = await get(next); // one hop only; a second redirect fails below
  }
  const body = await res.text();
  if (!res.ok) throw new Error(`OpenProject API ${res.status}: ${body.slice(0, 300)}`);
  if (body.trimStart().startsWith("<")) {
    // Cloudflare Access served its login page instead of the API
    throw new Error(
      `Cloudflare Access blocked the request (got HTML, not JSON). ` +
      `Run: cloudflared access login ${OP_URL} and ensure CF_USE_CLOUDFLARED=1 is set.`
    );
  }
  return JSON.parse(body);
}

/**
 * Activity _links.user carries only an href, never a title, so an activity's
 * author is unresolvable without a second lookup. Report attribution depends
 * on it: "who moved this ticket today" is the difference between counting a
 * ticket as your work and correctly excluding a QA status flip.
 */
const userNameCache = new Map();
async function resolveUser(href) {
  const id = href?.split("/").pop();
  if (!id) { return null; }
  if (!userNameCache.has(id)) {
    try {
      const u = await opGet(`/api/v3/users/${id}`);
      userNameCache.set(id, u.name || u.login || `user ${id}`);
    } catch {
      userNameCache.set(id, `user ${id}`);
    }
  }
  return { id: Number(id), name: userNameCache.get(id) };
}

/**
 * Paginating opGet, for the endpoints that really do page.
 * /principals caps at 100 per page and silently drops the rest, so a broad
 * name search loses matches without any signal. /projects has the same shape.
 * Activities and attachments are NOT paginated and must not use this.
 */
async function opGetAllPages(path, params = {}) {
  const pageSize = 100;
  const out = [];
  let offset = 1;
  for (;;) {
    const data = await opGet(path, { ...params, pageSize, offset });
    const batch = data._embedded?.elements ?? [];
    out.push(...batch);
    const total = data.total ?? out.length;
    if (batch.length === 0 || out.length >= total || out.length >= 5000) { break; }
    offset += 1;
  }
  return out;
}

/** Ids go straight into URL paths, so anything but a positive integer is rejected. */
function positiveId(v, label = "id") {
  const n = typeof v === "string" && /^\d+$/.test(v) ? Number(v) : v;
  if (!Number.isSafeInteger(n) || n <= 0) {
    throw new Error(`${label} must be a positive integer, got ${JSON.stringify(v)}`);
  }
  return n;
}

/** Absolute Location of a 3xx response, or null when it is not a redirect. */
function redirectTarget(res, from) {
  const location = res.status >= 300 && res.status < 400 ? res.headers.get("location") : null;
  if (!location) return null;
  try {
    return new URL(location, from).href;
  } catch {
    throw new Error(`Invalid redirect URL: ${location}`);
  }
}

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch {
    throw new Error(`Invalid URL: ${url}`);
  }
}

/** Last dot-part of the filename, or "bin" when it is missing or unsafe for a path. */
function safeExt(filename) {
  const parts = String(filename ?? "").split(".");
  const ext = parts.length > 1 ? parts.pop().toLowerCase() : "";
  return /^[a-z0-9]{1,8}$/.test(ext) ? ext : "bin";
}

const MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024;

// ---- tool implementations (compact output: trim HAL noise) ----

// API returns UTC; team works in IST, so convert every timestamp.
function ist(iso) {
  if (!iso) return null;
  return new Date(iso).toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata", hour12: false,
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  }).replace(",", "") + " IST";
}

function wpSummary(wp) {
  return {
    id: wp.id,
    subject: wp.subject,
    type: wp._links?.type?.title,
    status: wp._links?.status?.title,
    assignee: wp._links?.assignee?.title || null,
    author: wp._links?.author?.title,
    project: wp._links?.project?.title,
    priority: wp._links?.priority?.title,
    percentDone: wp.percentageDone,
    createdAt: ist(wp.createdAt),
    updatedAt: ist(wp.updatedAt),
    parent: wpRef(wp._links?.parent),
    description: wp.description?.raw || null,
  };
}

/** {id, subject} from a HAL link, or null. Costs no extra request. */
function wpRef(link) {
  const id = link?.href?.split("/").pop();
  return id ? { id: Number(id), subject: link.title } : null;
}

/**
 * Children and relations of one work package. Two extra GETs, so this runs for
 * get_work_package only, never per row in a search result.
 */
async function wpLinks(id) {
  const kids = await opGet("/api/v3/work_packages", {
    filters: JSON.stringify([{ parent: { operator: "=", values: [String(id)] } }]),
    pageSize: 100,
  });
  const rel = await opGet(`/api/v3/work_packages/${id}/relations`);
  return {
    children: (kids._embedded?.elements ?? []).map((c) => ({
      id: c.id, subject: c.subject, status: c._links?.status?.title,
    })),
    relations: (rel._embedded?.elements ?? []).map((r) => {
      // from/to order is not fixed, so report whichever end is not this ticket.
      const from = Number(r._links?.from?.href?.split("/").pop());
      const to = Number(r._links?.to?.href?.split("/").pop());
      const other = from === Number(id) ? to : from;
      return { type: r.type, workPackage: other, description: r.description || null };
    }),
  };
}

/**
 * Behaviour hints from the MCP tools spec. Every tool here issues HTTP GET only,
 * so a client can skip confirmation prompts and safely retry. openWorldHint is
 * true because the data lives in an external system, not in a closed set.
 */
const READ_ONLY = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: true,
};

/** Human-readable names, shown by clients that display tool titles. */
const TITLES = {
  find_user: "Find OpenProject User",
  list_projects: "List Projects",
  search_work_packages: "Search Tickets",
  get_work_package: "Read Ticket",
  get_work_package_activities: "Read Ticket History",
  get_work_package_attachments: "List Ticket Attachments",
  download_attachment: "Download Attachment",
};

const TOOLS = {
  find_user: {
    description: "Find OpenProject users/groups by (partial) name. Returns id + name.",
    outputSchema: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "number" },
          name: { type: "string" },
          type: { type: "string", description: "User or Group" },
        },
        required: ["id", "name"],
      },
    },
    inputSchema: {
      type: "object",
      properties: { name: { type: "string", description: "Partial name, e.g. 'burhan'" } },
      required: ["name"],
      additionalProperties: false,
    },
    async run(a) {
      const filters = JSON.stringify([{ name: { operator: "~", values: [a.name] } }]);
      const elements = await opGetAllPages("/api/v3/principals", { filters });
      return elements.map((p) => ({ id: p.id, name: p.name, type: p._type }));
    },
  },
  list_projects: {
    description: "List visible OpenProject projects (id, identifier, name).",
    outputSchema: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "number" },
          identifier: { type: "string" },
          name: { type: "string" },
          active: { type: "boolean" },
        },
        required: ["id", "name"],
      },
    },
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    async run() {
      const elements = await opGetAllPages("/api/v3/projects");
      return elements.map((p) => ({
        id: p.id, identifier: p.identifier, name: p.name, active: p.active,
      }));
    },
  },
  search_work_packages: {
    description:
      "Search work packages by free-text subject and/or filters. Returns most recently updated first unless sort is set.",
    maxResultSizeChars: 200000,
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "Free-text match on subject" },
        project_id: { type: "number", description: "Limit to one project id" },
        status: { type: "string", enum: ["open", "closed", "all"], description: "Default open" },
        assignee_me: { type: "boolean", description: "Only work packages assigned to me" },
        assignee_name: { type: "string", description: "Assignee by (partial) name, e.g. 'burhan', resolved via principals lookup" },
        updated_since: { type: "string", description: "Only WPs updated on/after this date (YYYY-MM-DD)" },
        updated_until: { type: "string", description: "Only WPs updated on/before this date (YYYY-MM-DD, inclusive). Default: today" },
        page_size: { type: "number", description: "Max results, default 20" },
        sort: { type: "string", enum: ["newest", "oldest"], description: "Sort by createdAt: newest or oldest. Default when omitted: most recently updated first" },
        offset: { type: "number", description: "1-based page number for pagination (use with page_size to page past the first batch)" },
      },
      additionalProperties: false,
    },
    async run(a) {
      const filters = [];
      if (a.query) filters.push({ subject: { operator: "~", values: [a.query] } });
      const status = a.status || "open";
      if (status !== "all") filters.push({ status: { operator: status === "open" ? "o" : "c", values: [] } });
      if (a.assignee_me) filters.push({ assignee: { operator: "=", values: ["me"] } });
      if (a.assignee_name) {
        const pf = JSON.stringify([{ name: { operator: "~", values: [a.assignee_name] } }]);
        const found = (await opGet("/api/v3/principals", { filters: pf }))._embedded.elements;
        if (!found.length) throw new Error(`No OpenProject user matches "${a.assignee_name}". Try find_user`);
        filters.push({ assignee: { operator: "=", values: [String(found[0].id)] } });
      }
      if (a.updated_since || a.updated_until) {
        // Server-TZ trap: "<>d" with today's date as upper bound EXCLUDES today's
        // updates. Always push the upper bound one day past the inclusive end date.
        const end = a.updated_until || ist(new Date().toISOString()).slice(0, 10).split("/").reverse().join("-");
        const d = new Date(end + "T00:00:00Z");
        d.setUTCDate(d.getUTCDate() + 1);
        const upper = d.toISOString().slice(0, 10);
        filters.push({ updatedAt: { operator: "<>d", values: [a.updated_since || "1970-01-01", upper] } });
      }
      const path = a.project_id
        ? `/api/v3/projects/${positiveId(a.project_id, "project_id")}/work_packages`
        : "/api/v3/work_packages";
      const data = await opGet(path, {
        filters: JSON.stringify(filters),
        sortBy: JSON.stringify(a.sort ? [["createdAt", a.sort === "oldest" ? "asc" : "desc"]] : [["updatedAt", "desc"]]),
        pageSize: a.page_size || 20,
        offset: a.offset || 1,
      });
      return { total: data.total, items: data._embedded.elements.map(wpSummary) };
    },
  },
  get_work_package: {
    description: "Get one work package by id: full description, plus its parent, child tickets and related tickets.",
    maxResultSizeChars: 200000,
    inputSchema: {
      type: "object",
      properties: { id: { type: "number" } },
      required: ["id"],
      additionalProperties: false,
    },
    async run(a) {
      const id = positiveId(a.id);
      const [wp, links] = await Promise.all([
        opGet(`/api/v3/work_packages/${id}`),
        wpLinks(id),
      ]);
      return { ...wpSummary(wp), ...links };
    },
  },
  get_work_package_activities: {
    description: "Get comments + change journal for a work package, oldest first. Returns the whole journal. On a very long ticket use limit+offset to pull it in chunks.",
    maxResultSizeChars: 200000,
    inputSchema: {
      type: "object",
      properties: {
        id: { type: "number" },
        limit: { type: "number", description: "Max activities to return. Omit for all. Use with offset to walk a very long ticket in chunks when the full journal overflows the tool-output limit." },
        offset: { type: "number", description: "0-based index of the first activity to return. Default 0." },
      },
      required: ["id"],
      additionalProperties: false,
    },
    async run(a) {
      const data = await opGet(`/api/v3/work_packages/${positiveId(a.id)}/activities`);
      const from = a.offset || 0;
      const all = data._embedded.elements;
      const slice = a.limit ? all.slice(from, from + a.limit) : all.slice(from);
      const authors = await Promise.all(slice.map((act) => resolveUser(act._links?.user?.href)));
      return slice.map((act, i) => ({
        version: act.version,
        user: authors[i]?.name ?? null,
        userId: authors[i]?.id ?? null,
        createdAt: ist(act.createdAt),
        comment: act.comment?.raw || null,
        changes: (act.details || []).map((d) => d.raw),
      }));
    },
  },

  get_work_package_attachments: {
    description: "List attachments (files, images) for a work package. Returns id, filename, contentType, size, createdAt, author, and downloadUrl for each attachment.",
    outputSchema: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "number" },
          fileName: { type: "string" },
          fileSize: { type: "number" },
          contentType: { type: "string" },
          createdAt: { type: ["string", "null"], description: "DD/MM/YYYY HH:mm IST" },
          author: { type: ["string", "null"] },
          downloadUrl: { type: ["string", "null"] },
        },
        required: ["id", "fileName"],
      },
    },
    inputSchema: {
      type: "object",
      properties: { id: { type: "number", description: "Work package ID" } },
      required: ["id"],
      additionalProperties: false,
    },
    async run(a) {
      const data = await opGet(`/api/v3/work_packages/${positiveId(a.id)}/attachments`);
      return data._embedded.elements.map((att) => ({
        id: att.id,
        fileName: att.fileName,
        fileSize: att.fileSize,
        contentType: att.contentType,
        createdAt: ist(att.createdAt),
        author: att._links?.author?.title || null,
        downloadUrl: att._links?.staticDownloadLocation?.href || att._links?.downloadLocation?.href || null,
      }));
    },
  },

  download_attachment: {
    // Reads from OpenProject but writes a local file, so it is not read-only.
    annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: true },
    description: "Download an attachment by ID (max 50 MB) and save it to a fresh private temp directory. Returns the local file path so Claude Code can Read/view it as an image.",
    inputSchema: {
      type: "object",
      properties: {
        id: { type: "number", description: "Attachment ID from get_work_package_attachments" },
        filename: { type: "string", description: "Original filename (used for extension)" },
      },
      required: ["id", "filename"],
      additionalProperties: false,
    },
    async run(a) {
      const id = positiveId(a.id);
      const att = await opGet(`/api/v3/attachments/${id}`);
      const downloadUrl = att._links?.staticDownloadLocation?.href || att._links?.downloadLocation?.href;
      if (!downloadUrl) throw new Error("No download URL found for attachment " + id);

      // Relative paths come from OpenProject (e.g. /api/v3/attachments/123/content), so make them absolute.
      const absoluteUrl = downloadUrl.startsWith("/") ? OP_URL + downloadUrl : downloadUrl;
      const opOrigin = originOf(OP_URL);
      // Credentials go only to the OpenProject origin, never to a presigned storage URL.
      const headersFor = (url) => originOf(url) === opOrigin
        ? { Authorization: "Basic " + Buffer.from("apikey:" + API_KEY).toString("base64"), ...cfHeaders() }
        : {};
      const get = (url) => fetch(url, {
        headers: headersFor(url),
        redirect: "manual",
        signal: AbortSignal.timeout(60000),
      });

      let res = await get(absoluteUrl);
      const next = redirectTarget(res, absoluteUrl);
      if (next) {
        await res.body?.cancel();
        res = await get(next); // one hop only; a second redirect fails below
      }
      if (!res.ok) {
        const body = await res.text();
        throw new Error(`Download failed ${res.status}: ${body.slice(0, 300)}`);
      }

      const tooBig = () => new Error(`Attachment ${id} exceeds the ${MAX_ATTACHMENT_BYTES / 1024 / 1024} MB limit`);
      if (Number(res.headers.get("content-length")) > MAX_ATTACHMENT_BYTES) {
        await res.body?.cancel();
        throw tooBig();
      }
      const chunks = [];
      let size = 0;
      for await (const chunk of res.body ?? []) {
        size += chunk.length;
        if (size > MAX_ATTACHMENT_BYTES) throw tooBig();
        chunks.push(chunk);
      }
      const buffer = Buffer.concat(chunks);

      const dir = await mkdtemp(join(tmpdir(), "op-attachment-"));
      const tmpPath = join(dir, `${id}.${safeExt(a.filename)}`);
      await writeFile(tmpPath, buffer, { flag: "wx" });

      return { path: tmpPath, size: buffer.length, contentType: att.contentType };
    },
  },
};

// ---- minimal MCP stdio transport (newline-delimited JSON-RPC 2.0) ----

/**
 * The one spec revision this transport implements. 2025-06-18 is what adds
 * structuredContent to tool results, which is why results carry both a text
 * block and the parsed value: a client on an older revision reads the text and
 * behaves exactly as before.
 */
const PROTOCOL_VERSION = "2025-06-18";

/**
 * MCP 2025-06-18 requires structuredContent to be a JSON object, so a tool that
 * naturally returns a list is wrapped under `items` instead of being sent bare.
 * A bare array made strict clients reject the whole result.
 */
function structuredResult(value) {
  if (Array.isArray(value)) return { items: value };
  if (value && typeof value === "object") return value;
  return { value };
}

/** Same wrap for the declared schema, so outputSchema keeps matching the payload. */
function wrapListSchema(schema) {
  return schema?.type === "array"
    ? { type: "object", properties: { items: schema }, required: ["items"] }
    : schema;
}

function send(msg) {
  process.stdout.write(JSON.stringify(msg) + "\n");
}

const rl = createInterface({ input: process.stdin, terminal: false });
rl.on("line", async (line) => {
  line = line.trim();
  if (!line) return;
  let req;
  try { req = JSON.parse(line); } catch { return; }
  if (req.id === undefined) return; // notification: nothing to answer

  try {
    if (req.method === "initialize") {
      send({
        jsonrpc: "2.0", id: req.id,
        result: {
          // Answer with what this server actually implements, never an echo of
          // whatever the client asked for. Echoing claims support for features
          // (resultType, _meta, structuredContent) that are not implemented here.
          protocolVersion: PROTOCOL_VERSION,
          capabilities: { tools: {} },
          serverInfo: { name: "openproject-readonly", version: "1.0.0" },
        },
      });
    } else if (req.method === "tools/list") {
      send({
        jsonrpc: "2.0", id: req.id,
        result: {
          tools: Object.entries(TOOLS).map(([name, t]) => ({
            name,
            title: TITLES[name],
            description: t.description,
            inputSchema: t.inputSchema,
            ...(t.outputSchema ? { outputSchema: wrapListSchema(t.outputSchema) } : {}),
            annotations: t.annotations ?? READ_ONLY,
            ...(t.maxResultSizeChars ? { _meta: { "anthropic/maxResultSizeChars": t.maxResultSizeChars } } : {}),
          })),
        },
      });
    } else if (req.method === "tools/call") {
      const tool = TOOLS[req.params?.name];
      if (!tool) throw new Error(`Unknown tool: ${req.params?.name}`);
      const result = await tool.run(req.params?.arguments || {});
      send({
        jsonrpc: "2.0", id: req.id,
        result: {
          content: [{ type: "text", text: JSON.stringify(result, null, 2) }],
          structuredContent: structuredResult(result),
        },
      });
    } else if (req.method === "ping") {
      send({ jsonrpc: "2.0", id: req.id, result: {} });
    } else {
      send({ jsonrpc: "2.0", id: req.id, error: { code: -32601, message: `Method not found: ${req.method}` } });
    }
  } catch (err) {
    if (req.method === "tools/call") {
      send({
        jsonrpc: "2.0", id: req.id,
        result: { content: [{ type: "text", text: `Error: ${err.message}` }], isError: true },
      });
    } else {
      send({ jsonrpc: "2.0", id: req.id, error: { code: -32603, message: err.message } });
    }
  }
});
