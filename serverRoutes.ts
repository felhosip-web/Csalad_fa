import { readFile } from 'node:fs/promises';
import path from 'node:path';
import express from 'express';

export async function registerProductionSpaRoutes(app: express.Express, distDir: string): Promise<void> {
  // Read the immutable build entry point once at startup, not on every fallback request.
  const indexHtml = await readFile(path.join(distDir, 'index.html'), 'utf8');
  app.use(express.static(distDir));
  // Express 5 requires a named wildcard; braces include the root path as well.
  app.get('/{*splat}', (_req, res) => {
    res.status(200).type('html').send(indexHtml);
  });
}
