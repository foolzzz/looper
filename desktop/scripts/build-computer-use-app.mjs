import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const desktopDir = path.resolve(__dirname, "..");
const repoRoot = path.resolve(desktopDir, "..");

const APP_NAME = "Looper Computer Use.app";
const EXECUTABLE_NAME = "Looper Computer Use";
const BUNDLE_ID = "com.looper.desktop";
const ICON_NAME = "AppIcon.icns";

const swiftSource = path.join(
  repoRoot,
  "looper",
  "agents",
  "browser",
  "desktop",
  "native",
  "macos_ax_helper.swift",
);
const iconCandidates = [
  path.join(desktopDir, "assets", "icon.icns"),
  path.join(repoRoot, "looper", "agents", "browser", "desktop", "native", ICON_NAME),
];

const buildDir = path.join(desktopDir, "build");
const appBundleDir = path.join(buildDir, APP_NAME);
const hashFile = path.join(buildDir, ".Looper Computer Use.sha256");

function readPackageVersion() {
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(desktopDir, "package.json"), "utf8"));
    if (typeof pkg.version === "string" && pkg.version.trim()) {
      return pkg.version.trim();
    }
  } catch {
    // Fall back to 1.0.
  }
  return "1.0";
}

function resolveIconSource() {
  for (const candidate of iconCandidates) {
    if (fs.existsSync(candidate) && !fs.lstatSync(candidate).isSymbolicLink()) {
      return candidate;
    }
  }
  return null;
}

function renderInfoPlist({ version, includeIcon }) {
  const iconEntry = includeIcon
    ? `\t<key>CFBundleIconFile</key>\n\t<string>${path.parse(ICON_NAME).name}</string>\n`
    : "";
  return `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>CFBundleDevelopmentRegion</key>
\t<string>en</string>
\t<key>CFBundleDisplayName</key>
\t<string>${EXECUTABLE_NAME}</string>
\t<key>CFBundleExecutable</key>
\t<string>${EXECUTABLE_NAME}</string>
${iconEntry}\t<key>CFBundleIdentifier</key>
\t<string>${BUNDLE_ID}</string>
\t<key>CFBundleInfoDictionaryVersion</key>
\t<string>6.0</string>
\t<key>CFBundleName</key>
\t<string>${EXECUTABLE_NAME}</string>
\t<key>CFBundlePackageType</key>
\t<string>APPL</string>
\t<key>CFBundleShortVersionString</key>
\t<string>${version}</string>
\t<key>CFBundleVersion</key>
\t<string>1</string>
\t<key>LSUIElement</key>
\t<true/>
</dict>
</plist>
`;
}

function computeDigest({ sourcePath, iconPath, plistXml, signIdentity }) {
  const h = crypto.createHash("sha256");
  h.update("swift:");
  h.update(fs.readFileSync(sourcePath));
  h.update("\nicon:");
  if (iconPath) {
    h.update(fs.readFileSync(iconPath));
  }
  h.update("\nplist:");
  h.update(plistXml);
  h.update(`\nidentity:${signIdentity}\n`);
  return h.digest("hex");
}

function main() {
  if (process.platform !== "darwin") {
    console.log("Skipping Looper Computer Use.app build on non-darwin platform");
    return;
  }

  if (!fs.existsSync(swiftSource)) {
    throw new Error(`Swift helper source not found: ${swiftSource}`);
  }
  if (!fs.existsSync("/usr/bin/swiftc")) {
    throw new Error("swiftc compiler not found at /usr/bin/swiftc");
  }

  const force = process.argv.includes("--force") || process.env.LOOPER_REBUILD_COMPUTER_USE === "1";
  const signIdentity =
    (
      process.env.LOOPER_MAC_SIGN_IDENTITY ||
      process.env.CSC_NAME ||
      process.env.LOOPER_DESKTOP_SIGN_IDENTITY ||
      "-"
    ).trim() || "-";

  const version = readPackageVersion();
  const iconSource = resolveIconSource();
  const plistXml = renderInfoPlist({ version, includeIcon: Boolean(iconSource) });
  const digest = computeDigest({
    sourcePath: swiftSource,
    iconPath: iconSource,
    plistXml,
    signIdentity,
  });

  const executablePath = path.join(appBundleDir, "Contents", "MacOS", EXECUTABLE_NAME);
  const infoPlistPath = path.join(appBundleDir, "Contents", "Info.plist");

  if (
    !force &&
    fs.existsSync(executablePath) &&
    fs.existsSync(infoPlistPath) &&
    fs.existsSync(hashFile) &&
    fs.readFileSync(hashFile, "utf8").trim() === digest
  ) {
    console.log(`Reusing up-to-date ${APP_NAME} at ${appBundleDir}`);
    return;
  }

  const contentsDir = path.join(appBundleDir, "Contents");
  const macosDir = path.join(contentsDir, "MacOS");
  const resourcesDir = path.join(contentsDir, "Resources");

  fs.mkdirSync(macosDir, { recursive: true, mode: 0o755 });
  fs.mkdirSync(resourcesDir, { recursive: true, mode: 0o755 });

  const tmpBinary = path.join(macosDir, `.${EXECUTABLE_NAME}.${process.pid}.tmp`);
  console.log(`Compiling ${APP_NAME} from ${path.relative(repoRoot, swiftSource)}...`);
  try {
    execFileSync(
      "/usr/bin/swiftc",
      [
        "-O",
        swiftSource,
        "-o",
        tmpBinary,
        "-framework",
        "Foundation",
        "-framework",
        "ApplicationServices",
        "-framework",
        "CoreGraphics",
        "-framework",
        "AppKit",
        "-framework",
        "ImageIO",
      ],
      { stdio: "inherit" },
    );
    fs.chmodSync(tmpBinary, 0o755);
    fs.renameSync(tmpBinary, executablePath);
  } catch (err) {
    if (fs.existsSync(tmpBinary)) {
      fs.unlinkSync(tmpBinary);
    }
    throw err;
  }

  if (iconSource) {
    const dstIcon = path.join(resourcesDir, ICON_NAME);
    fs.copyFileSync(iconSource, dstIcon);
    fs.chmodSync(dstIcon, 0o644);
  }

  fs.writeFileSync(infoPlistPath, plistXml, { encoding: "utf8", mode: 0o644 });

  if (fs.existsSync("/usr/bin/codesign")) {
    const signArgs = ["--force", "--deep"];
    if (signIdentity !== "-") {
      signArgs.push("--options", "runtime", "--timestamp");
    }
    signArgs.push("--sign", signIdentity, "--identifier", BUNDLE_ID, appBundleDir);
    console.log(`Signing ${APP_NAME} (identity=${signIdentity === "-" ? "adhoc" : signIdentity}, id=${BUNDLE_ID})...`);
    execFileSync("/usr/bin/codesign", signArgs, { stdio: "inherit" });
  }

  fs.writeFileSync(hashFile, `${digest}\n`, { encoding: "utf8", mode: 0o644 });
  console.log(`Built ${APP_NAME} at ${appBundleDir}`);
}

main();
