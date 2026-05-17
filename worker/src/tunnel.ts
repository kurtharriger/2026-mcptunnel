/**
 * TunnelSession Durable Object — one instance per userId.
 *
 * Lifecycle:
 *   1. Local daemon calls /{userId}/connect?key=K  →  WebSocket accepted + key stored
 *   2. claude.ai calls  /{userId}/mcp?key=K        →  request forwarded to daemon over WS
 *   3. Daemon sends back JSON response              →  returned to claude.ai as HTTP
 *
 * Auth:
 *   First daemon connection claims the slot and stores the key.
 *   All subsequent connections (daemon or HTTP) must supply the same key.
 *   Key is in the query string because claude.ai doesn't support Bearer tokens for MCP.
 *
 * Pending requests live only in memory. If the DO hibernates mid-request the
 * pending map is lost; callers get a 504. For personal/dev scale this is fine.
 */

export interface Env {
  SESSIONS: DurableObjectNamespace;
}

interface Pending {
  resolve: (r: Response) => void;
  timeoutId: ReturnType<typeof setTimeout>;
}

const REQUEST_TIMEOUT_MS = 30_000;

export class TunnelSession implements DurableObject {
  // In-flight requests waiting for daemon response: requestId → resolve fn
  private pending = new Map<string, Pending>();

  constructor(private state: DurableObjectState, _env: Env) {}

  // ---------- Routing ----------

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const endpoint = url.pathname.split('/').filter(Boolean).pop();

    if (endpoint === 'connect') return this.handleDaemonUpgrade(request, url);
    if (endpoint === 'mcp') return this.handleMcpRequest(request, url);

    return new Response('Not found', { status: 404 });
  }

  // ---------- Daemon WebSocket ----------

  /** Accept a WebSocket connection from the local daemon. */
  private async handleDaemonUpgrade(request: Request, url: URL): Promise<Response> {
    if (request.headers.get('Upgrade') !== 'websocket') {
      return new Response('Expected WebSocket upgrade', { status: 426 });
    }

    const key = url.searchParams.get('key') ?? '';
    const authError = await this.checkKey(key, /* allowFirstClaim */ true);
    if (authError) return authError;

    // Drop any existing daemon connection (reconnect scenario)
    for (const ws of this.state.getWebSockets('daemon')) {
      ws.close(1000, 'Replaced by new connection');
    }

    const [client, server] = Object.values(new WebSocketPair());
    this.state.acceptWebSocket(server, ['daemon']);

    return new Response(null, { status: 101, webSocket: client });
  }

  /** Handle a response message from the daemon. */
  async webSocketMessage(ws: WebSocket, raw: string | ArrayBuffer): Promise<void> {
    let msg: { requestId: string; status: number; headers: Record<string, string>; body: string };
    try {
      msg = JSON.parse(typeof raw === 'string' ? raw : new TextDecoder().decode(raw));
    } catch {
      return; // Ignore malformed messages
    }

    const pending = this.pending.get(msg.requestId);
    if (!pending) return;

    clearTimeout(pending.timeoutId);
    this.pending.delete(msg.requestId);
    pending.resolve(new Response(msg.body, { status: msg.status, headers: msg.headers }));
  }

  /** Reject all pending requests when the daemon disconnects. */
  async webSocketClose(_ws: WebSocket): Promise<void> {
    this.drainPending('Daemon disconnected');
  }

  async webSocketError(_ws: WebSocket): Promise<void> {
    this.drainPending('Daemon connection error');
  }

  private drainPending(reason: string): void {
    for (const [_id, pending] of this.pending) {
      clearTimeout(pending.timeoutId);
      pending.resolve(jsonError(503, reason));
    }
    this.pending.clear();
  }

  // ---------- MCP HTTP request ----------

  /** Forward an MCP HTTP request to the daemon and return its response. */
  private async handleMcpRequest(request: Request, url: URL): Promise<Response> {
    const key = url.searchParams.get('key') ?? '';
    const authError = await this.checkKey(key, /* allowFirstClaim */ false);
    if (authError) return authError;

    // Add CORS headers so claude.ai can reach us
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    const daemons = this.state.getWebSockets('daemon');
    if (daemons.length === 0) {
      return withCors(jsonError(503, 'Daemon not connected — run: mcptunnel daemon'));
    }

    const requestId = crypto.randomUUID();
    const bodyText = await request.text();

    // Strip connection-level headers before forwarding
    const headers: Record<string, string> = {};
    for (const [k, v] of request.headers) {
      if (!['host', 'content-length', 'connection', 'transfer-encoding'].includes(k)) {
        headers[k] = v;
      }
    }

    return new Promise<Response>((resolve) => {
      const timeoutId = setTimeout(() => {
        this.pending.delete(requestId);
        resolve(withCors(jsonError(504, 'Daemon timeout')));
      }, REQUEST_TIMEOUT_MS);

      this.pending.set(requestId, { resolve, timeoutId });
      daemons[0].send(JSON.stringify({ requestId, headers, body: bodyText }));
    }).then(withCors);
  }

  // ---------- Auth ----------

  /**
   * Check the provided key against storage.
   * allowFirstClaim=true: if no key is stored yet, stores this one and accepts it
   *   (only the daemon's connect endpoint should set this).
   */
  private async checkKey(key: string, allowFirstClaim: boolean): Promise<Response | null> {
    if (!key) return new Response('Missing key', { status: 401 });

    const stored = await this.state.storage.get<string>('key');
    if (!stored) {
      if (!allowFirstClaim) return new Response('Unauthorized — daemon not registered', { status: 401 });
      await this.state.storage.put('key', key);
      return null;
    }

    if (stored !== key) return new Response('Invalid key', { status: 403 });
    return null;
  }
}

// ---------- Helpers ----------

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
