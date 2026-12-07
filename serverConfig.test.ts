import assert from 'node:assert/strict';
import { test } from 'node:test';
import { PYTHON_HOST, resolvePythonPort, resolveWebHost, resolveWebPort } from './serverConfig.ts';

test('local default host is loopback', () => {
  assert.equal(resolveWebHost({}), '127.0.0.1');
});

test('Railway environment binds 0.0.0.0', () => {
  assert.equal(resolveWebHost({ RAILWAY_ENVIRONMENT_ID: 'abc' }), '0.0.0.0');
});

test('FTREE_WEB_HOST overrides local and Railway defaults', () => {
  assert.equal(resolveWebHost({ FTREE_WEB_HOST: '10.0.0.5' }), '10.0.0.5');
  assert.equal(resolveWebHost({ FTREE_WEB_HOST: '::', RAILWAY_ENVIRONMENT_ID: 'abc' }), '::');
});

test('blank FTREE_WEB_HOST is ignored', () => {
  assert.equal(resolveWebHost({ FTREE_WEB_HOST: '  ' }), '127.0.0.1');
});

test('web port comes from PORT, default 3000', () => {
  assert.equal(resolveWebPort({ PORT: '8080' }), 8080);
  assert.equal(resolveWebPort({}), 3000);
});

test('python backend stays on loopback and FTREE_PORT, default 8001', () => {
  assert.equal(PYTHON_HOST, '127.0.0.1');
  assert.equal(resolvePythonPort({}), 8001);
  assert.equal(resolvePythonPort({ FTREE_PORT: '9001' }), 9001);
});
