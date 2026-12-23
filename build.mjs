// Baut aus netz-monitor.html die installierbare Web-App im Ordner docs/.
// Aufruf: node build.mjs   (die Veröffentlichen-Skripte machen das automatisch)
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = dirname(fileURLToPath(import.meta.url));
let src = readFileSync(join(dir, 'netz-monitor.html'), 'utf8');

// Version = Bauzeit in deutscher Zeit, egal in welcher Zeitzone gebaut wird (JJJJ-MM-TT.hhmmss)
const version = new Date().toLocaleString('sv-SE', { timeZone: 'Europe/Berlin' }).replace(' ', '.').replaceAll(':', '');

const head = `
<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" href="icons/apple-touch-icon.png">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="CheckMySpeed">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="format-detection" content="telephone=no">`;

const body = `
<!-- PWA: Service Worker, Update-Hinweis, Versionsanzeige (eingefügt von build.mjs) -->
<div id="pwaUpdate" hidden style="position:fixed;left:50%;transform:translateX(-50%);top:calc(env(safe-area-inset-top,0px) + 8px);z-index:50;background:#4cc4dc;color:#000;font:600 15px/1.3 system-ui,-apple-system,sans-serif;padding:10px 16px;border-radius:999px;box-shadow:0 4px 18px rgba(0,0,0,.5);cursor:pointer;max-width:calc(100vw - 32px);text-align:center">Neue Version verfügbar – tippen zum Laden</div>
<script>
(() => {
  const current = document.querySelector('meta[name="app-version"]').content;
  const banner = document.getElementById('pwaUpdate');
  banner.addEventListener('click', () => location.reload());
  if (!('serviceWorker' in navigator) || !location.protocol.startsWith('http')) return;
  let reg = null;
  navigator.serviceWorker.register('sw.js').then((r) => { reg = r; }).catch((e) => console.warn('Service Worker:', e));
  async function check() {
    try {
      if (reg) reg.update().catch(() => {});
      const res = await fetch('version.json?r=' + Date.now(), { cache: 'no-store' });
      const { version } = await res.json();
      if (version && version !== current) banner.hidden = false;
    } catch { /* offline: später erneut */ }
  }
  setTimeout(check, 3000);
  setInterval(check, 30 * 60 * 1000);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') check(); });
})();
</script>
`;

// Version auch in die Quelle schreiben, damit Kopien ohne Web-App sie im Footer zeigen
if (!/<meta name="app-version" content="[^"]*">/.test(src)) throw new Error('netz-monitor.html: app-version fehlt');
src = src.replace(/<meta name="app-version" content="[^"]*">/, `<meta name="app-version" content="${version}">`);
writeFileSync(join(dir, 'netz-monitor.html'), src);

if (!src.includes('</head>') || !src.includes('</body>')) throw new Error('netz-monitor.html: <head> oder <body> fehlt');
let html = src
  .replace(/<meta name="theme-color"[^>]*>/, '<meta name="theme-color" content="#000000">')
  .replace('</head>', head + '\n</head>')
  .replace(/<\/body>(?![\s\S]*<\/body>)/, body + '</body>');

writeFileSync(join(dir, 'docs', 'index.html'), html);
writeFileSync(join(dir, 'docs', 'version.json'), JSON.stringify({ version }) + '\n');
writeFileSync(join(dir, 'docs', 'sw.js'), readFileSync(join(dir, 'sw-vorlage.js'), 'utf8').replace('__VERSION__', version));
console.log('Web-App gebaut, Version ' + version);
