import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./index.css";
import App from "./App";
import { installSessionGuard } from "@/lib/session";

installSessionGuard();

const PRELOAD_RELOAD_KEY = "looper:preload-reload-at";
const PRELOAD_RELOAD_COOLDOWN_MS = 15_000;

window.addEventListener("vite:preloadError", (event) => {
  try {
    const now = Date.now();
    const last = Number(window.sessionStorage.getItem(PRELOAD_RELOAD_KEY) ?? "0");
    if (Number.isFinite(last) && now - last < PRELOAD_RELOAD_COOLDOWN_MS) {
      return;
    }
    window.sessionStorage.setItem(PRELOAD_RELOAD_KEY, String(now));
  } catch {
    // Storage unavailable; fall back to RouteErrorBoundary instead of risking a reload loop.
    return;
  }
  event.preventDefault();
  window.location.reload();
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
