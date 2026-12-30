import os
import plistlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from fake_backup import CAMERA, JUNE, LOCAL, MARCH, PASSWORD, UDID, make_backup
from iphone_unpack import Problem, files, unpack as unpack_module
from iphone_unpack.app import App, Job
from iphone_unpack.settings import clean_folder


def run(app, kind="unpack", password=PASSWORD, backup=UDID, job=None):
    return app.run(job or Job(kind), getattr(app, kind)(backup, password))


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


def no_temp_left(app):
    temp = Path(app.roots.data) / "temp"
    assert not temp.exists() or not list(temp.iterdir())
    assert not list(Path(app.roots.output).rglob("*.part"))


@pytest.mark.parametrize("encrypted", [True, False])
def test_everything_lands_in_place(app, encrypted):
    make_backup(app.roots.backups, encrypted)
    job = run(app, password=PASSWORD if encrypted else "")
    assert job.state == "done", job.message
    got = tree(app.roots.output)
    photos = {k: v for k, v in got.items() if k.startswith("Photos/Test Phone/")}
    assert sorted(photos.values(), key=len) == [b"photo one", b"another photo, same name", b"video two" * 300_000]
    assert {k.split("/")[2] for k in photos} == {"2024-06", "2023-03"}
    assert "Photos/Test Phone/2024-06/IMG_0001.HEIC" in photos
    wa = {k.removeprefix("WhatsApp/Test Phone/"): v for k, v in got.items() if k.startswith("WhatsApp/")}
    by_content = {v: k for k, v in wa.items()}
    assert by_content[b"wa a"].startswith("Chats/Alex Example/2024-06-15_")
    assert by_content[b"wa e"].startswith("Chats/Alex Example (3)/")
    assert by_content[b"wa b"].startswith("Groups/Book_ Club _ 7/Robin_2024-06-15_") and by_content[b"wa b"].endswith("_b.pdf")
    assert by_content[b"wa c"].startswith("Groups/Book_ Club _ 7/Kim_")
    assert by_content[b"wa d"].startswith("Groups/Book_ Club _ 7/Me_")
    assert by_content[b"wa lost"].startswith("Not linked to a chat/2023-03-10_")
    assert len(wa) == 6
    assert got["Documents/Test Phone/Voice memos/20240615 120000.m4a"] == b"memo"
    assert got["Documents/Test Phone/Files/Taxes/2024.pdf"] == b"tax"
    assert got["Documents/Test Phone/Files/empty.txt"] == b""
    assert not any(b"not wanted" in v or b"SECRET" in v or v.startswith(b"SQLite") for v in got.values())
    movie = next(Path(app.roots.output).rglob("IMG_0002.MOV"))
    assert int(movie.stat().st_mtime) == MARCH
    no_temp_left(app)


def test_second_run_adds_nothing_then_only_the_new_file(app):
    assert run(app).result["unpacked"]["new"] == 12
    assert not any(row["new"] for row in run(app, "preview").result["preview"].values())
    before = tree(app.roots.output)
    again = run(app).result["unpacked"]
    assert (again["new"], again["failed"]) == (0, 0)
    assert tree(app.roots.output) == before
    from fake_backup import standard_files
    make_backup(app.roots.backups, True, standard_files(app.roots.data) + [(CAMERA, "Media/DCIM/101APPLE/IMG_0004.HEIC", b"fresh", JUNE)])
    assert run(app, "preview").result["preview"]["photos"]["new"] == 1
    assert run(app).result["unpacked"]["new"] == 1
    after = tree(app.roots.output)
    assert after.pop("Photos/Test Phone/2024-06/IMG_0004.HEIC") == b"fresh" and after == before


def test_lost_list_does_not_duplicate(app):
    run(app)
    before = tree(app.roots.output)
    shutil.rmtree(Path(app.roots.data) / "unpacked")
    job = run(app)
    assert job.result["unpacked"]["new"] == 0 and tree(app.roots.output) == before


def test_existing_file_with_the_same_name_is_kept(app):
    mine = Path(app.roots.output, "Photos/Test Phone/2024-06/IMG_0001.HEIC")
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"my own file")
    assert run(app).state == "done"
    assert mine.read_bytes() == b"my own file"
    contents = [p.read_bytes() for p in mine.parent.glob("IMG_0001_*.HEIC")]
    assert sorted(contents) == [b"another photo, same name", b"photo one"]


def test_preview_writes_nothing(app):
    result = run(app, "preview").result["preview"]
    assert result["photos"]["files"] == result["photos"]["new"] == 4
    assert result["whatsapp"]["files"] == 7
    assert result["files"]["files"] == 3
    assert tree(app.roots.output) == {} and not os.path.exists(os.path.join(app.roots.data, "unpacked"))
    no_temp_left(app)


@pytest.mark.parametrize("password, text", [("wrong", "password is wrong"), ("", "Type its password")])
def test_wrong_password(app, password, text):
    job = run(app, password=password)
    assert job.state == "failed" and text in job.message
    assert tree(app.roots.output) == {}
    no_temp_left(app)


def test_cancel_then_continue(app, monkeypatch):
    job = Job("Unpack")
    real, calls = unpack_module._place, []

    def place(*args):
        calls.append(1)
        if len(calls) == 3:
            job.cancel()
        return real(*args)

    monkeypatch.setattr(unpack_module, "_place", place)
    run(app, job=job)
    assert job.state == "cancelled"
    no_temp_left(app)
    done = len(tree(app.roots.output))
    assert 0 < done < 12
    assert run(app).state == "done" and len(tree(app.roots.output)) == 12


def test_one_damaged_file_does_not_stop_the_rest(app):
    from fake_backup import file_id
    bad = file_id(CAMERA, "Media/DCIM/100APPLE/IMG_0002.MOV")
    blob = Path(app.roots.backups, UDID, bad[:2], bad)
    whole = blob.read_bytes()
    blob.write_bytes(whole[:1000])
    job = run(app)
    assert job.state == "problems" and job.result["unpacked"]["failed"] == 1 and job.result["unpacked"]["new"] == 11
    no_temp_left(app)
    blob.write_bytes(whole)
    assert run(app).result["unpacked"]["new"] == 1


def test_file_cut_so_that_its_padding_looks_valid(app):
    content = b"A" * 111 + b"\x01" + b"B" * 5000  # the first 112 bytes end like a finished encrypted file
    folder = make_backup(app.roots.backups, True, [(CAMERA, "Media/DCIM/100APPLE/IMG_0002.MOV", content, JUNE)])
    from fake_backup import file_id
    identity = file_id(CAMERA, "Media/DCIM/100APPLE/IMG_0002.MOV")
    blob = folder / identity[:2] / identity
    whole = blob.read_bytes()
    blob.write_bytes(whole[:112])
    job = run(app)
    assert job.state == "problems" and job.result["unpacked"]["failed"] == 1 and tree(app.roots.output) == {}
    blob.write_bytes(whole)
    assert run(app).result["unpacked"]["new"] == 1
    assert list(tree(app.roots.output).values()) == [content]


def damage_chat_list(app, how):
    from fake_backup import WHATSAPP, file_id
    folder = make_backup(app.roots.backups, False)
    identity = file_id(WHATSAPP, "ChatStorage.sqlite")
    blob = folder / identity[:2] / identity
    db = sqlite3.connect(folder / "Manifest.db")
    if how == "garbage":
        blob.write_bytes(b"not a database" * 1000)
    elif how == "missing":
        blob.unlink()
    elif how == "bad entry":
        db.execute("UPDATE Files SET file = 'x' WHERE fileID = ?", (identity,))
    elif how == "absent":
        db.execute("DELETE FROM Files WHERE fileID = ?", (identity,))
    db.commit()
    db.close()


@pytest.mark.parametrize("how", ["garbage", "missing", "bad entry"])
def test_unreadable_chat_list_skips_whatsapp_for_now(app, how):
    damage_chat_list(app, how)
    job = run(app, password="")
    assert job.state == "problems" and "WhatsApp was skipped" in job.message
    assert not any(k.startswith("WhatsApp") for k in tree(app.roots.output)) and job.result["unpacked"]["new"] == 6
    make_backup(app.roots.backups, False)
    assert run(app, password="").result["unpacked"]["new"] == 6
    assert any("/Chats/Alex Example/" in k for k in tree(app.roots.output))


def test_no_chat_list_at_all_still_unpacks(app):
    damage_chat_list(app, "absent")
    job = run(app, password="")
    assert job.state == "done" and "no WhatsApp chat list" in job.result["notes"][0] and job.result["unpacked"]["new"] == 12


def test_live_chat_list_may_be_shorter_than_listed(app):
    from fake_backup import WHATSAPP
    folder = make_backup(app.roots.backups, False)
    db = sqlite3.connect(folder / "Manifest.db")
    (identity, record), = db.execute("SELECT fileID, file FROM Files WHERE domain = ? AND relativePath = 'ChatStorage.sqlite'", (WHATSAPP,))
    data = plistlib.loads(record)
    data["$objects"][1]["Size"] += 4096
    db.execute("UPDATE Files SET file = ? WHERE fileID = ?", (plistlib.dumps(data, fmt=plistlib.FMT_BINARY), identity))
    db.commit()
    db.close()
    assert run(app, password="").state == "done"


def test_unreadable_backup_is_named(app, monkeypatch):
    folder = os.path.join(app.roots.backups, UDID)
    assert app.state()["unreadable"] == []
    real_open, real_scan = open, os.scandir

    def no_open(path, *args, **kwargs):
        if str(path).startswith(folder):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", no_open)
    state = app.state()
    assert state["unreadable"] == [folder] and state["backups"] == []
    monkeypatch.undo()

    def no_scan(path="."):
        if str(path) == app.roots.backups:
            raise PermissionError(13, "Permission denied")
        return real_scan(path)

    monkeypatch.setattr(os, "scandir", no_scan)
    assert app.state()["unreadable"] == [app.roots.backups]


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, reason="needs a normal Linux user")
def test_unreadable_backup_for_real(app):
    folder = Path(app.roots.backups, UDID)
    folder.chmod(0)
    try:
        assert app.state()["unreadable"] == [str(folder)]
    finally:
        folder.chmod(0o700)


def test_path_traversal_is_impossible(app, tmp_path):
    make_backup(app.roots.backups, True, [
        (LOCAL, "File Provider Storage/../../../../evil1.txt", b"1", JUNE),
        (LOCAL, "File Provider Storage/C:\\evil2.txt", b"2", JUNE),
        (LOCAL, "File Provider Storage/..\\..\\evil3.txt", b"3", JUNE),
        (LOCAL, "File Provider Storage//etc/evil4.txt", b"4", JUNE),
        (LOCAL, "File Provider Storage/CON/nul.txt", b"5", JUNE),
        (LOCAL, "File Provider Storage/" + "\U0001f600" * 200 + ".txt", b"6", JUNE),
        (CAMERA, "Media/DCIM/100APPLE/..", b"7", JUNE),
    ])
    job = run(app)
    assert job.state == "done", job.result
    base = Path(app.roots.output)
    assert job.result["unpacked"]["new"] == 6  # "..\\..\\evil3.txt" counts as a hidden file
    assert len(tree(base)) == 6
    everything = [p for p in tmp_path.rglob("*evil*")]
    assert len(everything) == 3 and all(base in p.parents for p in everything)


def test_file_ids_cannot_point_outside_the_backup(app, tmp_path):
    (tmp_path / "secret").write_bytes(b"outside")
    folder = make_backup(app.roots.backups, False)
    db = sqlite3.connect(folder / "Manifest.db")
    db.execute("UPDATE Files SET fileID = '../../../secret' WHERE relativePath LIKE '%IMG_0001%' AND relativePath LIKE '%100APPLE%'")
    db.commit()
    db.close()
    job = run(app, password="")
    assert b"outside" not in tree(app.roots.output).values()
    assert job.state == "problems" and "1 entries" in job.message


def test_link_in_the_output_folder_is_not_followed(app, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = Path(app.roots.output, "Photos/Test Phone/2024-06")
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:  # a normal Windows account may only make junctions
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    job = run(app)
    assert job.result["unpacked"]["failed"] >= 1 and not list(outside.iterdir())


def test_unfinished_backup_is_refused(app):
    Path(app.roots.backups, UDID, "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "uploading"}))
    job = run(app)
    assert job.state == "failed" and "not finished" in job.message


def test_not_enough_space(app, monkeypatch):
    usage = shutil.disk_usage(app.roots.output)
    monkeypatch.setattr(unpack_module.shutil, "disk_usage", lambda _: usage._replace(free=1000))
    job = run(app)
    assert job.state == "failed" and "Not enough space" in job.message and tree(app.roots.output) == {}


def test_one_job_at_a_time(app):
    from iphone_unpack.app import FileLock
    with FileLock(os.path.join(app.roots.data, "job.lock")):
        assert "Another job" in run(app).message
    assert run(app).state == "done"


def test_publish_never_overwrites_without_hard_links(tmp_path, monkeypatch):
    def refuse(*_):
        raise PermissionError("no hard links")
    monkeypatch.setattr(os, "link", refuse)
    (tmp_path / "a").write_bytes(b"new")
    (tmp_path / "b").write_bytes(b"old")
    with pytest.raises(FileExistsError):
        files.publish(str(tmp_path / "a"), str(tmp_path / "b"))
    assert (tmp_path / "b").read_bytes() == b"old"
    files.publish(str(tmp_path / "a"), str(tmp_path / "c"))
    assert (tmp_path / "c").read_bytes() == b"new"


@pytest.mark.parametrize("name", ["..", ".", "", "a/b", "a\\b", "\0", "x" * 300 + ".jpg", "CON", "com1.txt", ".hidden", "a. ", "\u202egpj.exe"])
def test_safe_name(name):
    safe = files.safe_name(name)
    assert safe and not set(safe) & set('/\\\0:') and not safe.startswith(".") and not safe.endswith((".", " "))
    assert len(safe.encode()) <= 200 and files.safe_name(safe) == safe


@pytest.mark.parametrize("folder", ["../x", "/etc", "C:/x", "a\\b", "a/../b", ".git", "a/ .. /b", 5, None])
def test_folder_answers_stay_below_the_root(folder):
    with pytest.raises(Problem):
        clean_folder(folder)


def test_backups_in_subfolders_are_found(roots):
    make_backup(os.path.join(roots.backups, "MobileSync", "Backup"), False)
    assert list(App(roots).backups()) == [f"MobileSync/Backup/{UDID}"]
