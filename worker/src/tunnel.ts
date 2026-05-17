/**
 * TunnelSession Durable Object — one instance per instance_id.
 *
 * instance_id = sha256(registration_token).slice(0, 16)
 * It is public (appears in URLs) but doesn't expose the registration_token.
 *
 * Lifecycle:
 *   1. Daemon calls  /{instance_id}/connect?rt=RT
 *        → RT validated against stored hash; WebSocket accepted.
 *        → Daemon sends hello: {type:"hello", keys:[...], servers:[...], ...}
 *        → DO stores key set persistently for MCP request validation.
 *   2. claude.ai    /{instance_id}/mcp?key=K
 *        → key validated against stored key set; request forwarded to daemon.
 *   3. Monitoring   /{instance_id}/health?key=K
 *        → key validated; returns daemon info + request stats.
 *   4. Daemon disconnects → 30-day expiry alarm set.
 *      Daemon reconnects → alarm cancelled.
 *      Alarm fires       → storage.deleteAll() (slot freed, key set cleared).
 *
 * Auth split:
 *   registration_token  — daemon connect only (?rt=RT), never in MCP URL
 *   key                 — MCP/health requests (?key=K), shared with clients
 *
 * Pending requests and in-memory stats reset on DO cold start (acceptable at dev scale).
 */

export interface Env {
  SESSIONS: DurableObjectNamespace;
}

interface Pending {
  resolve: (r: Response) => void;
  timeoutId: ReturnType<typeof setTimeout>;
}

const REQUEST_TIMEOUT_MS = 30_000;
const EXPIRY_MS = 30 * 24 * 60 * 60 * 1000; // 30 days

interface DaemonHello {
  type: 'hello';
  version: string;
  hostname: string;
  servers: string[];
  keys: string[];
}

export class TunnelSession implements DurableObject {
  private pending = new Map<string, Pending>();

  // In-memory stats — reset on cold start
  private daemonConnectedAt: number | null = null;
  private daemonInfo: Omit<DaemonHello, 'type'> | null = null;
  private totalRequests = 0;
  private lastRequestAt: number | null = null;

  constructor(private state: DurableObjectState, _env: Env) {}

  // ---------- Routing ----------

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const endpoint = url.pathname.split('/').filter(Boolean).pop();

    if (endpoint === 'connect') return this.handleDaemonUpgrade(request, url);
    if (endpoint === 'mcp')     return this.handleMcpRequest(request, url);
    if (endpoint === 'health')  return this.handleHealth(request, url);

    return new Response('Not found', { status: 404 });
  }

  // ---------- DO alarm (slot expiry) ----------

  async alarm(): Promise<void> {
    // Daemon hasn't reconnected in 30 days — free the slot
    await this.state.storage.deleteAll();
  }

  // ---------- Daemon WebSocket ----------

  /** Validate registration token and accept the daemon WebSocket connection. */
  private async handleDaemonUpgrade(request: Request, url: URL): Promise<Response> {
    if (request.headers.get('Upgrade') !== 'websocket') {
      return new Response('Expected WebSocket upgrade', { status: 426 });
    }

    const rt = url.searchParams.get('rt') ?? '';
    const rtError = await this.checkRegistrationToken(rt);
    if (rtError) return rtError;

    // Cancel any pending expiry alarm — daemon is back
    await this.state.storage.deleteAlarm();

    for (const ws of this.state.getWebSockets('daemon')) {
      ws.close(1000, 'Replaced by new connection');
    }

    const [client, server] = Object.values(new WebSocketPair());
    this.state.acceptWebSocket(server, ['daemon']);

    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(_ws: WebSocket, raw: string | ArrayBuffer): Promise<void> {
    let msg: Partial<DaemonHello> & {
      requestId?: string; status?: number;
      headers?: Record<string, string>; body?: string;
    };
    try {
      msg = JSON.parse(typeof raw === 'string' ? raw : new TextDecoder().decode(raw));
    } catch {
      return;
    }

    // Hello: update in-memory daemon info and persist key set
    if (msg.type === 'hello') {
      this.daemonConnectedAt = Date.now();
      this.daemonInfo = {
        version: msg.version ?? '?',
        hostname: msg.hostname ?? '?',
        servers: msg.servers ?? [],
        keys: msg.keys ?? [],
      };
      // Persist key set so MCP requests can be validated even during brief disconnects
      if (msg.keys?.length) {
        await this.state.storage.put('keys', msg.keys);
      }
      return;
    }

    // MCP response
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
    this.daemonInfo = null;
    this.daemonConnectedAt = null;
    this.drainPending('Daemon disconnected');
    // Start 30-day expiry countdown
    await this.state.storage.setAlarm(Date.now() + EXPIRY_MS);
  }

  async webSocketError(_ws: WebSocket): Promise<void> {
    this.drainPending('Daemon connection error');
    await this.state.storage.setAlarm(Date.now() + EXPIRY_MS);
  }

  private drainPending(reason: string): void {
    for (const [_id, p] of this.pending) {
      clearTimeout(p.timeoutId);
      p.resolve(jsonError(503, reason));
    }
    this.pending.clear();
  }

  // ---------- MCP HTTP request ----------

  private async handleMcpRequest(request: Request, url: URL): Promise<Response> {
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    const key = url.searchParams.get('key') ?? '';
    const keyError = await this.validateKey(key);
    if (keyError) return keyError;

    const daemons = this.state.getWebSockets('daemon');
    if (daemons.length === 0) {
      return withCors(jsonError(503, 'Daemon not connected — run: mcptunnel daemon'));
    }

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
      daemons[0].send(JSON.stringify({ requestId, headers, body: bodyText }));
    }).then(withCors);
  }

  // ---------- Health ----------

  private async handleHealth(request: Request, url: URL): Promise<Response> {
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    const key = url.searchParams.get('key') ?? '';
    const keyError = await this.validateKey(key);
    if (keyError) return keyError;

    const daemons = this.state.getWebSockets('daemon');
    const body = JSON.stringify({
      daemon: {
        connected: daemons.length > 0,
        connectedAt: this.daemonConnectedAt
          ? new Date(this.daemonConnectedAt).toISOString()
          : null,
        info: this.daemonInfo,
      },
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
   * Validate the registration token for a daemon connect request.
   * First connect: store hash(RT) and accept.
   * Subsequent connects: compare against stored hash.
   */
  private async checkRegistrationToken(rt: string): Promise<Response | null> {
    if (!rt) return new Response('Missing registration token (rt)', { status: 401 });

    const storedHash = await this.state.storage.get<string>('rt_hash');
    if (!storedHash) {
      // First registration — claim the slot
      await this.state.storage.put('rt_hash', await sha256hex(rt));
      return null;
    }

    if (storedHash !== await sha256hex(rt)) {
      return new Response('Invalid registration token', { status: 403 });
    }
    return null;
  }

  /**
   * Validate an MCP access key against the stored key set.
   * The key set is persisted by the daemon's hello message.
   */
  private async validateKey(key: string): Promise<Response | null> {
    if (!key) return new Response('Missing key', { status: 401 });

    const keys = await this.state.storage.get<string[]>('keys');
    if (!keys?.length) {
      // No keys stored yet — daemon hasn't connected and sent hello
      return new Response('Unauthorized — daemon has not registered keys yet', { status: 401 });
    }

    if (!keys.includes(key)) {
      return new Response('Invalid key', { status: 403 });
    }
    return null;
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
