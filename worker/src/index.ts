/**
 * Cloudflare Worker entry point for mcptunnel.
 *
 * Routes /{userId}/mcp  → TunnelSession DO  (MCP requests from claude.ai / chatgpt)
 * Routes /{userId}/connect → TunnelSession DO  (WebSocket from local daemon)
 *
 * The DO for each userId holds the persistent daemon WebSocket and brokers
 * requests/responses between the HTTP caller and the local daemon.
 */

import { TunnelSession } from './tunnel';

export { TunnelSession };

export interface Env {
  SESSIONS: DurableObjectNamespace;
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);

    // Strip leading slash, split into [userId, endpoint, ...]
    const parts = url.pathname.replace(/^\/+/, '').split('/');
    const [userId, endpoint] = parts;

    if (!userId || !endpoint) {
      return new Response(
        'mcptunnel\n\nEndpoints:\n  /{userId}/mcp           – MCP endpoint (add to claude.ai)\n  /{userId}/connect       – daemon WebSocket (run mcptunnel daemon)\n  /{userId}/health?key=K  – status: daemon connected, last request, server list\n',
        { status: 400, headers: { 'Content-Type': 'text/plain' } }
      );
    }

    if (endpoint !== 'mcp' && endpoint !== 'connect' && endpoint !== 'health') {
      return new Response('Not found', { status: 404 });
    }

    // Each userId gets its own Durable Object
    const id = env.SESSIONS.idFromName(userId);
    const stub = env.SESSIONS.get(id);
    return stub.fetch(request);
  },
};
