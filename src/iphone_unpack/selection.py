"""Decides which files of a backup are unpacked and where each one goes."""

import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .files import safe_name

APPLE_EPOCH = 978307200
DATABASES = (".sqlite", ".sqlite3", ".db", "-wal", "-shm", "-journal")
VOICE = (".m4a", ".qta", ".caf", ".wav", ".aac")


@dataclass(frozen=True)
class Item:
    kind: str
    entry: object
    folder: tuple  # folders below the kind's folder
    name: str
    scope: tuple  # the same content is written only once below this folder
    deep: bool


def when(ts, pattern, fallback):
    try:
        return datetime.fromtimestamp(ts).strftime(pattern) if ts > 0 else fallback
    except (OSError, OverflowError, ValueError):
        return fallback


def photos(backup, layout):
    pattern = {"month": "%Y-%m", "year": "%Y"}.get(layout)
    for e in backup.entries("CameraRollDomain", "Media/DCIM/%"):
        folder = (when(e.mtime, pattern, "No date"),) if pattern else ()
        yield Item("photos", e, folder, safe_name(e.path.rsplit("/", 1)[-1]), (), True)


def files(backup):
    for domain, start in (("%com.apple.VoiceMemos%", "%Recordings/%"), ("MediaDomain", "Media/Recordings/%")):
        for e in backup.entries(domain, start):
            if e.path.lower().endswith(VOICE):
                yield Item("files", e, ("Voice memos",), safe_name(e.path.rsplit("/", 1)[-1]), ("Voice memos",), False)
    top = "File Provider Storage/"
    for e in backup.entries("AppDomainGroup-group.com.apple.FileProvider.LocalStorage", top + "%"):
        parts = [p for p in e.path[len(top):].split("/") if p]
        if not parts or any(p.startswith(".") and p not in (".", "..") for p in parts):
            continue  # .Trash and other hidden helpers
        folder = ("Files", *(safe_name(p) for p in parts[:-1]))
        yield Item("files", e, folder, safe_name(parts[-1]), folder, False)


# ---------------------------------------------------------------- WhatsApp

def whatsapp(backup, temp):
    domains = [r[0] for r in backup.db.execute(
        "SELECT DISTINCT domain FROM Files WHERE domain LIKE '%whatsapp%' ORDER BY domain")]
    for business in (False, True):
        mine = [d for d in domains if ("smb" in d.lower()) == business]
        top = ("WhatsApp Business",) if business else ()
        try:
            chats = _chat_list(backup, mine, temp)
        except (sqlite3.Error, OSError, ValueError, KeyError) as error:
            # Filing everything as "Not linked to a chat" would be permanent, so wait for a readable list.
            backup.problems.append(f"{'WhatsApp Business' if business else 'WhatsApp'} was skipped: its chat list could not be "
                                   f"read ({type(error).__name__}). Make a new backup and try again.")
            continue
        if mine and chats is None:
            backup.notes.append("This backup holds no WhatsApp chat list, so WhatsApp files are not sorted by chat.")
            chats = {}
        for domain in mine:
            pattern = domain.replace("%", "_")
            for e in backup.entries(pattern, "%"):
                if e.domain != domain:
                    continue
                key = e.path.removeprefix("Message/")
                name = key.rsplit("/", 1)[-1]
                hit = chats.get(key)
                ending = os.path.splitext(name)[1].lower()
                if (not hit and not e.path.startswith("Message/")) or name.lower().endswith(DATABASES) or "thumb" in ending:
                    continue
                if hit:
                    group, chat, sender, ts = hit
                    folder = (*top, group, chat)
                else:
                    folder, sender, ts = (*top, "Not linked to a chat"), None, e.mtime
                stamp = when(ts, "%Y-%m-%d_%H%M%S", "no-date")
                start = f"{safe_name(sender, 'Unknown', 60)}_{stamp}" if sender else stamp
                yield Item("whatsapp", e, folder, f"{start}_{safe_name(name, limit=140)}", folder, False)


def _chat_list(backup, domains, temp):
    """{media path: (group, chat folder, sender, time)} from WhatsApp's own list, or None when the
    backup has no such list. Raises when it is there but cannot be read. Message text is never read."""
    path = os.path.join(temp, "chats.sqlite")
    for domain in domains:
        if not backup.has(domain, "ChatStorage.sqlite"):
            continue
        for name in ("ChatStorage.sqlite", "ChatStorage.sqlite-wal"):
            target = path + name.removeprefix("ChatStorage.sqlite")
            if os.path.exists(target):
                os.unlink(target)
            for e in backup.entries(domain, name):
                if e.path == name and e.domain == domain:
                    backup.extract(e, target, live=True)
            if backup.has(domain, name) and not os.path.exists(target):
                raise ValueError("unreadable entry")
        break
    else:
        return None
    db = sqlite3.connect(path)
    try:
        return _read_chats(db)
    finally:
        db.close()
        for end in ("", "-wal", "-shm"):
            if os.path.exists(path + end):
                os.unlink(path + end)


def _usable(name):
    """WhatsApp sometimes stores encoded bytes where a name should be."""
    name = str(name or "").strip()
    encoded = " " not in name and re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", name) and re.search(r"[=+/]", name)
    return name if name and not encoded else ""


def _read_chats(db):
    def columns(table):
        return {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}

    media, message, chat = columns("ZWAMEDIAITEM"), columns("ZWAMESSAGE"), columns("ZWACHATSESSION")
    member, push = columns("ZWAGROUPMEMBER"), columns("ZWAPROFILEPUSHNAME")
    link = "m.Z_PK = i.ZMESSAGE" if "ZMESSAGE" in media else "m.ZMEDIAITEM = i.Z_PK"
    has_member = "ZGROUPMEMBER" in message and "ZMEMBERJID" in member
    jid = "g.ZMEMBERJID" if has_member else "NULL"
    rows = db.execute(f"""
        SELECT i.ZMEDIALOCALPATH, c.Z_PK, c.ZPARTNERNAME,
               {"c.ZCONTACTJID" if "ZCONTACTJID" in chat else "NULL"},
               {"c.ZSESSIONTYPE" if "ZSESSIONTYPE" in chat else "NULL"},
               m.ZMESSAGEDATE, {"m.ZISFROMME" if "ZISFROMME" in message else "0"}, {jid},
               {"g.ZCONTACTNAME" if has_member and "ZCONTACTNAME" in member else "NULL"},
               {f"(SELECT d.ZPARTNERNAME FROM ZWACHATSESSION d WHERE d.ZCONTACTJID = {jid} LIMIT 1)"
                if "ZCONTACTJID" in chat else "NULL"},
               {f"(SELECT p.ZPUSHNAME FROM ZWAPROFILEPUSHNAME p WHERE p.ZJID = {jid} LIMIT 1)"
                if {"ZJID", "ZPUSHNAME"} <= push else "NULL"}
        FROM ZWAMEDIAITEM i JOIN ZWAMESSAGE m ON {link} JOIN ZWACHATSESSION c ON c.Z_PK = m.ZCHATSESSION
        {"LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER" if has_member else ""}
        WHERE i.ZMEDIALOCALPATH IS NOT NULL ORDER BY m.ZMESSAGEDATE, i.ROWID""").fetchall()

    folders, taken = {}, set()
    for pk, name, chat_jid, kind in sorted({(r[1], r[2], r[3], r[4]) for r in rows}, key=lambda r: r[0]):
        address = str(chat_jid or "").lower()
        if address.endswith("@g.us"):
            group = "Groups"
        elif address.endswith(("@broadcast", "@newsletter")) or kind in (2, 3):
            group = "Status and channels"
        else:
            group = "Groups" if kind == 1 else "Chats"
        folder = safe_name(name or address.split("@")[0], f"Chat {pk}", 100)
        if (group, folder.casefold()) in taken:  # two chats with one name
            folder = f"{folder} ({pk})"
        taken.add((group, folder.casefold()))
        folders[pk] = (group, folder)

    result = {}
    for path, pk, _name, _jid, _kind, date, mine, sender_jid, contact, direct, pushed in rows:
        key = str(path).replace("\\", "/").lstrip("/").removeprefix("Message/")
        if key in result:
            continue
        group, folder = folders[pk]
        sender = None
        if group == "Groups":
            sender = "Me" if mine else (_usable(contact) or _usable(direct) or _usable(pushed)
                                        or str(sender_jid or "").split("@")[0] or "Unknown")
        result[key] = (group, folder, sender, (date or 0) + APPLE_EPOCH if date else 0)
    return result


def select(backup, choices, temp):
    items = []
    if choices["photos"]["on"]:
        items += photos(backup, choices["layout"])
    if choices["whatsapp"]["on"]:
        items += whatsapp(backup, temp)
    if choices["files"]["on"]:
        items += files(backup)
    return items
