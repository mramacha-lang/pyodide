# Standalone WasmFS OPFS with the published Pyodide ABI

The opt-in build starts from Pyodide 314.0.8. It uses Pyodide's pinned
Emscripten 5.0.3, unshared WebAssembly memory and published wheel ABI
`2026_0`. The Emscripten patch in `emsdk/patches/` backports the Agent
Foundry native OPFS mutation notifications. The non-threaded WasmFS backend
uses JavaScript Promise Integration (JSPI) for asynchronous OPFS operations.

Follow [Building from source](building-from-sources.md) for development
dependencies. Build the interpreter and copy the official release packages
and lockfile to its distribution directory. `stock_dist` is the directory
extracted from the official `pyodide-314.0.8.tar.bz2` release.

```sh
git submodule update --init
export PYODIDE_WASMFS=1
make all-but-packages
stock_dist=/absolute/path/to/extracted/release
find "$stock_dist" -maxdepth 1 -type f \
  \( -name '*.whl' -o -name '*.metadata' -o -name '*.zip' \) \
  ! -name python_stdlib.zip -exec cp {} dist/ \;
cp "$stock_dist/pyodide-lock.json" dist/
python -m pip install playwright
playwright install chromium
pytest src/tests/test_wasmfs_opfs.py
```

Use a dedicated browser worker and call `await pyodide.mountOPFS()` to mount
the origin's storage at `/opfs`. Execute Python file operations through
`await pyodide.runPythonAsync(code)` or a promising PyProxy call so JSPI
can suspend while the browser completes a filesystem operation.
Operations touching the same workspace from different workers should use
the same browser Web Lock. The backend publishes native mutation events on
the `emscripten-wasmfs-opfs` BroadcastChannel, with paths relative to the
origin's OPFS root.

## Verification

The Emscripten 5.0.3 backport passed the compiler's Chromium, Firefox, and
WebKit browser test for native events, persisted bytes, and injected failures.
The backport copies the exact byte view before writing because WebKit
otherwise passed the backing buffer to the OPFS writable stream.

The rebuilt interpreter loaded unchanged NumPy 2.4.6 and SciPy 1.18.0 wheels
from the official release in Node. All six focused tests passed in Chromium,
Firefox, and WebKit through `runPythonAsync()`. The tests verify both wheel
hashes against the release lock, observe unshared interpreter memory, check
the native update event, and read the saved NumPy array bytes back through
the browser. The wheel tests also use NumPy's native `tofile` and
`fromfile` methods on the mount. All 357 staged release package artifacts
matched the SHA-256 values in the official lock. Other cases cover flush,
close, rename, deletion, failure recovery, ZIP compression, SQLite
transactions, and two coordinated writers.

The stock and WasmFS builds had identical outcomes across all 346 Chromium
package-import cases, with 340 passes and six expected exclusions. The two
Node package imports that failed in the broad run both passed on retest.

| Upstream run | Stock passes | Stock failures | Stock errors | WasmFS passes | WasmFS failures | WasmFS errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Chromium with matching test HTTP backlog | 1,146 | 15 | 14 | 1,133 | 34 | 13 |
| Initial Node comparison | 1,151 | 20 | 0 | 1,094 | 46 | 37 |

The corrected Chromium run had 21 failures where the stock case passed.
Twelve cases exercise memory snapshots, eight exercise legacy filesystem
mounts or internals, and one disables JSPI. The initial stock and WasmFS
browser runs both saw intermittent package fetch failures, which also
caused follow-on failures when the shared test interpreter lacked pytest
dependencies.

The initial Node errors were concentrated in the NodeSockFS tests. After
fixing WasmFS mount and terminal behavior, the focused Node filesystem and
stream run passed 23 cases with one expected failure. Eight targeted
command-line tests passed after correcting mount setup order and directory
names in `getcwd()`.

Set the same HTTP accept backlog in both checkouts before comparing package
tests. This only changes the local test server configuration in Python.

```sh
mkdir -p build/test-harness
cat > build/test-harness/sitecustomize.py <<'PY'
import socketserver

socketserver.TCPServer.request_queue_size = 64
PY
export PYTHONPATH="$PWD/build/test-harness${PYTHONPATH:+:$PYTHONPATH}"
PYTHONHASHSEED=0 pytest --runtime chrome -n 3 --dist loadscope \
  --timeout=45 --timeout-method=signal
```

The WasmFS build currently lacks the legacy
IDBFS, PROXYFS and WORKERFS mounts, `mountNativeFS`, NodeSockFS, and
memory snapshots.
