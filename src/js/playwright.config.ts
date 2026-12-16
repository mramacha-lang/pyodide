import { defineConfig, devices } from "@playwright/test";
import path from "node:path";
const NODE = process.env.TEST_NODE;
const WASMFS = process.env.PYODIDE_WASMFS;
const baseURL = WASMFS ? "http://127.0.0.1:3000" : "http://localhost:3000";

const nodeConfig = {
  testDir: "test/integration",
  fullyParallel: true,
};

const browserConfig = {
  ...nodeConfig,
  webServer: {
    command: WASMFS
      ? "python3 ../tools/serve_wasmfs.py --port 3000"
      : "npx http-server -p 3000",
    url: baseURL,
    cwd: path.resolve(__dirname, "../../", "dist"),
  },
  use: {
    baseURL,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
};

export default defineConfig({
  ...(NODE ? nodeConfig : browserConfig),
});
