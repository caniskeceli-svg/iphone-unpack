"""Builds small made-up backups, plain or really encrypted the way iOS does it. No real data."""

import hashlib
import os
import plistlib
import sqlite3
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path
from plistlib import UID

from Crypto.Cipher import AES

PASSWORD = "correct horse"
UDID = "00008110-000A1B2C3D4E5F60"
APPLE_EPOCH = 978307200
JUNE = int(datetime(2024, 6, 15, 12, 0, tzinfo=timezone.utc).timestamp())
MARCH = int(datetime(2023, 3, 10, 12, 0, tzinfo=timezone.utc).timestamp())
CAMERA = "CameraRollDomain"
WHATSAPP = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
LOCAL = "AppDomainGroup-group.com.apple.FileProvider.LocalStorage"
MEMOS = "AppDomainGroup-group.com.apple.VoiceMemos.shared"


def file_id(domain, path):
    return hashlib.sha1(f"{domain}-{path}".encode()).hexdigest()


def wrap(key, secret):
    return AES.new(key, AES.MODE_KW).seal(secret)


def encrypt(data, key):
    n = 16 - len(data) % 16
    return AES.new(key, AES.MODE_CBC, iv=bytes(16)).encrypt(data + bytes([n]) * n)


def tlv(tag, value):
    value = struct.pack(">L", value) if isinstance(value, int) else value
    return tag + struct.pack(">L", len(value)) + value


def make_keybag(password):
    """-> (keybag bytes, {class: key}). Same structure as iOS, with few rounds so that tests are quick."""
    salt, salt2 = os.urandom(20), os.urandom(20)
    first = hashlib.pbkdf2_hmac("sha256", password.encode(), salt2, 1000, 32)
    master = hashlib.pbkdf2_hmac("sha1", first, salt, 100, 32)
    keys = {c: os.urandom(32) for c in (1, 2, 3, 4)}
    bag = (tlv(b"VERS", 5) + tlv(b"TYPE", 1) + tlv(b"UUID", os.urandom(16)) + tlv(b"HMCK", os.urandom(40)) + tlv(b"WRAP", 0)
           + tlv(b"SALT", salt) + tlv(b"ITER", 100) + tlv(b"DPWT", 0) + tlv(b"DPIC", 1000) + tlv(b"DPSL", salt2))
    for number, key in keys.items():
        bag += (tlv(b"UUID", os.urandom(16)) + tlv(b"CLAS", number) + tlv(b"WRAP", 2) + tlv(b"KTYP", 0)
                + tlv(b"WPKY", wrap(master, key)))
    return bag, keys


def chat_database(target):
    """WhatsApp's list: a direct chat, a group and a second chat with the same name."""
    db = sqlite3.connect(target)
    db.executescript("""
        CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZPARTNERNAME, ZCONTACTJID, ZSESSIONTYPE);
        CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZMEMBERJID, ZCONTACTNAME);
        CREATE TABLE ZWAPROFILEPUSHNAME (ZJID, ZPUSHNAME);
        CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION, ZMESSAGEDATE, ZISFROMME, ZGROUPMEMBER, ZTEXT);
        CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMESSAGE, ZMEDIALOCALPATH);
        INSERT INTO ZWACHATSESSION VALUES (1, 'Alex Example', '15550100@s.whatsapp.net', 0),
            (2, 'Book: Club / 7', '15550100-1@g.us', 1), (3, 'Alex Example', '15550101@s.whatsapp.net', 0);
        INSERT INTO ZWAGROUPMEMBER VALUES (1, '15550102@s.whatsapp.net', 'Robin'), (2, '15550103@s.whatsapp.net', NULL);
        INSERT INTO ZWAPROFILEPUSHNAME VALUES ('15550103@s.whatsapp.net', 'Kim');
    """)
    when = JUNE - APPLE_EPOCH
    for pk, chat, mine, member, path in (
            (1, 1, 0, None, "Media/1/a.jpg"), (2, 2, 0, 1, "Media/2/b.pdf"), (3, 2, 0, 2, "Media/2/c.jpg"),
            (4, 2, 1, None, "Media/2/d.mp4"), (5, 3, 0, None, "Media/3/e.jpg")):
        db.execute("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,'SECRET MESSAGE TEXT')", (pk, chat, when, mine, member))
        db.execute("INSERT INTO ZWAMEDIAITEM VALUES (?,?,?)", (pk, pk, path))
    db.commit()
    db.close()


def standard_files(work):
    chats = Path(work) / "made-up-chats.sqlite"
    chat_database(chats)
    content = chats.read_bytes()
    chats.unlink()
    return [
        (CAMERA, "Media/DCIM/100APPLE/IMG_0001.HEIC", b"photo one", JUNE),
        (CAMERA, "Media/DCIM/100APPLE/IMG_0002.MOV", b"video two" * 300_000, MARCH),
        (CAMERA, "Media/DCIM/101APPLE/IMG_0001.HEIC", b"another photo, same name", JUNE),
        (CAMERA, "Media/DCIM/101APPLE/IMG_0003.HEIC", b"photo one", JUNE),  # same content as the first
        (CAMERA, "Media/PhotoData/Thumbnails/x.jpg", b"not wanted", JUNE),
        (WHATSAPP, "ChatStorage.sqlite", content, JUNE),
        (WHATSAPP, "Message/Media/1/a.jpg", b"wa a", JUNE),
        (WHATSAPP, "Message/Media/1/a.thumb", b"thumb", JUNE),
        (WHATSAPP, "Message/Media/2/b.pdf", b"wa b", JUNE),
        (WHATSAPP, "Message/Media/2/c.jpg", b"wa c", JUNE),
        (WHATSAPP, "Message/Media/2/d.mp4", b"wa d", JUNE),
        (WHATSAPP, "Message/Media/3/e.jpg", b"wa e", JUNE),
        (WHATSAPP, "Message/Media/9/lost.jpg", b"wa lost", MARCH),
        (WHATSAPP, "Message/Media/9/hidden-database", b"SQLite format 3\0 and more", MARCH),
        (WHATSAPP, "Media/Profile/face.jpg", b"not wanted", JUNE),
        (MEMOS, "Recordings/20240615 120000.m4a", b"memo", JUNE),
        (MEMOS, "Recordings/CloudRecordings.db", b"not wanted", JUNE),
        (LOCAL, "File Provider Storage/Taxes/2024.pdf", b"tax", JUNE),
        (LOCAL, "File Provider Storage/empty.txt", b"", JUNE),
        (LOCAL, "File Provider Storage/.Trash/old.txt", b"not wanted", JUNE),
    ]


def make_backup(root, encrypted, files=None, udid=UDID, name="Test Phone", password=PASSWORD):
    folder = Path(root) / udid
    folder.mkdir(parents=True, exist_ok=True)
    bag, keys = make_keybag(password)
    database = folder / "Manifest.db"
    database.unlink(missing_ok=True)
    db = sqlite3.connect(database)
    db.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    for domain, path, content, mtime in standard_files(folder) if files is None else files:
        identity = file_id(domain, path)
        info = {"Size": len(content), "LastModified": mtime, "Birth": mtime, "Mode": 0o100644, "ProtectionClass": 3,
                "RelativePath": UID(2)}
        objects = ["$null", info, path]
        if encrypted and content:
            key = os.urandom(32)
            info["EncryptionKey"] = UID(3)
            objects.append({"NS.data": struct.pack("<L", 3) + wrap(keys[3], key)})
            stored = encrypt(content, key)
        else:
            stored = content
        record = plistlib.dumps({"$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": UID(1)},
                                 "$objects": objects}, fmt=plistlib.FMT_BINARY)
        db.execute("INSERT INTO Files VALUES (?,?,?,1,?)", (identity, domain, path, record))
        blob = folder / identity[:2] / identity
        blob.parent.mkdir(exist_ok=True)
        blob.write_bytes(stored)
        os.utime(blob, (mtime, mtime))
    db.commit()
    db.close()
    manifest = {"IsEncrypted": encrypted, "Version": "10.0", "Date": datetime(2024, 6, 16, 8, 0),
                "Lockdown": {"DeviceName": name, "UniqueDeviceID": udid, "ProductVersion": "18.5"}}
    if encrypted:
        key = os.urandom(32)
        database.write_bytes(encrypt(database.read_bytes(), key))
        manifest |= {"BackupKeyBag": bag, "ManifestKey": struct.pack("<l", 4) + wrap(keys[4], key)}
    (folder / "Manifest.plist").write_bytes(plistlib.dumps(manifest, fmt=plistlib.FMT_BINARY))
    (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished", "IsFullBackup": True}))
    return folder


if __name__ == "__main__":  # python tests/fake_backup.py FOLDER  makes one of each to play with
    make_backup(sys.argv[1], True)
    make_backup(sys.argv[1], False, udid="11118110-000A1B2C3D4E5F60", name="Old iPad")
    print(f"Made two backups in {sys.argv[1]}. Password of the encrypted one: {PASSWORD}")
