"""Phone Transfer - copy files between an Android phone and this PC over adb.

Needs Python 3.8+ (tkinter included) and adb. Drag and drop also needs the
tkinterdnd2 package. Never overwrites or deletes existing files on either side.
"""
import os
import queue
import re
import shlex
import shutil
import subprocess
import threading
import time
import tkinter as tk
from collections import deque, namedtuple
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import COPY, DND_FILES, REFUSE_DROP, TkinterDnD
except ImportError:  # everything except drag and drop still works
    TkinterDnD = None

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ROOT = "/sdcard"
SHORTCUTS = [("Storage", ROOT), ("Camera", ROOT + "/DCIM/Camera"),
             ("Pictures", ROOT + "/Pictures"), ("Downloads", ROOT + "/Download"),
             ("Documents", ROOT + "/Documents")]
# Small files are copied many at a time, because starting adb for each is slow.
SMALL_FILE = 8 * 1024 ** 2
BATCH_BYTES = 64 * 1024 ** 2
BATCH_FILES = 100
BATCH_CHARS = 12000  # Windows limits a command line to 32767 characters
STALL_SECONDS = 30      # give up on a copy that has not moved for this long
RECONNECT_SECONDS = 15  # how long to wait for a phone whose USB connection dropped
DEFAULT_DEST = os.path.join(os.path.expanduser("~"), "Downloads", "Phone")

Entry = namedtuple("Entry", "name path is_dir size mtime")
Job = namedtuple("Job", "source parts size mtime")  # parts: path relative to the destination


class AdbError(Exception):
    pass


# ---------------------------------------------------------------- adb helpers

def find_adb():
    local = os.environ.get("LOCALAPPDATA", "")
    for path in (shutil.which("adb"),
                 os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"),
                 r"C:\platform-tools\adb.exe"):
        if path and os.path.isfile(path):
            return path
    return None


ADB = find_adb()


def run(args, timeout=60):
    if not ADB:
        raise AdbError("adb was not found. Install it with:\nwinget install Google.PlatformTools")
    try:
        return subprocess.run([ADB] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise AdbError("The phone did not respond in time.")
    except OSError as e:
        raise AdbError("Could not run adb: %s" % e)


def list_devices():
    """Return [(serial, state, label)]."""
    result = run(["devices", "-l"])
    if result.returncode:
        raise AdbError(result.stderr.strip() or "adb devices failed")
    devices = []
    for line in result.stdout.splitlines():
        m = re.match(r"(\S+)\s+(device|unauthorized|offline)\b(.*)", line)
        if m:
            model = re.search(r"model:(\S+)", m.group(3))
            name = model.group(1).replace("_", " ") if model else "Phone"
            devices.append((m.group(1), m.group(2), "%s (%s)" % (name, m.group(1))))
    return devices


def find_devices():
    """Like list_devices, but restarts adb if it sees no working phone.

    After a USB drop the adb server can lose a phone that is still plugged in,
    or keep listing it as offline.
    """
    def usable():
        return any(state != "offline" for _, state, _ in devices)

    devices = list_devices()
    if not usable():
        run(["kill-server"], 15)
        run(["start-server"], 30)
        deadline = time.monotonic() + 5  # a new server needs a moment to find phones
        while not usable() and time.monotonic() < deadline:
            time.sleep(0.5)
            devices = list_devices()
    return devices


def stat_files(serial, path, find_args, timeout):
    """Run find+stat on the phone; return ([Entry], error text)."""
    # The trailing slash makes find follow /sdcard, which is a symlink.
    cmd = "find %s %s -exec stat -L -c '%%s|%%Y|%%F|%%n' {} +" % (
        shlex.quote(path.rstrip("/") + "/"), find_args)
    result = run(["-s", serial, "shell", cmd], timeout)
    entries = []
    for line in result.stdout.splitlines():
        fields = line.split("|", 3)
        if len(fields) == 4 and fields[0].isdigit():
            full = re.sub("/+", "/", fields[3])
            entries.append(Entry(full.rsplit("/", 1)[-1], full, fields[2] == "directory",
                                 int(fields[0]), int(fields[1])))
    return entries, result.stderr.strip()


def list_dir(serial, path):
    entries, error = stat_files(serial, path, "-mindepth 1 -maxdepth 1", 60)
    if error and not entries:
        raise AdbError(error.splitlines()[0])
    return entries


def safe_name(name):
    """Make an Android file name valid on Windows."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(". ") or "_"
    if re.match(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\.|$)", name):
        name = "_" + name
    return name


def plan_jobs(serial, entries):
    """Expand the selected files and folders into a flat list of Jobs."""
    jobs, warnings = [], []
    for e in entries:
        if not e.is_dir:
            jobs.append(Job(e.path, [safe_name(e.name)], e.size, e.mtime))
            continue
        files, error = stat_files(serial, e.path, "-type f", 600)
        if error:
            warnings.append("%s: %s" % (e.name, error.splitlines()[0]))
        for f in files:
            relative = f.path[len(e.path.rstrip("/")) + 1:]
            parts = [safe_name(p) for p in [e.name] + relative.split("/")]
            jobs.append(Job(f.path, parts, f.size, f.mtime))
    return jobs, warnings


def wait_for_phone(serial):
    """True if the phone is connected, or comes back within a few seconds."""
    for restart in (False, True):
        try:
            if restart and not find_devices():
                return False
            if run(["-s", serial, "wait-for-device"], RECONNECT_SECONDS).returncode == 0:
                return True
        except AdbError:
            pass
    return False


def adb_copy(args, on_poll, cancel):
    """Run a long adb command. Returns (exit code, last output line), or None if cancelled.

    on_poll() reports progress and returns the bytes copied so far. adb can hang for
    good when the USB connection drops, so a copy that stops moving raises AdbError.
    """
    size, moved = None, time.monotonic()
    proc = subprocess.Popen([ADB] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                            creationflags=NO_WINDOW)
    try:
        while True:
            try:
                lines = proc.communicate(timeout=0.25)[0].strip().splitlines()
                return proc.returncode, lines[-1] if lines else "copy failed"
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    return None
                try:
                    new_size = on_poll()
                except AdbError:
                    new_size = size
                if new_size != size:
                    size, moved = new_size, time.monotonic()
                elif time.monotonic() - moved > STALL_SECONDS:
                    raise AdbError("the phone stopped responding")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


# PcFolder and PhoneFolder are the two kinds of destination. Both offer:
#   free()               free space in bytes
#   choose_target(job)   (path, already_copied); never a path that is in use
#   copy(...)            copy one file; False if cancelled, AdbError/OSError if it failed
#   copy_batch(...)      copy many at once; returns one bool per file
#   clean_up()           last chance to remove temporary files
# on_bytes(bytes, files) reports how much of the current call is done. Data is written
# under a temporary .part name first, so an interrupted copy never looks complete.

class PcFolder:
    place = "this PC"

    def __init__(self, serial, path):
        self.serial, self.path = serial, path
        os.makedirs(path, exist_ok=True)

    def free(self):
        return shutil.disk_usage(self.path).free

    def clean_up(self):
        pass  # local temporary files are always removed straight away

    def choose_target(self, job):
        wanted = os.path.join(self.path, *job.parts)
        base, ext = os.path.splitext(wanted)
        target, n = wanted, 0
        while os.path.lexists(target):
            if os.path.isfile(target):
                st = os.stat(target)
                if st.st_size == job.size and abs(st.st_mtime - job.mtime) <= 2:
                    return target, True
            n += 1
            target = "%s (%d)%s" % (base, n, ext)
        return target, False

    def copy(self, job, target, on_bytes, cancel):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        part = "%s.%d.part" % (target, time.time_ns())

        def poll():
            size = os.path.getsize(part) if os.path.exists(part) else 0
            on_bytes(size, 0)
            return size

        try:
            result = adb_copy(["-s", self.serial, "pull", "-a", job.source, part], poll, cancel)
            if result is None:
                return False
            if result[0]:
                raise AdbError(result[1])
            os.rename(part, target)  # on Windows this refuses to overwrite
            return True
        finally:
            if os.path.exists(part):
                os.remove(part)

    def copy_batch(self, pairs, on_bytes, cancel):
        stage = os.path.join(self.path, "phone-transfer-%d.part" % time.time_ns())
        os.mkdir(stage)

        def poll():
            sizes = [os.path.getsize(f.path) for f in os.scandir(stage)]
            on_bytes(sum(sizes), max(len(sizes) - 1, 0))
            return sum(sizes)

        try:
            result = adb_copy(["-s", self.serial, "pull", "-a"]
                              + [job.source for job, _ in pairs] + [stage], poll, cancel)
            if result is None:
                return [False] * len(pairs)
            return [self.unstage(stage, job, target) for job, target in pairs]
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    @staticmethod
    def unstage(stage, job, target):
        staged = os.path.join(stage, job.parts[-1])
        try:
            if os.path.getsize(staged) != job.size:
                return False
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.rename(staged, target)
            return True
        except OSError:
            return False


def plan_uploads(paths):
    """Expand local files and folders into a flat list of Jobs."""
    jobs, warnings = [], []

    def add(path, parts):
        try:
            st = os.stat(path)
            jobs.append(Job(path, parts, st.st_size, int(st.st_mtime)))
        except OSError as e:
            warnings.append(str(e))

    for path in paths:
        path = os.path.normpath(path)
        name = os.path.basename(path)
        if not os.path.isdir(path):
            add(path, [name])
            continue
        for folder, _, files in os.walk(path, onerror=lambda e: warnings.append(str(e))):
            relative = os.path.relpath(folder, path)
            parts = [name] + ([] if relative == "." else relative.split(os.sep))
            for f in files:
                add(os.path.join(folder, f), parts + [f])
    return jobs, warnings


class PhoneFolder:
    place = "the phone"

    def __init__(self, serial, path, jobs):
        self.serial, self.path = serial, path.rstrip("/")
        self.made = set()
        self.leftovers = set()  # temporary paths that could not be removed yet
        # Keys are lower case because phone storage ignores case.
        self.existing = {e.path.lower(): e for e in list_dir(serial, path)}
        for top in {j.parts[0] for j in jobs if len(j.parts) > 1}:
            entry = self.existing.get((self.path + "/" + top).lower())
            if entry and entry.is_dir:
                inside, error = stat_files(serial, entry.path, "-mindepth 1", 600)
                if error:
                    raise AdbError(error.splitlines()[0])
                self.existing.update((e.path.lower(), e) for e in inside)

    def shell(self, cmd):
        result = run(["-s", self.serial, "shell", cmd])
        if result.returncode:
            raise AdbError(result.stderr.strip() or result.stdout.strip() or "phone command failed")
        return result.stdout.strip()

    def free(self):
        blocks, size = self.shell("stat -f -c '%a %S' " + shlex.quote(self.path + "/")).split()
        return int(blocks) * int(size)

    def choose_target(self, job):
        wanted = "/".join([self.path] + job.parts)
        folder, name = wanted.rsplit("/", 1)
        base, ext = os.path.splitext(name)
        target, n = wanted, 0
        while target.lower() in self.existing:
            e = self.existing[target.lower()]
            if not e.is_dir and e.size == job.size and abs(e.mtime - job.mtime) <= 2:
                return target, True
            n += 1
            target = "%s/%s (%d)%s" % (folder, base, n, ext)
        return target, False

    def remember(self, job, target):
        self.existing[target.lower()] = Entry(target.rsplit("/", 1)[-1], target, False,
                                              job.size, job.mtime)

    def discard(self, path):
        """Remove one of our own temporary files or folders."""
        self.leftovers.add(path)
        if wait_for_phone(self.serial):
            self.clean_up()

    def clean_up(self):
        for path in sorted(self.leftovers):
            try:
                self.shell("rm -rf " + shlex.quote(path))
                self.leftovers.discard(path)
            except AdbError:
                pass  # tried again after the next file, and at the end

    def copy(self, job, target, on_bytes, cancel):
        folder = target.rsplit("/", 1)[0]
        if folder not in self.made:
            self.shell("mkdir -p " + shlex.quote(folder))
            self.made.add(folder)
        part = "%s.%d.part" % (target, time.time_ns())
        quoted = shlex.quote(part)

        def poll():
            out = run(["-s", self.serial, "shell", "stat -c %s " + quoted], 10).stdout.strip()
            size = int(out) if out.isdigit() else 0
            on_bytes(size, 0)
            return size

        moved = False
        try:
            result = adb_copy(["-s", self.serial, "push", job.source, part], poll, cancel)
            if result is None:
                return False
            if result[0]:
                raise AdbError(result[1])
            self.shell("if [ -e {1} ]; then echo 'a file with this name appeared on the phone' >&2; "
                       "exit 1; fi; mv {0} {1}".format(quoted, shlex.quote(target)))
            moved = True
            self.remember(job, target)
            return True
        finally:
            if not moved:
                self.discard(part)

    def copy_batch(self, pairs, on_bytes, cancel):
        stage = "%s/phone-transfer-%d.part" % (self.path, time.time_ns())
        quoted = shlex.quote(stage)
        self.shell("mkdir " + quoted)

        def poll():
            out = run(["-s", self.serial, "shell", "stat -c %s " + quoted + "/*"], 10).stdout.split()
            sizes = [int(x) for x in out if x.isdigit()]
            on_bytes(sum(sizes), max(len(sizes) - 1, 0))
            return sum(sizes)

        try:
            result = adb_copy(["-s", self.serial, "push"] + [job.source for job, _ in pairs]
                              + [stage + "/"], poll, cancel)
            if result is None or result[0]:
                return [False] * len(pairs)
            folders = sorted({target.rsplit("/", 1)[0] for _, target in pairs})
            script = ["cd %s && mkdir -p %s || exit 1" % (
                          quoted, " ".join(shlex.quote(f) for f in folders)),
                      'm() { if [ ! -e "$2" ] && mv "./$1" "$2"; then echo ok; else echo no; fi; }']
            script += ["m %s %s" % (shlex.quote(job.parts[-1]), shlex.quote(target))
                       for job, target in pairs]
            answers = run(["-s", self.serial, "shell", "\n".join(script)], 300).stdout.split()
            if len(answers) != len(pairs):
                raise AdbError("The phone stopped responding.")
            done = [a == "ok" for a in answers]
            for (job, target), ok in zip(pairs, done):
                if ok:
                    self.remember(job, target)
            return done
        finally:
            self.discard(stage)


def make_batches(jobs, dest_length=0):
    """Group small files into lists that adb can copy in one go; the rest stay alone.

    Files in a batch share one temporary folder, so their names must differ.
    """
    batches, groups = [], []  # a group is [jobs, names, bytes, characters]
    for job in jobs:
        name = job.parts[-1]
        # adb keeps the source name, so a file that must be renamed goes alone.
        if job.size > SMALL_FILE or re.split(r"[\\/]", job.source)[-1] != name:
            batches.append([job])
            continue
        target = dest_length + sum(len(p) + 1 for p in job.parts)
        chars = max(len(job.source) + 3, 2 * target + len(name) + 10)
        for g in groups:
            if (len(g[0]) < BATCH_FILES and g[2] + job.size <= BATCH_BYTES
                    and g[3] + chars <= BATCH_CHARS and name.lower() not in g[1]):
                g[0].append(job)
                g[1].add(name.lower())
                g[2] += job.size
                g[3] += chars
                break
        else:
            groups.append([[job], {name.lower()}, job.size, chars])
            batches.append(groups[-1][0])
    return batches


class Rate:
    """Speed over the last few seconds, and the time left at that speed."""
    WINDOW = 8

    def __init__(self, total):
        self.total = total
        self.samples = deque()

    def update(self, now, done):
        """Return text such as '35.0 MB/s, 2 min left', or '' until it is known."""
        self.samples.append((now, done))
        while now - self.samples[0][0] > self.WINDOW and len(self.samples) > 2:
            self.samples.popleft()
        elapsed = now - self.samples[0][0]
        moved = done - self.samples[0][1]
        if elapsed < 1 or moved <= 0:
            return ""
        speed = moved / elapsed
        return "%s/s, %s left" % (human(speed), duration((self.total - done) / speed))


def duration(seconds):
    seconds = max(1, int(round(seconds)))
    if seconds < 60:
        return "%d s" % seconds
    minutes = int(round(seconds / 60))
    if minutes < 60:
        return "%d min" % minutes
    return "%d h %d min" % divmod(minutes, 60)


def matches(name, query):
    """True if the name contains every word of the query, in any order."""
    name = name.casefold()
    return all(word in name for word in query.casefold().split())


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return ("%d %s" if unit == "B" else "%.1f %s") % (size, unit)
        size /= 1024
    return "%.1f TB" % size


# ------------------------------------------------------------------------ GUI

class App(TkinterDnD.Tk if TkinterDnD else tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Phone Transfer")
        self.geometry("860x600")
        self.minsize(640, 420)
        self.events = queue.Queue()  # callables that worker threads hand to the GUI
        self.cancel = threading.Event()
        self.copying = False
        self.devices = []
        self.serial = None
        self.path = ROOT
        self.entries = []
        self.rows = {}
        self.note = ""  # result of the last transfer, shown until the user moves on
        self.request = 0  # discards listings that arrive after navigating away
        self.sort_key, self.sort_desc = "name", False
        self.build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.pump_id = self.after(50, self.pump)
        if TkinterDnD:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<DropEnter>>", self.on_drag)
            self.dnd_bind("<<DropPosition>>", self.on_drag)
            self.dnd_bind("<<DropLeave>>", lambda e: self.show_selection())
            self.dnd_bind("<<Drop>>", self.on_drop)
        self.refresh_devices()

    def build(self):
        pad = {"padx": 8, "pady": 4}
        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="Phone:").pack(side="left")
        self.device_box = ttk.Combobox(top, state="readonly", width=36)
        self.device_box.pack(side="left", padx=6)
        self.device_box.bind("<<ComboboxSelected>>", lambda e: self.pick_device())
        ttk.Button(top, text="Reconnect", command=self.refresh_devices).pack(side="left")
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *a: self.on_search())
        box = ttk.Entry(top, textvariable=self.search, width=28)
        box.pack(side="right")
        ttk.Label(top, text="Search this folder:").pack(side="right", padx=6)
        box.bind("<Escape>", lambda e: self.search.set(""))
        self.bind("<Control-f>", lambda e, b=box: b.focus_set())

        nav = ttk.Frame(self)
        nav.pack(fill="x", **pad)
        ttk.Button(nav, text="↑ Up", width=6, command=self.go_up).pack(side="left")
        for label, path in SHORTCUTS:
            ttk.Button(nav, text=label, command=lambda p=path: self.go(p)).pack(side="left", padx=2)
        self.path_var = tk.StringVar(value=ROOT)
        box = ttk.Entry(nav, textvariable=self.path_var)
        box.pack(side="left", fill="x", expand=True, padx=(6, 0))
        box.bind("<Return>", lambda e: self.go(self.path_var.get()))

        # Bottom widgets are packed first so they stay visible in a small window.
        bottom = ttk.Frame(self)
        bottom.pack(side="bottom", fill="x", **pad)
        self.status = tk.StringVar()
        ttk.Label(bottom, textvariable=self.status).pack(fill="x")
        self.bar = ttk.Progressbar(bottom, maximum=1.0)
        self.bar.pack(fill="x", pady=4)
        row = ttk.Frame(bottom)
        row.pack(fill="x")
        ttk.Label(row, text="Save to:").pack(side="left")
        self.dest = tk.StringVar(value=DEFAULT_DEST)
        ttk.Entry(row, textvariable=self.dest).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(row, text="Browse…", command=self.browse).pack(side="left")
        ttk.Button(row, text="Open folder", command=self.open_dest).pack(side="left", padx=4)
        self.copy_button = ttk.Button(row, text="Copy to PC", command=self.copy_to_pc)
        self.copy_button.pack(side="left")
        row = ttk.Frame(bottom)
        row.pack(fill="x", pady=(6, 0))
        ttk.Label(row, text="Send to the phone folder shown above"
                  + (" (or drop files here):" if TkinterDnD else ":")).pack(side="left")
        self.files_button = ttk.Button(row, text="Send files…", command=self.send_files)
        self.files_button.pack(side="left", padx=6)
        self.folder_button = ttk.Button(row, text="Send folder…", command=self.send_folder)
        self.folder_button.pack(side="left")
        self.cancel_button = ttk.Button(row, text="Cancel", command=self.cancel_transfer,
                                        state="disabled")
        self.cancel_button.pack(side="right")

        middle = ttk.Frame(self)
        middle.pack(fill="both", expand=True, **pad)
        self.tree = ttk.Treeview(middle, columns=("size", "mtime"), selectmode="extended")
        for col, key, text, width in (("#0", "name", "Name", 480), ("size", "size", "Size", 90),
                                      ("mtime", "mtime", "Modified", 140)):
            self.tree.heading(col, text=text, command=lambda k=key: self.sort_by(k))
            self.tree.column(col, width=width, stretch=col == "#0",
                             anchor="e" if col == "size" else "w")
        scroll = ttk.Scrollbar(middle, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", lambda e: self.open_row(self.tree.focus()))
        self.tree.bind("<BackSpace>", lambda e: self.go_up())
        self.tree.bind("<Control-a>", lambda e: self.tree.selection_set(self.tree.get_children()))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_selection())

    # -- threading: workers never touch tkinter, they post callables instead

    def pump(self):
        while True:
            try:
                callback = self.events.get_nowait()
            except queue.Empty:
                break
            callback()
        self.pump_id = self.after(50, self.pump)

    def background(self, work, done, failed):
        def target():
            try:
                result = work()
            except Exception as e:
                message = str(e) or type(e).__name__
                self.events.put(lambda: failed(message))
            else:
                self.events.put(lambda: done(result))
        threading.Thread(target=target, daemon=True).start()

    def say(self, text):
        if not self.copying:
            self.status.set(text)

    # -- device and browsing

    def refresh_devices(self):
        self.say("Looking for phones…")
        self.background(find_devices, self.show_devices, self.say)

    def show_devices(self, devices):
        self.devices = devices
        self.device_box["values"] = [
            label if state == "device" else "%s - %s" % (label, state)
            for _, state, label in devices]
        if not devices:
            self.device_box.set("")
            self.serial = None
            self.clear()
            self.say("No phone found. Connect it by USB and turn on USB debugging, "
                     "then press Reconnect.")
            return
        serials = [d[0] for d in devices]
        ready = [i for i, d in enumerate(devices) if d[1] == "device"]
        index = serials.index(self.serial) if self.serial in serials else (ready or [0])[0]
        self.device_box.current(index)
        self.pick_device()

    def pick_device(self):
        serial, state, _ = self.devices[self.device_box.current()]
        self.serial = serial if state == "device" else None
        if self.serial:
            self.go(self.path)
            return
        self.clear()
        self.say("Unlock the phone and tap Allow on the USB debugging prompt, then press Reconnect."
                 if state == "unauthorized" else "The phone is offline. Unplug it and plug it back in.")

    def clear(self):
        self.request += 1
        self.entries = []
        self.fill()

    def go(self, path, keep_note=False):
        if not self.serial:
            return
        if not keep_note:
            self.note = ""
        path = "/" + path.strip().strip("/")
        self.request += 1
        request, serial = self.request, self.serial
        self.say("Loading %s…" % path)

        def done(entries):
            if request == self.request:
                moved = path != self.path
                self.path, self.entries = path, entries
                if moved:
                    self.search.set("")
                self.path_var.set(path)
                self.fill()
                self.show_selection()

        def failed(message):
            if request == self.request:
                self.path_var.set(self.path)
                self.say("Cannot open %s: %s" % (path, message))

        self.background(lambda: list_dir(serial, path), done, failed)

    def go_up(self):
        if self.path not in (ROOT, "/"):
            self.go(self.path.rsplit("/", 1)[0])

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        visible = [e for e in self.entries if matches(e.name, self.search.get())]
        items = sorted(visible, reverse=self.sort_desc,
                       key=lambda e: e.name.lower() if self.sort_key == "name"
                       else getattr(e, self.sort_key))
        items.sort(key=lambda e: not e.is_dir)  # stable: folders stay first
        for e in items:
            date = time.strftime("%Y-%m-%d %H:%M", time.localtime(e.mtime))
            row = self.tree.insert("", "end", text=("📁 " if e.is_dir else "📄 ") + e.name,
                                   values=("" if e.is_dir else human(e.size), date))
            self.rows[row] = e

    def on_search(self):
        self.note = ""
        self.fill()
        self.show_selection()

    def sort_by(self, key):
        # Dates and sizes are most useful newest/largest first.
        self.sort_desc = not self.sort_desc if key == self.sort_key else key != "name"
        self.sort_key = key
        self.fill()

    def on_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) in ("tree", "cell"):
            self.open_row(self.tree.identify_row(event.y))

    def open_row(self, row):
        entry = self.rows.get(row)
        if entry and entry.is_dir:
            self.go(entry.path)

    def selected(self):
        return [self.rows[r] for r in self.tree.selection() if r in self.rows]

    def show_selection(self):
        chosen = self.selected()
        if not chosen and self.search.get().strip():
            self.say("%d of %d items match the search." % (len(self.rows), len(self.entries)))
            return
        if not chosen:
            self.say(self.note or "%d items. Select files or folders, then press Copy to PC."
                     % len(self.entries))
            return
        folders = sum(e.is_dir for e in chosen)
        size = sum(e.size for e in chosen if not e.is_dir)
        self.say("Selected: %d files (%s), %d folders"
                 % (len(chosen) - folders, human(size), folders))

    # -- destination

    def browse(self):
        start = self.dest.get() if os.path.isdir(self.dest.get()) else os.path.expanduser("~")
        folder = filedialog.askdirectory(initialdir=start)
        if folder:
            self.dest.set(os.path.normpath(folder))

    def open_dest(self):
        if os.path.isdir(self.dest.get()):
            os.startfile(self.dest.get())
        else:
            self.say("That folder does not exist yet. It is created on the first copy.")

    # -- transferring

    def copy_to_pc(self):
        chosen, dest = self.selected(), self.dest.get().strip()
        if not self.serial or not chosen:
            self.say("Select files or folders first.")
        elif not os.path.isabs(dest):
            messagebox.showerror("Phone Transfer", "Choose a full folder path to save to.")
        else:
            self.start(self.download, chosen, dest)

    def send_files(self):
        if self.phone_ready():
            self.send(filedialog.askopenfilenames(title="Send files to " + self.path))

    def send_folder(self):
        if self.phone_ready():
            folder = filedialog.askdirectory(title="Send folder to " + self.path, mustexist=True)
            if folder:
                self.send([folder])

    def on_drag(self, event):
        if self.copying or not self.serial:
            return REFUSE_DROP
        self.say("Drop to send to %s" % self.path)
        return COPY

    def on_drop(self, event):
        if self.copying or not self.serial:
            return REFUSE_DROP
        paths = self.tk.splitlist(event.data)
        # Return first: Explorer stays frozen until the drop is answered.
        self.after(10, lambda: self.send(paths))
        return COPY

    def phone_ready(self):
        if not self.serial:
            self.say("No phone is connected.")
        return bool(self.serial)

    def send(self, paths):
        if any(not os.path.basename(os.path.normpath(p)) for p in paths):
            messagebox.showerror("Phone Transfer", "Choose files or folders, not a whole drive.")
        elif paths and self.phone_ready():
            self.start(self.upload, list(paths), self.path)

    def start(self, work, items, dest):
        if self.copying:
            return
        self.cancel.clear()
        self.set_copying(True)
        self.bar["value"] = 0
        self.status.set("Counting files…")
        serial = self.serial
        self.background(lambda: work(serial, items, dest), self.finish,
                        lambda message: self.finish((message, [])))

    def set_copying(self, copying):
        self.copying = copying
        for button in (self.copy_button, self.files_button, self.folder_button):
            button["state"] = "disabled" if copying else "normal"
        self.cancel_button["state"] = "normal" if copying else "disabled"

    def cancel_transfer(self):
        self.cancel.set()
        self.status.set("Cancelling…")

    def progress(self, text, fraction):
        def update():
            if self.copying and not self.cancel.is_set():
                self.status.set(text)
                self.bar["value"] = fraction
        self.events.put(update)

    # download, upload and transfer run on a worker thread

    def download(self, serial, chosen, dest):
        jobs, problems = plan_jobs(serial, chosen)
        return self.transfer(jobs, problems, PcFolder(serial, dest))

    def upload(self, serial, paths, dest):
        jobs, problems = plan_uploads(paths)
        return self.transfer(jobs, problems, PhoneFolder(serial, dest, jobs))

    def transfer(self, jobs, problems, dest):
        """Copy every job that is not already there. Returns (summary, problems)."""
        todo = [job for job in jobs if not dest.choose_target(job)[1]]
        skipped = len(jobs) - len(todo)
        total = sum(j.size for j in todo)
        free = dest.free()
        if total > free:
            raise AdbError("Not enough space on %s: need %s, only %s free."
                           % (dest.place, human(total), human(free)))
        rate = Rate(total)
        handled = finished = copied = 0  # files dealt with, their bytes, files copied
        connected = True

        def report(name, limit, size=0, files=0):
            done = finished + min(size, limit)
            speed = rate.update(time.monotonic(), done)
            self.progress("%d of %d - %s   (%s of %s%s)" % (
                min(handled + files + 1, len(todo)), len(todo), name, human(done), human(total),
                ", " + speed if speed else ""), done / total if total else 0)

        for batch in make_batches(todo, len(dest.path) + 1):
            if self.cancel.is_set() or not connected:
                break
            if len(batch) > 1:
                pairs = [(job, dest.choose_target(job)[0]) for job in batch]
                limit = sum(j.size for j in batch)
                name = "small files"
                report(name, limit)
                try:
                    results = dest.copy_batch(
                        pairs, lambda n, f: report(name, limit, n, f), self.cancel)
                except (AdbError, OSError):
                    results = [False] * len(batch)
                good = [job for job, ok in zip(batch, results) if ok]
                copied += len(good)
                handled += len(good)
                finished += sum(j.size for j in good)
                # Retry the others one by one, which also finds the exact error.
                batch = [job for job, ok in zip(batch, results) if not ok]
            for job in batch:
                if self.cancel.is_set():
                    break
                report(job.parts[-1], job.size)
                for last_try in (False, True):
                    try:
                        target, exists = dest.choose_target(job)
                        if exists:
                            skipped += 1
                        elif dest.copy(job, target,
                                       lambda n, f: report(job.parts[-1], job.size, n), self.cancel):
                            copied += 1
                        break
                    except (AdbError, OSError) as e:
                        connected = wait_for_phone(dest.serial)
                        if last_try or not connected or self.cancel.is_set():
                            problems.append("%s: %s" % ("/".join(job.parts), e))
                            break
                if self.cancel.is_set():
                    break
                if not connected:
                    problems.append("The phone was disconnected, so copying stopped.")
                    break
                handled += 1
                finished += job.size
        dest.clean_up()
        summary = "%s: %d copied to %s" % (
            "Cancelled" if self.cancel.is_set() else "Done" if connected else "Stopped",
            copied, dest.place)
        if skipped:
            summary += ", %d already there" % skipped
        if problems:
            summary += ", %d problems" % len(problems)
        return summary, problems

    def finish(self, result):
        summary, problems = result
        self.set_copying(False)
        self.bar["value"] = 1 if summary.startswith("Done") and not problems else 0
        self.status.set(summary)
        self.note = summary
        self.go(self.path, keep_note=True)  # show files that were just sent
        if problems:
            more = "\n…and %d more" % (len(problems) - 10) if len(problems) > 10 else ""
            messagebox.showwarning("Phone Transfer",
                                   summary + "\n\n" + "\n".join(problems[:10]) + more)

    def close(self):
        if self.copying:
            if not messagebox.askyesno("Phone Transfer", "A copy is still running. Stop it and quit?"):
                return
            self.cancel.set()
            deadline = time.time() + 3  # let the worker remove its partial file
            while self.copying and time.time() < deadline:
                self.update()
                time.sleep(0.05)
        self.destroy()

    def destroy(self):
        self.after_cancel(self.pump_id)
        super().destroy()


if __name__ == "__main__":
    App().mainloop()
