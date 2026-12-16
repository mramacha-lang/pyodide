"""Browser integration tests for the standalone pthreads WasmFS build."""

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
let py;
self.onmessage = async ({ data }) => {
    try {
        py ??= await loadPyodide({ lockFileContents: { packages: {}, info: { abi_version: "2026_99" } } });
        if (data.path !== undefined) {
            await py.mountOPFS(data.path);
        }
        if (data.packages) {
            await py.loadPackage(data.packages);
        }
        if (data.writeFile) {
            py.FS.writeFile(...data.writeFile);
        }
        let value;
        if (data.code !== undefined) {
            value = py.runPython(data.code);
            if (typeof value?.toJs === "function") {
                const proxy = value;
                value = proxy.toJs();
                proxy.destroy();
            }
        }
        self.postMessage({ value });
    } catch (error) {
        self.postMessage({ error: String(error) });
    }
};
"""

PAGE_INIT = """
() => {
    window.events = [];
    const channel = new BroadcastChannel("emscripten-wasmfs-opfs");
    channel.onmessage = ({ data }) => events.push(data);
    window.startWorker = () => {
        const worker = new Worker("./test-wasmfs-worker.mjs", { type: "module" });
        return {
            stop: () => worker.terminate(),
            run: (message) => new Promise((resolve, reject) => {
                const timer = setTimeout(() => reject(Error("Pyodide timed out")), 30000);
                worker.onmessage = ({ data }) => {
                    clearTimeout(timer);
                    resolve(data);
                };
                worker.onerror = ({ message }) => {
                    clearTimeout(timer);
                    reject(Error(message));
                };
                worker.postMessage(message);
            }),
        };
    };
    window.guest = startWorker();
}
"""


@pytest.fixture
def wasmfs_page(request, tmp_path):
    from playwright.sync_api import sync_playwright

    dist = Path(request.config.getoption("--dist-dir")).resolve()
    headers = {
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Embedder-Policy": "require-corp",
    }
    with spawn_web_server(dist, extra_headers=headers) as (host, port, _):
        with sync_playwright() as playwright:
            browser_type = getattr(
                playwright, os.environ.get("PYODIDE_WASMFS_BROWSER", "chromium")
            )
            # WebKit's ephemeral contexts reject OPFS access.
            with browser_type.launch_persistent_context(
                tmp_path / "browser-profile",
                executable_path=os.environ.get("CHROMIUM_EXECUTABLE"),
            ) as context:
                page = context.new_page()

                def worker_source(route):
                    route.fulfill(
                        body=WORKER,
                        content_type="text/javascript",
                        headers=headers,
                    )

                page.route("**/test-wasmfs-worker.mjs", worker_source)
                page.goto(f"http://{host}:{port}/")
                assert page.evaluate("crossOriginIsolated")
                page.evaluate(PAGE_INIT)
                yield page


def run_python(page, code, **args):
    result = page.evaluate("message => guest.run(message)", {"code": code, **args})
    assert "error" not in result, result.get("error")
    return result.get("value")


def wait_for_event(page, kind, name):
    page.wait_for_function(
        "([kind, name]) => events.some(e => e.type === kind && e.path.at(-1) === name)",
        arg=[kind, name],
    )


def test_native_opfs_python_io_and_changes(wasmfs_page):
    page = wasmfs_page
    page.evaluate(
        """async () => {
            const root = await navigator.storage.getDirectory();
            const workspace = await root.getDirectoryHandle("workspace", { create: true });
            const initial = await workspace.getFileHandle("initial.txt", { create: true });
            const writable = await initial.createWritable();
            await writable.write("from the browser");
            await writable.close();
        }"""
    )
    assert (
        run_python(
            page,
            """
from pathlib import Path
root = Path("/opfs/workspace")
(root / "initial.txt").read_text()
""",
            path="/opfs",
        )
        == "from the browser"
    )
    run_python(
        page,
        """
import os
f = (root / "out.bin").open("w+b", buffering=0)
f.write(b"abcd")
f.seek(1)
f.write(b"XY")
""",
    )
    wait_for_event(page, "add", "out.bin")
    assert not page.evaluate(
        "events.some(e => e.type === 'update' && e.path.at(-1) === 'out.bin')"
    )
    run_python(page, "os.fsync(f.fileno())")
    wait_for_event(page, "update", "out.bin")
    assert (
        page.evaluate(
            """async () => {
            const folder = await (await navigator.storage.getDirectory()).getDirectoryHandle("workspace");
            return await (await (await folder.getFileHandle("out.bin")).getFile()).text();
        }"""
        )
        == "aXYd"
    )
    run_python(
        page,
        """
f.truncate(2)
f.close()
(root / "out.bin").rename(root / "renamed.bin")
assert (root / "renamed.bin").read_bytes() == b"aX"
(root / "renamed.bin").unlink()
""",
    )
    wait_for_event(page, "rename", "renamed.bin")
    wait_for_event(page, "delete", "renamed.bin")
    assert page.evaluate("events.find(e => e.type === 'rename').oldPath") == [
        "workspace",
        "out.bin",
    ]


def test_zip_persists_across_workers(wasmfs_page):
    page = wasmfs_page
    run_python(
        page,
        """
from zipfile import ZipFile, ZIP_DEFLATED
with ZipFile("/opfs/workspace.zip", "w", ZIP_DEFLATED) as archive:
    archive.writestr("nested/✓.txt", "hello from Python")
""",
        path="/opfs",
    )
    wait_for_event(page, "update", "workspace.zip")
    page.evaluate("guest.stop(); window.guest = startWorker()")
    assert (
        run_python(
            page,
            """
from zipfile import ZipFile
with ZipFile("/opfs/workspace.zip") as archive:
    assert archive.testzip() is None
    result = archive.read("nested/✓.txt").decode()
result
""",
            path="/opfs",
        )
        == "hello from Python"
    )


@pytest.mark.parametrize(
    "path", ["relative", "/", "/../opfs", "/a/./b", "/a//b", "/opfs\0"]
)
def test_rejects_invalid_mount_path(wasmfs_page, path):
    result = wasmfs_page.evaluate("path => guest.run({ path })", path)
    assert "normalized absolute path" in result["error"]


def test_rejects_repeat_mount_and_unavailable_paths(wasmfs_page):
    page = wasmfs_page
    run_python(page, "None", path="/opfs")
    for path in ["/opfs", "/missing-parent/opfs"]:
        result = page.evaluate("path => guest.run({ path })", path)
        assert "error" in result
    assert run_python(page, "(__import__('os').listdir('/opfs'))") == []


def test_sqlite_commit_rollback_and_reopen(wasmfs_page):
    page = wasmfs_page
    run_python(
        page,
        """
import sqlite3
from contextlib import closing
with closing(sqlite3.connect("/opfs/test.sqlite")) as db:
    db.execute("create table data (value text)")
    db.execute("insert into data values (?)", ("committed",))
    db.commit()
    db.execute("insert into data values (?)", ("rolled back",))
    db.rollback()
""",
        path="/opfs",
    )
    wait_for_event(page, "update", "test.sqlite")
    page.evaluate("guest.stop(); window.guest = startWorker()")
    assert (
        run_python(
            page,
            """
import sqlite3
with sqlite3.connect("file:/opfs/test.sqlite?mode=ro", uri=True) as db:
    result = db.execute("select value from data").fetchone()[0]
    assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
db.close()
result
""",
            path="/opfs",
        )
        == "committed"
    )


def test_directory_entries_and_cross_mount_rename(wasmfs_page):
    assert (
        run_python(
            wasmfs_page,
            """
import errno
import os
from pathlib import Path
directory = Path("/opfs/directory")
directory.mkdir()
source = directory / "file.txt"
source.write_text("data")
assert [p.name for p in directory.iterdir()] == ["file.txt"]
try:
    os.rename(source, "/tmp/file.txt")
except OSError as exc:
    assert exc.errno == errno.EXDEV, exc
else:
    raise AssertionError("cross-filesystem rename unexpectedly succeeded")
assert source.read_text() == "data"
source.unlink()
directory.rmdir()
assert list(Path("/opfs").iterdir()) == []
""",
            path="/opfs",
        )
        is None
    )


def test_numpy_wheel_reads_and_writes_opfs(wasmfs_page, request):
    dist = Path(request.config.getoption("--dist-dir"))
    wheels = sorted(dist.glob("numpy-*.whl"))
    if not wheels:
        pytest.skip("build the NumPy wheel for the same WasmFS interpreter")
    page = wasmfs_page
    assert run_python(
        page,
        """
import numpy as np
original = np.arange(1024, dtype=np.int32).reshape(32, 32)
np.save("/opfs/array.npy", original)
result = np.load("/opfs/array.npy")
assert np.array_equal(original, result)
int(result.sum())
""",
        path="/opfs",
        packages=[f"./{wheels[0].name}"],
    ) == sum(range(1024))
    wait_for_event(page, "update", "array.npy")


def test_browser_edits_and_serialized_workers_share_the_same_bytes(wasmfs_page):
    page = wasmfs_page
    run_python(
        page,
        """
from pathlib import Path
path = Path("/opfs/shared.txt")
path.write_text("created by Python")
""",
        path="/opfs",
    )
    wait_for_event(page, "update", "shared.txt")
    page.evaluate(
        """async () => {
            const root = await navigator.storage.getDirectory();
            const handle = await root.getFileHandle("shared.txt");
            const writable = await handle.createWritable();
            await writable.write("updated by browser");
            await writable.close();
        }"""
    )
    assert run_python(page, "path.read_text()") == "updated by browser"
    result = page.evaluate(
        """async () => {
            const other = startWorker();
            try {
                const append = (worker, suffix, path) =>
                    navigator.locks.request("wasmfs-test-workspace", () =>
                        worker.run({
                            code: `with open("/opfs/shared.txt", "a") as f: f.write(${JSON.stringify(suffix)})`,
                            path,
                        })
                    );
                return await Promise.all([
                    append(guest, "!"),
                    append(other, "?", "/opfs"),
                ]);
            } finally {
                other.stop();
            }
        }"""
    )
    assert all("error" not in item for item in result), result
    assert run_python(page, "path.read_text()") == "updated by browser!?"


def test_terminating_worker_releases_open_file(wasmfs_page):
    page = wasmfs_page
    run_python(
        page,
        """
import os
open_file = open("/opfs/held.bin", "w+b", buffering=0)
open_file.write(b"flushed before termination")
os.fsync(open_file.fileno())
""",
        path="/opfs",
    )
    wait_for_event(page, "update", "held.bin")
    page.evaluate("guest.stop(); window.guest = startWorker()")
    assert (
        run_python(
            page,
            """
with open("/opfs/held.bin", "r+b") as reopened:
    text = reopened.read().decode()
    reopened.truncate(0)
text
""",
            path="/opfs",
        )
        == "flushed before termination"
    )


def test_failed_operations_leave_existing_data_intact(wasmfs_page):
    assert (
        run_python(
            wasmfs_page,
            """
import errno
import os
from pathlib import Path
base = Path("/opfs")
source = base / "source.txt"
source.write_bytes(b"unchanged")
for operation, expected in [
    (lambda: (base / "missing").read_bytes(), errno.ENOENT),
    (lambda: (source / "child").write_bytes(b"invalid"), errno.ENOTDIR),
    (lambda: os.open(source, os.O_CREAT | os.O_EXCL | os.O_WRONLY), errno.EEXIST),
    (lambda: os.unlink(base), errno.EISDIR),
]:
    try:
        operation()
    except OSError as exc:
        assert exc.errno == expected, (exc, expected)
    else:
        raise AssertionError("operation unexpectedly succeeded")
assert list(base.iterdir()) == [source]
source.read_bytes().decode()
""",
            path="/opfs",
        )
        == "unchanged"
    )


def test_recovers_after_browser_exclusive_handle_is_released(wasmfs_page):
    page = wasmfs_page
    page.evaluate(
        """async () => {
            const code = `
                let access;
                self.onmessage = async ({ data }) => {
                    try {
                        if (data === "open") {
                            const root = await navigator.storage.getDirectory();
                            const file = await root.getFileHandle("locked.bin", { create: true });
                            access = await file.createSyncAccessHandle();
                            access.write(new Uint8Array([17, 23]));
                            access.flush();
                        } else {
                            access.close();
                        }
                        self.postMessage(null);
                    } catch (error) {
                        self.postMessage(String(error));
                    }
                };
            `;
            const url = URL.createObjectURL(new Blob([code], { type: "text/javascript" }));
            const holder = new Worker(url);
            window.exclusiveHandle = command => new Promise((resolve, reject) => {
                holder.onmessage = ({ data }) => data ? reject(new Error(data)) : resolve();
                holder.onerror = reject;
                holder.postMessage(command);
            });
            try {
                await exclusiveHandle("open");
            } finally {
                URL.revokeObjectURL(url);
            }
        }"""
    )
    assert run_python(
        page,
        """
import errno
from pathlib import Path
path = Path("/opfs/locked.bin")
try:
    with path.open("r+b"):
        raise AssertionError("writable open unexpectedly succeeded")
except OSError as exc:
    assert exc.errno == errno.EACCES, exc
list(path.read_bytes())
""",
        path="/opfs",
    ) == [17, 23]
    assert page.evaluate("events.filter(e => e.path.at(-1) === 'locked.bin')") == []
    page.evaluate("exclusiveHandle('close')")
    assert run_python(
        page,
        """
with path.open("ab") as file:
    file.write(bytes([31]))
list(path.read_bytes())
""",
    ) == [17, 23, 31]
    wait_for_event(page, "update", "locked.bin")


def test_python_thread_start_does_not_block_opfs(wasmfs_page):
    assert (
        run_python(
            wasmfs_page,
            """
from pathlib import Path
from threading import Thread

try:
    Thread(target=lambda: None).start()
except RuntimeError as exc:
    assert "can't start new thread" in str(exc)
else:
    raise AssertionError("Python threads should remain unavailable")

path = Path("/opfs/still-usable.txt")
path.write_text("ok")
path.read_text()
""",
            path="/opfs",
        )
        == "ok"
    )


def test_sparse_file_ranges_and_truncate(wasmfs_page):
    page = wasmfs_page
    assert (
        run_python(
            page,
            r"""
import os
offset = (8 << 20) + 17
with open("/opfs/sparse.bin", "w+b", buffering=0) as f:
    f.seek(offset)
    f.write(b"\x00\xff")
    assert f.seek(0, os.SEEK_END) == offset + 2
    f.seek(offset - 2)
    assert f.read(4) == b"\x00\x00\x00\xff"
    f.truncate(offset + 1)
    assert os.fstat(f.fileno()).st_size == offset + 1
offset + 1
""",
            path="/opfs",
        )
        == (8 << 20) + 18
    )
    wait_for_event(page, "update", "sparse.bin")
    assert page.evaluate(
        """async () => {
            const root = await navigator.storage.getDirectory();
            const file = await (await root.getFileHandle("sparse.bin")).getFile();
            return [file.size, ...new Uint8Array(await file.slice(-3).arrayBuffer())];
        }"""
    ) == [(8 << 20) + 18, 0, 0, 0]


def test_seeded_file_operations_match_the_browser_bytes(wasmfs_page):
    page = wasmfs_page
    python_digest = run_python(
        page,
        """
import hashlib
import random
from io import BytesIO

rng = random.Random(41)
expected = BytesIO()
with open("/opfs/состояние.bin", "w+b", buffering=0) as actual:
    for _ in range(128):
        offset = rng.randrange(32 * 1024)
        operation = rng.choice(("read", "write", "truncate"))
        if operation == "truncate":
            actual.truncate(offset)
            if offset > len(expected.getbuffer()):
                position = expected.tell()
                expected.seek(offset - 1)
                expected.write(b"\\x00")
                expected.seek(position)
            else:
                expected.truncate(offset)
        else:
            actual.seek(offset)
            expected.seek(offset)
            size = rng.randrange(1, 4096)
            if operation == "write":
                data = rng.randbytes(size)
                assert actual.write(data) == expected.write(data)
            else:
                assert actual.read(size) == expected.read(size)
    actual.seek(0)
    assert actual.read() == expected.getvalue()
hashlib.sha256(expected.getvalue()).hexdigest()
""",
        path="/opfs",
    )
    browser_digest = page.evaluate(
        """async () => {
            const root = await navigator.storage.getDirectory();
            const file = await (await root.getFileHandle("состояние.bin")).getFile();
            const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
            return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0"))
                .join("");
        }"""
    )
    assert browser_digest == python_digest


def test_javascript_filesystem_replacement_reaches_python(wasmfs_page):
    page = wasmfs_page
    query = "message => guest.run(message)"
    result = page.evaluate(
        query, {"path": "/opfs", "writeFile": ["/opfs/shared.txt", "0123456789"]}
    )
    assert "error" not in result, result.get("error")
    result = page.evaluate(query, {"writeFile": ["/opfs/shared.txt", "new"]})
    assert "error" not in result, result.get("error")
    wait_for_event(page, "update", "shared.txt")
    assert (
        run_python(
            page,
            '(__import__("pathlib").Path("/opfs/shared.txt").read_text())',
        )
        == "new"
    )
