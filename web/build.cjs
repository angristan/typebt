'use strict';
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const read = name => fs.readFileSync(path.join(__dirname, name), 'utf8').replace(/\r\n/g, '\n');
const styles = ['desktop.css', 'adaptive.css'].map(read).join('\n');
const code = ['icons.js', 'model.js', 'components.js', 'history.js', 'actions.js', 'location.js', 'api.js'].map(read).join('\n');
const bootstrap = read('bootstrap.js');
const hashes = [bootstrap, code].map(text =>
  `'sha256-${crypto.createHash('sha256').update(text).digest('base64')}'`).join(' ');
const ribbon = encodeURIComponent(read('ribbon.svg'));
const result = read('frame.html')
  .replaceAll('ICON', () => ribbon)
  .replace('HASHES', () => hashes)
  .replace('BOOTSTRAP', () => bootstrap)
  .replace('STYLE', () => styles)
  .replace('CODE', () => code);
const out = path.resolve(__dirname, '..', 'build');
fs.mkdirSync(out, { recursive: true });
fs.writeFileSync(path.join(out, 'index.html'), result);
