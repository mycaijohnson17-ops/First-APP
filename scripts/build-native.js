const fs = require('fs');
const path = require('path');

const root = path.resolve(__dirname, '..');
const dist = path.join(root, 'dist');
const staticDir = path.join(root, 'static');

fs.rmSync(dist, { recursive: true, force: true });
fs.mkdirSync(dist, { recursive: true });

if (fs.existsSync(staticDir)) {
  fs.cpSync(staticDir, path.join(dist, 'static'), { recursive: true });
}

const serverUrl = (process.env.CAPACITOR_SERVER_URL || '').trim();
const launchUrl = serverUrl || 'https://campus-circle.onrender.com';

fs.writeFileSync(
  path.join(dist, 'index.html'),
  `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="theme-color" content="#2563eb">
    <title>Campus Circle</title>
    <style>
      body { margin: 0; display: grid; place-items: center; min-height: 100vh;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        background: #fff; color: #172033; }
      main { text-align: center; padding: 24px; }
      a { color: #2563eb; }
    </style>
  </head>
  <body>
    <main><h1>Campus Circle</h1><p>Opening your campus app...</p>
      <p><a id="open" href="${launchUrl}">Open Campus Circle</a></p>
    </main>
    <script>
      location.replace(document.getElementById('open').href);
    </script>
  </body>
</html>
`
);

fs.copyFileSync(
  path.join(root, 'static', 'manifest.webmanifest'),
  path.join(dist, 'manifest.webmanifest')
);

console.log(`Built native web shell in ${dist}`);
