"""Native WasmFS integration against the published Pyodide wheel ABI."""

import hashlib
import json
import os
from pathlib import Path

import pytest
from pytest_pyodide import spawn_web_server

pytestmark = pytest.mark.skipif(
    not os.environ.get("PYODIDE_WASMFS"),
    reason="requires the standalone WasmFS build",
)

WORKER = """
import { loadPyodide } from "./pyodide.mjs";

let pyodide;
self.onmessage = async ({ data: { code, packages } }) => {
    try {
        if (!pyodide) {
            self.postMessage({ stage: "loading interpreter" });
            pyodide = await loadPyodide();
            self.postMessage({ stage: "mounting OPFS" });
            await pyodide.mountOPFS();
        }
        if (packages) {
            self.postMessage({ stage: "loading " + packages.join(", ") });
            await pyodide.loadPackage(packages);
        }
        self.postMessage({ stage: "running Python" });
        const result = await pyodide.runPythonAsync(code);
        self.postMessage({
            result,
            memory: Object.prototype.toString.call(pyodide._module.HEAPU8.buffer),
        });
    } catch (error) {
        self.postMessage({ error: String(error), stack: error.stack });
    }
};
"""


@pytest.fixture
def opfs_page(request, tmp_path):
    from playwright.sync_api import sync_playwright

    dist = Path(request.config.getoption("--dist-dir")).resolve()
    with spawn_web_server(dist) as (host, port, _), sync_playwright() as playwright:
        browser_type = getattr(
            playwright, os.environ.get("PYODIDE_WASMFS_BROWSER", "chromium")
        )
        with browser_type.launch_persistent_context(tmp_path / "browser") as context:
            page = context.new_page()
            page.route(
                "**/wasmfs-test-worker.mjs",
                lambda route: route.fulfill(
                    body=WORKER, content_type="text/javascript"
                ),
            )
            page.goto(f"http://{host}:{port}/")
            page.evaluate("""
                () => {
                    window.changes = [];
                    window.opfsChannel = new BroadcastChannel("emscripten-wasmfs-opfs");
                    opfsChannel.onmessage = ({data}) => changes.push(data);
                    window.createGuest = () =>
                        new Worker("./wasmfs-test-worker.mjs", { type: "module" });
                    window.guest = createGuest();
                    window.runPython = (message, worker = guest) => new Promise((resolve, reject) => {
                        let stage = "starting worker";
                        const timer = setTimeout(() =>
                            reject(new Error("Pyodide timed out while " + stage)), 30000);
                        worker.onmessage = ({data}) => {
                            if (data.stage) {
                                stage = data.stage;
                                return;
                            }
                            clearTimeout(timer);
                            resolve(data);
                        };
                        worker.onerror = ({message}) => {
                            clearTimeout(timer);
                            reject(new Error(message));
                        };
                        worker.postMessage(message);
                    });
                }
            """)
            yield page


def run_python(page, code, packages=None):
    reply = page.evaluate("runPython", {"code": code, "packages": packages})
    assert "error" not in reply, reply
    assert reply["memory"] == "[object ArrayBuffer]"
    return reply.get("result")


def verify_wheels(dist, names):
    lock = json.loads((dist / "pyodide-lock.json").read_text())
    assert lock["info"]["abi_version"] == "2026_0"
    assert lock["info"]["platform"] == "emscripten_5_0_3"
    for name in names:
        package = lock["packages"][name]
        wheel = dist / package["file_name"]
        with wheel.open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == package["sha256"]


@pytest.mark.parametrize("library", ["numpy", "scipy"])
def test_published_wheel_opfs_round_trip(opfs_page, request, library):
    packages = ["numpy"] if library == "numpy" else ["numpy", "scipy"]
    verify_wheels(Path(request.config.getoption("--dist-dir")), packages)
    code = """
import asyncio
import os
import numpy as np
from pathlib import Path

await asyncio.sleep(0)
array = np.array([2.0, 4.0, 8.0], dtype="<f8")
"""
    if library == "scipy":
        code += """
from scipy.linalg import solve
assert np.array_equal(solve(np.diag(array), array), np.ones(3))
"""
    code += """
os.chdir("/opfs")
assert Path.cwd() == Path("/opfs")
path = Path("array.npy")
np.save(path, array)
assert np.array_equal(np.load(path), array)
raw_path = Path("raw.bin")
array.tofile(raw_path)
assert np.array_equal(np.fromfile(raw_path, dtype=array.dtype), array)
"""
    run_python(opfs_page, code, packages)
    opfs_page.wait_for_function(
        """changes.some(event => event.type === "update"
            && event.path.join("/") === "array.npy")"""
    )
    assert opfs_page.evaluate("""
        async () => {
            const root = await navigator.storage.getDirectory();
            const file = await (await root.getFileHandle("array.npy")).getFile();
            const raw = await (await root.getFileHandle("raw.bin")).getFile();
            const bytes = new Uint8Array(await file.arrayBuffer());
            const view = new DataView(bytes.buffer);
            const rawView = new DataView(await raw.arrayBuffer());
            return [
                ...bytes.slice(0, 6),
                view.getFloat64(bytes.length - 24, true),
                view.getFloat64(bytes.length - 16, true),
                view.getFloat64(bytes.length - 8, true),
                rawView.getFloat64(0, true),
                rawView.getFloat64(8, true),
                rawView.getFloat64(16, true),
            ];
        }
    """) == [147, 78, 85, 77, 80, 89, 2, 4, 8, 2, 4, 8]


def test_flush_close_rename_and_delete(opfs_page):
    page = opfs_page
    run_python(
        page,
        """
import os
f = open("/opfs/live.txt", "wb", buffering=0)
f.write(b"first")
""",
    )
    page.wait_for_function("changes.length === 1")
    assert page.evaluate("changes") == [{"type": "add", "path": ["live.txt"]}]
    run_python(page, "os.fsync(f.fileno())")
    page.wait_for_function("changes.length === 2")
    run_python(page, 'f.write(b"second"); f.close()')
    page.wait_for_function("changes.length === 3")
    run_python(page, 'os.rename("/opfs/live.txt", "/opfs/renamed.txt")')
    assert (
        page.evaluate("""
        async () => {
            const root = await navigator.storage.getDirectory();
            return (await (await root.getFileHandle("renamed.txt")).getFile()).text();
        }
    """)
        == "firstsecond"
    )
    run_python(page, 'os.unlink("/opfs/renamed.txt")')
    page.wait_for_function("changes.length === 5")
    assert page.evaluate("changes") == [
        {"type": "add", "path": ["live.txt"]},
        {"type": "update", "path": ["live.txt"]},
        {"type": "update", "path": ["live.txt"]},
        {"type": "rename", "path": ["renamed.txt"], "oldPath": ["live.txt"]},
        {"type": "delete", "path": ["renamed.txt"]},
    ]


def test_invalid_opfs_operations_leave_existing_bytes_intact(opfs_page):
    page = opfs_page
    assert (
        run_python(
            page,
            """
import errno
from pathlib import Path

path = Path("/opfs/entry.txt")
path.write_text("kept")
for operation, expected in [
    (lambda: path.open("xb"), errno.EEXIST),
    (lambda: (path / "child").open("wb"), errno.ENOTDIR),
    (lambda: path.with_name("missing").read_text(), errno.ENOENT),
]:
    try:
        operation()
    except OSError as error:
        assert error.errno == expected, error
    else:
        raise AssertionError("unexpected success")
path.read_text()
""",
        )
        == "kept"
    )


def test_stdlib_zip_and_sqlite_persist(opfs_page):
    page = opfs_page
    run_python(
        page,
        """
import sqlite3
from contextlib import closing
from zipfile import ZIP_DEFLATED, ZipFile

with ZipFile("/opfs/archive.zip", "w", ZIP_DEFLATED) as archive:
    archive.writestr("nested/雪.txt", "stored in OPFS")
with ZipFile("/opfs/archive.zip") as archive:
    assert archive.read("nested/雪.txt") == b"stored in OPFS"

with closing(sqlite3.connect("/opfs/data.sqlite")) as db:
    db.execute("create table entries (name text)")
    db.execute("insert into entries values ('persisted')")
    db.commit()
    db.execute("insert into entries values ('discarded')")
    db.rollback()
with closing(sqlite3.connect("/opfs/data.sqlite")) as db:
    assert db.execute("select name from entries").fetchall() == [("persisted",)]
""",
    )
    assert page.evaluate("""
        async () => {
            const root = await navigator.storage.getDirectory();
            const file = async name => (await root.getFileHandle(name)).getFile();
            const zip = await file("archive.zip");
            const database = await file("data.sqlite");
            return [
                Array.from(new Uint8Array(await zip.slice(0, 4).arrayBuffer())),
                await database.slice(0, 16).text(),
            ];
        }
    """) == [[80, 75, 3, 4], "SQLite format 3\0"]


def test_coordinated_writers_and_worker_restart(opfs_page):
    page = opfs_page
    run_python(page, 'open("/opfs/shared.txt", "w").close()')
    result = page.evaluate("""
        async () => {
            const second = createGuest();
            const append = (worker, text) => navigator.locks.request("workspace", async () => {
                const code = `with open("/opfs/shared.txt", "a") as file:
                    file.write(${JSON.stringify(text)})`;
                const result = await runPython({code}, worker);
                if (result.error) throw new Error(result.error);
            });
            try {
                await Promise.all([append(guest, "first"), append(second, "second")]);
            } finally {
                guest.terminate();
                second.terminate();
            }
            window.guest = createGuest();
            return runPython({code: 'open("/opfs/shared.txt").read()'});
        }
    """)
    assert "error" not in result, result
    assert result["result"] in {"firstsecond", "secondfirst"}
