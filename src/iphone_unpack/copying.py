"""Makes a dated, verified second copy of a whole backup.

<copy folder>/<date>/<backup folder>/...   and <date>/SHA256SUMS (check it with: sha256sum -c SHA256SUMS)
Files that did not change since the last copy share its disk space through hard links where the disk allows it.
Each of those is read again and compared with its recorded hash first; a damaged one is copied fresh from the backup.
"""

import os
import re
import shutil
import stat
from datetime import datetime

from . import Problem
from .files import long_path, publish, remove_quietly, sha256, write_part
from .unpack import SPARE

DATED = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}(_\d+)?")
SUMS = "SHA256SUMS"


def tree(root):
    """{relative path: (size, time)}. Times are cut to microseconds: disks store them with different precision."""
    out, stack = {}, [""]
    while stack:
        here = stack.pop()
        with os.scandir(long_path(os.path.join(root, here))) as entries:
            for e in entries:
                rel = f"{here}/{e.name}" if here else e.name
                info = e.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(rel)
                elif stat.S_ISREG(info.st_mode):
                    out[rel] = (info.st_size, info.st_mtime_ns // 1000)
    return out


def read_sums(folder, top):
    """{relative path: hash} of a finished copy."""
    out = {}
    try:
        with open(long_path(os.path.join(folder, SUMS)), encoding="utf-8") as f:
            for line in f:
                digest, _, path = line.rstrip("\n").partition("  ")
                if path.startswith(top + "/"):
                    out[path[len(top) + 1:]] = digest
    except OSError:
        pass
    return out


def copy_backup(source, target, job):
    """Raises Problem when anything does not match. Only a complete, verified copy gets its final name."""
    top = os.path.basename(os.path.normpath(source))
    job.update(step="Second copy: comparing", done=0, total=0)
    os.makedirs(long_path(target), exist_ok=True)
    names = sorted(os.listdir(long_path(target)))
    finished = [n for n in names if DATED.fullmatch(n) and os.path.isfile(os.path.join(target, n, SUMS))
                and os.path.isdir(os.path.join(target, n, top))]
    want = tree(source)
    old_top, old, old_sums = None, {}, {}
    if finished:
        last = os.path.join(target, finished[-1])
        old_top, old, old_sums = os.path.join(last, top), tree(os.path.join(last, top)), read_sums(last, top)
    link = {r for r in want if old.get(r) == want[r] and r in old_sums}
    damaged = set()
    job.update(step="Second copy: checking the previous one", done=0, total=len(link))
    for n, rel in enumerate(sorted(link)):
        job.check()
        job.update(done=n)
        try:
            good = sha256(os.path.join(old_top, rel), job.check) == old_sums[rel]
        except OSError:
            good = False
        if not good:
            damaged.add(rel)
    link -= damaged
    if finished and len(link) == len(want) == len(old):
        return {"folder": last, "copied": 0, "shared": 0, "checked": len(want), "damaged": 0, "unchanged": True}

    unfinished = [n for n in names if n.endswith(".partial") and DATED.fullmatch(n.removesuffix(".partial"))]
    work = os.path.join(target, unfinished[-1] if unfinished
                        else datetime.now().strftime("%Y-%m-%d_%H%M%S") + ".partial")
    work_top = os.path.join(work, top)
    os.makedirs(long_path(work_top), exist_ok=True)
    have = tree(work_top)
    for rel in [r for r in have if have[r] != want.get(r)]:  # only inside our own unfinished copy
        remove_quietly(os.path.join(work_top, rel))
        del have[rel]
    need = sum(size for r, (size, _) in want.items() if r not in link and r not in have)
    free = shutil.disk_usage(target).free
    if free < need + SPARE:
        raise Problem(f"Not enough space for the second copy: {(need + SPARE) / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free.")

    job.update(step="Second copy: copying", done=0, total=len(want))
    sums, verify, shared, copied = {}, [], 0, 0
    for n, rel in enumerate(sorted(want)):
        job.check()
        job.update(done=n)
        src, dst = os.path.join(source, rel), os.path.join(work_top, rel)
        if rel in have:
            sums[rel] = sha256(src, job.check)
            verify.append(rel)
            continue
        os.makedirs(long_path(os.path.dirname(dst)), exist_ok=True)
        if rel in link:
            try:
                os.link(long_path(os.path.join(old_top, rel)), long_path(dst))
                sums[rel] = old_sums[rel]
                shared += 1
                continue
            except OSError:
                pass  # no hard links on this disk: copy it
        part, sums[rel] = write_part(src, os.path.dirname(dst), os.stat(long_path(src)).st_mtime_ns, job.check)
        publish(part, dst)
        verify.append(rel)
        copied += 1

    job.update(step="Second copy: checking", done=0, total=len(verify))
    for n, rel in enumerate(verify):
        job.check()
        job.update(done=n)
        if sha256(os.path.join(work_top, rel), job.check) != sums[rel]:
            remove_quietly(os.path.join(work_top, rel))  # so that the next try copies it again
            raise Problem("The second copy does not match the original. Check the disk, then try again.")
    if tree(source) != want:
        raise Problem("The backup changed while it was being copied. Try again when no backup is running.")
    if {r: v[0] for r, v in tree(work_top).items()} != {r: v[0] for r, v in want.items()}:
        raise Problem("The second copy is not complete. Try again.")
    with open(long_path(os.path.join(work, SUMS)), "w", encoding="utf-8", newline="\n") as f:
        f.writelines(f"{sums[rel]}  {top}/{rel}\n" for rel in sorted(sums))
        f.flush()
        os.fsync(f.fileno())
    final = work.removesuffix(".partial")
    n = 1
    while os.path.lexists(final):
        final = f"{work.removesuffix('.partial')}_{n}"
        n += 1
    os.rename(long_path(work), long_path(final))
    return {"folder": final, "copied": copied, "shared": shared, "checked": len(want), "damaged": len(damaged), "unchanged": False}
