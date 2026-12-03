import test from 'node:test';
import assert from 'node:assert/strict';
import { ChildProcess, spawn, spawnSync } from 'node:child_process';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { BlenderBridge } from '../src/bridge/client.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, '..', '..', '..');
const blenderPython = process.env.BLENDER_PYTHON_BIN ||
  (process.platform === 'win32' ? ['python', 'py'] : ['python3', 'python']).find((candidate) =>
    spawnSync(candidate, ['-c', 'import sys'], { timeout: 3000, stdio: 'ignore' }).status === 0,
  );

function getFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      if (!addr || typeof addr === 'string') {
        srv.close();
        reject(new Error('Failed to get free port'));
        return;
      }
      const p = addr.port;
      srv.close(() => resolve(p));
    });
    srv.on('error', reject);
  });
}

async function startPythonAddon(port: number, token: string): Promise<ChildProcess> {
  const driver = path.join(repoRoot, 'tests', 'python', 'mock_bpy_driver.py');
  const proc = spawn(blenderPython!, ['-B', driver, '--port', String(port), '--token', token], {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  await new Promise<void>((resolve, reject) => {
    let stdout = '';
    let stderr = '';
    const timer = setTimeout(() => {
      proc.kill();
      reject(new Error(`Python addon driver timed out. stdout=${stdout} stderr=${stderr}`));
    }, 8000);

    proc.stdout.on('data', (chunk) => {
      stdout += chunk.toString();
      if (stdout.includes('READY ')) {
        clearTimeout(timer);
        resolve();
      }
    });
    proc.stderr.on('data', (chunk) => {
      stderr += chunk.toString();
    });
    proc.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`Python addon driver exited early (${code}). stderr=${stderr}`));
    });
  });

  return proc;
}

test('Cross-language integration: TypeScript BlenderBridge <-> Python mcp_connector_v2', {
  skip: blenderPython ? false : 'Set BLENDER_PYTHON_BIN to run the Python integration test',
}, async () => {
  const port = await getFreePort();
  const token = 'cross_lang_secret_token_2026';
  const proc = await startPythonAddon(port, token);

  const bridge = new BlenderBridge({
    instanceId: 'py-int',
    host: '127.0.0.1',
    port,
    authToken: token,
    reconnectEnabled: false,
    heartbeatIntervalMs: 0,
  });

  const badBridge = new BlenderBridge({
    instanceId: 'py-int-bad',
    host: '127.0.0.1',
    port,
    authToken: 'wrong-token',
    reconnectEnabled: false,
    heartbeatIntervalMs: 0,
  });

  try {
    // 1. Unauthorized token must fail
    await assert.rejects(() => badBridge.connect());

    // 2. Valid token connects and executes standardized v2 commands
    await bridge.connect();
    const ver = await bridge.send('get_version');
    assert.equal(ver.success, true);
    assert.equal((ver.data as { protocol_version: string }).protocol_version, '2.0');

    const prim = await bridge.send('create_primitive', {
      primitive_type: 'CUBE',
      name: 'StudioCube',
      size: 2,
      location: [1, 2, 3],
    });
    assert.equal(prim.success, true);
    assert.equal((prim.data as { name: string }).name, 'StudioCube');

    const scene = await bridge.send('get_scene_info', { filter_type: 'MESH' });
    assert.equal(scene.success, true);
    const names = ((scene.data as { objects: Array<{ name: string }> }).objects || []).map((o) => o.name);
    assert.ok(names.includes('StudioCube'));

    // 3. Async task submission & completion
    const asyncRes = await bridge.executeLongRunning(
      'set_material',
      { object_name: 'StudioCube', preset: 'GLASS', color: [0.1, 0.5, 0.9] },
      { waitTimeoutMs: 5000, pollIntervalMs: 25 },
    );
    assert.equal(asyncRes.success, true);
    assert.equal((asyncRes.data as { preset: string }).preset, 'GLASS');

    // 4. Session info
    const sess = await bridge.send('session_info');
    assert.equal(sess.success, true);
    assert.equal((sess.data as { instance_id: string }).instance_id, 'integration-test');
  } finally {
    badBridge.disconnect();
    bridge.disconnect();
    proc.kill();
    await new Promise<void>((resolve) => proc.once('exit', () => resolve()));
  }
});
