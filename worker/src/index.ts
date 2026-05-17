/**
 * Cloudflare Worker entry point for mcptunnel.
 *
 * Routes /{instanceId}/mcp?key=K       → TunnelSession DO  (MCP requests from clients)
 * Routes /{instanceId}/connect?rt=RT   → TunnelSession DO  (WebSocket from local daemon)
 * Routes /{instanceId}/health?key=K    → TunnelSession DO  (status endpoint)
 *
 * instance_id = sha256(registration_token).slice(0, 16) — computed by the daemon,
 * public in URLs, does not expose the registration_token.
 */

import { TunnelSession } from './tunnel';

export { TunnelSession };

export interface Env {
  SESSIONS: DurableObjectNamespace;
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const parts = url.pathname.replace(/^\/+/, '').split('/');
    const [instanceId, endpoint] = parts;

    if (!instanceId || !endpoint) {
      return new Response(
        'mcptunnel\n\n' +
        'Endpoints:\n' +
        '  /{instanceId}/mcp?key=K       – MCP endpoint (add to claude.ai)\n' +
        '  /{instanceId}/connect?rt=RT   – daemon WebSocket (run: mcptunnel daemon)\n' +
        '  /{instanceId}/health?key=K    – status: daemon connected, key set, request stats\n',
        { status: 400, headers: { 'Content-Type': 'text/plain' } }
      );
    }

    if (!['mcp', 'connect', 'health'].includes(endpoint)) {
      return new Response('Not found', { status: 404 });
    }

    const id = env.SESSIONS.idFromName(instanceId);
    const stub = env.SESSIONS.get(id);
    return stub.fetch(request);
  },
};
