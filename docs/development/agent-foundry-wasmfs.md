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
python -m pip install playwright
playwright install chromium firefox webkit
pytest src/tests/test_wasmfs_opfs.py
```

Serve the compiled files from the same secure origin as the dedicated worker,
such as localhost, with
`Cross-Origin-Opener-Policy: same-origin` and
`Cross-Origin-Embedder-Policy: require-corp`. Inside a dedicated browser
worker, call `loadPyodide()` and then `await pyodide.mountOPFS("/opfs")` before using
ordinary Python file APIs under that path. With a core-only build, pass
`lockFileContents: { packages: {}, info: { abi_version: "2026_99" } }` to skip loading a package index.

The mount exposes the origin's complete OPFS to that Pyodide instance. Use
a dedicated origin when testing untrusted scripts. Changing Python's current
working directory establishes the default path for relative access.

Pyodide executes on the dedicated worker. WasmFS uses an Emscripten pthread
for the browser's synchronous access handles. Python thread creation retains
Pyodide's usual unsupported behavior because exhausting the browser's worker
pool can otherwise deadlock. When several workers write the same files,
coordinate their calls through the same Web Lock.

The patched backend publishes
same-origin mutations on the `emscripten-wasmfs-opfs` BroadcastChannel. An
event path is relative to the browser's OPFS root, so the JavaScript mount
name is absent from the event. Content updates publish after flush or close.

The upstream suite also needs the recipe-built core test packages. Build
those for the same compiler and pthread configuration as the interpreter.
The pinned Rust toolchain needs the `rust-src` component because its bundled
WebAssembly standard library is compiled for unshared memory.

```sh
rustup component add rust-src --toolchain 1.93.0
RUSTC_BOOTSTRAP=1 CARGO_UNSTABLE_BUILD_STD=std,panic_abort,panic_unwind \
  make PYODIDE_PACKAGES=tag:pytest,tag:pyodide.test,numpy
```

Serve the local build with `python tools/serve_wasmfs.py --directory dist`.
The standalone build uses the private development ABI tag `2026_99`.
Public Pyodide binary wheels import unshared Wasm memory and cannot link into
this pthreads build. Pure-Python wheels are independent of this memory ABI.
The view returned by `PyProxy.getBuffer()` uses shared Wasm memory. For
browser APIs such as `TextDecoder.decode()` that require an unshared buffer,
pass a copy of the view.
Memory snapshots are available in the original Pyodide build. The test configuration
starts the WasmFS runtime from scratch and serves it with cross-origin
isolation headers. The baseline uses the stock release and its own artifacts.

```sh
pytest --runtime node
pytest --runtime chrome
pytest --runtime firefox
PYODIDE_WASMFS_BROWSER=firefox pytest src/tests/test_wasmfs_opfs.py
PYODIDE_WASMFS_BROWSER=webkit pytest src/tests/test_wasmfs_opfs.py
```

The browser tests use a fresh persistent profile for each case. OPFS is
unavailable in WebKit's ephemeral Playwright profiles.

## Verification

The standalone build started in Node and in dedicated Chromium, Firefox and
WebKit workers with the Agent Foundry compiler. All 20 focused tests passed
in each browser. The suite covered native
byte reads, writes and truncation, events at flush and close, ZIP and SQLite
persistence, two workers sharing a browser lock, malformed paths, cross-mount
rename errors, sparse reads and truncation, JavaScript file replacement,
browser lock contention and recovery, a seeded file-operation workload, and
handle release after worker termination. It also checks that a rejected
Python thread start leaves OPFS usable. NumPy 2.4.6 and
the chained shared-library fixture were rebuilt and loaded with the private
ABI. Stock NumPy failed at the shared-memory import, as expected.

The broad upstream runs included the core suite and the staged test wheels.
The following runs preceded the Python thread fix and later browser-stream
changes.

| Runtime | Passed | Failed | Errors | Skipped | Run status |
| --- | ---: | ---: | ---: | ---: | --- |
| Node | 764 | 53 | 89 | 798 | First run completed. A later run lost its pytest workers and ended early. |
| Chromium | 846 | 39 | 7 | 812 | Completed |
| Firefox | 812 | 34 | 0 | 814 | Completed |

The stock 314.0.8 release and the WasmFS build both passed 21 Node stream
tests with one expected failure when run in a pseudo-terminal. The WasmFS
build passed 20 Chromium stream tests with two expected failures after making
the JavaScript stream buffers compatible with browser text encoders. The
compiler's OPFS suite passed 14 cases and skipped two unsupported
configurations.

The standalone variant currently lacks `mountNativeFS`, `useNodeSockFS`,
IDBFS, PROXYFS, WORKERFS, and interpreter snapshots. Full upstream parity
also depends on resolving remaining package-loader and harness failures and
rebuilding the complete Pyodide package catalog for shared memory.
