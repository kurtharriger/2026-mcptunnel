/**
 * TunnelSession Durable Object — one instance per registration_id.
 *
 * URL structure: /{registration_id}/{key_id}/{endpoint}
 *
 *   registration_id = sha256(registration_key)[:16]  — first path segment, routes to this DO
 *   key_id          = sha256(auth_key)[:16]           — second path segment, MCP request auth
 *
 * Auth keeps no raw credentials in the DO:
 *   Daemon connect:  validate registration token and bind key_id to the authenticated socket
 *   MCP/health:      sha256(?key=K)[:16] == key_id in path == socket's authorized key_id
 *
 * The DO holds no persistent storage. Daemon info and stats are in-memory and reset on
 * hibernation, which is acceptable — the WebSocket survives hibernation and MCP requests
 * continue routing normally. A cold DO with no active connection costs nothing.
 *
 * Lifecycle:
 *   1. Daemon connects to /{registration_id}/{key_id}/connect
 *        → RT validated via hash; WebSocket accepted with its authorized key ID.
 *        → Daemon sends hello: {type:"hello", version, hostname, servers}
 *   2. claude.ai POST /{registration_id}/{key_id}/mcp?key=K
 *        → key validated against the authenticated socket; request forwarded over WebSocket.
 *   3. Monitoring GET /{registration_id}/{key_id}/health?key=K
 *        → key validated against the authenticated socket; sends health_request and returns
 *          the live daemon response plus relay-side stats. If daemon doesn't respond
 *          within 5s, returns a 504 in the daemon field.
 */

interface Pending {
  resolve: (r: Response) => void;
  timeoutId: ReturnType<typeof setTimeout>;
}

const REQUEST_TIMEOUT_MS = 30_000;

export class TunnelSession implements DurableObject {
  private pending = new Map<string, Pending>();

  // In-memory stats — reset on hibernation, acceptable at personal/dev scale
  private totalRequests = 0;
  private lastRequestAt: number | null = null;

  constructor(private state: DurableObjectState, private env: { TUNNEL_AUTH_KEY?: string }) {}

  // ---------- Routing ----------

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const parts = url.pathname.split('/').filter(Boolean);
    // Expected path: [registrationId, keyId, endpoint]
    const registrationId = parts[0] ?? '';
    const keyId = parts[1] ?? '';
    const endpoint = parts[2] ?? '';

    if (endpoint === 'connect') return this.handleDaemonUpgrade(request, registrationId, keyId);
    if (endpoint === 'mcp')     return this.handleMcpRequest(request, url, keyId);
    if (endpoint === 'health')  return this.handleHealth(request, url, keyId);

    return new Response('Not found', { status: 404 });
  }

  // ---------- Daemon WebSocket ----------

  /** Validate registration token from Authorization header and accept the daemon WebSocket. */
  private async handleDaemonUpgrade(request: Request, registrationId: string, keyId: string): Promise<Response> {
    if (request.headers.get('Upgrade') !== 'websocket') {
      return new Response('Expected WebSocket upgrade', { status: 426 });
    }

    const authHeader = request.headers.get('Authorization') ?? '';
    const rt = authHeader.startsWith('Bearer ') ? authHeader.slice(7) : '';
    const rtError = await this.checkRegistrationToken(rt, registrationId);
    if (rtError) return rtError;

    const tunnelKeyError = this.checkTunnelAuthKey(request);
    if (tunnelKeyError) return tunnelKeyError;
    if (!/^[0-9a-f]{16}$/.test(keyId)) {
      return new Response('Invalid key identifier', { status: 400 });
    }

    // Disconnect any existing daemon — new connection takes over
    for (const ws of this.state.getWebSockets('daemon')) {
      ws.close(1000, 'Replaced by new connection');
    }

    const [client, server] = Object.values(new WebSocketPair());
    this.state.acceptWebSocket(server, ['daemon']);
    // Only the authenticated registration handshake can set this binding.
    // Attachments survive Durable Object hibernation without storing raw keys.
    server.serializeAttachment({ keyId });

    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(_ws: WebSocket, raw: string | ArrayBuffer): Promise<void> {
    let msg: {
      type?: string; requestId?: string; status?: number;
      headers?: Record<string, string>; body?: string; data?: unknown;
    };
    try {
      msg = JSON.parse(typeof raw === 'string' ? raw : new TextDecoder().decode(raw));
    } catch {
      return;
    }

    // Health response: resolve the pending health_request promise with daemon's live data
    if (msg.type === 'health_response') {
      if (!msg.requestId) return;
      const pending = this.pending.get(msg.requestId);
      if (!pending) return;
      clearTimeout(pending.timeoutId);
      this.pending.delete(msg.requestId);
      pending.resolve(new Response(JSON.stringify(msg.data ?? null), {
        headers: { 'content-type': 'application/json' },
      }));
      return;
    }

    // MCP response from daemon
    if (!msg.requestId) return;
    const pending = this.pending.get(msg.requestId);
    if (!pending) return;
    clearTimeout(pending.timeoutId);
    this.pending.delete(msg.requestId);
    pending.resolve(new Response(msg.body ?? '', {
      status: msg.status ?? 500,
      headers: msg.headers ?? {},
    }));
  }

  async webSocketClose(_ws: WebSocket): Promise<void> {
    this.drainPending('Daemon disconnected');
  }

  async webSocketError(_ws: WebSocket): Promise<void> {
    this.drainPending('Daemon connection error');
  }

  private drainPending(reason: string): void {
    for (const [_id, p] of this.pending) {
      clearTimeout(p.timeoutId);
      p.resolve(jsonError(503, reason));
    }
    this.pending.clear();
  }

  // ---------- MCP HTTP request ----------

  private async handleMcpRequest(request: Request, url: URL, keyId: string): Promise<Response> {
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    const daemon = await this.authorizeDaemon(url, keyId);
    if (daemon instanceof Response) return withCors(daemon);

    const requestId = crypto.randomUUID();
    const bodyText = await request.text();

    const headers: Record<string, string> = {};
    for (const [k, v] of request.headers) {
      if (!['host', 'content-length', 'connection', 'transfer-encoding'].includes(k)) {
        headers[k] = v;
      }
    }

    this.totalRequests++;
    this.lastRequestAt = Date.now();

    return new Promise<Response>((resolve) => {
      const timeoutId = setTimeout(() => {
        this.pending.delete(requestId);
        resolve(withCors(jsonError(504, 'Daemon timeout')));
      }, REQUEST_TIMEOUT_MS);

      this.pending.set(requestId, { resolve, timeoutId });
      daemon.send(JSON.stringify({ requestId, headers, body: bodyText }));
    }).then(withCors);
  }

  // ---------- Health ----------

  private async handleHealth(request: Request, url: URL, keyId: string): Promise<Response> {
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    const daemon = await this.authorizeDaemon(url, keyId);
    if (daemon instanceof Response) return withCors(daemon);

    // Ask the authorized daemon for its live health data. Timeout after 5s.
    let daemonData: unknown = null;
    const requestId = crypto.randomUUID();
    const daemonResp = await new Promise<Response>((resolve) => {
      const timeoutId = setTimeout(() => {
        this.pending.delete(requestId);
        resolve(new Response(JSON.stringify({ error: 'timeout' }), {
          headers: { 'content-type': 'application/json' },
        }));
      }, 5_000);
      this.pending.set(requestId, { resolve, timeoutId });
      daemon.send(JSON.stringify({ type: 'health_request', requestId }));
    });
    try { daemonData = await daemonResp.json(); } catch { /* leave null */ }

    const body = JSON.stringify({
      connected: true,
      daemon: daemonData,
      stats: {
        totalRequests: this.totalRequests,
        lastRequestAt: this.lastRequestAt
          ? new Date(this.lastRequestAt).toISOString()
          : null,
      },
    }, null, 2);

    return withCors(new Response(body, { headers: { 'Content-Type': 'application/json' } }));
  }

  // ---------- Auth ----------

  /**
   * Validate daemon registration token: sha256(rt)[:16] must equal registrationId from path.
   * RT is sent as "Authorization: Bearer <RT>" — never appears in a URL.
   */
  private async checkRegistrationToken(rt: string, registrationId: string): Promise<Response | null> {
    if (!rt) return new Response('Missing registration token (Authorization: Bearer <RT>)', { status: 401 });
    if ((await sha256hex(rt)).slice(0, 16) !== registrationId) {
      return new Response('Invalid registration token', { status: 403 });
    }
    return null;
  }

  /**
   * Validate tunnel auth key from X-Tunnel-Auth-Key header.
   * Only enforced when TUNNEL_AUTH_KEY env var is set on the Worker.
   * Allows the operator to restrict which daemons may register tunnels.
   */
  private checkTunnelAuthKey(request: Request): Response | null {
    const required = this.env.TUNNEL_AUTH_KEY;
    if (!required) return null;
    const provided = request.headers.get('X-Tunnel-Auth-Key') ?? '';
    if (provided !== required) {
      return new Response('Invalid or missing tunnel auth key', { status: 403 });
    }
    return null;
  }

  /** Authenticate the client and return only the socket bound to that key ID. */
  private async authorizeDaemon(url: URL, keyId: string): Promise<WebSocket | Response> {
    const key = url.searchParams.get('key') ?? '';
    if (!key) return new Response('Missing key', { status: 401 });
    if ((await sha256hex(key)).slice(0, 16) !== keyId) {
      return new Response('Invalid key', { status: 403 });
    }

    const daemons = this.state.getWebSockets('daemon').filter(ws => ws.readyState === WebSocket.OPEN);
    if (daemons.length !== 1) {
      return jsonError(503, 'Daemon not connected or reconnecting');
    }
    const daemon = daemons[0];
    const attachment = daemon.deserializeAttachment();
    // Fail closed on sockets established before this change. Reconnect to bind them.
    if (!attachment || typeof attachment.keyId !== 'string') {
      return jsonError(503, 'Daemon must reconnect to establish key binding');
    }
    if (attachment.keyId !== keyId) {
      return new Response('Invalid key', { status: 403 });
    }
    return daemon;
  }
}

// ---------- Helpers ----------

async function sha256hex(input: string): Promise<string> {
  const data = new TextEncoder().encode(input);
  const buf = await crypto.subtle.digest('SHA-256', data);
  return Array.from(new Uint8Array(buf))
    .map(b => b.toString(16).padStart(2, '0'))
    .join('');
}

function corsHeaders(): Record<string, string> {
  return {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': '*',
  };
}

function withCors(response: Response): Response {
  const r = new Response(response.body, response);
  for (const [k, v] of Object.entries(corsHeaders())) r.headers.set(k, v);
  return r;
}

function jsonError(status: number, message: string): Response {
  return new Response(
    JSON.stringify({ jsonrpc: '2.0', error: { code: -32000, message }, id: null }),
    { status, headers: { 'Content-Type': 'application/json' } }
  );
}
