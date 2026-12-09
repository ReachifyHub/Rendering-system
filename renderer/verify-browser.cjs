#!/usr/bin/env node
'use strict';

const { spawnSync } = require('node:child_process');
const path = require('node:path');
const { createRequire } = require('node:module');

const chromeMode = process.argv[2];
if (!['headless-shell', 'chrome-for-testing'].includes(chromeMode)) {
  throw new Error('Usage: verify-browser.cjs headless-shell|chrome-for-testing');
}

const browserRequire = createRequire(path.join(__dirname, 'browser', 'package.json'));
const { ensureBrowser } = browserRequire('@remotion/renderer');

(async () => {
  const browser = await ensureBrowser({
    chromeMode,
    logLevel: 'error',
    onBrowserDownload: () => {
      throw new Error(`Image verification found no preinstalled ${chromeMode}; refusing another download.`);
    },
  });
  if (!browser.path) {
    throw new Error(`Remotion returned no executable path for ${chromeMode}.`);
  }

  const result = spawnSync(browser.path, [
    '--headless',
    '--no-sandbox',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--dump-dom',
    'about:blank',
  ], { encoding: 'utf8', timeout: 30_000 });
  if (result.error || result.status !== 0 || !String(result.stdout || '').toLowerCase().includes('<html')) {
    const diagnostic = result.error ? result.error.message :
      `exit=${result.status}, signal=${result.signal || 'none'}, stderr=${String(result.stderr || '').slice(-1500)}`;
    throw new Error(`Preinstalled ${chromeMode} failed its headless launch check: ${diagnostic}`);
  }
  process.stdout.write(`Verified Remotion ${chromeMode} at ${browser.path} launches headlessly.\n`);
})().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exitCode = 1;
});
