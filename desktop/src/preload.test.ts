import { describe, expect, it, vi } from "vitest";

const invoke = vi.fn();
const exposeInMainWorld = vi.fn();

vi.mock("electron", () => ({
  contextBridge: { exposeInMainWorld },
  ipcRenderer: { invoke },
}));

type StlStudioBridge = {
  openLogsFolder: () => Promise<string>;
  setPersistentDiagnosticsEnabled: (enabled: boolean) => Promise<void>;
};

// Vitest clears mock call history before every test (clearMocks defaults to
// true since vitest 5), so a test cannot rely on a call recorded by an earlier
// one. Re-run the preload script fresh for each test and return what it exposed.
// The explicit mockClear keeps this helper correct even if clearMocks is turned off.
async function loadBridge(): Promise<{ key: string; api: StlStudioBridge }> {
  exposeInMainWorld.mockClear();
  vi.resetModules();
  await import("./preload");
  expect(exposeInMainWorld).toHaveBeenCalledTimes(1);
  const [key, api] = exposeInMainWorld.mock.calls[0] as [string, StlStudioBridge];
  return { key, api };
}

describe("preload", () => {
  it("exposes stlStudio on the main world with the diagnostics bridge", async () => {
    const { key, api } = await loadBridge();

    expect(key).toBe("stlStudio");
    expect(api).toEqual(
      expect.objectContaining({
        openLogsFolder: expect.any(Function),
        setPersistentDiagnosticsEnabled: expect.any(Function),
      }),
    );
  });

  it("openLogsFolder invokes diagnostics:open-logs", async () => {
    const { api } = await loadBridge();

    invoke.mockResolvedValueOnce("/logs");
    await expect(api.openLogsFolder()).resolves.toBe("/logs");
    expect(invoke).toHaveBeenCalledWith("diagnostics:open-logs");
  });

  it("setPersistentDiagnosticsEnabled invokes diagnostics:set-enabled with the flag", async () => {
    const { api } = await loadBridge();

    invoke.mockResolvedValueOnce(undefined);
    await api.setPersistentDiagnosticsEnabled(true);
    expect(invoke).toHaveBeenCalledWith("diagnostics:set-enabled", true);
  });
});
