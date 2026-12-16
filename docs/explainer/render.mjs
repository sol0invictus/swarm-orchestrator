// Draw frames of explainer.html: node render.mjs <out dir> [fps] [first second] [last second] [only these seconds, comma separated]
// PAGE names another video's page; the default is the explainer.html beside this file.
import { chromium } from 'playwright';
import { fileURLToPath, pathToFileURL } from 'url';
import path from 'path';
import fs from 'fs';

const [, , out, fps = '30', from = '0', to = '', only = ''] = process.argv;
const page_url = pathToFileURL(path.resolve(process.env.PAGE || path.join(path.dirname(fileURLToPath(import.meta.url)), 'explainer.html'))).href;
fs.mkdirSync(out, { recursive: true });
const browser = await chromium.launch({ executablePath: process.env.CHROME || undefined });
const open = async () => {
  const p = await browser.newPage({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1 });
  p.on('pageerror', e => { console.error('page error:', e.message); process.exitCode = 1; });
  await p.goto(page_url);
  await p.waitForFunction(() => window.seek && [...document.images].every(i => i.complete));
  return p;
};
if (only) {
  const p = await open();
  for (const t of only.split(',')) {
    await p.evaluate(s => window.seek(s), +t);
    await p.screenshot({ path: path.join(out, `at-${String(t).padStart(5, '0')}.png`) });
  }
} else {
  const first = await open(), total = await first.evaluate(() => T.total);
  const a = Math.round(+from * fps), b = Math.ceil((to ? +to : total) * fps), workers = 6;
  let next = a;
  await Promise.all(Array.from({ length: workers }, async (_, w) => {
    const p = w ? await open() : first;
    for (let f; (f = next++) < b;) {
      await p.evaluate(s => window.seek(s), f / fps);
      await p.screenshot({ path: path.join(out, `f${String(f).padStart(6, '0')}.jpg`), type: 'jpeg', quality: 93 });
    }
  }));
  console.log(`${b - a} frames`);
}
await browser.close();
