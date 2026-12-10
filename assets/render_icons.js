// Renders the app's PNG icon set from the SVG sources in this folder.
//   node assets/render_icons.js
//   convert assets/favicon-16x16.png assets/favicon-32x32.png assets/favicon.ico
// Needs Playwright with Chromium (require('playwright')).
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');
const dir = __dirname;
const jobs = [
  ['logo-master.svg', 512, 'icon-512.png'], ['logo-master.svg', 192, 'icon-192.png'],
  ['logo-master.svg', 180, 'apple-touch-icon.png'], ['logo-master.svg', 96, 'logo-header.png'],
  ['logo-master.svg', 512, 'preview-512.png'],
  ['logo-maskable.svg', 512, 'icon-512-maskable.png'], ['logo-maskable.svg', 192, 'icon-192-maskable.png'],
  ['logo-small.svg', 32, 'favicon-32x32.png'], ['logo-small.svg', 16, 'favicon-16x16.png'],
];
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  for (const [src, px, out] of jobs) {
    const svg = fs.readFileSync(path.join(dir, src), 'utf8')
      .replace('width="512" height="512"', `width="${px}" height="${px}"`);
    await page.setViewportSize({ width: px, height: px });
    await page.setContent(`<html><body style="margin:0;background:transparent">${svg}</body></html>`);
    await page.locator('svg').screenshot({ path: path.join(dir, out), omitBackground: true });
  }
  await browser.close();
})();
