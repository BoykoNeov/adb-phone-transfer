"""Tests against a real phone, driving the real window. Skipped if none is connected.

Each test works in its own new folders and removes them afterwards.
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


def open_bytes(path):
    with open(path, "rb") as f:
        return f.read()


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

    def delete(self, names, answer):
        """Select the named rows, press Delete and answer the question; return its text."""
        self.app.tree.selection_set([r for r, e in self.app.rows.items() if e.name in names])
        with mock.patch.object(pt.messagebox, "askyesno", return_value=answer) as ask:
            self.app.delete()
            self.wait(lambda: ask.called)
            if answer:
                self.finish()
            else:
                self.wait(lambda: not self.app.copying)
        self.assertEqual(ask.call_args[1]["default"], "no")
        return ask.call_args[0][1]

    def test_delete(self):
        odd = "it's $HOME & `x` [a].txt"
        shell("cd %s && mkdir -p dir/sub && echo 1 > dir/sub/.hidden && echo 2 > dir/b && echo 3 > keep.txt"
              " && echo 4 > %s" % (self.remote, shlex.quote(odd)))
        self.app.go(self.remote)
        self.wait(lambda: len(self.app.rows) == 3)
        before = sorted(self.phone_files())
        question = self.delete(["dir", odd], False)
        self.assertIn(odd, question)
        self.assertIn("Total: 3 files (6 B), 1 selected folders.", question)
        self.assertEqual(self.app.status.get(), "Nothing was deleted.")
        self.assertEqual(sorted(self.phone_files()), before)
        self.delete(["dir", odd], True)
        self.assertEqual(self.app.note, "Done: 2 of 2 items deleted from the phone")
        self.assertEqual(shell("ls -A " + self.remote).stdout.split(), ["keep.txt"])
        self.assertEqual([e.name for e in self.app.rows.values()], ["keep.txt"])

    def open(self, path):
        self.app.go(path)
        self.wait(lambda: self.app.path == path and not self.app.status.get().startswith("Loading"))

    def move(self, names, dest):
        self.app.tree.selection_set([r for r, e in self.app.rows.items() if e.name in names])
        self.app.pick_up()
        self.open(dest)
        self.assertIn("press Move here", self.app.status.get())
        self.app.move_here()
        return self.finish()

    def test_move(self):
        odd = "it's $HOME & `x` [a].txt"
        shell("cd %s && mkdir -p dir/empty to && echo 1 > dir/.hidden && echo 2 > %s && echo new > Clash.txt"
              " && echo old > to/clash.txt" % (self.remote, shlex.quote(odd)))
        self.open(self.remote)
        self.assertEqual(self.move(["dir", odd, "Clash.txt"], self.remote + "/to"),
                         "Done: 2 of 3 items moved to %s/to, 1 problems" % self.remote)
        self.warned.assert_called_once()
        self.assertEqual(shell("cd %s && cat Clash.txt to/clash.txt to/dir/.hidden to/%s && ls -d to/dir/empty"
                               % (self.remote, shlex.quote(odd))).stdout.split(),
                         ["new", "old", "1", "2", "to/dir/empty"])
        self.assertEqual(sorted(shell("ls -A " + self.remote).stdout.split()), ["Clash.txt", "to"])
        self.assertEqual(str(self.app.here_button["state"]), "disabled")

    def test_move_into_itself_or_give_up(self):
        shell("mkdir -p %s/dir/sub" % self.remote)
        self.open(self.remote)
        self.app.tree.selection_set(self.app.tree.get_children())
        self.app.pick_up()
        self.open(self.remote + "/dir/sub")
        with mock.patch.object(pt.messagebox, "showerror") as error:
            self.app.move_here()
        self.assertIn("into itself", error.call_args[0][1])
        self.assertFalse(self.app.copying)
        self.app.forget_move()
        self.assertEqual(self.app.moving, [])
        self.assertEqual(shell("ls " + self.remote).stdout.split(), ["dir"])

    def other_storage(self):
        """A folder on another file system, standing in for an SD card."""
        other = "/data/local/tmp/pt_test_" + uuid.uuid4().hex
        self.assertEqual(shell("mkdir " + other).returncode, 0)
        self.addCleanup(shell, "rm -r " + other)
        patcher = mock.patch.object(pt, "can_delete", lambda path: path.startswith((self.remote, other)))
        patcher.start()
        self.addCleanup(patcher.stop)
        return other

    def test_move_to_another_storage(self):
        other = self.other_storage()
        shell("cd %s && mkdir -p 'my dir/empty' && echo 1 > 'my dir/a' && echo 2 > b.txt"
              " && touch -d 2020-01-01T00:00:00 b.txt" % self.remote)
        before = shell("stat -c %%Y %s/b.txt" % self.remote).stdout
        self.open(self.remote)
        self.assertEqual(self.move(["my dir", "b.txt"], other), "Done: 2 of 2 items moved to " + other)
        self.assertEqual(shell("ls -A " + self.remote).stdout, "")
        self.assertEqual(shell("cd %s && find . | sort" % other).stdout.splitlines(),
                         [".", "./b.txt", "./my dir", "./my dir/a", "./my dir/empty"])
        self.assertEqual(shell("stat -c %%Y %s/b.txt" % other).stdout, before)

    def test_bad_copy_keeps_the_original(self):
        other = self.other_storage()
        shell("echo 1 > %s/a" % self.remote)
        self.open(self.remote)
        with mock.patch.object(pt, "adb_copy", return_value=(0, "")):  # claims success, copies nothing
            self.assertIn("0 of 1 items moved", self.move(["a"], other))
        self.assertEqual(shell("ls -A " + self.remote).stdout.split(), ["a"])
        self.assertEqual(shell("ls -A " + other).stdout, "")

    def test_cancel_move_to_another_storage(self):
        other = self.other_storage()
        shell("dd if=/dev/zero of=%s/big bs=1048576 count=1500" % self.remote)
        self.open(self.remote)
        self.app.tree.selection_set(self.app.tree.get_children())
        self.app.pick_up()
        self.open(other)
        self.app.move_here()
        self.wait(lambda: "MB copied" in self.app.status.get())
        self.app.cancel_transfer()
        self.assertEqual(self.finish(), "Cancelled: 0 of 1 items moved to " + other)
        time.sleep(1)  # a cp that is still running would show up again
        self.assertEqual(shell("ls -A " + other).stdout, "")
        self.assertEqual(shell("pgrep -f '^cp -R.*%s'" % other).stdout, "")
        self.assertEqual(shell("stat -c %%s %s/big" % self.remote).stdout.strip(), str(1500 << 20))

    def test_new_folder(self):
        for name, summary in (("it's $new папка", "Done: created the folder it's $new папка"),
                              ("IT'S $new папка", "The folder was not created")):
            with mock.patch.object(pt.simpledialog, "askstring", return_value=name):
                self.app.new_folder()
            self.assertEqual(self.finish(), summary)
        self.assertEqual([(e.name, e.is_dir) for e in self.app.rows.values()], [("it's $new папка", True)])
        with mock.patch.object(pt.simpledialog, "askstring", return_value="a/b"), \
                mock.patch.object(pt.messagebox, "showerror") as error:
            self.app.new_folder()
        error.assert_called_once()
        self.assertFalse(self.app.copying)

    def move_from_pc(self, *paths, answer=True):
        self.app.move_from_pc.set(True)
        with mock.patch.object(pt.messagebox, "askyesno", return_value=answer) as ask:
            self.app.send(list(paths))
        self.assertEqual(ask.call_args[1]["default"], "no")
        return self.finish() if answer else self.app.status.get()

    def test_move_from_pc(self):
        names = ["it's $HOME & `x`.txt", "под папка/снимка.txt", "one/a.jpg", "two/a.jpg", "empty.bin"]
        for name in names:
            self.make("src/top/" + name, b"" if name == "empty.bin" else os.urandom(3000))
        large = self.make("src/large.bin", os.urandom(1 << 20) * 9)
        top, source = os.path.join(self.dir, "src", "top"), os.path.join(self.dir, "src")
        before = self.tree(source)
        self.assertEqual(self.move_from_pc(top, large, answer=False), "Nothing was moved.")
        self.assertEqual((self.tree(source), self.phone_files()), (before, []))
        self.app.move_from_pc.set(False)
        self.send(os.path.join(top, "one"))  # a copy that is already there does not stop the move
        self.assertEqual(self.move_from_pc(top, large, os.path.join(top, "one")),
                         "Done: 6 of 6 files moved to the phone")
        self.assertEqual(os.listdir(source), [])
        shell("rm -r %s/one" % self.remote)
        self.open(self.remote)
        self.fetch()
        self.assertEqual(self.tree(self.back), before)

    def test_move_from_pc_keeps_what_differs(self):
        # Same size and date as the file on the phone, so it is not copied, but not the same file.
        self.send(self.make("src/a.txt", b"old"))
        path = self.make("src/a.txt", b"new")
        self.assertEqual(self.move_from_pc(path), "Done: 0 of 1 files moved to the phone, 1 problems")
        self.assertIn("not identical", self.warned.call_args[0][1])
        self.assertEqual(open_bytes(path), b"new")

    def test_cancel_move_from_pc(self):
        small = self.make("src/small.txt", b"x")
        large = self.make("src/large.bin", os.urandom(1 << 20) * 400)
        self.app.move_from_pc.set(True)
        with mock.patch.object(pt.messagebox, "askyesno", return_value=True):
            self.app.send([small, large])
        self.wait(lambda: self.app.bar["value"] > 0.02)
        self.app.cancel_transfer()
        self.assertEqual(self.finish(),
                         "Cancelled: 1 copied to the phone; nothing was removed from this PC")
        self.assertTrue(os.path.exists(small) and os.path.exists(large))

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
