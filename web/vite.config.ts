import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { defineConfig, type Plugin } from "vite";

function sourceFingerprint(): Plugin {
  let outDir: string;
  return {
    name: "looper-source-fingerprint",
    apply: "build",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      const root = path.resolve(import.meta.dirname, "..");
      execFileSync(process.env.PYTHON ?? "python3", [
        path.join(root, "looper/components.py"), root, outDir,
      ]);
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), sourceFingerprint()],
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "./src"),
    },
  },
  base: "./",
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "react-vendor",
              test: /[\\/]node_modules[\\/](react|react-dom|scheduler)[\\/]/,
              priority: 30,
            },
            {
              name: "xterm-vendor",
              test: /[\\/]node_modules[\\/]@xterm[\\/]/,
              priority: 25,
            },
            {
              name: "xyflow-vendor",
              test: /[\\/]node_modules[\\/]@xyflow[\\/]/,
              priority: 25,
            },
            {
              name: "markdown-vendor",
              test: /[\\/]node_modules[\\/](react-markdown|remark-.*|rehype-.*|unified|mdast-.*|hast-.*|micromark.*|unist-.*|vfile.*|property-information)[\\/]/,
              priority: 20,
            },
            {
              name: "lucide-icons",
              test: /[\\/]node_modules[\\/]lucide-react[\\/]/,
              priority: 15,
            },
          ],
        },
      },
    },
  },
  server: {
    proxy: {
      "/api": "http://localhost:8767",
    },
  },
});
