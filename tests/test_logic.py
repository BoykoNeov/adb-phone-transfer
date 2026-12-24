"""Tests that need no phone."""
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

import phone_transfer as pt


def job(name, size=10, mtime=1600000000, folder="/sdcard/x"):
    parts = name.split("/")
    return pt.Job(folder + "/" + name, parts, size, mtime)


class Names(unittest.TestCase):
    def test_safe_name(self):
        for name, expected in [("photo.jpg", "photo.jpg"), ("a:b?.txt", "a_b_.txt"),
                               ("con.txt", "_con.txt"), ("dots..", "dots"), ("...", "_"),
                               ("снимка.jpg", "снимка.jpg")]:
            self.assertEqual(pt.safe_name(name), expected)

    def test_search(self):
        self.assertTrue(pt.matches("Holiday Photo.JPG", "photo hol"))
        self.assertTrue(pt.matches("Снимка.jpg", "снимка"))
        self.assertTrue(pt.matches("anything", "  "))
        self.assertFalse(pt.matches("Holiday.jpg", "holiday png"))


class Speed(unittest.TestCase):
    def test_human_and_duration(self):
        self.assertEqual(pt.human(512), "512 B")
        self.assertEqual(pt.human(1536), "1.5 KB")
        self.assertEqual(pt.duration(0), "1 s")
        self.assertEqual(pt.duration(59.4), "59 s")
        self.assertEqual(pt.duration(120), "2 min")
        self.assertEqual(pt.duration(3599), "1 h 0 min")

    def test_rate(self):
        mb = 1024 ** 2
        rate = pt.Rate(100 * mb)
        self.assertEqual(rate.update(0, 0), "")
        self.assertEqual(rate.update(0.5, 5 * mb), "")  # too early to say
        self.assertEqual(rate.update(2, 20 * mb), "10.0 MB/s, 8 s left")

    def test_rate_follows_recent_speed(self):
        rate = pt.Rate(10000)
        for second in range(20):
            rate.update(second, second * 100)
        for second in range(20, 40):
            text = rate.update(second, 1900 + (second - 19) * 10)
        self.assertTrue(text.startswith("10 B/s"), text)

    def test_stalled(self):
        rate = pt.Rate(100)
        rate.update(0, 50)
        self.assertEqual(rate.update(5, 50), "")


class Batches(unittest.TestCase):
    def check(self, jobs, dest_length=0):
        batches = pt.make_batches(jobs, dest_length)
        self.assertEqual(sorted(j.source for b in batches for j in b),
                         sorted(j.source for j in jobs))
        for b in batches:
            names = [j.parts[-1].lower() for j in b]
            self.assertEqual(len(names), len(set(names)))
            self.assertLessEqual(len(b), pt.BATCH_FILES)
            if len(b) > 1:
                self.assertLessEqual(sum(j.size for j in b), pt.BATCH_BYTES)
        return batches

    def test_small_files_are_grouped(self):
        self.assertLessEqual(len(self.check([job("f%d.txt" % i) for i in range(250)])), 4)

    def test_large_files_stay_alone(self):
        batches = self.check([job("a"), job("big", pt.SMALL_FILE + 1), job("b")])
        self.assertEqual([len(b) for b in batches], [2, 1])

    def test_byte_limit(self):
        self.check([job("f%d" % i, pt.SMALL_FILE) for i in range(20)])

    def test_equal_names_are_separated(self):
        batches = self.check([job("%d/%s" % (i, n)) for i in range(3) for n in ("Cover.jpg", "cover.JPG", "x")])
        self.assertEqual(len(batches), 6)

    def test_renamed_files_stay_alone(self):
        renamed = pt.Job("/sdcard/a:b", ["a_b"], 1, 1)
        self.assertIn([renamed], self.check([job("x"), renamed, job("y")]))

    def test_command_line_limit(self):
        for b in self.check([job("д" * 100 + str(i)) for i in range(200)], 150):
            self.assertLess(sum(len(j.source) + 3 for j in b), 32000)


class PcSide(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = self.temp.name

    def write(self, name, size, mtime=1600000000):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        os.utime(path, (mtime, mtime))
        return path

    def test_choose_target(self):
        dest = pt.PcFolder("serial", self.dir)
        path = os.path.join(self.dir, "a.txt")
        self.assertEqual(dest.choose_target(job("a.txt")), (path, False))
        self.write("a.txt", 10)
        self.assertEqual(dest.choose_target(job("a.txt")), (path, True))
        numbered = os.path.join(self.dir, "a (1).txt")
        self.assertEqual(dest.choose_target(job("a.txt", 11)), (numbered, False))
        self.assertEqual(dest.choose_target(job("a.txt", 10, 1500000000)), (numbered, False))
        self.write("a (1).txt", 11)
        self.assertEqual(dest.choose_target(job("a.txt", 11)), (numbered, True))

    def test_plan_uploads(self):
        self.write("top/one.txt", 1)
        self.write("top/sub/two.txt", 2)
        single = self.write("three.txt", 3)
        jobs, warnings = pt.plan_uploads([os.path.join(self.dir, "top"), single,
                                          os.path.join(self.dir, "missing")])
        self.assertEqual({"/".join(j.parts): j.size for j in jobs},
                         {"top/one.txt": 1, "top/sub/two.txt": 2, "three.txt": 3})
        self.assertEqual(len(warnings), 1)


class AdbCopy(unittest.TestCase):
    """Uses Python in place of adb."""

    def copy(self, code, on_poll=lambda: 0, cancel=None):
        with mock.patch.object(pt, "ADB", sys.executable):
            return pt.adb_copy(["-c", code], on_poll, cancel or threading.Event())

    def test_result(self):
        self.assertEqual(self.copy("print('one'); print('two'); exit(3)"), (3, "two"))

    def test_cancel(self):
        cancel = threading.Event()
        cancel.set()
        self.assertIsNone(self.copy("import time; time.sleep(60)", cancel=cancel))

    def test_stalled_copy_is_stopped(self):
        with mock.patch.object(pt, "STALL_SECONDS", 0.5):
            with self.assertRaises(pt.AdbError):
                self.copy("import time; time.sleep(60)")

    def test_moving_copy_is_not_stopped(self):
        with mock.patch.object(pt, "STALL_SECONDS", 0.5):
            sizes = iter(range(1000))
            self.assertEqual(self.copy("import time; time.sleep(2); print('ok')", lambda: next(sizes)),
                             (0, "ok"))


class PhoneNames(unittest.TestCase):
    def test_choose_target_ignores_case(self):
        dest = pt.PhoneFolder.__new__(pt.PhoneFolder)
        dest.path = "/sdcard/x"
        dest.existing = {"/sdcard/x/a.txt": pt.Entry("A.txt", "/sdcard/x/A.txt", False, 10, 1600000000)}
        self.assertEqual(dest.choose_target(job("a.TXT")), ("/sdcard/x/a.TXT", True))
        self.assertEqual(dest.choose_target(job("a.TXT", 5)), ("/sdcard/x/a (1).TXT", False))


if __name__ == "__main__":
    unittest.main()
