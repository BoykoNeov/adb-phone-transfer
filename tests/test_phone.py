"""Tests against a real phone, driving the real window. Skipped if none is connected.

Each test works in its own new folder under Download and removes it afterwards.
"""
import os
import shlex
import tempfile
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

import phone_transfer as pt

try:
    SERIAL = next((s for s, state, _ in pt.find_devices() if state == "device"), None)
except pt.AdbError:
    SERIAL = None


def shell(cmd):
    return pt.run(["-s", SERIAL, "shell", cmd])


@unittest.skipUnless(SERIAL, "no phone connected")
class Phone(unittest.TestCase):
    def setUp(self):
        self.remote = "/sdcard/Download/pt_test_" + uuid.uuid4().hex
        self.assertEqual(shell("mkdir " + self.remote).returncode, 0)
        self.addCleanup(shell, "rm -r " + self.remote)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = temp.name
        self.back = os.path.join(self.dir, "back")
        patcher = mock.patch.object(pt.messagebox, "showwarning")
        self.warned = patcher.start()
        self.addCleanup(patcher.stop)
        self.app = pt.App()
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        self.app.dest.set(self.back)
        self.wait(lambda: self.app.entries)
        self.app.go(self.remote)
        self.wait(lambda: self.app.path == self.remote)

    def wait(self, condition, seconds=60):
        end = time.time() + seconds
        while not condition():
            self.assertLess(time.time(), end, "timed out: " + self.app.status.get())
            self.app.update()
            time.sleep(0.01)

    def finish(self):
        """Wait for the transfer and the refresh after it; return the summary."""
        request = self.app.request
        self.wait(lambda: not self.app.copying)
        self.wait(lambda: self.app.request > request)
        self.wait(lambda: not self.app.status.get().startswith("Loading"))
        return self.app.note

    def send(self, *paths):
        self.app.send(list(paths))
        return self.finish()

    def fetch(self):
        self.app.tree.selection_set(self.app.tree.get_children())
        self.app.copy_to_pc()
        return self.finish()

    def make(self, name, data, mtime=1600000000):
        path = os.path.join(self.dir, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        os.utime(path, (mtime, mtime))
        return path

    def tree(self, root):
        found = {}
        for folder, _, files in os.walk(root):
            for f in files:
                path = os.path.join(folder, f)
                with open(path, "rb") as handle:
                    found[os.path.relpath(path, root)] = (handle.read(), int(os.stat(path).st_mtime) // 4)
        return found

    def phone_files(self):
        return shell("find %s -type f" % self.remote).stdout.splitlines()

    def test_round_trip(self):
        for name in ("a b.txt", "it's $HOME & `x`.txt", "под папка/снимка (x).txt", "-dash.txt",
                     "one/cover.jpg", "two/cover.jpg", "deep/er/file.bin"):
            self.make("src/It's a $test/" + name, os.urandom(3000))
        self.make("src/It's a $test/empty.bin", b"")
        source = os.path.join(self.dir, "src", "It's a $test")
        self.assertEqual(self.send(source), "Done: 8 copied to the phone")
        self.assertEqual(self.send(source), "Done: 0 copied to the phone, 8 already there")
        self.assertEqual(self.fetch(), "Done: 8 copied to this PC")
        self.assertEqual(self.fetch(), "Done: 0 copied to this PC, 8 already there")
        self.assertEqual(self.tree(os.path.join(self.dir, "src")), self.tree(self.back))
        self.assertFalse([f for f in self.phone_files() if ".part" in f])

    def test_never_overwrites(self):
        paths = [self.make("src/a.txt", b"old"), self.make("src/b.txt", b"same")]
        self.send(*paths)
        self.fetch()
        self.make("src/a.txt", b"new!")
        self.assertEqual(self.send(*paths), "Done: 1 copied to the phone, 1 already there")
        self.assertEqual(shell("cat %s/a.txt" % self.remote).stdout, "old")
        self.assertEqual(shell("cat '%s/a (1).txt'" % self.remote).stdout, "new!")
        with open(os.path.join(self.back, "a.txt"), "wb") as f:
            f.write(b"my edit")
        self.fetch()
        with open(os.path.join(self.back, "a.txt"), "rb") as f:
            self.assertEqual(f.read(), b"my edit")

    def test_name_clash_inside_a_batch(self):
        # a.txt becomes "a (1).txt", which is also the name of another file being sent.
        self.send(self.make("first/a.txt", b"1"))
        summary = self.send(self.make("src/a.txt", b"22"), self.make("src/a (1).txt", b"333"))
        self.assertEqual(summary, "Done: 2 copied to the phone")
        found = shell("cd %s && cat *" % self.remote).stdout
        self.assertEqual(sorted(found), sorted("122333"))

    def test_batch_falls_back_when_a_file_fails(self):
        paths = [self.make("src/f%d.txt" % i, b"x") for i in range(3)]
        real = pt.plan_uploads

        def plan(items):
            jobs, warnings = real(items)
            os.remove(paths[1])  # disappears between planning and copying
            return jobs, warnings

        with mock.patch.object(pt, "plan_uploads", plan):
            self.assertEqual(self.send(*paths), "Done: 2 copied to the phone, 1 problems")
        self.warned.assert_called_once()
        self.assertEqual(len(self.phone_files()), 2)

    def test_cancel_leaves_nothing_behind(self):
        path = self.make("big.bin", os.urandom(1 << 20) * 400)
        self.app.send([path])
        self.wait(lambda: self.app.bar["value"] > 0.02)
        self.app.cancel_transfer()
        self.assertEqual(self.finish(), "Cancelled: 0 copied to the phone")
        self.assertEqual(self.phone_files(), [])

    @unittest.skipUnless(os.environ.get("PHONE_DROP_TEST"),
                         "set PHONE_DROP_TEST=1; the phone may need replugging afterwards")
    def test_connection_drop_while_sending(self):
        # Files over SMALL_FILE go one by one, the rest in a batch; drop during each.
        data = os.urandom(1 << 20)
        paths = [self.make("src/s%d.bin" % i, data * 7) for i in range(9)]
        paths.append(self.make("src/large.bin", data * 300))
        for path, part in ((paths[:9], "small files"), (paths[9:], "large.bin")):
            self.app.send(path)
            self.wait(lambda: part in self.app.status.get() and self.app.bar["value"] > 0.02)
            pt.run(["-s", SERIAL, "reconnect"])
            self.wait(lambda: not self.app.copying, 120)
            self.assertEqual(self.app.note, "Done: %d copied to the phone" % len(path))
            self.app.update()
        self.assertEqual(sorted(f.rsplit("/", 1)[-1] for f in self.phone_files()),
                         sorted(os.path.basename(p) for p in paths))

    def test_speed_is_shown(self):
        path = self.make("big.bin", os.urandom(1 << 20) * 400)
        self.app.send([path])
        self.wait(lambda: "/s, " in self.app.status.get() and " left" in self.app.status.get())
        self.app.cancel_transfer()
        self.finish()

    def test_search(self):
        self.send(*[self.make("src/" + n, b"x") for n in ("Beach one.jpg", "beach two.jpg", "city.jpg")])
        self.app.search.set("BEACH")
        self.app.update()
        self.assertEqual(sorted(e.name for e in self.app.rows.values()), ["Beach one.jpg", "beach two.jpg"])
        self.assertEqual(self.app.status.get(), "2 of 3 items match the search.")
        self.assertEqual(self.fetch(), "Done: 2 copied to this PC")
        self.app.go("/sdcard/Download")
        self.wait(lambda: self.app.path == "/sdcard/Download")
        self.assertEqual(self.app.search.get(), "")

    @unittest.skipUnless(pt.TkinterDnD, "tkinterdnd2 is not installed")
    def test_drop(self):
        paths = [self.make("src/with space.txt", b"x"), self.make("src/br{ace.txt", b"y")]
        data = self.app.tk.call("list", *paths)
        self.assertEqual(self.app.on_drag(SimpleNamespace()), pt.COPY)
        self.assertEqual(self.app.on_drop(SimpleNamespace(data=data)), pt.COPY)
        self.wait(lambda: self.app.copying)
        self.assertEqual(self.app.on_drop(SimpleNamespace(data=data)), pt.REFUSE_DROP)
        self.assertEqual(self.finish(), "Done: 2 copied to the phone")


if __name__ == "__main__":
    unittest.main()
