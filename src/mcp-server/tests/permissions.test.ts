import test from 'node:test';
import assert from 'node:assert/strict';
import { PermissionGuard } from '../src/security/permissions.js';

test('readonly profile allows read tools and blocks write/script tools', () => {
  const guard = new PermissionGuard({ profile: 'readonly', requireConfirmDestructive: false });
  assert.equal(guard.check('status').allowed, true);
  assert.equal(guard.check('scene').allowed, true);
  assert.equal(guard.check('session', { action: 'info' }).allowed, true);

  assert.equal(guard.check('prim').allowed, false);
  assert.equal(guard.check('run').allowed, false);
  assert.equal(guard.check('session', { action: 'new' }).allowed, false);
});

test('standard profile allows write tools and blocks script/destructive tiers', () => {
  const guard = new PermissionGuard({ profile: 'standard', requireConfirmDestructive: false });
  assert.equal(guard.check('prim').allowed, true);
  assert.equal(guard.check('render').allowed, true);
  assert.equal(guard.check('session', { action: 'save' }).allowed, true);

  assert.equal(guard.check('run').allowed, false);
  assert.equal(guard.check('session', { action: 'new' }).allowed, false);
});

test('full profile respects deniedTools, allowedTools, and requireConfirmDestructive', () => {
  const guard = new PermissionGuard({
    profile: 'full',
    deniedTools: new Set(['export']),
    requireConfirmDestructive: true,
  });

  assert.equal(guard.check('export').allowed, false);
  assert.equal(guard.check('run').allowed, true);

  const missingConfirm = guard.check('session', { action: 'new' });
  assert.equal(missingConfirm.allowed, false);
  assert.equal(missingConfirm.code, 'CONFIRMATION_REQUIRED');

  const confirmed = guard.check('session', { action: 'new', confirm: true });
  assert.equal(confirmed.allowed, true);
});
