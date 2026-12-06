'use strict';
// First code of a tool-less DSH process. Node runs this --require preload before
// the application entry and its packages. The only module loaded here is the
// builtin fs. The key is kept in memory for the credentials service and is not
// copied into the environment.
const fs = require('node:fs');
const fdName = 'LOOPER_DSH_KEY_FD';
const raw = process.env[fdName];
delete process.env[fdName];
const fd = Number(raw);
if (!Number.isInteger(fd) || fd < 3) {
  throw new Error('the provider key was not handed off');
}
let value = '';
try {
  value = fs.readFileSync(fd, 'utf8');
} finally {
  try { fs.closeSync(fd); } catch { /* already closed */ }
}
globalThis[Symbol.for('looper.dsh.providerKeyFd')] = fd;
if (typeof value !== 'string' || value.trim() === '') {
  throw new Error('the provider key was empty');
}
globalThis[Symbol.for('looper.dsh.providerKey')] = value.trim();
