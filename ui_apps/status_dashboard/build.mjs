import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import esbuild from 'esbuild';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../..');
const outFile = path.join(repoRoot, 'src', 'mcp4chatgpt', 'ui', 'status_dashboard.html');
const css = fs.readFileSync(path.join(here, 'src', 'styles.css'), 'utf8');

const bundled = await esbuild.build({
  entryPoints: [path.join(here, 'src', 'app.js')],
  bundle: true,
  format: 'iife',
  minify: true,
  target: 'es2022',
  write: false,
  platform: 'browser',
  logLevel: 'info',
});

const minifiedCss = await esbuild.transform(css, {
  loader: 'css',
  minify: true,
  target: 'es2022',
});

const js = bundled.outputFiles[0].text.replace(/<\/script/gi, '<\\/script');
const safeCss = minifiedCss.code.trim().replace(/<\/style/gi, '<\\/style');

const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>MCP4ChatGPT Status &amp; Tasks</title>
<style>${safeCss}</style>
</head>
<body>
<div id="app"></div>
<script>${js}</script>
</body>
</html>
`;

fs.mkdirSync(path.dirname(outFile), {recursive: true});
fs.writeFileSync(outFile, html, 'utf8');
process.stdout.write(`Built ${outFile} (${Buffer.byteLength(html, 'utf8')} bytes)\n`);
