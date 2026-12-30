import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from fake_backup import PASSWORD, UDID, make_backup, standard_files
from iphone_unpack import Problem, cli, copying
from iphone_unpack.app import App, Job
from iphone_unpack.settings import Roots
from test_unpack import run, tree


def turn_copy_on(app, folder="Phones"):
    answers = {**app.settings.data["defaults"], "copy": {"on": True, "folder": folder}}
    return app.settings.save_setup(answers)


def test_nothing_runs_before_setup(roots, answers):
    app = App(roots)
    make_backup(roots.backups, True)
    for start in (lambda: app.unpack(UDID, PASSWORD), lambda: app.preview(UDID, PASSWORD), lambda: app.copy(UDID),
                  lambda: app.make_backup(UDID, False)):
        with pytest.raises(Problem, match="setup"):
            start()
    app.settings.save_setup(answers)
    with pytest.raises(Problem, match="Choose first where"):  # setup is done, but this phone is new
        app.unpack(UDID, PASSWORD)
    assert tree(roots.output) == {}


def test_questions_must_be_answered(roots, answers):
    app = App(roots)
    for broken in ({**answers, "copy": {"on": None, "folder": ""}}, {**answers, "layout": "weekly"}, {**answers, "photos": None}):
        with pytest.raises(Problem):
            app.settings.save_setup(broken)
    assert not app.settings.ready and not os.path.exists(app.settings.path)


def test_checking_creates_nothing(roots, answers):
    app = App(roots)
    answers["copy"] = {"on": True, "folder": "Phones"}
    _, checks = app.settings.check_setup(answers)
    assert all(c["ok"] and c["free"] > 0 for c in checks.values())
    assert not list(Path(roots.output).iterdir()) and not list(Path(roots.copy).iterdir())


def test_same_disk_warning(roots, answers, monkeypatch):
    app = App(roots)
    answers["copy"] = {"on": True, "folder": ""}
    assert app.settings.check_setup(answers)[1]["copy"]["same_disk"] is True
    real = os.stat

    def stat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if str(path) == roots.backups:
            return os.stat_result((*info[:2], info.st_dev + 1, *info[3:10]))
        return info

    monkeypatch.setattr("iphone_unpack.settings.os.stat", stat)
    assert app.settings.check("copy", "")["same_disk"] is False


def test_unwritable_folder(roots, answers, monkeypatch):
    app = App(roots)
    Path(roots.output, "Photos").write_text("a file, not a folder")
    with pytest.raises(Problem, match="not a folder"):
        app.settings.save_setup(answers)
    answers["photos"]["folder"] = "Pictures"
    real = open

    def refuse(path, mode="r", *args, **kwargs):
        if "x" in mode:
            raise PermissionError(13, "Permission denied")
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse)
    with pytest.raises(Problem, match="cannot be written"):
        app.settings.save_setup(answers)
    assert not app.settings.ready


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, reason="needs a normal Linux user")
def test_unwritable_folder_for_real(roots, answers):
    locked = Path(roots.output, "Photos")
    locked.mkdir(mode=0o500)
    with pytest.raises(Problem, match="cannot be written"):
        App(roots).settings.save_setup(answers)


def test_folders_may_not_overlap(roots, answers, tmp_path):
    app = App(roots)
    answers["whatsapp"]["folder"] = "Photos/WhatsApp"
    with pytest.raises(Problem, match="separate folder"):
        app.settings.save_setup(answers)
    inside = App(Roots(roots.backups, str(tmp_path), roots.data))
    answers["whatsapp"]["folder"] = "backups/x"
    with pytest.raises(Problem, match="apart from the backups"):
        inside.settings.save_setup(answers)


def test_container_refuses_folders_without_a_mount(tmp_path, roots, answers):
    if os.stat(tmp_path).st_dev != os.stat("/").st_dev:
        pytest.skip("temp folder is on another disk than /")
    boxed = App(Roots(roots.backups, roots.output, roots.data, container=True))
    with pytest.raises(Problem, match="lost with the next update"):
        boxed.settings.save_setup(answers)


def test_changed_folder_does_not_unpack_again(app):
    assert run(app).result["unpacked"]["new"] == 12
    before = tree(app.roots.output)
    choices = json.loads(json.dumps(app.settings.device(UDID)))
    choices["photos"]["folder"] = "New place"
    app.settings.save_device(UDID, "Test Phone", choices)
    assert run(app).result["unpacked"]["new"] == 0
    assert tree(app.roots.output) == before
    make_backup(app.roots.backups, True, standard_files(app.roots.data)
                + [("CameraRollDomain", "Media/DCIM/102APPLE/IMG_9.JPG", b"later", 1718452800)])
    assert run(app).result["unpacked"]["new"] == 1
    assert tree(app.roots.output) == before | {"New place/2024-06/IMG_9.JPG": b"later"}


def test_kind_switched_off_and_layouts(app):
    choices = json.loads(json.dumps(app.settings.device(UDID)))
    choices["whatsapp"]["on"] = choices["files"]["on"] = False
    choices["layout"] = "flat"
    app.settings.save_device(UDID, "Test Phone", choices)
    run(app)
    assert all(k.startswith("Photos/Test Phone/IMG_") for k in tree(app.roots.output))
    choices["whatsapp"]["on"] = True
    app.settings.save_device(UDID, "Test Phone", choices)
    assert run(app).result["unpacked"]["new"] == 6


def test_two_phones_with_one_name_get_separate_folders(app):
    other = app.settings.device_suggestion("22228110-000A1B2C3D4E5F60", "Test Phone")
    assert other["photos"]["folder"] != app.settings.device(UDID)["photos"]["folder"]


def test_no_copy_when_the_answer_is_no(app):
    assert "copy" not in run(app).result
    assert not list(Path(app.roots.copy).iterdir())


def test_copy_is_dated_verified_and_shares_unchanged_files(app):
    turn_copy_on(app)
    job = run(app)
    assert job.state == "done", job.message
    first = Path(job.result["copy"]["folder"])
    assert first.parent == Path(app.roots.copy, "Phones", UDID)
    assert tree(first / UDID) == tree(Path(app.roots.backups, UDID))
    sums = (first / "SHA256SUMS").read_text().splitlines()
    assert len(sums) == len(tree(first / UDID))
    assert run(app).result["copy"]["unchanged"] is True

    photo = next(p for p in Path(app.roots.backups, UDID).glob("??/*"))
    photo.write_bytes(photo.read_bytes() + b"0" * 16)
    kept = tree(first)
    second = app.run(Job("copy"), app.copy(UDID)).result["copy"]
    assert second["copied"] == 1 and second["shared"] == len(sums) - 1 and second["folder"] != str(first)
    assert tree(first) == kept
    twin = next(p for p in (first / UDID).glob("??/*") if p.name != photo.name)
    assert os.path.samefile(twin, Path(second["folder"], UDID, twin.parent.name, twin.name))


def test_damaged_file_in_the_last_copy_is_replaced_and_reported(app):
    turn_copy_on(app)
    first = Path(app.run(Job("copy"), app.copy(UDID)).result["copy"]["folder"])
    victim = next((first / UDID).glob("??/*"))
    info = victim.stat()
    victim.write_bytes(b"\xff" * info.st_size)  # same size and time, other content
    os.utime(victim, ns=(info.st_atime_ns, info.st_mtime_ns))
    job = app.run(Job("copy"), app.copy(UDID))
    result = job.result["copy"]
    assert job.state == "problems" and "1 files in the previous second copy are damaged" in job.message
    assert (result["damaged"], result["copied"]) == (1, 1) and result["shared"] == result["checked"] - 1
    assert tree(Path(result["folder"], UDID)) == tree(Path(app.roots.backups, UDID))
    again = app.run(Job("copy"), app.copy(UDID))
    assert again.state == "done" and again.result["copy"]["unchanged"] and again.result["copy"]["checked"] == result["checked"]


def test_copy_without_hard_links(app, monkeypatch):
    turn_copy_on(app)
    app.run(Job("copy"), app.copy(UDID))
    os.utime(Path(app.roots.backups, UDID, "Status.plist"), (1, 1))

    def refuse(*_):
        raise OSError("not supported")
    monkeypatch.setattr(os, "link", refuse)
    result = app.run(Job("copy"), app.copy(UDID)).result["copy"]
    assert result["shared"] == 0 and result["copied"] > 10


def test_failed_copy_is_reported(app, monkeypatch):
    turn_copy_on(app)
    real = copying.write_part

    def damage(source, folder, *args):
        part, digest = real(source, folder, *args)
        if source.endswith("Status.plist"):
            with open(part, "r+b") as f:
                f.write(b"XXXX")
        return part, digest

    monkeypatch.setattr(copying, "write_part", damage)
    job = run(app)
    assert job.state == "problems" and "second copy FAILED" in job.message and "copy" not in job.result
    assert job.result["unpacked"]["new"] == 12
    names = os.listdir(Path(app.roots.copy, "Phones", UDID))
    assert all(n.endswith(".partial") for n in names)
    monkeypatch.setattr(copying, "write_part", real)
    job = app.run(Job("copy"), app.copy(UDID))
    assert job.state == "done", job.message
    assert tree(Path(job.result["copy"]["folder"], UDID)) == tree(Path(app.roots.backups, UDID))
    assert not [n for n in os.listdir(Path(app.roots.copy, "Phones", UDID)) if n.endswith(".partial")]


def test_cancelled_copy_continues(app):
    turn_copy_on(app)
    job = Job("copy")
    real = job.update

    def update(**values):
        real(**values)
        if values.get("done") == 5:
            job.cancel()
    job.update = update
    app.run(job, app.copy(UDID))
    assert job.state == "cancelled"
    assert app.run(Job("copy"), app.copy(UDID)).state == "done"


def test_no_copy_folder_connected(roots, answers):
    app = App(Roots(roots.backups, roots.output, roots.data))
    answers["copy"] = {"on": True, "folder": ""}
    with pytest.raises(Problem, match="connected"):
        app.settings.save_setup(answers)


def test_setup_creates_missing_folders_but_not_the_copies_disk(tmp_path, capsys):
    base = [f"--{n}={tmp_path / n}" for n in ("backups", "output", "data")]
    assert cli.main([*base, "list"]) == 1 and "iphone-unpack setup" in capsys.readouterr().err
    assert cli.main([*base, f"--copies={tmp_path / 'disk'}", "setup", "--copy", "."]) == 1
    assert "connect that disk" in capsys.readouterr().err and not (tmp_path / "disk").exists()
    assert cli.main([*base, "setup", "--no-copy"]) == 0
    assert (tmp_path / "backups").is_dir() and (tmp_path / "output").is_dir()


def test_command_line_exit_code_for_unreadable_entries(app, capsys):
    folder = make_backup(app.roots.backups, False)
    db = sqlite3.connect(folder / "Manifest.db")
    db.execute("UPDATE Files SET file = 'x' WHERE relativePath LIKE '%IMG_0002%'")
    db.commit()
    db.close()
    r = app.roots
    base = ["--backups", r.backups, "--output", r.output, "--data", r.data]
    assert cli.main([*base, "unpack", UDID]) == 1
    assert "1 entries" in capsys.readouterr().err


def test_command_line(roots):
    make_backup(roots.backups, True)
    base = [sys.executable, "-m", "iphone_unpack", "--backups", roots.backups, "--output", roots.output, "--data", roots.data,
            "--copies", roots.copy]
    env = os.environ | {"PYTHONPATH": str(Path(cli.__file__).parents[1])}

    def call(*args, text=""):
        return subprocess.run([*base, *args], input=text, capture_output=True, text=True, env=env, timeout=50)

    assert UDID in call("list").stdout
    early = call("unpack", UDID, "--password-stdin", text=PASSWORD + "\n")
    assert early.returncode == 1 and "setup" in early.stderr
    assert call("setup").returncode == 1  # nobody answered the question about the second copy
    done = call("setup", "--copy", ".", "--photos", "Pics", "--no-files", "--layout", "year")
    assert done.returncode == 0 and "WARNING: this is the same disk" in done.stdout
    assert call("device", UDID).returncode == 0
    assert "4 files" in call("preview", UDID, "--password-stdin", text=PASSWORD + "\n").stdout
    wrong = call("unpack", UDID, "--password-stdin", text="nope\n")
    assert wrong.returncode == 1 and "wrong" in wrong.stderr
    good = call("unpack", UDID, "--password-stdin", text=PASSWORD + "\n")
    assert good.returncode == 0 and "New: 9 files" in good.stdout and "Second copy:" in good.stdout
    assert Path(roots.output, "Pics/Test Phone/2024/IMG_0001.HEIC").exists()
    for result in (early, wrong, good):
        assert PASSWORD not in result.stdout + result.stderr
