import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

/**
 * Resolve Apple notarization auth arguments from environment variables.
 * Supports either App Store Connect API Key or Apple ID + app-specific password.
 */
function resolveNotaryAuthArgs(env = process.env) {
  const apiKey = env.APPLE_API_KEY?.trim();
  const apiKeyId = env.APPLE_API_KEY_ID?.trim();
  const apiIssuer = env.APPLE_API_ISSUER?.trim();
  if (apiKey && apiKeyId && apiIssuer) {
    return ["--key", apiKey, "--key-id", apiKeyId, "--issuer", apiIssuer];
  }

  const appleId = env.APPLE_ID?.trim();
  const password = env.APPLE_APP_SPECIFIC_PASSWORD?.trim();
  const teamId = env.APPLE_TEAM_ID?.trim();
  if (appleId && password && teamId) {
    return ["--apple-id", appleId, "--password", password, "--team-id", teamId];
  }

  return null;
}

/**
 * electron-builder afterSign hook for macOS notarization and stapling.
 * Skips cleanly with exit 0 when unsigned or when Apple credentials are absent.
 */
export default async function notarize(context) {
  if (context.electronPlatformName !== "darwin") {
    return;
  }

  const configuredIdentity = context.packager?.config?.mac?.identity;
  const hasSignIdentity =
    configuredIdentity !== null &&
    (Boolean(configuredIdentity) ||
      Boolean(process.env.LOOPER_MAC_SIGN_IDENTITY?.trim()) ||
      Boolean(process.env.CSC_NAME?.trim()) ||
      Boolean(process.env.CSC_LINK?.trim()));

  const authArgs = resolveNotaryAuthArgs(process.env);
  if (!authArgs || !hasSignIdentity) {
    console.log("Skipping notarization: Apple Developer credentials not configured");
    return;
  }

  const appName = context.packager.appInfo.productFilename;
  const appPath = path.join(context.appOutDir, `${appName}.app`);
  if (!fs.existsSync(appPath)) {
    throw new Error(`Expected macOS app bundle at ${appPath}`);
  }

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-notarize-"));
  const zipPath = path.join(tmpDir, `${appName}.zip`);

  try {
    console.log(`Verifying deep code signature of ${appName}.app before notarization...`);
    execFileSync("/usr/bin/codesign", ["--verify", "--deep", "--strict", "--verbose=2", appPath], {
      stdio: "inherit",
    });

    console.log(`Packaging ${appName}.app for Apple notarization...`);
    execFileSync("/usr/bin/ditto", ["-c", "-k", "--keepParent", appPath, zipPath], {
      stdio: "inherit",
    });

    console.log(`Submitting ${appName}.app to Apple notarytool (--wait)...`);
    execFileSync("xcrun", ["notarytool", "submit", zipPath, ...authArgs, "--wait"], {
      stdio: "inherit",
    });

    console.log(`Stapling notarization ticket to ${appName}.app...`);
    execFileSync("xcrun", ["stapler", "staple", appPath], {
      stdio: "inherit",
    });
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}
