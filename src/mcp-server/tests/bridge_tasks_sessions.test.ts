import test from 'node:test';
import assert from 'node:assert/strict';
import { AddressInfo } from 'node:net';
import { WebSocketServer } from 'ws';
import { BlenderBridge } from '../src/bridge/client.js';
import { SessionAndInstanceManager } from '../src/sessions/manager.js';

function createAuthMockServer(expectedToken: string) {
  let rejectUpgrade = false;
  const wss = new WebSocketServer({
    host: '127.0.0.1',
    port: 0,
    verifyClient: (info, done) => {
      if (rejectUpgrade) {
        done(false, 503, 'Unavailable');
        return;
      }
      const auth = info.req.headers.authorization;
      if (auth !== `Bearer ${expectedToken}`) {
        done(false, 401, 'Unauthorized');
        return;
      }
      done(true);
    },
  });

  const tasks = new Map<string, { status: string; polls: number }>();

  wss.on('connection', (ws) => {
    ws.on('message', (raw) => {
      const msg = JSON.parse(raw.toString());
      if (msg.type === 'ping') {
        ws.send(JSON.stringify({ id: msg.id, protocol_version: '2.0', success: true, data: { pong: 1 } }));
        return;
      }
      if (msg.type === 'get_version') {
        ws.send(
          JSON.stringify({
            id: msg.id,
            protocol_version: '2.0',
            success: true,
            data: { blender_version: '5.3.0', addon_version: '2.2.0', scene_name: 'Scene' },
          }),
        );
        return;
      }
      if (msg.type === 'submit_task') {
        const taskId = `task_${Date.now()}`;
        tasks.set(taskId, { status: 'QUEUED', polls: 0 });
        ws.send(
          JSON.stringify({
            id: msg.id,
            protocol_version: '2.0',
            success: true,
            data: { task_id: taskId, command: msg.params.command, status: 'QUEUED', created_at: 1 },
          }),
        );
        return;
      }
      if (msg.type === 'task_status') {
        const entry = tasks.get(msg.params.task_id);
        if (!entry) {
          ws.send(JSON.stringify({ id: msg.id, success: false, error: { code: 'NOT_FOUND', message: 'missing' } }));
          return;
        }
        entry.polls += 1;
        if (entry.polls >= 2) {
          ws.send(
            JSON.stringify({
              id: msg.id,
              success: true,
              data: {
                task_id: msg.params.task_id,
                command: 'render_preview',
                status: 'COMPLETED',
                created_at: 1,
                duration_ms: 42,
                result: { output_path: 'out.png', resolution: [512, 512], render_time_seconds: 0.1, file_size_kb: 12 },
              },
            }),
          );
        } else {
          ws.send(
            JSON.stringify({
              id: msg.id,
              success: true,
              data: { task_id: msg.params.task_id, command: 'render_preview', status: 'RUNNING', created_at: 1 },
            }),
          );
        }
      }
    });
  });

  return {
    wss,
    get port() {
      return (wss.address() as AddressInfo).port;
    },
    setRejectUpgrade(v: boolean) {
      rejectUpgrade = v;
    },
    close: () => new Promise<void>((resolve) => wss.close(() => resolve())),
  };
}

test('BlenderBridge authenticates, rejects bad token, reconnects, and completes async long-running task', async () => {
  const token = 'ts_bridge_secret_token_987';
  const srv = createAuthMockServer(token);
  await new Promise<void>((r) => srv.wss.once('listening', r));

  const badBridge = new BlenderBridge({
    host: '127.0.0.1',
    port: srv.port,
    authToken: 'wrong',
    reconnectEnabled: false,
  });
  await assert.rejects(() => badBridge.connect());
  badBridge.disconnect();

  const bridge = new BlenderBridge({
    host: '127.0.0.1',
    port: srv.port,
    authToken: token,
    reconnectEnabled: true,
    reconnectInitialDelayMs: 50,
    reconnectMaxDelayMs: 100,
    heartbeatIntervalMs: 0,
  });

  await bridge.connect();
  const ver = await bridge.send('get_version');
  assert.equal(ver.success, true);

  // Force drop from server side and verify auto-reconnect works
  for (const client of srv.wss.clients) {
    client.terminate();
  }
  await new Promise((r) => setTimeout(r, 250));
  const verAfterReconnect = await bridge.send('get_version');
  assert.equal(verAfterReconnect.success, true);

  // Execute long-running task via submit_task + task_status polling
  const renderRes = await bridge.executeLongRunning(
    'render_preview',
    { output_path: 'out.png' },
    { waitTimeoutMs: 5000, pollIntervalMs: 30 },
  );
  assert.equal(renderRes.success, true);
  assert.equal((renderRes.data as { output_path: string }).output_path, 'out.png');

  bridge.disconnect();
  await srv.close();
});

test('SessionAndInstanceManager routes across default shared and isolated instances', async () => {
  const srv1 = createAuthMockServer('tok_1');
  const srv2 = createAuthMockServer('tok_2');
  await Promise.all([
    new Promise<void>((r) => srv1.wss.once('listening', r)),
    new Promise<void>((r) => srv2.wss.once('listening', r)),
  ]);

  const defaultBridge = new BlenderBridge({
    instanceId: 'default',
    host: '127.0.0.1',
    port: srv1.port,
    authToken: 'tok_1',
    reconnectEnabled: false,
    heartbeatIntervalMs: 0,
  });
  const mgr = new SessionAndInstanceManager(defaultBridge);
  mgr.registerInstance({
    id: 'worker-a',
    host: '127.0.0.1',
    port: srv2.port,
    role: 'isolated',
    authToken: 'tok_2',
  });

  assert.equal(mgr.listInstances().length, 2);
  assert.equal(mgr.activeInstanceId, 'default');

  mgr.selectInstance('worker-a');
  assert.equal(mgr.activeInstanceId, 'worker-a');
  const res = await mgr.getBridge().send('get_version');
  assert.equal(res.success, true);

  mgr.disconnectAll();
  await Promise.all([srv1.close(), srv2.close()]);
});
