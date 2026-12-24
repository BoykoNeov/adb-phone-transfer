"""Phone Transfer - copy files between an Android phone and this PC over adb.

Needs only Python 3.8+ (tkinter included) and adb. Never overwrites or deletes
existing files on either side.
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
from collections import namedtuple
from tkinter import filedialog, messagebox, ttk

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ROOT = "/sdcard"
SHORTCUTS = [("Storage", ROOT), ("Camera", ROOT + "/DCIM/Camera"),
             ("Pictures", ROOT + "/Pictures"), ("Downloads", ROOT + "/Download"),
             ("Documents", ROOT + "/Documents")]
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


def choose_target(job, dest):
    """Return (path, already_copied). Never picks a path that would overwrite a file."""
    wanted = os.path.join(dest, *job.parts)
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


def pull(serial, job, target, on_bytes, cancel):
    """Copy one file through a temporary .part file. Returns False if cancelled."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    part = target + ".part"
    n = 0
    while os.path.lexists(part):
        n += 1
        part = "%s.%d.part" % (target, n)
    proc = subprocess.Popen([ADB, "-s", serial, "pull", "-a", job.source, part],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                            creationflags=NO_WINDOW)
    try:
        while True:
            try:
                output = proc.communicate(timeout=0.2)[0]
                break
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    return False
                if os.path.exists(part):
                    on_bytes(os.path.getsize(part))
        if proc.returncode:
            lines = output.strip().splitlines()
            raise AdbError(lines[-1] if lines else "copy failed")
        os.rename(part, target)  # on Windows this refuses to overwrite
        return True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        if os.path.exists(part):
            os.remove(part)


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
    """A destination folder on the phone, and what it already contains."""

    def __init__(self, serial, path, jobs):
        self.serial, self.path = serial, path.rstrip("/")
        self.made = set()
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
        """Return (path, already_copied), like the PC version above."""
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

    def push(self, job, target, on_bytes, cancel):
        """Send one file through a temporary .part file. Returns False if cancelled."""
        folder = target.rsplit("/", 1)[0]
        if folder not in self.made:
            self.shell("mkdir -p " + shlex.quote(folder))
            self.made.add(folder)
        part = "%s.%d.part" % (target, time.time_ns())
        quoted = shlex.quote(part)
        proc = subprocess.Popen([ADB, "-s", self.serial, "push", job.source, part],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                creationflags=NO_WINDOW)
        moved = False
        try:
            while True:
                try:
                    output = proc.communicate(timeout=0.3)[0]
                    break
                except subprocess.TimeoutExpired:
                    if cancel.is_set():
                        return False
                    size = run(["-s", self.serial, "shell", "stat -c %s " + quoted]).stdout.strip()
                    if size.isdigit():
                        on_bytes(int(size))
            if proc.returncode:
                lines = output.strip().splitlines()
                raise AdbError(lines[-1] if lines else "sending failed")
            self.shell("if [ -e {1} ]; then echo 'a file with this name appeared on the phone' >&2; "
                       "exit 1; fi; mv {0} {1}".format(quoted, shlex.quote(target)))
            moved = True
            self.existing[target.lower()] = Entry(target.rsplit("/", 1)[-1], target, False,
                                                  job.size, job.mtime)
            return True
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            if not moved:
                try:
                    self.shell("rm -f " + quoted)
                except AdbError:
                    pass  # phone unplugged; nothing more can be done


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return ("%d %s" if unit == "B" else "%.1f %s") % (size, unit)
        size /= 1024
    return "%.1f TB" % size


# ------------------------------------------------------------------------ GUI

class App(tk.Tk):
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
        self.after(50, self.pump)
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
        ttk.Label(row, text="Send to the phone folder shown above:").pack(side="left")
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
        self.after(50, self.pump)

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
        self.background(list_devices, self.show_devices, self.say)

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
                self.path, self.entries = path, entries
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
        items = sorted(self.entries, reverse=self.sort_desc,
                       key=lambda e: e.name.lower() if self.sort_key == "name"
                       else getattr(e, self.sort_key))
        items.sort(key=lambda e: not e.is_dir)  # stable: folders stay first
        for e in items:
            date = time.strftime("%Y-%m-%d %H:%M", time.localtime(e.mtime))
            row = self.tree.insert("", "end", text=("📁 " if e.is_dir else "📄 ") + e.name,
                                   values=("" if e.is_dir else human(e.size), date))
            self.rows[row] = e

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
            if folder and not os.path.basename(os.path.normpath(folder)):
                messagebox.showerror("Phone Transfer", "Choose a folder, not a whole drive.")
            elif folder:
                self.send([folder])

    def phone_ready(self):
        if not self.serial:
            self.say("No phone is connected.")
        return bool(self.serial)

    def send(self, paths):
        if paths and self.phone_ready():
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
        os.makedirs(dest, exist_ok=True)
        return self.transfer(
            serial, jobs, problems, shutil.disk_usage(dest).free, "this PC",
            lambda job: choose_target(job, dest),
            lambda job, target, on_bytes: pull(serial, job, target, on_bytes, self.cancel))

    def upload(self, serial, paths, dest):
        jobs, problems = plan_uploads(paths)
        phone = PhoneFolder(serial, dest, jobs)
        return self.transfer(
            serial, jobs, problems, phone.free(), "the phone", phone.choose_target,
            lambda job, target, on_bytes: phone.push(job, target, on_bytes, self.cancel))

    def transfer(self, serial, jobs, problems, free, place, choose, copy):
        """Copy every job that is not already there. Returns (summary, problems)."""
        todo = [job for job in jobs if not choose(job)[1]]
        skipped = len(jobs) - len(todo)
        total = sum(j.size for j in todo)
        if total > free:
            raise AdbError("Not enough space on %s: need %s, only %s free."
                           % (place, human(total), human(free)))
        finished = copied = 0
        for i, job in enumerate(todo, 1):
            if self.cancel.is_set():
                break

            def on_bytes(n, base=finished, i=i, job=job):
                done = base + min(n, job.size)
                self.progress("%d of %d - %s   (%s of %s)" % (
                    i, len(todo), job.parts[-1], human(done), human(total)),
                    done / total if total else 0)

            on_bytes(0)
            try:
                target, exists = choose(job)
                if exists:
                    skipped += 1
                elif copy(job, target, on_bytes):
                    copied += 1
                else:
                    break
            except (AdbError, OSError) as e:
                problems.append("%s: %s" % ("/".join(job.parts), e))
                if run(["-s", serial, "get-state"]).stdout.strip() != "device":
                    problems.append("The phone was disconnected, so copying stopped.")
                    break
            finished += job.size
        summary = "%s: %d copied to %s" % (
            "Cancelled" if self.cancel.is_set() else "Done", copied, place)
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


if __name__ == "__main__":
    App().mainloop()
