import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const MACH_O_MAGICS = [
  Buffer.from([0xfe, 0xed, 0xfa, 0xce]),
  Buffer.from([0xce, 0xfa, 0xed, 0xfe]),
  Buffer.from([0xfe, 0xed, 0xfa, 0xcf]),
  Buffer.from([0xcf, 0xfa, 0xed, 0xfe]),
  Buffer.from([0xca, 0xfe, 0xba, 0xbe]),
  Buffer.from([0xbe, 0xba, 0xfe, 0xca]),
];

function isMachO(filePath) {
  let fd;
  try {
    const stat = fs.lstatSync(filePath);
    if (stat.isSymbolicLink() || !stat.isFile() || stat.size < 4) {
      return false;
    }
    fd = fs.openSync(filePath, "r");
    const buf = Buffer.alloc(4);
    fs.readSync(fd, buf, 0, 4, 0);
    return MACH_O_MAGICS.some((m) => m.equals(buf));
  } catch {
    return false;
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {}
    }
  }
}

function collectMachOFiles(rootDir) {
  const libs = [];
  const bins = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isSymbolicLink()) continue;
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile() && isMachO(full)) {
        if (entry.name.endsWith(".dylib") || entry.name.endsWith(".so") || entry.name.includes(".dylib.")) {
          libs.push(full);
        } else {
          bins.push(full);
        }
      }
    }
  };
  walk(rootDir);
  // Bottom-up: sign deepest shared libraries first, then executables.
  const depthSort = (a, b) => b.split(path.sep).length - a.split(path.sep).length || a.localeCompare(b);
  libs.sort(depthSort);
  bins.sort(depthSort);
  return { libs, bins };
}

/**
 * electron-builder afterPack hook: signs every nested Mach-O binary and shared
 * library inside Contents/Resources/runtime-bundle bottom-up when a Developer ID
 * signing identity is configured. Skips cleanly for unsigned local builds.
 */
export default async function signStandaloneRuntime(context) {
  if (context.electronPlatformName !== "darwin") {
    return;
  }

  const identity =
    context.packager?.config?.mac?.identity ||
    process.env.LOOPER_MAC_SIGN_IDENTITY?.trim() ||
    process.env.CSC_NAME?.trim() ||
    "";
  if (!identity) {
    console.log("Skipping standalone runtime signing: unsigned local build");
    return;
  }

  const appName = context.packager.appInfo.productFilename;
  const appPath = path.join(context.appOutDir, `${appName}.app`);

  // Re-sign bundled Looper Computer Use.app with the configured Developer ID identity.
  const computerUseApp = path.join(appPath, "Contents", "Resources", "Looper Computer Use.app");
  if (fs.existsSync(computerUseApp)) {
    console.log("Signing bundled Looper Computer Use.app with Developer ID identity...");
    execFileSync(
      "/usr/bin/codesign",
      [
        "--force",
        "--deep",
        "--options",
        "runtime",
        "--timestamp",
        "--sign",
        identity,
        "--identifier",
        "com.looper.desktop",
        computerUseApp,
      ],
      { stdio: "inherit" },
    );
  }

  const runtimeDir = path.join(appPath, "Contents", "Resources", "runtime-bundle");
  if (!fs.existsSync(runtimeDir)) {
    return;
  }

  const entitlementsPath = path.resolve(
    context.packager.projectDir,
    "build",
    "entitlements.runtime.plist",
  );
  const { libs, bins } = collectMachOFiles(runtimeDir);
  console.log(
    `Signing ${libs.length} shared libraries and ${bins.length} executables in standalone runtime-bundle...`,
  );

  const signFile = (filePath, withEntitlements) => {
    const args = ["--force", "--options", "runtime", "--timestamp", "--sign", identity];
    if (withEntitlements && fs.existsSync(entitlementsPath)) {
      args.push("--entitlements", entitlementsPath);
    }
    args.push(filePath);
    execFileSync("/usr/bin/codesign", args, { stdio: "inherit" });
  };

  for (const lib of libs) {
    signFile(lib, false);
  }
  for (const bin of bins) {
    signFile(bin, true);
  }
}
