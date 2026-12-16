# Standalone Agent Foundry WasmFS build

This build uses Pyodide 314.0.8 and the Agent Foundry Emscripten
`4352fe7880f006af9049af6a1fa5076702c91fc5` revision (7.0.6-git).
Use a separate checkout for this build and for a stock Pyodide baseline.
Install the host tools from [Building from source](building-from-sources.md).
Initialize the `pyodide-build` submodule and use the build package version it
specifies when resolving the host Python requirements.

```sh
git submodule update --init
export PYODIDE_WASMFS=1
export PYODIDE_EMSCRIPTEN_ROOT=/path/to/agent-foundry/emscripten
export PYODIDE_EMSCRIPTEN_VERSION=7.0.6
export PATH="/path/to/agent-foundry/emsdk/upstream/bin:$PATH"
make all-but-packages
playwright install chromium
pytest src/tests/test_wasmfs_opfs.py
```

Serve the compiled files on a secure context such as localhost, with
`Cross-Origin-Opener-Policy: same-origin` and
`Cross-Origin-Embedder-Policy: require-corp`. Inside a dedicated browser
worker, call `loadPyodide()` and then `await pyodide.mountOPFS("/opfs")` before using
ordinary Python file APIs under that path. With a core-only build, pass
`lockFileContents: { packages: {}, info: { abi_version: "2026_99" } }` to skip loading a package index.

The mount exposes the origin's complete OPFS to that Pyodide instance. Use
a dedicated origin when testing untrusted scripts. Changing Python's current
working directory establishes the default path for relative access.

Pyodide executes on the dedicated worker. WasmFS uses an Emscripten pthread
for the browser's synchronous access handles. The patched backend publishes
same-origin mutations on the `emscripten-wasmfs-opfs` BroadcastChannel. An
event path is relative to the browser's OPFS root, so the JavaScript mount
name is absent from the event. Content updates publish after flush or close.

The upstream suite also needs the recipe-built core test packages. Build
those for the same compiler and pthread configuration as the interpreter.
The standalone build uses the private development ABI tag `2026_99`.
Public Pyodide binary wheels import unshared Wasm memory and cannot link into
this pthreads build. Pure-Python wheels are independent of this memory ABI.
Memory snapshots are available in the original Pyodide build. The test configuration
starts the WasmFS runtime from scratch and serves it with cross-origin
isolation headers. The baseline uses the stock release and its own artifacts.

```sh
pytest --runtime node,chrome,firefox
```

## Verification

The standalone build started in Node and in dedicated Firefox and Chromium
workers with the Agent Foundry compiler. The Chromium suite covered native
byte reads, writes and truncation, events at flush and close, ZIP and SQLite
persistence, two workers sharing a browser lock, malformed paths, cross-mount
rename errors, and handle release after worker termination. NumPy 2.4.6 and
the chained shared-library fixture were rebuilt and loaded with the private
ABI. Stock NumPy failed at the shared-memory import, as expected.

The full Pyodide compatibility matrix is still in progress. The standalone
variant currently lacks the legacy `mountNativeFS` and `useNodeSockFS` APIs,
IDBFS, PROXYFS, WORKERFS, and interpreter snapshots. These are outside the
native OPFS path and need separate compatibility work to pass the
corresponding upstream tests.
