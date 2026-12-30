"""Ties settings, backups and jobs together. Used by both the web page and the command line."""

import os
import shutil
import tempfile
import threading
import time

from . import Cancelled, Problem, usb
from .backup import Backup, find_backups
from .copying import copy_backup
from .files import is_inside
from .selection import select
from .settings import KINDS, LAYOUTS, Settings, device_key, suggestion
from .unpack import DoneList, summary, unpack


class Job:
    def __init__(self, title):
        self.title, self.state = title, "running"
        self.step, self.done, self.total = "Starting", 0, 0
        self.message, self.result = "", None
        self.on_cancel = None
        self._cancel = threading.Event()

    @property
    def cancelled(self):
        return self._cancel.is_set()

    def check(self):
        if self.cancelled:
            raise Cancelled

    def cancel(self):
        self._cancel.set()
        if stop := self.on_cancel:
            stop()

    def update(self, **values):
        for name, value in values.items():
            setattr(self, name, value)

    def view(self):
        return {k: getattr(self, k) for k in ("title", "state", "step", "done", "total", "message", "result")} | {
            "cancelling": self.cancelled and self.state == "running"}


class FileLock:
    """One job at a time, also between the web page and the command line."""

    def __init__(self, path):
        self.path, self.file = path, None

    def __enter__(self):
        self.file = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise Problem("Another job is running. Wait for it or cancel it.") from None
        return self

    def __exit__(self, *_):
        self.file.close()


class App:
    def __init__(self, roots):
        os.makedirs(roots.data, exist_ok=True)
        if not os.path.isdir(roots.backups):
            raise Problem(f"The backups folder {roots.backups} does not exist. Create it, or run: iphone-unpack setup")
        self.roots = roots
        self.settings = Settings(roots)
        self.job = None
        self._start = threading.Lock()

    # ------------------------------------------------------------ jobs
    def run(self, job, work):
        """Runs work(job) here and records how it ended. Unexpected errors show their type only."""
        try:
            with FileLock(os.path.join(self.roots.data, "job.lock")):
                job.result = work(job)
            job.state = "problems" if job.message else "done"
        except Cancelled as cancelled:
            job.state, job.message = "cancelled", str(cancelled) or "Cancelled. What was finished before stays."
        except Problem as problem:
            job.state, job.message = "failed", str(problem)
        except Exception as error:
            job.state, job.message = "failed", f"Unexpected error ({type(error).__name__})."
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {job.title}: {job.state}", flush=True)
        return job

    def start(self, title, work):
        with self._start:
            if self.job and self.job.state == "running":
                raise Problem("Another job is running. Wait for it or cancel it.")
            self.job = Job(title)
            threading.Thread(target=self.run, args=(self.job, work), daemon=True).start()
            return self.job

    # ------------------------------------------------------------ backups
    def backups(self):
        return find_backups(self.roots.backups)[0]

    def backup(self, backup_id):
        found = self.backups().get(backup_id) if isinstance(backup_id, str) else None
        if not found:
            raise Problem("This backup is not there any more.")
        return found

    def _private_temp(self):
        """A folder only this program can read. Leftovers of a killed run go first; the lock makes that safe."""
        base = os.path.join(self.roots.data, "temp")
        shutil.rmtree(base, ignore_errors=True)
        os.makedirs(base, mode=0o700, exist_ok=True)
        return tempfile.TemporaryDirectory(dir=base, prefix="job-")

    def _choices(self, found):
        self.settings.require()
        choices = self.settings.device(found["device"])
        if not choices:
            raise Problem(f"Choose first where the files of \"{found['name']}\" should go.")
        if not any(choices[k]["on"] for k in KINDS):
            raise Problem("Everything is switched off for this phone, so there is nothing to unpack.")
        return choices

    def _done_list(self, device):
        return DoneList(os.path.join(self.roots.data, "unpacked", device_key(device) + ".txt"))

    def preview(self, backup_id, password):
        found = self.backup(backup_id)
        choices = self._choices(found)

        def work(job):
            job.update(step="Opening the backup")
            with self._private_temp() as temp, Backup(found["folder"], password, temp) as backup:
                job.check()
                job.update(step="Counting files")
                counts = summary(select(backup, choices, temp), self._done_list(found["device"]))
                self._report(backup, job)
                return {"preview": counts, "notes": backup.notes, "backup": backup_id}
        return work

    def unpack(self, backup_id, password):
        found = self.backup(backup_id)
        choices = self._choices(found)

        def work(job):
            targets = {}
            for kind in KINDS:
                if choices[kind]["on"]:
                    check = self.settings.check("output", choices[kind]["folder"])
                    if not check["ok"]:
                        raise Problem(f"{KINDS[kind]}: {check['problem']}")
                    targets[kind] = check["path"]
            job.update(step="Opening the backup")
            with self._private_temp() as temp, Backup(found["folder"], password, temp) as backup:
                job.check()
                job.update(step="Counting files")
                items = select(backup, choices, temp)
                stats = unpack(backup, items, targets, self._done_list(found["device"]), temp, job)
                result = {"unpacked": stats, "notes": backup.notes, "backup": backup_id}
                self._report(backup, job)
            if stats["failed"]:
                self._add(job, f"{stats['failed']} files could not be unpacked. They are tried again next time.")
            self._second_copy(found["folder"], job, result)
            return result
        return work

    @staticmethod
    def _add(job, text):
        """A job with a message ends as 'problems', not as 'done'."""
        job.message = f"{job.message} {text}".strip()

    def _report(self, backup, job):
        for problem in backup.problems:
            self._add(job, problem)
        if backup.unreadable:
            self._add(job, f"{len(backup.unreadable)} entries in the backup's file list could not be read, so those files are missing.")

    def _copy_target(self, folder):
        self.settings.require()
        copy = self.settings.data["copy"]
        if not copy["on"]:
            return None
        check = self.settings.check("copy", copy["folder"])
        if not check["ok"]:
            raise Problem(check["problem"])
        return os.path.join(check["path"], device_key(os.path.basename(os.path.normpath(folder))))

    def _second_copy(self, folder, job, result):
        """After other work: a failure here must be loud, but does not undo that work."""
        try:
            if target := self._copy_target(folder):
                result["copy"] = self._copy_now(folder, target, job)
        except (Problem, OSError) as error:
            reason = str(error) if isinstance(error, Problem) else f"{type(error).__name__}: {error.strerror}"
            self._add(job, f"The second copy FAILED: {reason}")

    def _copy_now(self, folder, target, job):
        made = copy_backup(folder, target, job)
        if made["damaged"]:
            self._add(job, f"{made['damaged']} files in the previous second copy are damaged. The new copy has good ones. "
                           "Check that disk.")
        return made

    def copy(self, backup_id):
        folder = self.backup(backup_id)["folder"]
        self.settings.require()
        if not self.settings.data["copy"]["on"]:
            raise Problem("The second copy is switched off. Turn it on in Settings.")

        def work(job):
            return {"copy": self._copy_now(folder, self._copy_target(folder), job)}
        return work

    def phones(self):
        return [p | {"existing": usb.existing(p["device"], self.roots.backups)} for p in usb.phones()]

    def make_backup(self, udid, full, update_existing=False, copy_first=False):
        self.settings.require()
        there = usb.existing(udid, self.roots.backups)
        if there and not update_existing:
            raise Problem("There is already a backup of this phone. A new run updates it in place, and if that run is "
                          "interrupted the backup cannot be used until a later run finishes. Confirm that you want this "
                          "(on the command line: --update-existing), and make a second copy first if you can (--copy-first).")
        if copy_first and not self.settings.data["copy"]["on"]:
            raise Problem("The second copy is switched off. Turn it on in Settings.")

        def work(job):
            old = os.path.join(self.roots.backups, udid)
            if copy_first and there == "complete":  # a failure here stops the job before the old backup is touched
                self._copy_now(old, self._copy_target(old), job)
            folder = usb.make_backup(udid, self.roots.backups, bool(full), job)
            result = {"backup_made": os.path.basename(folder)}
            self._second_copy(folder, job, result)
            return result
        return work

    # ------------------------------------------------------------ what the page shows
    def folders(self, which):
        """Existing folders, two levels deep, as suggestions."""
        root = self.roots.copy if which == "copy" else self.roots.output
        out = []
        if not root or not os.path.isdir(root):
            return out

        def look(folder, left):
            try:
                with os.scandir(folder) as entries:
                    below = sorted((e for e in entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                                   key=lambda e: e.name)
            except OSError:
                return
            for e in below[:100]:
                if is_inside(e.path, root):
                    out.append(os.path.relpath(e.path, root).replace(os.sep, "/"))
                    if left:
                        look(e.path, left - 1)
        look(root, 1)
        return out[:500]

    def state(self):
        backups = []
        found, closed = find_backups(self.roots.backups)
        for backup_id, b in found.items():
            backups.append({"id": backup_id, **{k: b[k] for k in ("device", "name", "ios", "date", "encrypted", "complete")},
                            "ready": self.settings.device(b["device"]) is not None,
                            "choices": self.settings.device_suggestion(b["device"], b["name"])})
        return {
            "ready": self.settings.ready,
            "settings": self.settings.data and {k: self.settings.data[k] for k in ("copy", "defaults")},
            "suggestion": suggestion(),
            "kinds": KINDS,
            "layouts": LAYOUTS,
            "roots": {"backups": self.roots.backups, "output": self.roots.output, "copy": self.roots.copy},
            "backups": backups,
            "unreadable": closed,
            "usb": "off" if usb.switched_off() else "missing" if usb.missing() else "ready",
            "job": self.job.view() if self.job else None,
        }
