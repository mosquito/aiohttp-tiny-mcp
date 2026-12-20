/* Browser MCP client; revision differences are defined in REVISIONS. */

"use strict";


const REVISIONS = {
  "2026-07-28": {
    describe: "server/discover",
    handshake: false,       // no initialize, and nothing to complete
    meta: true,             // identity and capabilities on every request
    versionHeader: true,
    methodHeader: true,     // Mcp-Method, and Mcp-Name where it applies
    ask: "result",          // the question comes back as the result
    extensions: true,
  },
  "2025-11-25": {
    describe: "initialize",
    handshake: true,        // stated once, and remembered
    meta: false,
    versionHeader: true,
    methodHeader: false,
    ask: "push",            // pushed on the open stream, answered separately
  },
  "2025-06-18": {
    describe: "initialize",
    handshake: true,
    meta: false,
    versionHeader: true,
    methodHeader: false,
    ask: "push",
  },
  "2025-03-26": {
    describe: "initialize",
    handshake: true,
    meta: false,
    versionHeader: false,   // its absence is what implies this revision
    methodHeader: false,
    ask: "arguments",       // the question rides in the tool call itself
  },
  "2024-11-05": {
    // The first published revision. It predates Streamable HTTP, so a real
    // client of it speaks the two-endpoint HTTP+SSE transport instead; this
    // page reaches a server that accepts the revision over the transport it
    // has, which is what makes it useful for seeing the projection.
    describe: "initialize",
    handshake: true,
    meta: false,
    versionHeader: false,
    methodHeader: false,
    ask: "arguments",
  },
};

const NAME_HEADER_METHODS = new Set(["tools/call", "resources/read", "prompts/get"]);

// Package-specific retry fields for the pre-elicitation revision.
const ASKED_META = "dev.aiohttp-tiny-mcp/inputRequired";
const ANSWERS_KEY = "mcpAnswers";
const STATE_KEY = "mcpState";

const CLIENT = { name: "aiohttp-tiny-mcp-console", version: "0.1.0" };
const SKILLS_EXTENSION = "io.modelcontextprotocol/skills";

const DRIVEN = new Set([ANSWERS_KEY, STATE_KEY]);


function authenticationSchemes(challenge) {
  // Commas separate challenges and parameters, except inside quoted strings.
  const parts = challenge.match(/(?:[^,"]|"(?:\\.|[^"\\])*")+/g) || [];
  const schemes = parts.flatMap((part) => {
    const match = part.trim().match(/^([\w!#$%&'*+.^`|~-]+)(?:\s+(?!\s*=)|$)/);
    return match ? [match[1].toLowerCase()] : [];
  });
  return [...new Set(schemes)];
}

function bearerMetadata(challenge) {
  const parts = challenge.match(/(?:[^,"]|"(?:\\.|[^"\\])*")+/g) || [];
  let bearer = false;
  for (let part of parts) {
    part = part.trim();
    const scheme = part.match(/^([\w!#$%&'*+.^`|~-]+)(?:\s+(?!\s*=)|$)/);
    if (scheme) {
      bearer = scheme[1].toLowerCase() === "bearer";
      part = part.slice(scheme[0].length);
    }
    const param = part.match(/^resource_metadata\s*=\s*"((?:\\.|[^"\\])*)"$/i);
    if (bearer && param) return param[1].replace(/\\(.)/g, "$1");
  }
  return null;
}

class HttpError extends Error {
  constructor(response) {
    const status = response.status;
    super(status === 401 ? "Authentication required (HTTP 401)."
      : status === 403 ? "Access denied (HTTP 403)."
      : `HTTP ${status}: request failed.`);
    this.status = status;
    this.schemes = authenticationSchemes(response.headers.get("WWW-Authenticate") || "");
    this.resourceMetadata = bearerMetadata(response.headers.get("WWW-Authenticate") || "");
  }
}

function oauthUrl(value, origin) {
  const url = new URL(value);
  if (url.origin !== origin || url.username || url.password || url.hash) {
    throw new Error("Console OAuth endpoints must use this server's origin without URL credentials or fragments.");
  }
  return url;
}

async function oauthJson(url, options = {}) {
  const response = await fetch(url, {credentials: "omit", redirect: "error", ...options});
  if (!response.ok) throw new Error(`OAuth request failed (HTTP ${response.status}).`);
  const data = await response.json();
  if (!data || typeof data !== "object" || Array.isArray(data) || data.error) {
    throw new Error("The OAuth server returned an invalid response.");
  }
  return data;
}

async function discoverOAuth(metadataUri, endpoint) {
  const origin = new URL(endpoint).origin;
  const resource = await oauthJson(oauthUrl(metadataUri, origin));
  // Query parameters can select a wire revision without changing the MCP resource.
  const target = new URL(endpoint);
  target.search = "";
  const resourceUrl = oauthUrl(resource.resource, origin);
  if (resourceUrl.href !== target.href) throw new Error("OAuth metadata describes another MCP resource.");
  const issuer = resource.authorization_servers?.[0];
  const issuerUrl = oauthUrl(issuer, origin);
  if (issuerUrl.search) throw new Error("The OAuth issuer must not contain a query string.");
  const metadataUrl = new URL("/.well-known/oauth-authorization-server" +
    issuerUrl.pathname.replace(/\/$/, ""), origin);
  const server = await oauthJson(metadataUrl);
  if (server.issuer !== issuer || server.authorization_response_iss_parameter_supported !== true ||
      !server.code_challenge_methods_supported?.includes("S256") ||
      !server.response_types_supported?.includes("code") ||
      !server.token_endpoint_auth_methods_supported?.includes("none")) {
    throw new Error("The OAuth server must support public clients, issuer validation, and PKCE S256.");
  }
  return {
    issuer, resource: resource.resource,
    authorize: oauthUrl(server.authorization_endpoint, origin).href,
    token: oauthUrl(server.token_endpoint, origin).href,
    scopes: Array.isArray(resource.scopes_supported) ? resource.scopes_supported : [],
  };
}

function oauthRandom() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return oauthBase64(bytes);
}

function oauthBase64(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function oauthChallenge(verifier) {
  return oauthBase64(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));
}

async function exchangeOAuthCode(config, clientId, redirectUri, verifier, state, response) {
  if (response.state !== state || response.iss !== config.issuer) {
    throw new Error("The OAuth response state or issuer does not match this sign-in.");
  }
  if (response.error || typeof response.code !== "string" || !response.code) {
    throw new Error("OAuth sign-in was refused or cancelled.");
  }
  const result = await oauthJson(config.token, {
    method: "POST",
    headers: {"Content-Type": "application/x-www-form-urlencoded", Accept: "application/json"},
    body: new URLSearchParams({grant_type: "authorization_code", client_id: clientId,
      redirect_uri: redirectUri, resource: config.resource, code: response.code, code_verifier: verifier}),
  });
  if (typeof result.access_token !== "string" || !result.access_token ||
      String(result.token_type).toLowerCase() !== "bearer") {
    throw new Error("The OAuth server returned no usable Bearer token.");
  }
  return result.access_token;
}

class ConsoleCredentials {
  constructor() { this.clear(); }

  static scope(endpoint) {
    const url = new URL(endpoint);
    return url.origin + url.pathname;
  }

  clear() {
    this.endpoint = null;
    this.method = null;
    this.headers = {};
    this.record = null;
  }

  storageKey(endpoint) {
    return this.legacyStorageKey(ConsoleCredentials.scope(endpoint));
  }

  legacyStorageKey(endpoint) {
    if (typeof location === "undefined" || typeof location.pathname !== "string") return null;
    return `mcp-console-credentials:${JSON.stringify([location.pathname, endpoint])}`;
  }

  apply(endpoint, method, username, secret, header) {
    if (typeof endpoint !== "string" || !endpoint ||
        ![username, secret, header].every((value) => typeof value === "string")) {
      throw new Error("Enter valid authentication fields.");
    }
    let name = "Authorization";
    let value;
    if (method === "basic") {
      if (username.includes(":") || /[\x00-\x1f\x7f]/.test(username + secret)) {
        throw new Error("Basic credentials cannot contain control characters or a colon in the username.");
      }
      const bytes = new TextEncoder().encode(`${username}:${secret}`);
      let binary = "";
      bytes.forEach((byte) => { binary += String.fromCharCode(byte); });
      value = `Basic ${btoa(binary)}`;
    } else if (method === "bearer") {
      if (!/^[A-Za-z0-9._~+/-]+=*$/.test(secret)) throw new Error("Enter a valid Bearer token.");
      value = `Bearer ${secret}`;
    } else if (method === "custom") {
      name = header.trim();
      // Restrict custom credentials to Authorization and application X-* headers.
      if (!/^(Authorization|X-[A-Za-z0-9-]+)$/i.test(name)) {
        throw new Error("Use Authorization or an X-* authentication header.");
      }
      if (!/^[\x20-\x7e]+$/.test(secret) || secret !== secret.trim()) {
        throw new Error("The header value must use printable ASCII without surrounding spaces.");
      }
      value = secret;
    } else if (method !== "none" && method !== "query") {
      throw new Error("Choose an authentication method.");
    }
    endpoint = ConsoleCredentials.scope(endpoint);
    this.endpoint = endpoint;
    this.method = method;
    this.headers = value === undefined ? {} : { [name]: value };
    this.record = { endpoint, method, username, secret, header };
  }

  set(endpoint, method, username, secret, header) {
    this.apply(endpoint, method, username, secret, header);
    try {
      const key = this.storageKey(endpoint);
      if (key && typeof localStorage !== "undefined") {
        localStorage.setItem(key, JSON.stringify({ version: 1, ...this.record }));
      }
    } catch {}
  }

  restore(endpoint) {
    this.clear();
    try {
      const key = this.storageKey(endpoint);
      if (!key || typeof localStorage === "undefined") return false;
      const legacyKey = this.legacyStorageKey(endpoint);
      const stored = localStorage.getItem(key);
      const legacy = stored === null && legacyKey !== key;
      const record = JSON.parse(legacy ? localStorage.getItem(legacyKey) : stored);
      const expected = legacy ? endpoint : ConsoleCredentials.scope(endpoint);
      if (!record || record.version !== 1 || record.endpoint !== expected) return false;
      this.apply(endpoint, record.method, record.username, record.secret, record.header);
      if (legacy) {
        try {
          localStorage.setItem(key, JSON.stringify({version: 1, ...this.record}));
          localStorage.removeItem(legacyKey);
        } catch {}
      }
      return true;
    } catch {
      return false;
    }
  }

  forget(endpoint) {
    try {
      const key = this.storageKey(endpoint);
      if (key && typeof localStorage !== "undefined") {
        localStorage.removeItem(key);
        const legacyKey = this.legacyStorageKey(endpoint);
        if (legacyKey !== key) localStorage.removeItem(legacyKey);
      }
    } catch {}
    if (this.endpoint === ConsoleCredentials.scope(endpoint)) this.clear();
  }

  forEndpoint(endpoint) {
    return ConsoleCredentials.scope(endpoint) === this.endpoint ? { ...this.headers } : {};
  }
}


class Client {
  constructor(url, version, options) {
    this.url = url;
    this.version = version;
    this.rules = REVISIONS[version];
    this.answerable = options.answerable;
    this.completion = Boolean(options.completion);
    this.onFrame = options.onFrame;       // every message, either way
    this.onNotify = options.onNotify;     // progress, logging, changes
    this.onQuestion = options.onQuestion; // returns an ElicitResult
    this.onCompletion = options.onCompletion;
    this.authHeaders = { ...(options.authHeaders || {}) };
    this.onAuthError = options.onAuthError;
    this.notifications = Boolean(options.notifications);
    this.onNotificationError = options.onNotificationError;
    this.abort = new AbortController();
    this.abort.signal.addEventListener("abort", () => this.stopNotifications(), { once: true });
    // Return the server-issued session id on subsequent requests.
    this.sessionId = null;
    this.counter = 0;
    this.tools = new Map();
    this.serverCapabilities = {};
    this.resourceUris = new Set();
    this.readUris = new Set();
    this.notificationStarted = false;
    this.notificationAbort = null;
    this.notificationTask = Promise.resolve();
    this.notificationFilter = null;
    this.lastEventId = null;
  }

  get capabilities() {
    return {
      ...(this.answerable ? { elicitation: {} } : {}),
      ...(this.completion ? { sampling: {} } : {}),
    };
  }

  answerer(method) {
    if (method === "elicitation/create" && this.answerable) return this.onQuestion;
    if (method === "sampling/createMessage" && this.completion) return this.onCompletion;
    return null;
  }

  async answer(request) {
    const callback = this.answerer(request.method);
    if (!callback) return { error: { code: -32601, message: `unsupported: ${request.method}` } };
    try {
      return { result: await callback(request.params || {}, this.abort.signal) };
    } catch (error) {
      return { error: { code: error.code ?? -32603, message: error.message } };
    }
  }

  nextId() {
    this.counter += 1;
    return this.counter;
  }

  decorate(params, method) {
    const shaped = { ...params };
    if (this.rules.meta) {
      shaped._meta = {
        ...(shaped._meta || {}),
        "io.modelcontextprotocol/protocolVersion": this.version,
        "io.modelcontextprotocol/clientInfo": CLIENT,
        "io.modelcontextprotocol/clientCapabilities": this.capabilities,
      };
    }
    return shaped;
  }

  headers(method, name) {
    const headers = {
      ...this.authHeaders,
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
    };
    if (this.rules.versionHeader) headers["MCP-Protocol-Version"] = this.version;
    if (this.rules.methodHeader) {
      headers["Mcp-Method"] = method;
      if (name && NAME_HEADER_METHODS.has(method)) headers["Mcp-Name"] = encodeHeader(name);
    }
    if (this.sessionId) headers["Mcp-Session-Id"] = this.sessionId;
    return headers;
  }

  async post(envelope, method, name, signal = this.abort.signal) {
    this.onFrame("sent", envelope);
    const response = await fetch(this.url, {
      method: "POST",
      headers: this.headers(method, name),
      body: JSON.stringify(envelope),
      credentials: "omit",
      redirect: "error",
      signal,
    });
    await this.checkResponse(response, signal);
    return response;
  }

  async checkResponse(response, signal) {
    if (signal.aborted) {
      await response.body?.cancel();
      throw new DOMException("The request was aborted.", "AbortError");
    }
    if (!response.ok) {
      const error = new HttpError(response);
      const authenticationFailure = error.status === 401 ||
        (error.status === 403 && error.schemes.length > 0);
      // Preserve protocol error codes and data on non-authentication failures.
      if (!authenticationFailure) {
        const body = await response.json().catch(() => null);
        if (body?.jsonrpc === "2.0" && body.error) {
          this.onFrame("received", body);
          throw Object.assign(new Error(body.error.message), {
            code: body.error.code, data: body.error.data, status: response.status,
          });
        }
      }
      if (!response.bodyUsed) await response.body?.cancel();
      if (authenticationFailure && !signal.aborted) this.onAuthError?.(error);
      throw error;
    }
  }

  // Read frames before EOF so pushed questions can be answered while the stream stays open.
  async *frames(envelope, method, name, signal = this.abort.signal) {
    const response = await this.post(envelope, method, name, signal);
    const issued = response.headers.get("Mcp-Session-Id");
    if (issued) this.sessionId = issued;
    yield* this.responseFrames(response, signal);
  }

  async *responseFrames(response, signal, onEventId) {
    const kind = (response.headers.get("Content-Type") || "").split(";")[0].trim();
    if (kind !== "text/event-stream") {
      const text = await response.text();
      if (!text || signal.aborted) return;
      const body = JSON.parse(text);
      this.onFrame("received", body);
      yield body;
      return;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let eventId = null;
    let data = [];
    const cancel = () => { reader.cancel().catch(() => {}); };
    signal.addEventListener("abort", cancel, { once: true });
    try {
      while (!signal.aborted) {
        const { value, done } = await reader.read();
        if (done || signal.aborted) break;
        buffer += decoder.decode(value, { stream: true });
        let cut;
        while ((cut = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0, cut).trim();
          buffer = buffer.slice(cut + 1);
          if (line.startsWith("id:")) eventId = line.slice(3).trim();
          if (line.startsWith("data:")) data.push(line.slice(5).trim());
          if (line !== "") continue;
          const text = data.join("\n");
          const body = text ? JSON.parse(text) : null;
          // Commit the resume cursor only after the complete event is received.
          if (eventId !== null) onEventId?.(eventId);
          eventId = null;
          data = [];
          if (body === null) continue;
          this.onFrame("received", body);
          yield body;
          if (signal.aborted) return;
        }
      }
    } finally {
      signal.removeEventListener("abort", cancel);
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  answers(frame, id) {
    if (!("result" in frame) && !("error" in frame)) return false;
    // Pre-decode errors have id: null but still answer this request.
    return frame.id === id || ("error" in frame && frame.id === null);
  }

  async request(method, params, name, signal = this.abort.signal) {
    const envelope = {
      jsonrpc: "2.0",
      id: this.nextId(),
      method,
      params: this.decorate(params || {}, method),
    };
    let body = null;
    for await (const frame of this.frames(envelope, method, name, signal)) {
      if (this.answers(frame, envelope.id)) {
        body = frame;
        break;
      }
      await this.incoming(frame);
    }
    if (body === null) throw new Error(`${method} ended without a reply`);
    if (body.error) {
      const failure = new Error(body.error.message);
      failure.code = body.error.code;
      failure.data = body.error.data;
      throw failure;
    }
    return body.result;
  }

  async notify(method, params) {
    const envelope = { jsonrpc: "2.0", method, params: this.decorate(params || {}, method) };
    const response = await this.post(envelope, method);
    await response.body?.cancel();
  }

  async incoming(frame) {
    if (frame.id === undefined || frame.id === null) {
      this.onNotify(frame);
      return;
    }
    if (!frame.method) return;
    const reply = { jsonrpc: "2.0", id: frame.id, ...await this.answer(frame) };
    const response = await this.post(reply, frame.method);
    await response.body?.cancel();
  }


  async initialize() {
    const params = this.rules.handshake
      ? { protocolVersion: this.version, clientInfo: CLIENT, capabilities: this.capabilities }
      : {};
    const result = await this.request(this.rules.describe, params);
    this.serverCapabilities = result.capabilities || {};
    if (this.rules.handshake) await this.notify("notifications/initialized", {});
    return result;
  }

  get extensions() {
    return this.rules.extensions ? this.serverCapabilities.extensions || {} : {};
  }

  notificationSelection() {
    const caps = this.serverCapabilities;
    const selected = {};
    for (const kind of ["tools", "prompts", "resources"]) {
      if (caps[kind]?.listChanged) selected[`${kind}ListChanged`] = true;
    }
    if (caps.resources?.subscribe) {
      const uris = [...new Set([...this.resourceUris, ...this.readUris])].sort();
      if (uris.length) selected.resourceSubscriptions = uris;
    }
    const methods = [...new Set(Object.values(this.extensions).flatMap((extension) => {
      const declared = extension.notifications || {};
      return Array.isArray(declared) ? declared : Object.keys(declared);
    }))].sort();
    if (methods.length) selected.methods = methods;
    return selected;
  }

  startNotifications() {
    if (!this.notifications || this.abort.signal.aborted) return;
    this.notificationStarted = true;
    const selected = this.notificationSelection();
    const listening = Object.keys(selected).length > 0 ||
      (!this.rules.meta && Object.hasOwn(this.serverCapabilities, "logging"));
    const key = JSON.stringify({ selected, listening });
    if (this.notificationFilter === key) return;
    this.notificationAbort?.abort();
    this.notificationFilter = key;
    const controller = new AbortController();
    this.notificationAbort = controller;
    const previous = this.notificationTask;
    this.notificationTask = previous.then(async () => {
      if (controller.signal.aborted || !listening) return;
      await this.listenNotifications(selected, controller.signal);
    });
  }

  stopNotifications() {
    this.notificationStarted = false;
    this.notificationFilter = null;
    this.notificationAbort?.abort();
    this.notificationAbort = null;
  }

  async listenNotifications(selected, signal) {
    let delay = 500;
    while (!signal.aborted) {
      try {
        let response;
        let id;
        if (this.rules.meta) {
          const method = "subscriptions/listen";
          id = this.nextId();
          response = await this.post({
            jsonrpc: "2.0", id, method,
            params: this.decorate({ notifications: selected }, method),
          }, method, undefined, signal);
        } else {
          for (const uri of selected.resourceSubscriptions || []) {
            if (signal.aborted) return;
            await this.request("resources/subscribe", { uri }, uri, signal);
          }
          if (signal.aborted) return;
          const headers = this.headers();
          headers.Accept = "text/event-stream";
          if (this.lastEventId !== null) headers["Last-Event-ID"] = this.lastEventId;
          response = await fetch(this.url, {
            method: "GET", headers, credentials: "omit", redirect: "error", signal,
          });
          await this.checkResponse(response, signal);
        }
        if (signal.aborted) {
          await response.body?.cancel();
          return;
        }
        const kind = (response.headers.get("Content-Type") || "").split(";")[0].trim();
        for await (const frame of this.responseFrames(response, signal, (eventId) => {
          if (!this.rules.meta) this.lastEventId = eventId;
        })) {
          if (signal.aborted) return;
          if (id !== undefined && this.answers(frame, id)) {
            if (frame.error) throw Object.assign(new Error(frame.error.message), frame.error);
            return;
          }
          delay = 500;
          await this.incoming(frame);
        }
        if (signal.aborted) return;
        if (kind !== "text/event-stream") {
          throw Object.assign(new Error("Notifications require an SSE response."), { permanent: true });
        }
        throw new Error("The notification stream closed. Reconnecting.");
      } catch (error) {
        if (signal.aborted) return;
        this.onNotificationError?.(error);
        const rejected = [-32600, -32601, -32602].includes(error.code);
        if (error.permanent || rejected || (error.status >= 400 && error.status < 500)) return;
        await new Promise((resolve) => {
          const finish = () => {
            clearTimeout(timer);
            signal.removeEventListener("abort", finish);
            resolve();
          };
          const timer = setTimeout(finish, delay);
          signal.addEventListener("abort", finish, { once: true });
          if (signal.aborted) finish();
        });
        delay = Math.min(delay * 2, 15000);
      }
    }
  }

  async pages(method, key) {
    const items = [];
    const seen = new Set();
    let cursor;
    do {
      const result = await this.request(method, cursor === undefined ? {} : { cursor });
      items.push(...(result[key] || []));
      cursor = result.nextCursor;
      if (cursor !== undefined && cursor !== null) {
        if (typeof cursor !== "string" || seen.has(cursor)) {
          throw new Error(`${method} returned an invalid or repeated cursor`);
        }
        seen.add(cursor);
      }
    } while (cursor !== undefined && cursor !== null);
    return items;
  }

  async listTools() {
    const tools = Object.hasOwn(this.serverCapabilities, "tools")
      ? await this.pages("tools/list", "tools") : [];
    this.tools = new Map(tools.map((tool) => [tool.name, tool]));
    return tools;
  }

  async listResources() {
    if (!Object.hasOwn(this.serverCapabilities, "resources")) {
      this.resourceUris.clear();
      this.readUris.clear();
      if (this.notificationStarted) this.startNotifications();
      return { resources: [], templates: [] };
    }
    const resources = await this.pages("resources/list", "resources");
    let templates = [];
    try {
      templates = await this.pages("resources/templates/list", "resourceTemplates");
    } catch (error) {
      /* A server with no templates may not expose the method. */
      if (error instanceof HttpError) throw error;
    }
    this.resourceUris = new Set(resources.map((resource) => resource.uri));
    if (this.notificationStarted) this.startNotifications();
    return { resources, templates };
  }

  async listPrompts() {
    return Object.hasOwn(this.serverCapabilities, "prompts")
      ? this.pages("prompts/list", "prompts") : [];
  }

  async listSkills() {
    if (!Object.hasOwn(this.extensions, SKILLS_EXTENSION)) return [];
    return this.pages("skills/list", "skills");
  }

  async getSkill(uri) {
    if (!Object.hasOwn(this.extensions, SKILLS_EXTENSION)) {
      throw new Error("This server has not declared the Skills extension for this revision.");
    }
    const result = await this.request("skills/get", { uri });
    if (!result.skill || result.skill.uri !== uri) {
      throw new Error("skills/get returned a different skill URI");
    }
    return result.skill;
  }

  async readResource(uri) {
    if (!Object.hasOwn(this.serverCapabilities, "resources")) {
      throw new Error("This server has not declared native resources for this connection.");
    }
    const result = await this.request("resources/read", { uri }, uri);
    this.readUris.add(uri);
    if (this.notificationStarted) this.startNotifications();
    return result;
  }

  async getPrompt(name, argumentValues) {
    if (!Object.hasOwn(this.serverCapabilities, "prompts")) {
      throw new Error("This server has not declared prompts for this connection.");
    }
    return this.request("prompts/get", { name, arguments: argumentValues }, name);
  }

  async callTool(name, argumentValues) {
    if (!Object.hasOwn(this.serverCapabilities, "tools")) {
      throw new Error("This server has not declared tools for this connection.");
    }
    let answers = {};
    let state = null;
    for (let round = 0; round < 8; round += 1) {
      const params = { name, arguments: { ...argumentValues } };
      if (Object.keys(answers).length) {
        // Resend previous answers because the handler restarts on each round.
        if (this.rules.ask === "arguments") {
          params.arguments[ANSWERS_KEY] = answers;
          if (state) params.arguments[STATE_KEY] = state;
        } else {
          params.inputResponses = answers;
          if (state) params.requestState = state;
        }
      }
      const result = await this.request("tools/call", params, name);
      const asked = this.asked(result);
      if (!asked) return result;
      if (Object.values(asked.requests).some((request) => !this.answerer(request.method))) return result;
      state = asked.state;
      for (const [key, request] of Object.entries(asked.requests)) {
        const reply = await this.answer(request);
        answers[key] = reply.error || reply.result;
      }
    }
    throw new Error(`${name} is still asking after 8 rounds`);
  }

  asked(result) {
    if (this.rules.ask === "result" && result.resultType === "input_required") {
      return { requests: result.inputRequests || {}, state: result.requestState || null };
    }
    if (this.rules.ask === "arguments") {
      const carried = (result._meta || {})[ASKED_META];
      if (carried) {
        return { requests: carried.inputRequests || {}, state: carried.requestState || null };
      }
    }
    return null;
  }
}

function encodeHeader(value) {
  const text = String(value);
  const plain = /^[\x20-\x7E]*$/.test(text) && text === text.trim();
  if (plain) return text;
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  bytes.forEach((byte) => { binary += String.fromCharCode(byte); });
  return `=?base64?${btoa(binary)}?=`;
}


const page = {
  addAgent: document.getElementById("add-agent"),
  agentSetup: document.getElementById("agent-setup"),
  agentForm: document.getElementById("agent-form"),
  agentMethod: document.getElementById("agent-method"),
  agentLevel: document.getElementById("agent-level"),
  agentName: document.getElementById("agent-name"),
  agentEndpoint: document.getElementById("agent-endpoint"),
  agentHeadersField: document.getElementById("agent-headers-field"),
  agentHeaders: document.getElementById("agent-headers"),
  agentTools: document.getElementById("agent-tools"),
  agentResources: document.getElementById("agent-resources"),
  agentResourcesField: document.getElementById("agent-resources-field"),
  agentPrompts: document.getElementById("agent-prompts"),
  agentPromptsField: document.getElementById("agent-prompts-field"),
  agentExtensions: document.getElementById("agent-extensions"),
  agentTarget: document.getElementById("agent-target"),
  agentInstructions: document.getElementById("agent-instructions"),
  agentLanguage: document.getElementById("agent-language"),
  agentCode: document.getElementById("agent-code"),
  agentVerify: document.getElementById("agent-verify"),
  agentDocs: document.getElementById("agent-docs"),
  agentError: document.getElementById("agent-error"),
  agentCopyStatus: document.getElementById("agent-copy-status"),
  agentClose: document.getElementById("agent-close"),
  agentCopy: document.getElementById("agent-copy"),
  serverTitle: document.getElementById("server-title"),
  serverIcon: document.getElementById("server-icon"),
  authOAuth: document.getElementById("auth-oauth"),
  authOAuthStatus: document.getElementById("auth-oauth-status"),
  authenticate: document.getElementById("authenticate"),
  authentication: document.getElementById("authentication"),
  authForm: document.getElementById("auth-form"),
  authMessage: document.getElementById("auth-message"),
  authEndpoint: document.getElementById("auth-endpoint"),
  authMethod: document.getElementById("auth-method"),
  authUser: document.getElementById("auth-user"),
  authUserField: document.getElementById("auth-user-field"),
  authHeader: document.getElementById("auth-header"),
  authHeaderField: document.getElementById("auth-header-field"),
  authSecret: document.getElementById("auth-secret"),
  authSecretLabel: document.getElementById("auth-secret-label"),
  authSecretField: document.getElementById("auth-secret-field"),
  authError: document.getElementById("auth-error"),
  authClear: document.getElementById("auth-clear"),
  authCancel: document.getElementById("auth-cancel"),
  endpoint: document.getElementById("endpoint"),
  endpointManual: document.getElementById("endpoint-manual"),
  endpointDeclared: document.getElementById("endpoint-declared"),
  endpointSelect: document.getElementById("endpoint-select"),
  endpointDescription: document.getElementById("endpoint-description"),
  endpointParameters: document.getElementById("endpoint-parameters"),
  revision: document.getElementById("revision"),
  answerable: document.getElementById("answerable"),
  completion: document.getElementById("sampling"),
  notifications: document.getElementById("notifications"),
  connect: document.getElementById("connect"),
  refresh: document.getElementById("refresh"),
  status: document.getElementById("status"),
  catalogue: document.getElementById("catalogue"),
  subject: document.getElementById("subject"),
  about: document.getElementById("about"),
  args: document.getElementById("arguments"),
  invoke: document.getElementById("invoke"),
  outcome: document.getElementById("outcome"),
  traffic: document.getElementById("traffic"),
  follow: document.getElementById("follow"),
  clear: document.getElementById("clear"),
  greeting: document.getElementById("greeting"),
  trafficPanel: document.getElementById("traffic-panel"),
  trafficToggle: document.getElementById("traffic-toggle"),
  cataloguePanel: document.getElementById("catalogue-panel"),
  catalogueToggle: document.getElementById("catalogue-toggle"),
  question: document.getElementById("question"),
  questionText: document.getElementById("question-text"),
  questionFields: document.getElementById("question-fields"),
  answerForm: document.getElementById("answer"),
  completionDialog: document.getElementById("sampling-request"),
  completionDetails: document.getElementById("sampling-details"),
  completionText: document.getElementById("sampling-text"),
};

let client = null;
let chosen = null;
let serverInstructions = "";
let endpointUrl = null;
//: Where the page was told the endpoint is. The field starts from it and may add a query.
let configuredEndpoint = null;
let endpointDeclarations = [];
// The query options that each endpoint reads. An undeclared endpoint shows only these.
let endpointOptions = { type: "object", properties: {} };
let endpointFields = [];
const credentials = new ConsoleCredentials();
let authEndpoint = null;
let authSchemes = [];
let oauthConfig = null;
let oauthMetadata = null;
let oauthGeneration = 0;
let cancelOAuth = null;
let agentConnection = null;
const agentNames = new Map();

function agentNameKey(url) {
  return endpointDeclarations[matchingEndpoint(url)]?.path || ConsoleCredentials.scope(url.href);
}

function defaultAgentName(url) {
  return endpointDeclarations[matchingEndpoint(url)]?.server_name ||
    (page.serverTitle.textContent.trim().toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 64)) || "mcp";
}

function resetAgentResources() {
  if (!page.agentResources) return;
  const disabled = document.documentElement.dataset.resourceTools === "false";
  page.agentResourcesField.hidden = disabled;
  page.agentPromptsField.hidden = disabled;
  if (!agentConnection || !page.agentResources.value.startsWith("code")) {
    page.agentResources.value = agentResourceDefaults(page.agentMethod.value).join(",");
  }
  if (!agentConnection || !page.agentPrompts.value.startsWith("code")) {
    page.agentPrompts.value = agentPromptDefaults(page.agentMethod.value).join(",");
  }
  page.agentExtensions.value = agentExtensionsDefault(page.agentMethod.value);
}

function agentLevelKey() {
  return `mcp-console-agent-level:${location.pathname}`;
}

function rememberedAgentLevel() {
  try {
    if (localStorage.getItem(agentLevelKey()) === "project") return "project";
  } catch {}
  return "user";
}

function renderAgentSetup() {
  page.agentCopyStatus.textContent = "";
  page.agentError.textContent = "";
  page.agentCode.value = "";
  page.agentCopy.disabled = true;
  page.agentTarget.textContent = "";
  page.agentInstructions.textContent = "";
  page.agentVerify.textContent = "";
  page.agentDocs.hidden = true;
  try {
    if (!agentConnection) return;
    const variants = agentConfigurations({
      endpoint: agentConnection.url,
      level: page.agentLevel.value,
      name: page.agentName.value,
      headers: page.agentHeaders.checked ? agentConnection.headers : {},
      toolMode: endpointOptions.properties.tools ? page.agentTools?.value : undefined,
      resourceTools: document.documentElement.dataset.resourceTools !== "false",
      promptModes: page.agentPrompts ? page.agentPrompts.value.split(",") : undefined,
      extensions: page.agentExtensions ? page.agentExtensions.value : undefined,
      resourceModes: page.agentResources ? page.agentResources.value.split(",") : undefined,
    });
    const choice = page.agentMethod.value;
    page.agentMethod.textContent = "";
    for (const variant of variants) {
      const option = element("option", null, variant.label);
      option.value = variant.id;
      page.agentMethod.append(option);
    }
    const variant = variants.find(item => item.id === choice) || variants[0];
    page.agentMethod.value = variant.id;
    page.agentTarget.textContent = `Configuration file: ${variant.target}`;
    page.agentInstructions.textContent = variant.instructions;
    page.agentLanguage.textContent = variant.language.toUpperCase();
    page.agentCode.value = variant.code;
    page.agentCode.rows = Math.max(4, Math.min(14, variant.code.trimEnd().split("\n").length));
    page.agentVerify.textContent = variant.verify;
    page.agentDocs.href = variant.link;
    page.agentDocs.hidden = false;
    page.agentCopy.disabled = false;
  } catch (error) {
    page.agentError.textContent = error.message;
  }
}

function openAgentSetup() {
  agentConnection = null;
  page.agentMethod.textContent = "";
  resetAgentResources();
  page.agentLevel.value = rememberedAgentLevel();
  page.agentHeaders.checked = true;
  page.agentHeadersField.hidden = true;
  page.agentEndpoint.textContent = "";
  renderAgentSetup();
  try {
    const typed = page.endpoint.value.trim() || configuredEndpoint.href;
    const url = new URL(typed, location.origin);
    if (url.origin !== location.origin) throw new Error("The endpoint must be on this server.");
    if (url.username || url.password) throw new Error("Enter credentials through Authentication.");
    url.hash = "";
    const saved = new ConsoleCredentials();
    saved.restore(url.href);
    const headers = credentials.endpoint === ConsoleCredentials.scope(url.href)
      ? credentials.forEndpoint(url.href) : saved.forEndpoint(url.href);
    agentConnection = {url: url.href, headers};
    if (page.agentTools && endpointOptions.properties.tools) {
      const tools = url.searchParams.getAll("tools");
      page.agentTools.value = tools.length === 1 ? tools[0] : "";
      for (const [name, field] of [["resources", page.agentResources], ["prompts", page.agentPrompts]]) {
        const modes = url.searchParams.getAll(name);
        if (modes.includes("code")) field.value = modes.includes("native") ? "code,native" : "code";
      }
    }
    page.agentName.value = agentNames.get(agentNameKey(url)) ?? defaultAgentName(url);
    page.agentEndpoint.textContent = url.href;
    page.agentHeadersField.hidden = !Object.keys(headers).length;
    renderAgentSetup();
  } catch (error) {
    page.agentError.textContent = error.message;
  }
  if (!page.agentSetup.open) page.agentSetup.showModal();
}

function setupAgentDialog() {
  if (!page.addAgent || !page.agentSetup) return;
  if (page.agentTools && endpointOptions.properties.tools) {
    page.agentTools.parentElement.hidden = false;
    page.agentTools.onchange = renderAgentSetup;
    for (const field of [page.agentResources, page.agentPrompts]) {
      field.add(new Option("Code Mode", "code"));
      field.add(new Option("Code Mode + native", "code,native"));
    }
  }
  page.addAgent.onclick = openAgentSetup;
  page.agentMethod.onchange = () => {
    resetAgentResources();
    renderAgentSetup();
  };
  if (page.agentResources) {
    page.agentResources.onchange = renderAgentSetup;
    page.agentPrompts.onchange = renderAgentSetup;
    page.agentExtensions.onchange = renderAgentSetup;
  }
  page.agentLevel.onchange = () => {
    try { localStorage.setItem(agentLevelKey(), page.agentLevel.value); } catch {}
    renderAgentSetup();
  };
  page.agentName.oninput = () => {
    if (agentConnection) agentNames.set(agentNameKey(new URL(agentConnection.url)), page.agentName.value);
    renderAgentSetup();
  };
  page.agentHeaders.onchange = renderAgentSetup;
  page.agentClose.onclick = () => page.agentSetup.close();
  page.agentForm.onsubmit = event => event.preventDefault();
  page.agentSetup.addEventListener("close", () => {
    agentConnection = null;
    page.agentCode.value = "";
    page.agentEndpoint.textContent = "";
  });
  page.agentCopy.onclick = async () => {
    if (!page.agentCode.value) return;
    try {
      await navigator.clipboard.writeText(page.agentCode.value);
      page.agentCopyStatus.textContent = "Configuration copied.";
    } catch {
      page.agentCode.focus();
      page.agentCode.select();
      page.agentCopyStatus.textContent = "Copy the selected configuration with your keyboard.";
    }
  };
}

function resetOAuth() {
  oauthGeneration++;
  oauthConfig = null;
  oauthMetadata = null;
  cancelOAuth?.();
  page.authOAuth.hidden = true;
  page.authOAuthStatus.textContent = "";
}

async function offerOAuth(metadataUri, endpoint) {
  if (!document.documentElement.dataset.oauthClientId) return;
  const generation = ++oauthGeneration;
  oauthConfig = null;
  page.authOAuth.hidden = true;
  page.authOAuthStatus.textContent = "Checking OAuth sign-in…";
  try {
    const found = await discoverOAuth(metadataUri, endpoint);
    if (generation !== oauthGeneration) return;
    oauthConfig = found;
    page.authOAuth.hidden = false;
    page.authOAuthStatus.textContent = "Sign in, or enter credentials below.";
  } catch (error) {
    if (generation === oauthGeneration) page.authOAuthStatus.textContent = error.message;
  }
}

async function signInOAuth() {
  if (!oauthConfig) return;
  cancelOAuth?.();
  const config = oauthConfig;
  const endpoint = authenticationEndpoint().href;
  const popup = window.open("about:blank", "_blank", "popup,width=600,height=760");
  if (!popup) { page.authError.textContent = "Allow pop-up windows to sign in."; return; }
  const verifier = oauthRandom(), state = oauthRandom();
  const redirectUri = new URL(document.documentElement.dataset.console + "/oauth-callback", location.origin).href;
  const clientId = document.documentElement.dataset.oauthClientId;
  let cancelled = false;
  cancelOAuth = () => { cancelled = true; popup.close(); };
  page.authOAuth.disabled = true;
  page.authError.textContent = "";
  let cleanup = () => {};
  try {
    const codeChallenge = await oauthChallenge(verifier);
    if (cancelled) throw new Error("OAuth sign-in was cancelled.");
    const response = await new Promise((resolve, reject) => {
      const listener = (event) => {
        if (event.origin !== location.origin || event.source !== popup ||
            event.data?.type !== "mcp-oauth-response") return;
        resolve(event.data.response);
      };
      const started = Date.now();
      const timer = setInterval(() => {
        if (popup.closed || Date.now() - started > 300000) reject(new Error("OAuth sign-in was cancelled or timed out."));
      }, 500);
      cancelOAuth = () => {
        cancelled = true;
        popup.close();
        reject(new Error("OAuth sign-in was cancelled."));
      };
      cleanup = () => {
        window.removeEventListener("message", listener);
        clearInterval(timer);
        cancelOAuth = null;
        popup.close();
      };
      window.addEventListener("message", listener);
      const authorize = new URL(config.authorize);
      for (const [key, value] of Object.entries({response_type: "code", client_id: clientId,
        redirect_uri: redirectUri, resource: config.resource, scope: config.scopes.join(" "),
        state, code_challenge: codeChallenge, code_challenge_method: "S256"})) {
        authorize.searchParams.set(key, value);
      }
      popup.location.href = authorize.href;
    });
    const token = await exchangeOAuthCode(config, clientId, redirectUri, verifier, state, response);
    if (cancelled) throw new Error("OAuth sign-in was cancelled.");
    const url = authenticationEndpoint();
    if (ConsoleCredentials.scope(endpoint) !== ConsoleCredentials.scope(url.href)) {
      throw new Error("The MCP endpoint changed during sign-in.");
    }
    page.endpoint.value = url.pathname + url.search;
    credentials.set(endpoint, "bearer", "", token, "");
    page.authenticate.textContent = "Authentication: OAuth";
    page.authentication.close();
    disconnect();
    await connect();
  } catch (error) {
    page.authError.textContent = error.message;
  } finally {
    cleanup();
    cancelOAuth = null;
    popup.close();
    page.authOAuth.disabled = false;
  }
}

function clearCredentials() {
  credentials.clear();
  page.authUser.value = "";
  page.authSecret.value = "";
  page.authenticate.textContent = "Authentication";
}

function authFields() {
  const method = page.authMethod.value;
  page.authUserField.hidden = method !== "basic";
  page.authHeaderField.hidden = method !== "custom";
  page.authSecretField.hidden = !["basic", "bearer", "custom"].includes(method);
  page.authSecret.required = !page.authSecretField.hidden;
  page.authSecretLabel.textContent = { basic: "Password", bearer: "Token", custom: "Header value" }[method] || "Token";
  page.authSecret.value = "";
  page.authSecret.edited = false;
  page.authError.textContent = "";
  let url;
  try { url = authenticationEndpoint(); } catch { return; }
  const saved = credentials.endpoint === ConsoleCredentials.scope(url.href)
    ? credentials : new ConsoleCredentials();
  if (saved !== credentials) saved.restore(url.href);
  if (saved.method === method && saved.record) {
    page.authUser.value = saved.record.username;
    page.authHeader.value = saved.record.header || "X-API-Key";
    page.authSecret.value = saved.record.secret;
  }
}

function updateAuthMethods(url) {
  if (url) page.authEndpoint.textContent = url.pathname + url.search;
  const declaration = selectedDeclaration();
  const labels = {none: "None", basic: "Basic", bearer: "Bearer token", query: "Query parameters",
    custom: "Custom header", oauth: "OAuth"};
  const methods = declaration?.auth || ["none", "basic", "bearer", "query", "custom"];
  const previous = page.authMethod.value;
  const saved = url && credentials.endpoint === ConsoleCredentials.scope(url.href)
    ? credentials : new ConsoleCredentials();
  if (url && saved !== credentials) saved.restore(url.href);
  page.authMethod.textContent = "";
  for (const method of methods) {
    const option = element("option", null, labels[method]);
    option.value = method;
    page.authMethod.append(option);
  }
  const preferred = saved.method || (url?.searchParams.has("token") ? "query" : "") ||
    authSchemes.find(scheme => methods.includes(scheme)) || previous;
  page.authMethod.value = methods.includes(preferred) ? preferred : methods[0];
  authFields();
  if (declaration?.auth && !declaration.auth.includes("oauth")) resetOAuth();
}

function openAuthentication(error) {
  let url;
  try { url = chosenEndpoint(); }
  catch (failure) { say(failure.message, "off"); return; }
  if (authEndpoint !== ConsoleCredentials.scope(url.href)) {
    resetOAuth();
    authSchemes = [];
    authEndpoint = ConsoleCredentials.scope(url.href);
  }
  if (error) authSchemes = error.schemes;
  endpointDialog(url);
  if (error?.resourceMetadata && error.resourceMetadata !== oauthMetadata &&
      (!selectedDeclaration()?.auth || selectedDeclaration().auth.includes("oauth"))) {
    oauthMetadata = error.resourceMetadata;
    offerOAuth(oauthMetadata, url.href);
  }
  page.authMessage.textContent = authSchemes.length
    ? `Server authentication: ${authSchemes.join(", ")}.`
    : "Choose an endpoint and its authentication method.";
  if (error) page.authError.textContent = error.message;
  if (!page.authentication.open) page.authentication.showModal();
}

function setupAuthentication() {
  page.authOAuth.onclick = signInOAuth;
  page.authenticate.onclick = () => openAuthentication();
  page.authMethod.onchange = authFields;
  page.authSecret.oninput = () => { page.authSecret.edited = true; };
  page.authCancel.onclick = () => page.authentication.close();
  page.authentication.addEventListener("close", () => {
    page.authSecret.value = "";
    cancelOAuth?.();
  });
  page.authClear.onclick = () => {
    let url;
    try { url = authenticationEndpoint(); } catch { url = chosenEndpoint(); }
    credentials.forget(url.href);
    for (const name of [...url.searchParams.keys()]) {
      if (name.toLowerCase() === "token") url.searchParams.delete(name);
    }
    try { localStorage.setItem(endpointKey(), url.pathname + url.search); } catch {}
    disconnect();
    clearCredentials();
    page.endpoint.value = url.pathname + url.search;
    resetOAuth();
    page.authentication.close();
  };
  page.authForm.onsubmit = async (event) => {
    event.preventDefault();
    try {
      const url = authenticationEndpoint();
      const method = page.authMethod.value;
      if (method === "oauth" && oauthConfig) {
        await signInOAuth();
        return;
      }
      if (method === "oauth") {
        if (credentials.endpoint !== ConsoleCredentials.scope(url.href)) credentials.restore(url.href);
        if (credentials.method !== "bearer") credentials.apply(url.href, "none", "", "", "");
      } else {
        credentials.set(url.href, method, page.authUser.value, page.authSecret.value, page.authHeader.value);
      }
      page.endpoint.value = url.pathname + url.search;
      page.authenticate.textContent = `Authentication: ${page.authMethod.selectedOptions[0].textContent}`;
      page.authentication.close();
      disconnect();
      await connect();
    } catch (error) {
      page.authError.textContent = error.message;
    }
  };
  page.endpoint.addEventListener("input", endpointChanged);
}

function endpointChanged() {
  let url;
  try {
    const typed = page.endpoint.value.trim();
    if (!typed) throw new Error("An endpoint is required.");
    url = new URL(typed, location.origin);
    if (url.origin !== location.origin || url.username || url.password) {
      throw new Error("The endpoint must be on this server.");
    }
  } catch {
    clearCredentials();
    resetOAuth();
    authEndpoint = null;
    authSchemes = [];
    return;
  }
  const scope = ConsoleCredentials.scope(url.href);
  if (credentials.endpoint !== scope) {
    clearCredentials();
    credentials.restore(url.href);
    page.authenticate.textContent = credentials.method ? `Authentication: ${credentials.method}` : "Authentication";
  }
  if (authEndpoint !== scope) {
    resetOAuth();
    authEndpoint = scope;
    authSchemes = [];
  }
  try { localStorage.setItem(endpointKey(), url.pathname + url.search); } catch {}
}

function selectedDeclaration() {
  return page.endpointSelect.value === "" ? null : endpointDeclarations[Number(page.endpointSelect.value)];
}

function endpointQuery() {
  return selectedDeclaration()?.query || endpointOptions;
}

function setupEndpoints() {
  endpointDeclarations = JSON.parse(document.documentElement.dataset.endpoints || "[]");
  try {
    endpointOptions = JSON.parse(document.documentElement.dataset.endpointOptions || "") || endpointOptions;
  } catch {}
  const changed = () => {
    let url;
    try {
      url = authenticationEndpoint();
      page.authEndpoint.textContent = url.pathname + url.search;
    } catch {}
  };
  page.endpointParameters.addEventListener("input", changed);
  page.endpointParameters.addEventListener("change", changed);
  if (!endpointDeclarations.length) return;
  page.endpointDeclared.hidden = false;
  const custom = element("option", null, "Custom URL");
  custom.value = "";
  page.endpointSelect.append(custom);
  endpointDeclarations.forEach((endpoint, index) => {
    const option = element("option", null, endpoint.path);
    option.value = String(index);
    page.endpointSelect.append(option);
  });
  page.endpointSelect.onchange = () => {
    updateDeclaredEndpoint();
    if (page.authMethod) {
      let url;
      try { url = authenticationEndpoint(); } catch {}
      const scope = url ? ConsoleCredentials.scope(url.href) : null;
      if (authEndpoint !== scope) {
        resetOAuth();
        authEndpoint = scope;
        authSchemes = [];
      }
      updateAuthMethods(url);
    }
  };
}

function matchingEndpoint(url) {
  const matches = endpointDeclarations.flatMap((item, index) => {
    const declared = new URL(item.path, location.origin);
    const fixed = [...declared.searchParams].filter(([name]) => !Object.hasOwn(item.query.properties || {}, name));
    return declared.pathname === url.pathname && fixed.every(([name, value]) => url.searchParams.getAll(name).includes(value))
      ? [{index, specificity: fixed.length}] : [];
  }).sort((first, second) => second.specificity - first.specificity);
  return matches.length ? matches[0].index : null;
}

function endpointDialog(url) {
  const matched = matchingEndpoint(url);
  page.endpointSelect.value = matched === null ? "" : String(matched);
  updateDeclaredEndpoint(url);
  page.authEndpoint.textContent = url.pathname + url.search;
  updateAuthMethods(url);
}

function authenticationEndpoint() {
  if (selectedDeclaration()) return declaredEndpoint();
  const url = chosenEndpoint();
  // The option fields are current only while the dialog shows them.
  return page.authentication.open ? withQueryFields(url, endpointOptions) : url;
}

function updateDeclaredEndpoint(url = null) {
  const selected = selectedDeclaration();
  page.endpointDescription.textContent = selected?.description || "Edit the endpoint URL in the main toolbar.";
  page.endpointParameters.textContent = "";
  page.endpointParameters.endpoint = url?.href || null;
  const query = endpointQuery();
  endpointFields = Object.keys(query.properties || {}).length
    ? buildFields(query, page.endpointParameters) : [];
  for (const input of endpointFields) {
    if (input.dataset.name.toLowerCase() === "token" && input.dataset.kind === "string") {
      input.type = "password";
      input.autocomplete = "off";
    }
    const values = url?.searchParams.getAll(input.dataset.name);
    if (!values?.length) continue;
    if (input.nullToggle) {
      input.nullToggle.checked = false;
      input.nullToggle.onchange();
    }
    const kind = input.dataset.kind;
    if (kind === "boolean") input.checked = values[0] === "true" || values[0] === "1";
    else if (kind === "choice") {
      const option = [...input.options].find(option => option.value && String(JSON.parse(option.value)) === values[0]);
      if (option) input.value = option.value;
    } else if (kind === "choices") {
      for (const option of input.choiceInputs) option.checked = values.includes(String(JSON.parse(option.value)));
    } else if (kind === "array") {
      const property = query.properties[input.dataset.name];
      const schema = property.items ? property : (property.anyOf || []).find(branch => branch.items);
      const itemType = schema?.items.type;
      const converted = values.map(value => ["number", "integer"].includes(itemType) ? Number(value)
        : itemType === "boolean" ? value === "true" : value);
      input.value = JSON.stringify(converted);
    } else input.value = values[0];
  }
}

function setEndpointDisabled(disabled) {
  page.endpoint.disabled = disabled;
}

function declaredEndpoint() {
  const selected = selectedDeclaration();
  if (!selected) throw new Error("Choose an MCP endpoint.");
  const url = new URL(page.endpointParameters.endpoint || selected.path, location.origin);
  if (url.origin !== location.origin || url.username || url.password || url.hash) {
    throw new Error("The endpoint must be a path on this server.");
  }
  return withQueryFields(url, selected.query);
}

function withQueryFields(url, query) {
  const absent = missing(endpointFields);
  if (absent.length) throw new Error(`Fill in query parameters: ${absent.map(input => input.dataset.name).join(", ")}.`);
  const values = readFields(endpointFields);
  for (const input of endpointFields) {
    if (input.dataset.kind === "string" && values[input.dataset.name] !== undefined && values[input.dataset.name] !== null) {
      values[input.dataset.name] = input.value;
    }
  }
  for (const name of query.required || []) {
    if (values[name] === null || values[name] === undefined || (Array.isArray(values[name]) && !values[name].length)) {
      throw new Error(`Fill in query parameter: ${name}.`);
    }
  }
  for (const name of Object.keys(query.properties || {})) {
    url.searchParams.delete(name);
  }
  for (const [name, value] of Object.entries(values)) {
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item === null) continue;
      if (!["string", "boolean", "number"].includes(typeof item) || (typeof item === "number" && !Number.isFinite(item))) {
        throw new Error(`${name}: query parameters must contain scalar values.`);
      }
      url.searchParams.append(name, String(item));
    }
  }
  return url;
}

function endpointKey() {
  return `mcp-console-endpoint:${location.pathname}`;
}

function rememberedEndpoint() {
  try {
    const kept = localStorage.getItem(endpointKey());
    if (!kept) return null;
    const url = new URL(kept, location.origin);
    return url.origin === location.origin && !url.username && !url.password ? kept : null;
  } catch { return null; }
}

function chosenEndpoint() {
  const typed = page.endpoint.value.trim() || configuredEndpoint.pathname;
  const url = new URL(typed, location.origin);
  if (url.origin !== location.origin) {
    throw new Error(`The endpoint must be on this server, not ${url.origin}.`);
  }
  if (url.username || url.password) throw new Error("Enter credentials through Authentication.");
  url.hash = "";
  page.endpoint.value = url.pathname + url.search;
  try { localStorage.setItem(endpointKey(), page.endpoint.value); } catch {}
  return url;
}

function element(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

function say(text, state) {
  page.status.textContent = text;
  page.status.className = `status ${state || ""}`;
}


function record(direction, body) {
  if (page.traffic.firstElementChild && page.traffic.firstElementChild.className === "empty") {
    page.traffic.textContent = "";
  }
  const frame = element("details", `frame ${direction}`);
  const label = body.method || (body.error ? `error ${body.error.code}` : "result");
  const summary = element("summary", null, `${label}${body.id !== undefined ? ` #${body.id}` : ""}`);
  frame.append(summary, valueViews(body));
  page.traffic.append(frame);
  if (page.follow.checked) page.traffic.scrollTop = page.traffic.scrollHeight;
  markTraffic();
}

function noticed(frame) {
  const params = frame.params || {};
  if (frame.method === "notifications/progress") {
    let bar = page.outcome.querySelector("progress");
    if (!bar) {
      bar = element("progress");
      page.outcome.prepend(bar);
    }
    bar.max = params.total || 1;
    bar.value = params.progress || 0;
    bar.title = params.message || "";
    return;
  }
  if (frame.method === "notifications/message") {
    const line = element("div", "note-line");
    line.append(element("span", "level", `${params.level} `), document.createTextNode(
      typeof params.data === "string" ? params.data : JSON.stringify(params.data)
    ));
    page.outcome.append(line);
    return;
  }
  const line = element("div", "note-line", `${frame.method} ${summarize(params)}`);
  page.outcome.append(line);
}


function askPerson(request) {
  const schema = request.requestedSchema || { type: "object", properties: {} };
  prose(request.message || "The server needs an answer.", page.questionText);
  page.questionFields.textContent = "";
  const fields = buildFields(schema, page.questionFields);
  page.question.showModal();

  return new Promise((resolve) => {
    page.answerForm.onsubmit = null;
    page.question.addEventListener(
      "close",
      () => {
        const action = page.question.returnValue || "cancel";
        if (action !== "accept") {
          resolve({ action });
          return;
        }
        resolve({ action: "accept", content: readFields(fields) });
      },
      { once: true }
    );
  });
}


function completePerson(request, signal) {
  page.completionDetails.replaceChildren(valueViews(request));
  page.completionText.value = "";
  page.completionDialog.returnValue = "cancel";
  page.completionDialog.showModal();
  page.completionText.focus();
  return new Promise((resolve, reject) => {
    const cancel = () => page.completionDialog.close("cancel");
    page.completionDialog.addEventListener("close", () => {
      signal.removeEventListener("abort", cancel);
      if (page.completionDialog.returnValue !== "accept") {
        reject(Object.assign(new Error("Completion was refused."), { code: -32000 }));
        return;
      }
      resolve({
        role: "assistant",
        content: { type: "text", text: page.completionText.value },
        model: "console-operator",
      });
    }, { once: true });
    signal.addEventListener("abort", cancel, { once: true });
    if (signal.aborted) cancel();
  });
}


function buildFields(schema, into, omit) {
  const properties = schema.properties || {};
  const required = new Set(schema.required || []);
  const skip = omit || new Set();
  const fields = [];
  for (const [name, property] of Object.entries(properties)) {
    if (skip.has(name)) continue;
    fields.push(buildField(name, property, required.has(name), into));
  }
  if (!fields.length) {
    into.append(element("p", "empty", "Nothing to fill in."));
  }
  return fields;
}

let fieldId = 0;

function fieldChoices(property) {
  if (Array.isArray(property.enum)) {
    return property.enum.map((value) => ({ value, title: String(value) }));
  }
  if (!Array.isArray(property.oneOf) || !property.oneOf.length) return null;
  const choices = [];
  for (const branch of property.oneOf) {
    if (!branch || typeof branch !== "object") return null;
    let value;
    if (branch.type === "null") value = null;
    else if (Object.hasOwn(branch, "const")) value = branch.const;
    else if (Array.isArray(branch.enum) && branch.enum.length === 1) value = branch.enum[0];
    else return null;
    choices.push({ value, title: branch.title ?? String(value) });
  }
  return choices;
}

function allowsNull(property) {
  if (property.default === null) return true;
  if (property.type === "null" || [].concat(property.type || []).includes("null")) return true;
  if (Object.hasOwn(property, "const") && property.const === null) return true;
  if (Array.isArray(property.enum) && property.enum.includes(null)) return true;
  return (property.anyOf || property.oneOf || []).some(allowsNull);
}

function buildField(name, property, isRequired, into) {
  const nullable = allowsNull(property);
  const branches = property.anyOf || property.oneOf || [];
  const nonNull = branches.filter((branch) => branch.type !== "null" &&
    !(Object.hasOwn(branch, "const") && branch.const === null));
  const effective = nullable && nonNull.length === 1
    ? { ...nonNull[0], ...property, enum: property.enum || nonNull[0].enum }
    : property;
  const kinds = [].concat(effective.type || inferType(effective));
  const choices = fieldChoices(effective)?.filter(({ value }) => value !== null);
  const baseKind = kinds.find((one) => one !== "null") || "string";
  const itemChoices = baseKind === "array" && effective.items ? fieldChoices(effective.items) : null;
  const kind = choices ? "choice" : itemChoices ? "choices" : baseKind;
  const row = element("div", kind === "boolean" && !nullable ? "argument flag" : "argument");
  const label = element("label", null, property.title || name);
  if (isRequired) label.append(element("span", "required", "*"));
  let input;

  if (kind === "choices") {
    input = element("fieldset", "choice-group");
    input.choiceInputs = itemChoices.map(({ value, title }) => {
      const option = element("label");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.value = JSON.stringify(value);
      checkbox.checked = Array.isArray(property.default) &&
        property.default.some((item) => JSON.stringify(item) === checkbox.value);
      option.append(checkbox, element("span", null, title));
      input.append(option);
      return checkbox;
    });
  } else if (choices) {
    input = element("select");
    if (!isRequired) input.append(element("option", null, ""));
    choices.forEach(({ value, title }) => {
      const option = element("option", null, title);
      option.value = JSON.stringify(value);
      input.append(option);
    });
    if (property.default !== undefined && property.default !== null) input.value = JSON.stringify(property.default);
  } else if (kind === "boolean") {
    input = element("input");
    input.type = "checkbox";
    if (property.default === true) input.checked = true;
  } else if (kind === "integer" || kind === "number") {
    input = element("input");
    input.type = "number";
    input.step = kind === "integer" ? "1" : "any";
    if (effective.minimum !== undefined) input.min = effective.minimum;
    if (effective.maximum !== undefined) input.max = effective.maximum;
    if (property.default !== undefined && property.default !== null) input.value = property.default;
  } else if (kind === "object" || kind === "array") {
    input = element("textarea");
    input.placeholder = kind === "array" ? "[]" : "{}";
    if (property.default !== undefined && property.default !== null) input.value = JSON.stringify(property.default, null, 2);
  } else {
    if (kind === "string" && effective["x-multiline"] === true && into.id !== "endpoint-parameters") {
      input = element("textarea");
      input.rows = 10;
      input.spellcheck = false;
    } else {
      input = element("input");
      input.type = "text";
    }
    if (property.default !== undefined && property.default !== null) input.value = property.default;
  }

  input.dataset.name = name;
  input.dataset.kind = kind;
  if (isRequired) input.dataset.required = "1";
  input.id = `argument-${++fieldId}`;
  label.htmlFor = input.id;
  if (kind === "choices") {
    label.id = `${input.id}-label`;
    input.setAttribute("aria-labelledby", label.id);
  }
  const heading = nullable ? element("div", "argument-heading") : row;
  heading.append(label);
  if (nullable) {
    const toggleLabel = element("label", "null-toggle");
    const toggle = element("input");
    toggle.type = "checkbox";
    toggle.checked = property.default === null || property.type === "null" || choices?.length === 0;
    toggle.onchange = () => { input.disabled = toggle.checked; };
    toggle.onchange();
    input.nullToggle = toggle;
    toggleLabel.append(toggle, element("span", null, "null"));
    heading.append(toggleLabel);
    row.append(heading);
  }
  row.append(input);
  if (property.description) row.append(element("div", "hint", property.description));
  into.append(row);
  return input;
}

function inferType(property) {
  const branches = property.anyOf || property.oneOf || [];
  const named = branches.map((branch) => branch.type).filter((type) => type && type !== "null");
  return named.length ? named : "string";
}

/* Empty inputs represent absent arguments, including for required-field validation. */
function missing(fields) {
  return fields.filter(
    (input) => input.dataset.required && !input.nullToggle?.checked &&
      !["boolean", "choices"].includes(input.dataset.kind) && !input.value.trim()
  );
}

function readFields(fields) {
  const values = {};
  fields.forEach((input) => {
    const name = input.dataset.name;
    const kind = input.dataset.kind;
    if (input.nullToggle?.checked) {
      values[name] = null;
      return;
    }
    if (kind === "choices") {
      values[name] = input.choiceInputs.filter((option) => option.checked)
        .map((option) => JSON.parse(option.value));
      return;
    }
    if (kind === "boolean") {
      values[name] = input.checked;
      return;
    }
    const raw = input.value.trim();
    if (kind === "integer" || kind === "number") {
      if (input.validity.badInput) throw new Error(`${name}: enter a valid number.`);
      if (raw === "") return;
      const value = input.valueAsNumber;
      if (!Number.isFinite(value) || (kind === "integer" && !Number.isInteger(value))) {
        throw new Error(`${name}: enter a valid ${kind}.`);
      }
      values[name] = value;
      return;
    }
    if (raw === "") return; // absent, which is not the same as empty
    if (kind === "choice") values[name] = JSON.parse(raw);
    else if (kind === "object" || kind === "array") {
      try {
        values[name] = JSON.parse(raw);
      } catch (error) {
        throw new Error(`${name}: ${error.message}`);
      }
    } else values[name] = input.tagName === "TEXTAREA" ? input.value : raw;
  });
  return values;
}


function rememberToolFields(name, fields) {
  const key = `mcp-console-form:${JSON.stringify([location.pathname, endpointUrl.href, name])}`;
  let saved;
  try {
    saved = JSON.parse(localStorage.getItem(key));
  } catch {
    // Storage can be unavailable or contain an incomplete draft.
  }
  for (const input of fields) {
    const state = saved && Object.hasOwn(saved, input.dataset.name) ? saved[input.dataset.name] : null;
    if (!state || state.kind !== input.dataset.kind) continue;
    if (input.choiceInputs && Array.isArray(state.value)) {
      input.choiceInputs.forEach((option) => { option.checked = state.value.includes(option.value); });
    } else if (input.dataset.kind === "boolean" && typeof state.value === "boolean") {
      input.checked = state.value;
    } else if (typeof state.value === "string") {
      if (input.dataset.kind !== "choice" || [...input.options].some((option) => option.value === state.value)) {
        input.value = state.value;
      }
    }
    if (input.nullToggle && typeof state.isNull === "boolean") {
      input.nullToggle.checked = state.isNull;
      input.nullToggle.onchange();
    }
  }
  const save = () => {
    const entries = fields.map((input) => [input.dataset.name, {
      kind: input.dataset.kind,
      value: input.choiceInputs
        ? input.choiceInputs.filter((option) => option.checked).map((option) => option.value)
        : input.dataset.kind === "boolean" ? input.checked : input.value,
      isNull: input.nullToggle?.checked || false,
    }]);
    try {
      localStorage.setItem(key, JSON.stringify(Object.fromEntries(entries)));
    } catch {
      // Keep the form usable when browser storage is blocked or full.
    }
  };
  for (const input of fields) {
    input.addEventListener("input", save);
    input.addEventListener("change", save);
    if (input.nullToggle) input.nullToggle.addEventListener("change", save);
  }
}


function iconView(icons) {
  const offered = (Array.isArray(icons) ? icons : []).filter((icon) =>
    typeof icon?.src === "string" && /^(https?:\/\/|data:image\/)/i.test(icon.src)
  );
  if (!offered.length) return null;
  const picture = element("picture", "declaration-icon");
  for (const theme of ["dark", "light"]) {
    const icon = offered.find((one) => one.theme === theme);
    if (!icon) continue;
    const source = document.createElement("source");
    source.media = `(prefers-color-scheme: ${theme})`;
    source.srcset = icon.src;
    picture.append(source);
  }
  const image = document.createElement("img");
  image.alt = "";
  image.referrerPolicy = "no-referrer";
  image.onerror = () => picture.remove();
  image.src = (offered.find((one) => !one.theme) || offered[0]).src;
  picture.append(image);
  return picture;
}


function show(items, title, into, describe, pick) {
  if (!items.length) return [];
  const buttons = [];
  const group = element("div", "group");
  group.append(element("h3", null, title));
  items.forEach((item) => {
    const button = element("button", "item");
    button.type = "button";
    const name = element("span", "name", describe.label(item));
    const icon = iconView(item.icons);
    if (icon) name.prepend(icon);
    (describe.tags ? describe.tags(item) : []).forEach((tag) => {
      name.append(element("span", `tag ${tag}`, tag));
    });
    button.append(name);
    const note = describe.note(item);
    if (note) button.append(element("span", "note", note));
    button.onclick = () => {
      page.catalogue.querySelectorAll(".item").forEach((other) => other.classList.remove("chosen"));
      button.classList.add("chosen");
      pick(item);
    };
    group.append(button);
    buttons.push(button);
  });
  into.append(group);
  return buttons;
}

function firstLine(text) {
  return plain((text || "").split("\n")[0]);
}

/* Escape server text before adding markdown tags; descriptions cannot supply HTML. */

const SAFE_LINK = /^(https?:|mailto:|#|\/)/i;

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/* Protect code spans from inline markup using placeholders absent from escaped input. */
function inline(text) {
  const spans = [];
  let marked = text.replace(/`([^`]+)`/g, (whole, code) => {
    spans.push(code);
    return `<c${spans.length - 1}>`;
  });

  marked = marked
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (whole, label, href) =>
      SAFE_LINK.test(href)
        ? `<a href="${href}" target="_blank" rel="noreferrer noopener">${label}</a>`
        : label
    )
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_]+)__/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>")
    .replace(/(^|[\s(])_([^_\s][^_]*)_/g, "$1<em>$2</em>");

  return marked.replace(/<c(\d+)>/g, (whole, index) => `<code>${spans[index]}</code>`);
}

function listItem(line) {
  const bullet = line.match(/^\s*[-*+]\s+(.*)$/);
  if (bullet) return { ordered: false, text: bullet[1] };
  const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
  if (numbered) return { ordered: true, text: numbered[1] };
  return null;
}

function markdownHtml(text) {
  const lines = String(text || "").split("\n");
  const out = [];
  let paragraph = [];
  let list = null;

  const endParagraph = () => {
    if (!paragraph.length) return;
    // Reflow source-wrapped paragraphs to the panel width.
    out.push(`<p>${inline(escapeHtml(paragraph.join(" ").trim()))}</p>`);
    paragraph = [];
  };
  const endList = () => {
    if (!list) return;
    const tag = list.ordered ? "ol" : "ul";
    out.push(`<${tag}>${list.items.map((item) => `<li>${item}</li>`).join("")}</${tag}>`);
    list = null;
  };
  const endBoth = () => {
    endParagraph();
    endList();
  };

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];

    if (/^\s*```/.test(line)) {
      endBoth();
      const code = [];
      for (index += 1; index < lines.length && !/^\s*```/.test(lines[index]); index += 1) {
        code.push(lines[index]);
      }
      out.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
      continue;
    }

    if (!line.trim()) {
      endBoth();
      continue;
    }

    const heading = line.match(/^ {0,3}(#{1,7})(?:[\t ]+(.*)|[\t ]*)$/);
    const headingTag = line.match(/^ {0,3}<h([1-7])>(.*?)<\/h\1>[\t ]*$/i);
    if (heading || headingTag) {
      endBoth();
      const level = heading ? heading[1].length : Number(headingTag[1]);
      const content = heading
        ? (heading[2] || "").replace(/[\t ]+#+[\t ]*$/, "").trim()
        : headingTag[2];
      const rendered = inline(escapeHtml(content));
      out.push(level === 7
        ? `<div role="heading" aria-level="7">${rendered}</div>`
        : `<h${level}>${rendered}</h${level}>`);
      continue;
    }

    const item = listItem(line);
    if (item) {
      endParagraph();
      if (!list || list.ordered !== item.ordered) {
        endList();
        list = { ordered: item.ordered, items: [] };
      }
      list.items.push(inline(escapeHtml(item.text)));
      continue;
    }

    // Indentation continues a preceding list or paragraph; otherwise it starts code.
    if (/^ {4,}\S/.test(line) && !list && !paragraph.length) {
      const code = [];
      while (index < lines.length && (/^ {4,}/.test(lines[index]) || !lines[index].trim())) {
        code.push(lines[index].replace(/^ {4}/, ""));
        index += 1;
      }
      index -= 1;
      out.push(`<pre><code>${escapeHtml(code.join("\n").replace(/\s+$/, ""))}</code></pre>`);
      continue;
    }

    if (list) {
      list.items[list.items.length - 1] += ` ${inline(escapeHtml(line.trim()))}`;
      continue;
    }
    paragraph.push(line.trim());
  }

  endBoth();
  return out.join("");
}

function prose(text, into) {
  into.innerHTML = markdownHtml(text);
}

/* Strip markdown for single-line button labels. */
function plain(text) {
  return String(text || "")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/^#{1,7}\s+/, "")
    .replace(/^\s*[-*+]\s+/, "");
}


function hints(tool) {
  const annotations = tool.annotations || {};
  const tags = [];
  if (annotations.destructiveHint) tags.push("destructive");
  if (annotations.readOnlyHint) tags.push("readonly");
  return tags;
}

async function loadCatalogue() {
  page.catalogue.textContent = "";
  const into = document.createDocumentFragment();

  const tools = await client.listTools();
  const toolButtons = show(tools, `Tools (${tools.length})`, into, {
    label: (tool) => tool.name,
    note: (tool) => firstLine(tool.description),
    tags: hints,
  }, (tool) => choose({ kind: "tool", item: tool }));

  const { resources, templates } = await client.listResources();
  show(resources, `Resources (${resources.length})`, into, {
    label: (resource) => resource.uri,
    note: (resource) => firstLine(resource.description) || resource.name,
  }, (resource) => choose({ kind: "resource", item: resource }));

  show(templates, `Resource templates (${templates.length})`, into, {
    label: (template) => template.uriTemplate,
    note: (template) => firstLine(template.description) || template.name,
  }, (template) => choose({ kind: "template", item: template }));

  const prompts = await client.listPrompts();
  show(prompts, `Prompts (${prompts.length})`, into, {
    label: (prompt) => prompt.name,
    note: (prompt) => firstLine(prompt.description),
  }, (prompt) => choose({ kind: "prompt", item: prompt }));

  const extensions = Object.entries(client.extensions).map(([name, capabilities]) => ({ name, capabilities }));
  show(extensions, `Extensions (${extensions.length})`, into, {
    label: (extension) => extension.name,
    note: () => "Capabilities and custom requests",
  }, (extension) => choose({ kind: "extension", item: extension }));

  if (Object.hasOwn(client.extensions, SKILLS_EXTENSION)) {
    try {
      const skills = await client.listSkills();
      show(skills, `Skills (${skills.length})`, into, {
        label: (skill) => (skill.frontmatter || {}).name || skill.uri,
        note: (skill) => `${skill.uri} — ${firstLine((skill.frontmatter || {}).description)}`,
      }, (skill) => choose({ kind: "skill", item: skill }));
      if (!skills.length) into.append(element("p", "empty", "No skills listed. Use skills/get with a known URI."));
    } catch (error) {
      if (error instanceof HttpError) throw error;
      into.append(element("p", "empty", `Could not list skills: ${error.message}`));
    }
  }

  if (!into.childNodes.length) {
    page.catalogue.append(element("p", "empty", "This server offers nothing."));
  } else {
    page.catalogue.append(into);
  }
  restoreTool(tools, toolButtons);
}

function restoreTool(tools, buttons) {
  let name;
  try {
    name = decodeURIComponent(location.hash.slice(1));
  } catch {
    return;
  }
  const index = tools.findIndex((tool) => tool.name === name);
  if (index !== -1) buttons[index].click();
}

function rememberTool(name) {
  const url = new URL(location.href);
  url.hash = name === null ? "" : encodeURIComponent(name);
  history.replaceState(history.state, "", url);
}

const TEMPLATE_VARIABLE = /\{(\+?)([^}]+)\}/g;

function expandResourceTemplate(template, values) {
  return template.replace(TEMPLATE_VARIABLE, (whole, operator, name) => {
    const value = values[name];
    if (value === undefined) return whole;
    if (!operator) return encodeURIComponent(value);
    return value.replace(
      /%[0-9A-Fa-f]{2}|[^A-Za-z0-9._~:/?#[\]@!$&'()*+,;=-]/gu,
      (part) => part.length === 3 ? part : encodeURIComponent(part)
    );
  });
}

function choose(what) {
  chosen = what;
  rememberTool(what.kind === "tool" ? what.item.name : null);
  if (catalogue) catalogue.fold();
  page.outcome.textContent = "";
  page.args.textContent = "";
  page.invoke.disabled = false;

  if (what.kind === "tool") {
    page.subject.textContent = what.item.name;
    prose(what.item.description, page.about);
    // Hide retry arguments managed by this client.
    chosen.fields = buildFields(what.item.inputSchema || {}, page.args, DRIVEN);
    rememberToolFields(what.item.name, chosen.fields);
    page.invoke.textContent = "Call";
  } else if (what.kind === "prompt") {
    page.subject.textContent = what.item.name;
    prose(what.item.description, page.about);
    const schema = {
      type: "object",
      properties: Object.fromEntries(
        (what.item.arguments || []).map((argument) => [
          argument.name,
          { type: "string", description: argument.description },
        ])
      ),
      required: (what.item.arguments || []).filter((one) => one.required).map((one) => one.name),
    };
    chosen.fields = buildFields(schema, page.args);
    page.invoke.textContent = "Get";
  } else if (what.kind === "extension") {
    page.subject.textContent = what.item.name;
    page.about.textContent = "Enter a method and its JSON parameters from the extension documentation.";
    reportValue("Capabilities", what.item.capabilities);
    if ((what.item.capabilities || {}).notifications) {
      // Method to the params field that carries its topic; null for a plain broadcast.
      reportValue("Broadcasts", what.item.capabilities.notifications);
    }
    chosen.fields = buildFields({
      properties: {
        method: { type: "string", default: what.item.name === SKILLS_EXTENSION ? "skills/list" : "" },
        params: { type: "object", default: {} },
      },
      required: ["method"],
    }, page.args);
    page.invoke.textContent = "Send";
  } else if (what.kind === "skill") {
    page.subject.textContent = (what.item.frontmatter || {}).name || what.item.uri;
    prose((what.item.frontmatter || {}).description, page.about);
    page.about.append(element("p", "hint", what.item.uri));
    chosen.fields = [];
    page.invoke.textContent = "Inspect";
    reportValue("Frontmatter", what.item.frontmatter);
  } else if (what.kind === "resource") {
    page.subject.textContent = what.item.uri;
    prose(what.item.description, page.about);
    chosen.fields = buildFields({}, page.args);
    page.invoke.textContent = "Read";
  } else {
    page.subject.textContent = what.item.uriTemplate;
    prose(what.item.description, page.about);
    const variables = [...what.item.uriTemplate.matchAll(TEMPLATE_VARIABLE)].map((one) => one[2]);
    const schema = {
      type: "object",
      properties: Object.fromEntries(variables.map((name) => [name, { type: "string" }])),
      required: variables,
    };
    chosen.fields = buildFields(schema, page.args);
    page.invoke.textContent = "Read";
  }
}


const COPY_ICON =
  '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">' +
  '<rect x="5.5" y="5.5" width="8" height="9" rx="1.5" fill="none" ' +
  'stroke="currentColor" stroke-width="1.3"/>' +
  '<path d="M10.5 3.5h-7a1.5 1.5 0 0 0-1.5 1.5v7" fill="none" ' +
  'stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>';

const DONE_ICON =
  '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">' +
  '<path d="M3 8.5l3.5 3.5L13 5" fill="none" stroke="currentColor" ' +
  'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

/* Fall back to execCommand when HTTP lacks the secure context required by Clipboard API. */
async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const carrier = document.createElement("textarea");
  carrier.value = text;
  carrier.setAttribute("readonly", "");
  carrier.style.position = "fixed";
  carrier.style.opacity = "0";
  document.body.append(carrier);
  carrier.select();
  document.execCommand("copy");
  carrier.remove();
}

function copyButton(text, what) {
  const button = element("button", "copy");
  button.type = "button";
  button.title = `Copy ${what}`;
  button.setAttribute("aria-label", `Copy ${what}`);
  button.innerHTML = COPY_ICON;
  button.onclick = async (event) => {
    event.stopPropagation();
    try {
      await copyText(text);
      button.innerHTML = DONE_ICON;
      button.classList.add("done");
      setTimeout(() => {
        button.innerHTML = COPY_ICON;
        button.classList.remove("done");
      }, 1200);
    } catch (error) {
      button.title = `Could not copy: ${error.message}`;
    }
  };
  return button;
}

function copyable(node, text, what) {
  const holder = element("span", "copyable");
  holder.append(node, copyButton(text, what || "this value"));
  return holder;
}

function copyTextOf(value) {
  if (value === null || value === undefined) return "null";
  if (typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}

/* Preserve JSON types; do not infer dates or other meanings from values. */

const LONG_TEXT = 70;

function scalar(value) {
  if (value === null || value === undefined) {
    return element("span", "value absent", "null");
  }
  if (typeof value === "boolean") {
    return element("span", `value boolean ${value}`, value ? "true" : "false");
  }
  if (typeof value === "number") {
    return element("span", "value number", String(value));
  }
  const text = String(value);
  if (text.includes("\n") || text.length > LONG_TEXT) {
    return element("pre", "value text", text);
  }
  return element("span", "value string", text || "—");
}

function isScalar(value) {
  return value === null || typeof value !== "object";
}

function renderValue(value, depth) {
  const level = depth || 0;
  if (isScalar(value)) {
    return value === null || value === undefined
      ? scalar(value)
      : copyable(scalar(value), copyTextOf(value), "this value");
  }

  if (Array.isArray(value)) {
    if (!value.length) return element("span", "value absent", "empty");
    const list = element("ol", "items");
    value.forEach((item) => {
      const row = element("li");
      row.append(renderValue(item, level + 1));
      list.append(row);
    });
    return list;
  }

  const names = Object.keys(value);
  if (!names.length) return element("span", "value absent", "empty");

  const table = element("div", "fields");
  names.forEach((name) => {
    const row = element("div", "field-row");
    const held = value[name];
    const label = element("span", "field-name");
    label.append(document.createTextNode(humanName(name)));
    const shown = element("div", "field-value");
    shown.append(renderValue(held, level + 1));
    if (!isScalar(held)) {
      shown.classList.add("nested");
      label.classList.add("labels-branch");
      label.append(copyButton(copyTextOf(held), humanName(name)));
    }
    row.append(label, shown);
    table.append(row);
  });
  return table;
}

/* Humanize field names, preserving dotted or slashed protocol keys. */
function humanName(name) {
  const text = String(name);
  if (/[./]/.test(text)) return text;
  return text
    .replace(/[_-]+/g, " ")
    .replace(/([a-z\d])([A-Z])/g, "$1 $2")
    .trim()
    .replace(/^./, (first) => first.toUpperCase());
}

function parsed(text) {
  try {
    return JSON.parse(text);
  } catch (error) {
    return undefined;
  }
}

/* Compare rendered values without treating object key order as a difference. */
function same(left, right) {
  if (left === undefined || right === undefined) return false;
  return JSON.stringify(sorted(left)) === JSON.stringify(sorted(right));
}

function sorted(value) {
  if (Array.isArray(value)) return value.map(sorted);
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.keys(value)
      .sort()
      .map((name) => [name, sorted(value[name])])
  );
}

function summarize(params) {
  return Object.entries(params || {})
    .filter(([name]) => name !== "_meta")
    .map(([name, value]) => `${name}=${isScalar(value) ? value : JSON.stringify(value)}`)
    .join(" ");
}

function valueViews(value) {
  const holder = element("div", "views");
  const bar = element("div", "views-bar");
  bar.append(copyButton(copyTextOf(value), "the whole message"));
  const toggle = element("button", "quiet tiny", "raw");
  toggle.type = "button";
  bar.append(toggle);

  const tree = element("div", "value-tree");
  tree.append(renderValue(value, 0));
  const raw = element("pre", "value-raw", JSON.stringify(value, null, 2));
  raw.hidden = true;

  toggle.onclick = (event) => {
    event.preventDefault();
    const showRaw = raw.hidden;
    raw.hidden = !showRaw;
    tree.hidden = showRaw;
    toggle.textContent = showRaw ? "tree" : "raw";
  };

  holder.append(bar, tree, raw);
  return holder;
}

function reportValue(title, value, failed) {
  const card = element("div", `result${failed ? " failed" : ""}`);
  card.append(element("h4", null, title));
  card.append(valueViews(value));
  page.outcome.append(card);
}

/* What to show for one tool result: text, a value, or both.
 *
 * A value is shown wherever there is one. `structuredContent` is one, and so
 * is text that parses as an object or an array -- a server states JSON
 * compactly because it is going over a wire, and the two revisions older than
 * 2025-06-18 have no `structuredContent` to put it in at all. Anything that
 * does not parse is not JSON and stays the text it is.
 *
 * `"5"`, `"true"` and `"null"` do parse, but to a number, a boolean and
 * nothing. None of those is a tree, and a tool that answers in one word means
 * the word.
 */
function resultViews(result, text) {
  const structured = result.structuredContent;
  const held = structured !== undefined && structured !== null;
  const fromText = parsed(text);
  const structural = fromText !== null && fromText !== undefined && typeof fromText === "object";
  const value = held ? structured : structural ? fromText : undefined;
  // Text that says the same thing as the value beside it says nothing the
  // second time.
  const repeats = value !== undefined && same(fromText, value);
  return {
    text: text && !repeats ? text : null,
    value,
    label: held && !repeats ? "Structured content" : "Result",
  };
}

function report(title, body, failed) {
  const card = element("div", `result${failed ? " failed" : ""}`);
  card.append(element("h4", null, title));
  const text = String(body);
  const held = parsed(text);
  card.append(element("pre", null, held === undefined ? text : JSON.stringify(held, null, 2)));
  page.outcome.append(card);
}

function resourceUris(value, found = new Set()) {
  if (!value || typeof value !== "object") return found;
  for (const [key, child] of Object.entries(value)) {
    if (key === "uri" && typeof child === "string" && /^[a-z][a-z0-9+.-]*:/i.test(child)) {
      found.add(child);
    } else if (child && typeof child === "object") resourceUris(child, found);
  }
  return found;
}

function reportContents(result) {
  const links = new Set();
  (result.contents || []).forEach((part) => {
    if (part.text === undefined) {
      reportValue(part.mimeType || "contents", part);
      return;
    }
    const held = parsed(part.text);
    if (held === undefined || typeof held !== "object") {
      report(part.mimeType || "contents", part.text);
    } else {
      reportValue(part.mimeType || "contents", held);
      resourceUris(held, links);
    }
  });
  if (links.size && Object.hasOwn(client.serverCapabilities, "resources")) {
    const group = element("div", "group");
    group.append(element("h4", null, "Read a resource"));
    links.forEach((uri) => {
      const button = element("button", "item", uri);
      button.type = "button";
      button.onclick = () => {
        choose({ kind: "resource", item: { uri } });
        invoke();
      };
      group.append(button);
    });
    page.outcome.append(group);
  }
}

async function verifiedSkillFile(result, file) {
  const parts = result.contents || [];
  if (parts.length !== 1 || parts[0].uri !== file.uri) {
    throw new Error("The resource response does not match the requested file.");
  }
  const part = parts[0];
  let bytes;
  if (typeof part.text === "string") bytes = new TextEncoder().encode(part.text);
  else if (typeof part.blob === "string") bytes = Uint8Array.from(atob(part.blob), (char) => char.charCodeAt(0));
  else throw new Error("The resource response has no file content.");
  if (bytes.length !== file.size) throw new Error("The file size differs from its manifest. Inspect the skill again.");
  if (!globalThis.crypto || !globalThis.crypto.subtle) {
    throw new Error("File verification requires HTTPS or localhost.");
  }
  const digest = new Uint8Array(await globalThis.crypto.subtle.digest("SHA-256", bytes));
  const hex = Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
  if (`sha256:${hex}` !== file.digest) throw new Error("The file digest differs from its manifest. Inspect the skill again.");
  return result;
}

function reportSkill(skill) {
  reportValue("Frontmatter", skill.frontmatter);
  const dynamic = skill.resources === "dynamic";
  if (!dynamic && !Array.isArray(skill.resources)) throw new Error("The skill has no file manifest.");
  if (dynamic) report("Files", "Read the current instructions below. This dynamic manifest provides no file digests.");
  else reportValue("File manifest", skill.resources);
  if (!Object.hasOwn(client.serverCapabilities, "resources")) {
    report("Files", "Native resource access is unavailable for this connection.");
    return;
  }
  const files = element("div", "group");
  files.append(element("h4", null, "Read a file"));
  const selected = chosen;
  const source = client;
  (dynamic ? [{ uri: skill.uri }] : skill.resources).forEach((file) => {
    const button = element("button", "item", dynamic ? file.uri : `${file.uri} (${file.size} bytes)`);
    button.type = "button";
    button.onclick = async () => {
      button.disabled = true;
      try {
        const content = await source.readResource(file.uri);
        const result = dynamic ? content : await verifiedSkillFile(content, file);
        if (chosen === selected && client === source) reportContents(result);
      } catch (error) {
        if (chosen === selected && client === source) report("Could not read file", error.message, true);
      } finally {
        button.disabled = false;
      }
    };
    files.append(button);
  });
  page.outcome.append(files);
}

async function invoke() {
  if (!chosen || !client) return;
  page.invoke.disabled = true;
  page.outcome.textContent = "";
  const empty = missing(chosen.fields);
  chosen.fields.forEach((input) => input.classList.remove("wanting"));
  if (empty.length) {
    empty.forEach((input) => input.classList.add("wanting"));
    const names = empty.map((input) => input.dataset.name).join(", ");
    report("Not sent", `${names} ${empty.length > 1 ? "are" : "is"} required.`, true);
    empty[0].focus();
    page.invoke.disabled = false;
    return;
  }
  try {
    const values = readFields(chosen.fields);
    let result;
    if (chosen.kind === "tool") {
      result = await client.callTool(chosen.item.name, values);
      const failed = result.isError === true;
      const text = (result.content || [])
        .map((block) => (block.type === "text" ? block.text : JSON.stringify(block)))
        .join("\n");
      const views = resultViews(result, text);
      if (views.text !== null) {
        report(failed ? "Result (isError)" : "Result", views.text, failed);
      }
      if (views.value !== undefined) reportValue(views.label, views.value, failed);
      if (views.text === null && views.value === undefined) {
        reportValue("Result", result, failed);
      }
    } else if (chosen.kind === "skill") {
      reportSkill(await client.getSkill(chosen.item.uri));
    } else if (chosen.kind === "extension") {
      const params = values.params === undefined ? {} : values.params;
      if (params === null || typeof params !== "object" || Array.isArray(params)) {
        throw new Error("params must be a JSON object");
      }
      result = await client.request(values.method, params);
      reportValue("Result", result);
    } else if (chosen.kind === "prompt") {
      result = await client.getPrompt(chosen.item.name, values);
      (result.messages || []).forEach((message) => {
        const content = message.content || {};
        report(message.role, content.text !== undefined ? content.text : content);
      });
    } else {
      const uri =
        chosen.kind === "resource"
          ? chosen.item.uri
          : expandResourceTemplate(chosen.item.uriTemplate, values);
      result = await client.readResource(uri);
      reportContents(result);
    }
  } catch (error) {
    const detail = error.code !== undefined ? ` (${error.code})` : "";
    report(`Failed${detail}`, error.message, true);
    if (error.data !== undefined && error.data !== null) {
      reportValue("Error data", error.data, true);
    }
  } finally {
    page.invoke.disabled = !client;
  }
}


function setServerInstructions(text, icons) {
  serverInstructions = text || "";
  if (page.serverTitle) page.serverTitle.disabled = !serverInstructions;
  if (page.serverIcon) {
    const icon = iconView(icons);
    page.serverIcon.replaceChildren(...(icon ? [icon] : []));
  }
}

function showServerInstructions(clearFragment = true) {
  if (!serverInstructions) return;
  chosen = null;
  if (clearFragment) rememberTool(null);
  page.catalogue.querySelectorAll(".item").forEach((item) => item.classList.remove("chosen"));
  page.subject.textContent = "Instructions";
  prose(serverInstructions, page.about);
  page.args.textContent = "";
  page.outcome.textContent = "";
  page.invoke.disabled = true;
  if (catalogue) catalogue.fold();
}

function rememberConnection(connected) {
  try {
    const key = `mcp-console-connection:${location.pathname}`;
    if (!connected) {
      sessionStorage.removeItem(key);
      return;
    }
    sessionStorage.setItem(key, JSON.stringify({
      endpoint: endpointUrl.href,
      revision: page.revision.value,
      answerable: page.answerable.checked,
      completion: page.completion.checked,
      notifications: page.notifications.checked,
    }));
  } catch {}
}

function restoreConnection() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(`mcp-console-connection:${location.pathname}`));
    if (!saved || typeof saved.endpoint !== "string" || !REVISIONS[saved.revision]
        || typeof saved.answerable !== "boolean" || typeof saved.notifications !== "boolean") return;
    const url = new URL(saved.endpoint);
    if (url.origin !== location.origin || url.username || url.password || url.hash) return;
    page.endpoint.value = url.pathname + url.search;
    page.revision.value = saved.revision;
    page.answerable.checked = saved.answerable;
    page.completion.checked = saved.completion === true;
    page.notifications.checked = saved.notifications;
    connect();
  } catch {}
}

function disconnect() {
  rememberConnection(false);
  // Sessions expire server-side; there is no close request.
  client?.abort.abort();
  client = null;
  setServerInstructions("");
  chosen = null;
  page.catalogue.textContent = "";
  page.catalogue.append(element("p", "empty", "Connect to see what this server offers."));
  page.subject.textContent = "Nothing selected";
  page.about.textContent = "";
  page.args.textContent = "";
  page.outcome.textContent = "";
  page.invoke.disabled = true;
  page.refresh.disabled = true;
  page.revision.disabled = false;
  page.answerable.disabled = false;
  page.completion.disabled = false;
  page.notifications.disabled = false;
  setEndpointDisabled(false);
  page.connect.textContent = "Connect";
  say("not connected", "");
}

async function connect() {
  rememberConnection(false);
  page.connect.disabled = true;
  page.authenticate.disabled = true;
  page.revision.disabled = true;
  page.answerable.disabled = true;
  page.completion.disabled = true;
  page.notifications.disabled = true;
  setEndpointDisabled(true);
  say("connecting", "");
  page.outcome.textContent = "";
  try {
    endpointUrl = chosenEndpoint();
    if (credentials.endpoint !== ConsoleCredentials.scope(endpointUrl.href)) credentials.restore(endpointUrl.href);
    page.authenticate.textContent = credentials.method ? `Authentication: ${credentials.method}` : "Authentication";
    client = new Client(endpointUrl.href, page.revision.value, {
      authHeaders: credentials.forEndpoint(endpointUrl.href),
      onAuthError: openAuthentication,
      answerable: page.answerable.checked,
      completion: page.completion.checked,
      notifications: page.notifications.checked,
      onNotificationError: (error) => report("Notifications interrupted", error.message, true),
      onFrame: record,
      onNotify: noticed,
      onQuestion: askPerson,
      onCompletion: completePerson,
    });
    const described = await client.initialize();
    const info = described.serverInfo || (described._meta || {})["io.modelcontextprotocol/serverInfo"] || {};
    setServerInstructions(described.instructions, info.icons);
    await loadCatalogue();
    page.refresh.disabled = false;
    say(`${info.name || "connected"} · ${client.version}`, "on");
    page.connect.textContent = "Disconnect";
    if (!chosen) showServerInstructions(false);
    client.startNotifications();
    rememberConnection(true);
  } catch (error) {
    client?.abort.abort();
    setServerInstructions("");
    client = null;
    page.refresh.disabled = true;
    page.revision.disabled = false;
    page.answerable.disabled = false;
    page.completion.disabled = false;
    page.notifications.disabled = false;
    setEndpointDisabled(false);
    page.connect.textContent = "Connect";
    say(error.message, "off");
    report("Could not connect", connectionHelp(error), true);
  } finally {
    page.connect.disabled = false;
    page.authenticate.disabled = false;
  }
}

function connectionHelp(error) {
  const lines = [error.message];
  if (endpointUrl && (error instanceof TypeError || /fetch/i.test(error.message))) {
    lines.push("", `The request to ${endpointUrl.href} did not reach a server.`);
  }
  return lines.join("\n");
}


const NARROW = "(max-width: 900px)";

function folding(panel, toggle, shutWhenNarrow) {
  const narrow = window.matchMedia(NARROW);
  let chosenByHand = false;

  const show = (open) => {
    panel.classList.toggle("shut", !open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) panel.classList.remove("waiting");
  };

  const settle = (isNarrow) => {
    chosenByHand = false;
    show(!isNarrow || !shutWhenNarrow);
  };

  settle(narrow.matches);

  // Fold on header clicks without intercepting its action buttons.
  panel.querySelector(".panel-head").onclick = (event) => {
    if (!narrow.matches) return;
    const control = event.target.closest("button, input, label, select");
    if (control && control !== toggle) return;
    chosenByHand = true;
    show(panel.classList.contains("shut"));
  };
  // Reset layout defaults when the viewport changes.
  narrow.addEventListener("change", (event) => settle(event.matches));

  return {
    fold: () => {
      if (narrow.matches) show(false);
    },
    isShut: () => panel.classList.contains("shut"),
    chosenByHand: () => chosenByHand,
  };
}

let traffic = null;
let catalogue = null;

function foldPanels() {
  traffic = folding(page.trafficPanel, page.trafficToggle, true);
  catalogue = folding(page.cataloguePanel, page.catalogueToggle, false);
}

function markTraffic() {
  if (!traffic || !traffic.isShut() || traffic.chosenByHand()) return;
  page.trafficPanel.classList.add("waiting");
}


function start() {
  if (page.serverTitle) page.serverTitle.onclick = () => showServerInstructions();
  setupAuthentication();
  Object.keys(REVISIONS).forEach((version) => {
    const option = element("option", null, version);
    option.value = version;
    page.revision.append(option);
  });
  let remembered;
  try { remembered = localStorage.getItem("mcp-console-revision"); } catch {}
  page.revision.value = REVISIONS[remembered] ? remembered : Object.keys(REVISIONS)[0];

  configuredEndpoint = new URL(document.documentElement.dataset.endpoint || "/mcp", location.origin);
  setupEndpoints();
  setupAgentDialog();
  page.endpoint.value = rememberedEndpoint() || configuredEndpoint.pathname + configuredEndpoint.search;
  if (!rememberedEndpoint() && endpointDeclarations.length) {
    page.endpointSelect.value = "0";
    updateDeclaredEndpoint();
    try {
      const url = declaredEndpoint();
      page.endpoint.value = url.pathname + url.search;
    } catch {}
  }
  page.endpoint.onkeydown = (event) => {
    if (event.key === "Enter" && !client) {
      event.preventDefault();
      connect();
    }
  };

  page.connect.onclick = () => (client ? disconnect() : connect());
  page.refresh.onclick = async () => {
    try {
      if (client.rules.extensions) {
        const described = await client.initialize();
        setServerInstructions(described.instructions, (described._meta || {})["io.modelcontextprotocol/serverInfo"]?.icons);
      }
      await loadCatalogue();
    } catch (error) {
      say(error.message, "off");
    }
  };
  // Call is the form's submit button, though it sits outside the form -- the
  // `form` attribute says which form it belongs to. That is what makes Enter
  // in a field call the tool: a form with several fields and no submit button
  // ignores Enter, which is the rule rather than a quirk. A textarea keeps
  // Enter for what Enter does in a textarea.
  page.args.onsubmit = (event) => {
    event.preventDefault();
    invoke();
  };
  foldPanels();
  page.clear.onclick = () => {
    page.traffic.textContent = "";
    page.traffic.append(element("p", "empty", "Every message, as it goes over the wire."));
  };
  page.revision.onchange = () => {
    try { localStorage.setItem("mcp-console-revision", page.revision.value); } catch {}
  };
  restoreConnection();
}

if (document.documentElement.dataset.oauthCallback === "true") {
  const params = new URLSearchParams(location.search);
  const response = Object.fromEntries(params);
  history.replaceState(null, "", location.pathname);
  if (window.opener && ![...params.keys()].some((key) => params.getAll(key).length !== 1)) {
    window.opener.postMessage({type: "mcp-oauth-response", response}, location.origin);
    document.getElementById("oauth-result").textContent = "Sign-in returned to the console. You can close this window.";
    window.close();
  } else {
    document.getElementById("oauth-result").textContent = "Open the console and start sign-in again.";
  }
} else {
  start();
}
