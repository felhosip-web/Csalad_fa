import assert from 'node:assert/strict';
import { mkdtemp, mkdir, rm, unlink, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import os from 'node:os';
import path from 'node:path';
import express from 'express';
import { test } from 'node:test';
import { registerProductionSpaRoutes } from './serverRoutes.ts';

test('Express 5 production routes serve root, nested SPA routes, and static assets without swallowing API routes', async () => {
  const distDir = await mkdtemp(path.join(os.tmpdir(), 'csaladfa-spa-'));
  const assetsDir = path.join(distDir, 'assets');
  await mkdir(assetsDir);
  await writeFile(path.join(distDir, 'index.html'), '<!doctype html><title>SPA shell</title>');
  await writeFile(path.join(assetsDir, 'app.js'), 'globalThis.appLoaded = true;');

  const app = express();
  app.get('/api/health', (_req, res) => res.status(200).json({ status: 'ok' }));
  await registerProductionSpaRoutes(app, distDir);
  // The fallback must serve the startup-loaded shell without per-request file access.
  await unlink(path.join(distDir, 'index.html'));

  const server = createServer(app);
  try {
    await new Promise<void>((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', resolve);
    });
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const baseUrl = `http://127.0.0.1:${address.port}`;

    const root = await fetch(baseUrl);
    assert.equal(root.status, 200);
    assert.match(await root.text(), /SPA shell/);

    const nested = await fetch(`${baseUrl}/people/42/details`);
    assert.equal(nested.status, 200);
    assert.match(await nested.text(), /SPA shell/);

    const asset = await fetch(`${baseUrl}/assets/app.js`);
    assert.equal(asset.status, 200);
    assert.equal(await asset.text(), 'globalThis.appLoaded = true;');

    const api = await fetch(`${baseUrl}/api/health`);
    assert.equal(api.status, 200);
    assert.deepEqual(await api.json(), { status: 'ok' });
  } finally {
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
    await rm(distDir, { recursive: true, force: true });
  }
});
