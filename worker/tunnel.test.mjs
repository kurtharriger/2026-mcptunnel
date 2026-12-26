import assert from 'node:assert/strict';
import { createHash, randomBytes } from 'node:crypto';
import { test } from 'node:test';
import { build } from 'esbuild';
import { Miniflare } from 'miniflare';

const hashId = key => createHash('sha256').update(key).digest('hex').slice(0, 16);
const randomKey = () => randomBytes(32).toString('hex');
const origin = 'http://localhost';
const compile = async entry => (await build({
  entryPoints: [new URL(entry, import.meta.url).pathname],
  bundle: true, format: 'esm', platform: 'neutral', write: false,
})).outputFiles[0].text;

test('the relay accepts only the key bound by the authenticated daemon', async () => {
  const registration = randomKey();
  const registrationId = hashId(registration);
  const key = randomKey();
  const keyId = hashId(key);
  const otherKey = randomKey();
  const otherId = hashId(otherKey);
  const operatorKey = randomKey();
  const mf = new Miniflare({
    modules: true,
    script: await compile('./src/index.ts'),
    durableObjects: { SESSIONS: 'TunnelSession' },
    bindings: { TUNNEL_AUTH_KEY: operatorKey },
    compatibilityDate: '2025-01-01',
  });
  const request = (endpoint, id, credential) => mf.dispatchFetch(
    origin + '/' + registrationId + '/' + id + '/' + endpoint +
      (credential === undefined ? '' : '?key=' + credential),
    endpoint === 'mcp'
      ? { method: 'POST', body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list' }) }
      : {},
  );
  const connect = (id, token, operator) => mf.dispatchFetch(
    origin + '/' + registrationId + '/' + id + '/connect',
    { headers: { Upgrade: 'websocket', Authorization: 'Bearer ' + token, 'X-Tunnel-Auth-Key': operator } },
  );

  let ws;
  const received = [];
  try {
    for (const endpoint of ['mcp', 'health']) {
      assert.equal((await request(endpoint, keyId, key)).status, 503);
    }
    assert.equal((await connect(keyId, randomKey(), operatorKey)).status, 403);
    assert.equal((await connect(keyId, registration, randomKey())).status, 403);
    assert.equal((await connect('invalid', registration, operatorKey)).status, 400);

    const upgrade = await connect(keyId, registration, operatorKey);
    assert.equal(upgrade.status, 101);
    ws = upgrade.webSocket;
    assert.ok(ws);
    ws.accept();
    ws.addEventListener('message', event => {
      const msg = JSON.parse(event.data);
      received.push(msg.type === 'health_request' ? 'health' : 'mcp');
      ws.send(JSON.stringify(msg.type === 'health_request'
        ? { type: 'health_response', requestId: msg.requestId, data: { status: 'running' } }
        : { requestId: msg.requestId, status: 200, headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: [] } }) }));
    });

    // Failed handshakes cannot replace the existing daemon or change its binding.
    assert.equal((await connect(otherId, randomKey(), operatorKey)).status, 403);
    assert.equal((await connect(otherId, registration, randomKey())).status, 403);
    for (const endpoint of ['mcp', 'health']) {
      assert.equal((await request(endpoint, keyId, undefined)).status, 401);
      assert.equal((await request(endpoint, keyId, otherKey)).status, 403);
      assert.equal((await request(endpoint, otherId, otherKey)).status, 403);
    }
    assert.deepEqual(received, [], 'unauthorized requests must not be forwarded');

    const health = await request('health', keyId, key);
    assert.equal(health.status, 200);
    assert.deepEqual((await health.json()).daemon, { status: 'running' });
    const mcp = await request('mcp', keyId, key);
    assert.equal(mcp.status, 200);
    assert.deepEqual((await mcp.json()).result, { tools: [] });
    assert.deepEqual(received, ['health', 'mcp']);
  } finally {
    ws?.close(1000);
    await mf.dispose();
  }
});

test('pre-update WebSockets with no saved key binding fail closed', async () => {
  const { TunnelSession } = await import('data:text/javascript;base64,' +
    Buffer.from(await compile('./src/tunnel.ts')).toString('base64'));
  const key = randomKey();
  const keyId = hashId(key);
  const existingSocket = {
    readyState: WebSocket.OPEN,
    deserializeAttachment: () => null,
    send: () => assert.fail('unbound socket must never receive requests'),
  };
  const session = new TunnelSession({ getWebSockets: () => [existingSocket] }, {});
  for (const endpoint of ['mcp', 'health']) {
    const response = await session.fetch(new Request(
      origin + '/registration/' + keyId + '/' + endpoint + '?key=' + key,
      { method: endpoint === 'mcp' ? 'POST' : 'GET' },
    ));
    assert.equal(response.status, 503);
  }
});
