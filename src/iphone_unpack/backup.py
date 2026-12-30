"""Reads one iPhone or iPad backup, encrypted or not. Never writes into the backup."""

import os
import plistlib
import shutil
import sqlite3
import struct
from dataclasses import dataclass

from iphone_backup_decrypt import utils

from . import Problem
from .files import CHUNK

MAX_RECORD = 100 * 1024  # a normal file record is 1 to 3 KB


@dataclass(frozen=True)
class Entry:
    id: str
    domain: str
    path: str
    size: int
    mtime: int
    key: bytes | None
    key_class: int

    @property
    def token(self):
        """Tells a changed or replaced file apart from the one seen in an earlier backup."""
        return f"{self.id}-{self.size}-{self.mtime}"


def read_plist(path):
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, OverflowError, struct.error, plistlib.InvalidFileException):
        return {}
    except Exception:  # expat errors for broken XML
        return {}


def describe(folder):
    """Name, date and state of a backup, without a password."""
    manifest = read_plist(os.path.join(folder, "Manifest.plist"))
    lockdown = manifest.get("Lockdown") if isinstance(manifest.get("Lockdown"), dict) else {}
    status = read_plist(os.path.join(folder, "Status.plist"))
    date = manifest.get("Date")
    return {
        "device": str(lockdown.get("UniqueDeviceID") or os.path.basename(folder)),
        "name": str(lockdown.get("DeviceName") or "iPhone"),
        "ios": str(lockdown.get("ProductVersion") or ""),
        "date": date.strftime("%Y-%m-%d %H:%M UTC") if hasattr(date, "strftime") else "",
        "encrypted": bool(manifest.get("IsEncrypted")),
        "complete": bool(manifest) and status.get("SnapshotState", "finished") == "finished",
    }


def is_backup(folder):
    return all(os.path.isfile(os.path.join(folder, n)) for n in ("Manifest.plist", "Manifest.db"))


def can_read(path):
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def find_backups(root, depth=3):
    """-> ({path relative to root: description}, [folders that cannot be read]), a few folders deep."""
    found, closed = {}, []

    def look(folder, left):
        if is_backup(folder):
            if not all(can_read(os.path.join(folder, n)) for n in ("Manifest.plist", "Manifest.db")):
                closed.append(folder)
                return
            found[os.path.relpath(folder, root).replace(os.sep, "/")] = describe(folder) | {"folder": folder}
            return
        if left == 0:
            return
        try:
            with os.scandir(folder) as entries:
                below = sorted(e.path for e in entries if e.is_dir(follow_symlinks=False) and not e.name.startswith("."))
        except OSError:
            closed.append(folder)
            return
        for path in below:
            look(path, left - 1)

    look(str(root), depth)
    return found, closed


class Backup:
    """Use as a context manager. temp must be a private folder; the caller removes it."""

    def __init__(self, folder, password, temp):
        self.folder, self.temp = folder, temp
        self.keybag = self.db = None
        manifest = read_plist(os.path.join(folder, "Manifest.plist"))
        if not manifest or not is_backup(folder):
            raise Problem("This folder does not hold a readable backup.")
        if not describe(folder)["complete"]:
            raise Problem("This backup is not finished. Make the backup again, then unpack it.")
        plain = os.path.join(temp, "Manifest.db")
        source = os.path.join(folder, "Manifest.db")
        self.encrypted = bool(manifest.get("IsEncrypted"))
        if self.encrypted:
            if not password:
                raise Problem("This backup is encrypted. Type its password.")
            try:
                self.keybag = utils.BackupKeyBag(manifest["BackupKeyBag"])
                unlocked = self.keybag.unlock_with_passphrase(password.encode("utf-8"))
            except Exception as error:
                raise Problem(f"The backup's key data cannot be read ({type(error).__name__}).") from None
            if not unlocked:
                raise Problem("The password is wrong.")
            try:
                key_class = struct.unpack("<l", manifest["ManifestKey"][:4])[0]
                key = self.keybag.unwrap_key_for_class(key_class, manifest["ManifestKey"][4:])
                utils.aes_decrypt_chunked(in_filename=source, key=key, out_filepath=plain)
            except Exception as error:
                raise Problem(f"The backup's file list cannot be decrypted ({type(error).__name__}).") from None
        else:
            shutil.copyfile(source, plain)
        try:
            self.db = sqlite3.connect(plain)
            self.db.execute("SELECT fileID, domain, relativePath, flags, file FROM Files LIMIT 1").fetchall()
        except sqlite3.Error:
            self.close()
            raise Problem("The backup's file list is damaged.") from None
        self.unreadable = set()  # ids of list entries that make no sense
        self.notes, self.problems = [], []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def entries(self, domain_like, path_like="%"):
        rows = self.db.execute(
            "SELECT fileID, domain, relativePath, file FROM Files WHERE flags = 1 AND domain LIKE ? "
            "AND relativePath LIKE ? ORDER BY fileID", (domain_like, path_like))
        for file_id, domain, path, record in rows:
            try:
                if len(record) > MAX_RECORD:
                    raise ValueError("record too large")
                info = utils.FilePlist(record)
                entry = Entry(file_id, domain, path, info.filesize, int(info.mtime or 0),
                              info.encryption_key, info.protection_class)
                utils.backup_file_path(self.folder, file_id)  # refuses ids that are not 40 hex digits
            except Exception:
                self.unreadable.add(str(file_id))
                continue
            yield entry

    def has(self, domain, path):
        return self.db.execute("SELECT 1 FROM Files WHERE domain = ? AND relativePath = ?", (domain, path)).fetchone() is not None

    def extract(self, entry, target, check=lambda: None, live=False):
        """Writes the plain content of one file to target, which must be in the private temp folder.
        live: a database that was in use during the backup; only for those the listed size may be wrong."""
        source = utils.backup_file_path(self.folder, entry.id)
        if entry.size == 0 and (entry.key is None or not os.path.exists(source)):
            open(target, "wb").close()
        elif self.encrypted:
            if entry.key is None:
                raise ValueError("no key for this file")
            key = self.keybag.unwrap_key_for_class(entry.key_class, entry.key)
            utils.aes_decrypt_chunked(in_filename=source, key=key, out_filepath=target)
        else:
            with open(source, "rb") as src, open(target, "wb") as dst:
                while block := src.read(CHUNK):
                    check()
                    dst.write(block)
        # A cut encrypted file can still end in valid-looking padding, so the size decides.
        if not live and os.path.getsize(target) < entry.size:
            raise ValueError("file is cut short")
