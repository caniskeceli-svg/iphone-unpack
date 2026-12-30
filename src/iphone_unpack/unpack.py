"""Writes the selected files. Adds only; never overwrites or deletes a finished file."""

import hashlib
import os
import shutil
from collections import Counter

from . import Problem
from .files import FolderIndex, add_suffix, existing_parent, is_inside, long_path, publish, remove_quietly, sha256, write_part
from .settings import KINDS

SPARE = 500 * 10**6  # always leave this much free
SQLITE = b"SQLite format 3\0"


class DoneList:
    """What was already unpacked for one phone. Holds hashes only, no file or chat names."""

    def __init__(self, path):
        self.path, self.tokens, self.contents = path, set(), set()
        self.file = None
        if os.path.exists(path):
            with open(path, encoding="ascii", errors="replace") as f:
                for line in f:
                    fields = line.rstrip("\n").split(" ")
                    if line.endswith("\n") and len(fields) == 3:
                        self.tokens.add(fields[0])
                        self.contents.add((fields[1], fields[2]))

    @staticmethod
    def scope(item):
        return hashlib.sha256("/".join((item.kind, *item.scope)).encode("utf-8", "replace")).hexdigest()[:16]

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.file = open(self.path, "a", encoding="ascii")
        if self.file.tell():
            self.file.write("\n")  # ends a line that a power cut left unfinished
        return self

    def __exit__(self, *_):
        self.file.close()

    def add(self, item, digest):
        scope = self.scope(item)
        self.file.write(f"{item.entry.token} {scope} {digest}\n")
        self.file.flush()
        self.tokens.add(item.entry.token)
        self.contents.add((scope, digest))


def summary(items, done):
    """Counts for the preview. 'new' can drop later: the same content may already be in the folder."""
    out = {k: {"files": 0, "bytes": 0, "new": 0, "new_bytes": 0} for k in KINDS}
    for item in items:
        row = out[item.kind]
        row["files"] += 1
        row["bytes"] += item.entry.size
        if item.entry.token not in done.tokens:
            row["new"] += 1
            row["new_bytes"] += item.entry.size
    return out


def check_space(items, targets, temp):
    need, biggest = Counter(), max((i.entry.size for i in items), default=0)
    where = {}
    for kind, path in targets.items():
        parent = existing_parent(path)
        device = os.stat(parent).st_dev
        where[device] = parent
        need[device] += sum(i.entry.size for i in items if i.kind == kind)
    device = os.stat(temp).st_dev
    where.setdefault(device, temp)
    need[device] += biggest
    for device, size in need.items():
        free = shutil.disk_usage(where[device]).free
        if free < size + SPARE:
            raise Problem(f"Not enough space: {(size + SPARE) / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free "
                          f"at {where[device]}. Nothing was written.")


def unpack(backup, items, targets, done, temp, job):
    """targets: {kind: absolute folder}. Returns counts."""
    stats = {"new": 0, "new_bytes": 0, "already_there": 0, "failed": 0, "reasons": Counter()}
    todo = [i for i in items if i.entry.token not in done.tokens]
    stats["already_there"] = len(items) - len(todo)
    check_space(todo, targets, temp)
    indexes = {}
    job.update(step="Unpacking", done=0, total=len(todo))
    with done:
        for n, item in enumerate(todo):
            job.check()
            job.update(done=n)
            plain = os.path.join(temp, "file")
            try:
                backup.extract(item.entry, plain, job.check)
                with open(plain, "rb") as f:
                    if item.kind == "whatsapp" and f.read(16) == SQLITE:
                        done.add(item, "0" * 64)  # a database without the usual name: never wanted
                        continue
                size, digest = os.path.getsize(plain), sha256(plain, job.check)
                scope = os.path.join(targets[item.kind], *item.scope)
                if (item.kind, item.scope) not in indexes:
                    indexes[item.kind, item.scope] = FolderIndex(scope, item.deep)
                index = indexes[item.kind, item.scope]
                if (done.scope(item), digest) in done.contents or index.has(size, digest, job.check):
                    stats["already_there"] += 1
                else:
                    path = _place(plain, item, targets[item.kind], digest, job)
                    index.add(path, size, digest)
                    stats["new"] += 1
                    stats["new_bytes"] += size
                done.add(item, digest)
            except (OSError, ValueError, KeyError) as error:
                stats["failed"] += 1
                stats["reasons"][type(error).__name__] += 1
                if isinstance(error, OSError) and shutil.disk_usage(existing_parent(targets[item.kind])).free < 10**7:
                    raise Problem("The disk is full. What was unpacked so far is safe.") from None
            finally:
                remove_quietly(plain)
        job.update(done=len(todo))
    stats["reasons"] = dict(stats["reasons"])
    return stats


def _place(plain, item, target, digest, job):
    folder = os.path.join(target, *item.folder)
    if not is_inside(folder, target):
        raise ValueError("unsafe path")
    os.makedirs(long_path(folder), exist_ok=True)
    if not is_inside(folder, target):  # a link that appeared in between
        raise ValueError("unsafe path")
    part, written = write_part(plain, folder, item.entry.mtime * 10**9, job.check)
    try:
        if written != digest:
            raise OSError("written file differs")
        short = item.entry.id[:8]
        for n in range(1000):
            name = item.name if n == 0 else add_suffix(item.name, f"_{short}" + (f"_{n}" if n > 1 else ""))
            path = os.path.join(folder, name)
            try:
                publish(part, path)
                return path
            except FileExistsError:
                continue
        raise OSError("no free name")
    except BaseException:
        remove_quietly(part)
        raise
