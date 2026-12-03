import test from 'node:test';
import assert from 'node:assert/strict';
import {
  BlenderRequestSchema,
  BlenderResponseSchema,
  PROTOCOL_VERSION,
  createRequest,
} from '../src/bridge/protocol.js';

test('createRequest sets protocol_version 2.0 and optional async/timeout_ms', () => {
  const req = createRequest('render_preview', { samples: 64 }, { async: true, timeoutMs: 45000 });
  const parsed = BlenderRequestSchema.parse(req);
  assert.equal(parsed.protocol_version, PROTOCOL_VERSION);
  assert.equal(parsed.type, 'render_preview');
  assert.equal(parsed.async, true);
  assert.equal(parsed.timeout_ms, 45000);
});

test('BlenderResponseSchema normalizes standardized v2 and legacy compact responses', () => {
  const v2 = BlenderResponseSchema.parse({
    id: 'req_1',
    protocol_version: '2.0',
    success: true,
    data: { name: 'Cube' },
    _meta: { duration_ms: 12.5 },
  });
  assert.equal(v2.success, true);
  assert.deepEqual(v2.data, { name: 'Cube' });
  assert.equal(v2._meta?.duration_ms, 12.5);

  const legacy = BlenderResponseSchema.parse({
    id: 'req_2',
    ok: 0,
    e: { c: 'ERR', m: 'failed' },
  });
  assert.equal(legacy.success, false);
  assert.deepEqual(legacy.error, { code: 'ERR', message: 'failed' });
});
