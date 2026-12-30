import path from 'node:path';
import express from 'express';

export function registerProductionSpaRoutes(app: express.Express, distDir: string): void {
  app.use(express.static(distDir));
  // Express 5 requires a named wildcard; braces include the root path as well.
  app.get('/{*splat}', (_req, res) => {
    res.sendFile(path.join(distDir, 'index.html'));
  });
}
