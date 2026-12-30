"""File helpers. Nothing here overwrites or deletes a finished file in an output folder."""

import hashlib
import os
import re
import secrets
import stat
import unicodedata

CHUNK = 4 << 20
PART = re.compile(r"\.iphone-unpack-[0-9a-f]{16}\.part")
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
# Control characters, characters Windows refuses, and the ones that reverse the reading direction.
BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]')


def long_path(path):
    """Windows refuses paths over 260 characters without this prefix."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def cut_bytes(text, limit):
    return text.encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")


def safe_name(name, fallback="unnamed", limit=180):
    """One harmless file or folder name: no separators, no '..', not hidden, not too long."""
    name = unicodedata.normalize("NFC", BAD.sub("_", str(name or ""))).strip().rstrip(". ")
    if name.startswith("."):
        name = "_" + name[1:]
    if name.split(".")[0].strip().upper() in RESERVED:
        name = "_" + name
    base, ext = os.path.splitext(name)
    if len(ext.encode("utf-8", "replace")) > 20:
        base, ext = name, ""
    name = (cut_bytes(base, limit - len(ext.encode("utf-8", "replace"))) + cut_bytes(ext, 20)).rstrip(". ")
    return name or fallback


def add_suffix(name, suffix):
    base, ext = os.path.splitext(name)
    return f"{base}{suffix}{ext}"


def is_inside(path, root):
    """True when path, with every link followed, is root itself or below it."""
    path, root = os.path.realpath(path), os.path.realpath(root)
    try:
        return os.path.commonpath((os.path.normcase(path), os.path.normcase(root))) == os.path.normcase(root)
    except ValueError:  # different drives
        return False


def existing_parent(path):
    path = os.path.abspath(path)
    while not os.path.lexists(path):
        path = os.path.dirname(path)
    return path


def sha256(path, check=lambda: None):
    digest = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        while block := f.read(CHUNK):
            check()
            digest.update(block)
    return digest.hexdigest()


def write_part(source, folder, mtime_ns=None, check=lambda: None):
    """Copies source into folder under a temporary name. Returns (temporary path, SHA-256)."""
    part = os.path.join(folder, f".iphone-unpack-{secrets.token_hex(8)}.part")
    digest = hashlib.sha256()
    try:
        with open(long_path(source), "rb") as src, open(long_path(part), "xb") as dst:
            while block := src.read(CHUNK):
                check()
                digest.update(block)
                dst.write(block)
            dst.flush()
            os.fsync(dst.fileno())
        if mtime_ns:
            os.utime(long_path(part), ns=(mtime_ns, mtime_ns))
    except BaseException:
        remove_quietly(part)
        raise
    return part, digest.hexdigest()


def publish(part, target):
    """Gives a finished temporary file its real name. Raises FileExistsError if the name is taken."""
    part, target = long_path(part), long_path(target)
    if os.name == "nt":
        os.rename(part, target)  # on Windows this never replaces a file
        return
    try:
        os.link(part, target)
        os.unlink(part)
    except FileExistsError:
        raise
    except OSError:  # no hard links here (exFAT, some network shares): reserve the name first
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        os.replace(part, target)


def remove_quietly(path):
    try:
        os.unlink(long_path(path))
    except OSError:
        pass


class FolderIndex:
    """Which contents a folder already holds. Files are hashed only when a new file has the same size."""

    def __init__(self, folder, deep):
        self.by_size, self.hashes = {}, {}
        for here, dirs, names in os.walk(long_path(folder)):
            if not deep:
                dirs.clear()
            for name in names:
                path = os.path.join(here, name)
                if PART.fullmatch(name):  # left behind by a run that was killed
                    remove_quietly(path)
                    continue
                try:
                    info = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    self.by_size.setdefault(info.st_size, []).append(path)

    def has(self, size, digest, check=lambda: None):
        for path in self.by_size.get(size, ()):
            if path not in self.hashes:
                try:
                    self.hashes[path] = sha256(path, check)
                except OSError:
                    self.hashes[path] = None
            if self.hashes[path] == digest:
                return True
        return False

    def add(self, path, size, digest):
        path = long_path(path)
        self.by_size.setdefault(size, []).append(path)
        self.hashes[path] = digest
