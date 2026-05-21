/**
 * Cloudflare Worker entry point for mcptunnel.
 *
 * Routes /{registrationId}/{keyId}/mcp?key=K    → TunnelSession DO  (MCP requests from clients)
 * Routes /{registrationId}/{keyId}/connect       → TunnelSession DO  (WebSocket from local daemon)
 * Routes /{registrationId}/{keyId}/health?key=K  → TunnelSession DO  (status endpoint)
 *
 * registration_id = sha256(registration_key)[:16] — first path segment, computed by daemon
 * key_id          = sha256(auth_key)[:16]          — second path segment, computed by daemon
 * Both are public in URLs; neither exposes the underlying secrets.
 */

import { TunnelSession } from './tunnel';

export { TunnelSession };

export interface Env {
  SESSIONS: DurableObjectNamespace;
  TUNNEL_AUTH_KEY?: string;
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const parts = url.pathname.replace(/^\/+/, '').split('/');
    const [registrationId, keyId, endpoint] = parts;

    if (!registrationId || !keyId || !endpoint) {
      return new Response(
        'mcptunnel\n\n' +
        'Endpoints:\n' +
        '  /{registrationId}/{keyId}/mcp?key=K    – MCP endpoint (add to claude.ai)\n' +
        '  /{registrationId}/{keyId}/connect       – daemon WebSocket (run: mcptunnel daemon)\n' +
        '  /{registrationId}/{keyId}/health?key=K  – status: daemon connected, request stats\n',
        { status: 400, headers: { 'Content-Type': 'text/plain' } }
      );
    }

    if (!['mcp', 'connect', 'health'].includes(endpoint)) {
      return new Response('Not found', { status: 404 });
    }

    const id = env.SESSIONS.idFromName(registrationId);
    const stub = env.SESSIONS.get(id);
    return stub.fetch(request);
  },
};
