"""The answers given on the setup page: where files go. Never holds a password."""

import hashlib
import json
import os
import re
import secrets
import shutil
from dataclasses import dataclass

from . import Problem
from .files import existing_parent, is_inside, safe_name

KINDS = {
    "photos": "Photos and videos",
    "whatsapp": "WhatsApp files",
    "files": "Voice memos and documents",
}
LAYOUTS = {"month": "One folder per month", "year": "One folder per year", "flat": "All in one folder"}


@dataclass(frozen=True)
class Roots:
    backups: str
    output: str
    data: str
    copy: str | None = None
    container: bool = False  # refuse folders that would be lost with the container


def clean_folder(text):
    """'Photos/Sam' style path below a root. Anything that could point elsewhere is refused."""
    if not isinstance(text, str) or len(text) > 400:
        raise Problem("That is not a folder name.")
    text = text.strip()
    if text.startswith("/") or "\\" in text or ":" in text:
        raise Problem("Type a folder below the one shown, for example Photos/Sam.")
    parts = [p.strip() for p in text.split("/") if p.strip()]
    for part in parts:
        if safe_name(part) != part:
            raise Problem(f"The folder name \"{part[:60]}\" cannot be used.")
    return "/".join(parts)


def device_key(device):
    if re.fullmatch(r"[0-9A-Za-z-]{8,64}", device):
        return device
    return "id-" + hashlib.sha256(device.encode("utf-8", "replace")).hexdigest()[:32]


def default_folders():
    env = os.environ.get
    return {
        "photos": env("IPHONE_UNPACK_PHOTOS", "Photos"),
        "whatsapp": env("IPHONE_UNPACK_WHATSAPP", "WhatsApp"),
        "files": env("IPHONE_UNPACK_FILES", "Documents"),
    }


def suggestion():
    return {"copy": {"on": None, "folder": ""}, "layout": "month",
            **{k: {"on": True, "folder": f} for k, f in default_folders().items()}}


def _choices(raw):
    if not isinstance(raw, dict):
        raise Problem("The answers are missing.")
    layout = raw.get("layout")
    if layout not in LAYOUTS:
        raise Problem("Choose how photos are sorted: by month, by year or in one folder.")
    out = {"layout": layout}
    for kind, title in KINDS.items():
        one = raw.get(kind)
        if not isinstance(one, dict) or not isinstance(one.get("on"), bool):
            raise Problem(f"Choose yes or no for: {title}.")
        out[kind] = {"on": one["on"], "folder": clean_folder(one.get("folder") or "")}
    return out


def _overlap(a, b):
    a, b = (os.path.normcase(os.path.realpath(p)) for p in (a, b))
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep) or b.startswith(a.rstrip(os.sep) + os.sep)


class Settings:
    def __init__(self, roots):
        self.roots = roots
        self.path = os.path.join(roots.data, "settings.json")
        self.data = None
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.data = json.load(f)
                self.data["copy"]["on"], self.data["defaults"]["photos"], self.data["devices"].items()
            except (ValueError, KeyError, TypeError, AttributeError):
                raise Problem(f"The settings file {self.path} is damaged. Rename it and start again.") from None

    @property
    def ready(self):
        return self.data is not None

    def require(self):
        if not self.ready:
            raise Problem("Finish the setup first: choose where your files should go.")

    def target(self, which, folder):
        root = self.roots.copy if which == "copy" else self.roots.output
        if not root:
            raise Problem("No folder for second copies is connected. See the README: mount one at /copy.")
        if not os.path.isdir(root):
            raise Problem(f"The folder {root} does not exist. If it is on another disk, connect that disk; otherwise create the folder.")
        path = os.path.join(root, *clean_folder(folder).split("/")) if folder else root
        if not is_inside(path, root):
            raise Problem("That folder leads outside the connected folder.")
        if _overlap(path, self.roots.backups) or _overlap(path, self.roots.data):
            raise Problem("Choose a folder apart from the backups folder and the app's own data folder.")
        return path

    def check(self, which, folder):
        """Tries a folder without creating it: writable, free space, same disk as the backups?"""
        result = {"path": "", "ok": False, "problem": "", "free": None, "same_disk": False}
        try:
            path = result["path"] = self.target(which, folder)
            parent = existing_parent(path)
            if not os.path.isdir(parent):
                raise Problem(f"{parent} is a file, not a folder.")
            info = os.stat(parent)
            if self.roots.container and info.st_dev == os.stat("/").st_dev:
                raise Problem("This folder is not connected to a disk of the server. "
                              "Files put here would be lost with the next update.")
            probe = os.path.join(parent, f".iphone-unpack-{secrets.token_hex(8)}.part")
            try:
                with open(probe, "xb") as f:
                    f.write(b"test")
                os.unlink(probe)
            except OSError as error:
                raise Problem(f"This folder cannot be written to ({error.strerror}).") from None
            result["free"] = shutil.disk_usage(parent).free
            result["same_disk"] = info.st_dev == os.stat(self.roots.backups).st_dev
            result["ok"] = True
        except Problem as problem:
            result["problem"] = str(problem)
        except OSError as error:
            result["problem"] = f"This folder cannot be used ({error.strerror})."
        return result

    def _check_choices(self, choices):
        checks = {k: self.check("output", choices[k]["folder"]) for k in KINDS if choices[k]["on"]}
        good = [k for k in checks if checks[k]["ok"]]
        for i, a in enumerate(good):
            for b in good[i + 1:]:
                if _overlap(checks[a]["path"], checks[b]["path"]):
                    checks[b].update(ok=False, problem=f"Use a separate folder: this one overlaps with {KINDS[a]}.")
        return checks

    def check_setup(self, raw):
        """-> (cleaned answers, {name: check}). Writes nothing that stays."""
        choices = _choices(raw)
        copy = raw.get("copy")
        if not isinstance(copy, dict) or not isinstance(copy.get("on"), bool):
            raise Problem("Choose whether you want a second copy of the backup: yes or no.")
        choices["copy"] = {"on": copy["on"], "folder": clean_folder(copy.get("folder") or "")}
        checks = self._check_choices(choices)
        if copy["on"]:
            checks["copy"] = self.check("copy", choices["copy"]["folder"])
        return choices, checks

    def check_device(self, raw):
        choices = _choices(raw)
        return choices, self._check_choices(choices)

    @staticmethod
    def _stop_on_problem(checks):
        for name, check in checks.items():
            if not check["ok"]:
                raise Problem(f"{KINDS.get(name, 'Second copy')}: {check['problem']}")

    def save_setup(self, raw):
        choices, checks = self.check_setup(raw)
        self._stop_on_problem(checks)
        devices = self.data["devices"] if self.ready else {}
        copy = choices.pop("copy")
        self._write({"version": 1, "copy": copy, "defaults": choices, "devices": devices})
        return checks

    def save_device(self, device, name, raw):
        self.require()
        choices, checks = self.check_device(raw)
        self._stop_on_problem(checks)
        devices = self.data["devices"] | {device_key(device): choices | {"name": name[:100]}}
        self._write(self.data | {"devices": devices})
        return checks

    def device(self, device):
        return self.data["devices"].get(device_key(device)) if self.ready else None

    def device_suggestion(self, device, name):
        """The saved answers, or the defaults with a subfolder named after the phone."""
        saved = self.device(device)
        if saved:
            return saved
        if not self.ready:
            return None
        defaults, own = self.data["defaults"], safe_name(name, "iPhone", 80)
        taken = {d[k]["folder"].casefold() for d in self.data["devices"].values() for k in KINDS}
        if any(f"{defaults[k]['folder']}/{own}".strip("/").casefold() in taken for k in KINDS):
            own = f"{own} {device_key(device)[-4:]}"
        return {"layout": defaults["layout"],
                **{k: {"on": defaults[k]["on"], "folder": f"{defaults[k]['folder']}/{own}".strip("/")} for k in KINDS}}

    def _write(self, data):
        temp = self.path + ".new"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.path)
        self.data = data
