"""Talks to a phone on USB through the separate libimobiledevice programs. No password ever passes through here."""

import os
import re
import shutil
import signal
import subprocess
import threading
import time

from . import Cancelled, Problem
from .backup import describe, is_backup

PROGRAMS = ("idevicebackup2", "idevice_id", "ideviceinfo", "idevicepair")
UDID = re.compile(r"[0-9A-Fa-f-]{24,41}")
PERCENT = re.compile(r"\]\s+(\d{1,3})%")
ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|[78])")
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
HOW_TO_ENCRYPT = ("Backup encryption is off on this phone. Turn it on once: in Finder (Mac) or Apple Devices (Windows) choose "
                  "\"Encrypt local backup\". The README shows another way without a Mac or Windows PC.")


def command(name):
    """The program's command line start, or None. Tests replace this."""
    path = shutil.which(name)
    return [path] if path else None


def switched_off():
    """USB=0 is for servers where the container cannot reach USB anyway."""
    return os.environ.get("USB") == "0"


def missing():
    return [p for p in PROGRAMS if command(p) is None]


def _ask(name, *args, timeout=20):
    if switched_off():
        raise Problem("USB backups are switched off here. Unpacking still works.")
    start = command(name)
    if start is None:
        raise Problem("The programs for USB backups (libimobiledevice) are not installed. Unpacking still works.")
    try:
        done = subprocess.run([*start, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise Problem("The phone did not answer. Unlock it, plug it in again and retry.") from None
    except OSError as error:
        raise Problem(f"{name} could not be started ({error.strerror}).") from None
    return done.returncode, (done.stdout + b"\n" + done.stderr).decode("utf-8", "replace").strip()


def _udids():
    code, text = _ask("idevice_id", "-l")
    return [line.split()[0] for line in text.splitlines() if line.strip() and UDID.fullmatch(line.split()[0])] if code == 0 else []


def _look_again():
    """In the container a phone plugged in later is seen only after the USB service restarts (docker/usb-watch.sh)."""
    flag = os.environ.get("IPHONE_UNPACK_RESCAN")
    if not flag:
        return False
    try:
        with open(flag, "w"):
            pass
    except OSError:
        return False
    time.sleep(4)
    return True


def _value(udid, *args):
    code, text = _ask("ideviceinfo", "-u", udid, *args)
    return text.splitlines()[0].strip() if code == 0 and text else ""


def phones():
    udids = _udids()
    if not udids and _look_again():
        udids = _udids()
    found = []
    for udid in udids:
        paired = _ask("idevicepair", "-u", udid, "validate")[0] == 0
        phone = {"device": udid, "paired": paired, "name": "iPhone", "ios": "", "encrypted": None}
        if paired:
            phone["name"] = _value(udid, "-k", "DeviceName") or "iPhone"
            phone["ios"] = _value(udid, "-k", "ProductVersion")
            answer = _value(udid, "-q", "com.apple.mobile.backup", "-k", "WillEncrypt")
            phone["encrypted"] = {"true": True, "false": False}.get(answer.lower())
        found.append(phone)
    return found


def check_udid(udid):
    if not isinstance(udid, str) or not UDID.fullmatch(udid):
        raise Problem("Unknown phone.")
    return udid


def pair(udid):
    code, text = _ask("idevicepair", "-u", check_udid(udid), "pair", timeout=60)
    if code == 0:
        return "Connected."
    if "passcode" in text.lower() or "trust" in text.lower():
        return "Unlock the phone, tap Trust, enter its passcode, then press this button again."
    raise Problem("The phone refused the connection. Unlock it, plug it in again and retry.")


def _open(argv):
    """A terminal makes the program report progress at once; Windows has none, a pipe works there."""
    if os.name == "nt":
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **NO_WINDOW)
        return proc, proc.stdout.fileno(), proc.stdout.close
    import pty
    ours, theirs = pty.openpty()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=theirs, stderr=theirs, start_new_session=True)
    except BaseException:
        os.close(ours)
        raise
    finally:
        os.close(theirs)
    return proc, ours, lambda: os.close(ours)


def _stop(proc):
    """Asks politely first, so that the phone ends its side of the backup."""
    if proc.poll() is None:
        proc.terminate() if os.name == "nt" else proc.send_signal(signal.SIGINT)

        def insist():
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                proc.kill()

        threading.Thread(target=insist, daemon=True).start()


def existing(udid, root):
    """'' when there is no backup of this phone yet, else 'complete' or 'unfinished'."""
    folder = os.path.join(root, check_udid(udid))
    try:
        if not os.path.isdir(folder) or not os.listdir(folder):
            return ""
    except OSError:
        raise Problem(f"{folder} cannot be read. Check its owner.") from None
    return "complete" if is_backup(folder) and describe(folder)["complete"] else "unfinished"


HALFWAY = "The backup of this phone is now unfinished and cannot be unpacked until a new backup run finishes."


def make_backup(udid, root, full, job):
    """Runs idevicebackup2, which updates an existing backup of the phone in place. Returns the backup's folder."""
    check_udid(udid)
    start = command("idevicebackup2")
    phone = next((p for p in phones() if p["device"] == udid), None)
    if start is None or phone is None:
        raise Problem("The phone is not connected. Plug it in and unlock it.")
    if not phone["paired"]:
        raise Problem("The phone does not trust this computer yet. Press Connect first.")
    if phone["encrypted"] is False:
        raise Problem(HOW_TO_ENCRYPT)
    if phone["encrypted"] is None:
        raise Problem("The phone did not say whether its backups are encrypted. Unlock it and try again.")
    job.check()
    job.update(step="Backing up. Unlock the phone; it may ask for its passcode", done=0, total=100)
    try:
        proc, output, close = _open([*start, "-u", udid, "backup", *(["--full"] if full else []), root])
    except OSError as error:
        raise Problem(f"idevicebackup2 could not be started ({error.strerror}).") from None
    job.on_cancel = lambda: _stop(proc)
    text, code = "", None
    try:
        if job.cancelled:
            _stop(proc)
        while True:
            try:
                block = os.read(output, 65536)
            except OSError:  # how a terminal says the program ended
                break
            if not block:
                break
            text = (text + ANSI.sub("", block.decode("utf-8", "replace")))[-8000:]
            if percent := PERCENT.findall(text):
                job.update(step="Backing up", done=min(100, int(percent[-1])), total=100)
            elif "Waiting for passcode" in text:
                job.update(step="Enter the passcode on the phone", done=0, total=100)
        proc.wait(60)
    except subprocess.TimeoutExpired:
        pass
    finally:
        job.on_cancel = None
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        close()
    if job.cancelled:
        raise Cancelled("Cancelled. " + HALFWAY if existing(udid, root) == "unfinished" else "")
    folder = os.path.join(root, udid)
    if proc.returncode != 0 or "Backup Successful" not in text or not is_backup(folder) or not describe(folder)["complete"]:
        code = re.search(r"(?:ErrorCode|Error Code) (-?\d+)", text)
        raise Problem("The backup did not finish" + (f" (error {code[1]})" if code else "") +
                      ". Unlock the phone, keep it plugged in and try again." + (" " + HALFWAY if existing(udid, root) == "unfinished" else ""))
    if not describe(folder)["encrypted"]:
        raise Problem("The phone made a backup without encryption. " + HOW_TO_ENCRYPT)
    return folder
