import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const srcShell = path.join(root, "src", "shell");
const dstShell = path.join(root, "dist-cjs", "shell");

fs.mkdirSync(dstShell, { recursive: true });
for (const entry of fs.readdirSync(srcShell)) {
  if (entry.endsWith(".html") || entry.endsWith(".css") || entry.endsWith(".svg")) {
    fs.copyFileSync(path.join(srcShell, entry), path.join(dstShell, entry));
  }
}
