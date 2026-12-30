"""Command line. Without the web page: list, setup, device, preview, unpack, copy, phones, backup."""

import argparse
import getpass
import os
import signal
import sys
import threading

from . import Problem, __version__, usb
from .app import App, Job
from .backup import find_backups
from .server import serve
from .settings import KINDS, LAYOUTS, Roots, suggestion


def gb(size):
    return f"{size / 1e9:.2f} GB"


def add_choices(parser):
    parser.add_argument("--layout", choices=LAYOUTS, help="photo folders by month, by year or flat")
    for kind, title in KINDS.items():
        group = parser.add_mutually_exclusive_group()
        group.add_argument(f"--{kind}", metavar="FOLDER", help=f"{title}: folder below the output folder")
        group.add_argument(f"--no-{kind}", action="store_true", help=f"{title}: do not unpack")


def parser():
    env = os.environ.get
    p = argparse.ArgumentParser(prog="iphone-unpack", description="Turn an iPhone or iPad backup into ordinary folders.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--backups", default=env("IPHONE_UNPACK_BACKUPS"), help="folder that holds the backups")
    p.add_argument("--output", default=env("IPHONE_UNPACK_OUTPUT"), help="files are unpacked below this folder")
    p.add_argument("--copies", default=env("IPHONE_UNPACK_COPIES"), help="second copies go below this folder (optional)")
    p.add_argument("--data", default=env("IPHONE_UNPACK_DATA"), help="this program's own folder: settings and lists")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="open the web page")
    s.add_argument("--address", default=env("IPHONE_UNPACK_ADDRESS", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(env("IPHONE_UNPACK_PORT", "8480")))
    sub.add_parser("list", help="show the backups")
    s = sub.add_parser("setup", help="answer the setup questions")
    group = s.add_mutually_exclusive_group()
    group.add_argument("--copy", metavar="FOLDER", help="make a second copy below the copies folder ('.' for the folder itself)")
    group.add_argument("--no-copy", action="store_true", help="no second copy")
    add_choices(s)
    s = sub.add_parser("device", help="choose where one phone's files go")
    s.add_argument("backup")
    add_choices(s)
    for name, text in (("preview", "count what would be unpacked, write nothing"), ("unpack", "unpack new files")):
        s = sub.add_parser(name, help=text)
        s.add_argument("backup", help="name shown by 'list'")
        s.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    sub.add_parser("copy", help="make the second copy now").add_argument("backup")
    sub.add_parser("phones", help="show phones on USB")
    sub.add_parser("pair", help="connect to a phone").add_argument("device")
    s = sub.add_parser("backup", help="back up a phone on USB")
    s.add_argument("device")
    s.add_argument("--update-existing", action="store_true",
                   help="allow updating this phone's existing backup in place; it is unusable while a run is unfinished")
    s.add_argument("--copy-first", action="store_true", help="make the second copy of the existing backup first")
    s.add_argument("--full", action="store_true", help="copy everything again instead of only what changed")
    return p


def ask(question, default):
    return input(f"{question} [{default}]: ").strip() or default


def ask_yes(question, default):
    while True:
        answer = ask(question + " (yes/no)", "" if default is None else "yes" if default else "no").lower()
        if answer in ("yes", "y", "no", "n"):
            return answer[0] == "y"


def choices(args, start, with_copy):
    """Answers from the options, or asked one by one when there are none."""
    raw = {k: dict(v) if isinstance(v, dict) else v for k, v in start.items()}
    given = args.layout or any(getattr(args, k) is not None or getattr(args, f"no_{k}") for k in KINDS)
    if with_copy:
        given = given or args.copy is not None or args.no_copy
    if given:
        for kind in KINDS:
            if getattr(args, f"no_{kind}"):
                raw[kind]["on"] = False
            elif getattr(args, kind) is not None:
                raw[kind] = {"on": True, "folder": getattr(args, kind)}
        raw["layout"] = args.layout or raw["layout"]
        if with_copy and args.no_copy:
            raw["copy"]["on"] = False
        elif with_copy and args.copy is not None:
            raw["copy"] = {"on": True, "folder": "" if args.copy == "." else args.copy}
        return raw
    if not sys.stdin.isatty():
        return raw
    if with_copy:
        raw["copy"]["on"] = ask_yes("Do you want a second copy of the iPhone backup somewhere else?", raw["copy"]["on"])
        if raw["copy"]["on"]:
            raw["copy"]["folder"] = ask("  Folder below the copies folder (empty: the folder itself)", raw["copy"]["folder"])
    for kind, title in KINDS.items():
        raw[kind]["on"] = ask_yes(f"Unpack {title.lower()}?", raw[kind]["on"])
        if raw[kind]["on"]:
            raw[kind]["folder"] = ask("  Folder below the output folder", raw[kind]["folder"])
    while (layout := ask(f"Sort photos by ({', '.join(LAYOUTS)})", raw["layout"])) not in LAYOUTS:
        pass
    return raw | {"layout": layout}


def print_checks(checks):
    for name, check in checks.items():
        print(f"{KINDS.get(name, 'Second copy')}: {check['path']}"
              + (f", {gb(check['free'])} free" if check["ok"] else f", PROBLEM: {check['problem']}"))
        if name == "copy" and check["same_disk"]:
            print("  WARNING: this is the same disk as the backup. A copy here does not help when that disk fails.")


def show_result(job):
    result = job.result or {}
    for kind, row in result.get("preview", {}).items():
        print(f"{KINDS[kind]}: {row['files']} files, {gb(row['bytes'])}; not unpacked yet: up to {row['new']}, {gb(row['new_bytes'])}")
    if "unpacked" in result:
        u = result["unpacked"]
        print(f"New: {u['new']} files, {gb(u['new_bytes'])}. Already there: {u['already_there']}. Failed: {u['failed']}.")
    if "copy" in result:
        c = result["copy"]
        print(f"Second copy: {c['folder']}" + (" (nothing changed)" if c["unchanged"] else
              f", {c['copied']} files copied, {c['shared']} unchanged files shared") + f". Checked: {c['checked']} files.")
    for note in result.get("notes", ()):
        print("Note:", note)
    if job.message:
        print(job.message, file=sys.stderr)


def run_job(app, title, work):
    """Ctrl+C cancels cleanly. The last line shows progress on a terminal."""
    job = Job(title)
    signal.signal(signal.SIGINT, lambda *_: job.cancel())
    worker = threading.Thread(target=app.run, args=(job, work))
    worker.start()
    shown = ""
    while worker.is_alive():
        worker.join(0.5)
        line = f"{job.step}: {job.done} of {job.total}" if job.total else job.step
        if sys.stderr.isatty() and line != shown:
            print(f"\r{line:<78}", end="", file=sys.stderr, flush=True)
            shown = line
    if shown:
        print(file=sys.stderr)
    show_result(job)
    return 0 if job.state == "done" else 1


def password_for(app, args):
    if not app.backup(args.backup)["encrypted"]:
        return ""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    return getpass.getpass("Backup password (not shown): ")


def run(args):
    missing = [f"--{n}" for n in ("backups", "output", "data") if not getattr(args, n)]
    if missing:
        raise Problem(f"Say which folders to use: {', '.join(missing)}. For example: iphone-unpack --backups ./backups "
                      "--output ./output --data ./data serve")
    full = {n: os.path.abspath(getattr(args, n)) for n in ("backups", "output", "data")}
    copies = os.path.abspath(args.copies) if args.copies else None
    container = os.environ.get("IPHONE_UNPACK_CONTAINER") == "1"
    if container and copies and not os.path.ismount(copies):
        copies = None  # the optional mount was left out
    if args.command == "setup":  # not the copies folder: its disk may just not be connected
        for name in ("backups", "output"):
            if not os.path.isdir(full[name]):
                os.makedirs(full[name])
                print(f"Created {full[name]}")
    app = App(Roots(**full, copy=copies, container=container))
    if args.command == "serve":
        serve(app, args.address, args.port, os.environ.get("IPHONE_UNPACK_HOSTS", "").split(","),
              os.environ.get("IPHONE_UNPACK_PAGE_PASSWORD", ""))
    elif args.command == "list":
        found, closed = find_backups(app.roots.backups)
        for folder in closed:
            print(f"{folder} cannot be read. Check its owner.", file=sys.stderr)
        for backup_id, b in found.items():
            print(f"{backup_id}\t{b['name']}\tiOS {b['ios']}\t{b['date']}\t{'encrypted' if b['encrypted'] else 'NOT encrypted'}"
                  f"{'' if b['complete'] else ', NOT finished'}")
        return 1 if closed else 0
    elif args.command == "setup":
        now = app.settings.data
        start = {**now["defaults"], "copy": now["copy"]} if now else suggestion()
        print_checks(app.settings.save_setup(choices(args, start, True)))
        print("Saved. Changing a folder later does not move or delete old files; only new files go to the new folder.")
    elif args.command == "device":
        app.settings.require()
        found = app.backup(args.backup)
        start = app.settings.device_suggestion(found["device"], found["name"])
        print_checks(app.settings.save_device(found["device"], found["name"], choices(args, start, False)))
        print("Saved.")
    elif args.command == "preview":
        return run_job(app, "Preview", app.preview(args.backup, password_for(app, args)))
    elif args.command == "unpack":
        return run_job(app, "Unpack", app.unpack(args.backup, password_for(app, args)))
    elif args.command == "copy":
        return run_job(app, "Second copy", app.copy(args.backup))
    elif args.command == "phones":
        for p in app.phones():
            state = "connected" if p["paired"] else "not trusted yet: run 'pair'"
            encrypted = {True: "encrypted backups", False: "backup encryption is OFF", None: ""}[p["encrypted"]]
            print(f"{p['device']}\t{p['name']}\t{state}\t{encrypted}")
    elif args.command == "pair":
        print(usb.pair(args.device))
    elif args.command == "backup":
        return run_job(app, "Backup", app.make_backup(args.device, args.full, args.update_existing, args.copy_first))
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parser().parse_args(argv)
    try:
        return run(args)
    except Problem as problem:
        print(problem, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 130
