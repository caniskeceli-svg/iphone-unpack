# iPhone Unpack

Turns an iPhone or iPad backup into ordinary folders. A small web page for a home server, plus a command line.

* **Unpacks** photos and videos, WhatsApp media and documents (one folder per chat), voice memos, and files stored
  "On My iPhone" in the Files app. Works with encrypted and unencrypted backups from Finder, iTunes, Apple Devices or this program.
* **Backs up** a phone plugged in by USB, using [libimobiledevice](https://libimobiledevice.org). Optional.
* **Keeps a second copy** of the backup in another place, dated and checked. Optional.

It only adds files. It never overwrites or deletes what it unpacked, and a second run adds only what is new.
WhatsApp messages are never read, shown or saved.

## What is tested

* Automatic tests run on Windows and Linux with **small made-up backups** (plain, and encrypted the way iOS does it):
  sorting, repeated runs, name collisions, wrong password, cancel, damaged files, hostile file names, second copies, requests from other sites.
* **The USB backup has not been tested with a real phone from this program.** The tests use a stand-in for `idevicebackup2`.
  If it fails, make the backup in Finder, iTunes or Apple Devices and unpack that.
* It has not been tried on every iOS version. Apple and WhatsApp change their formats now and then.

Use **Preview** first, and look through the result before you delete anything from your phone. This is not a replacement for the backup itself.

## Start with Docker

Copy [docker-compose.yml](docker-compose.yml) to an empty folder, then:

```sh
mkdir data backups output
echo "PAGE_PASSWORD=choose-something" > .env
docker compose up -d
```

Open `http://your-server:8480`. The first page asks:

1. Do you want a second copy of the backup somewhere else?
2. Which folder should photos and videos, WhatsApp files, and voice memos and documents go to? Each can be switched off.
3. One photo folder per month, per year, or all in one?

Nothing is written until you save. For each new phone it asks again where that phone's files go, and suggests a subfolder with its name.

To unpack a backup you already have, copy its folder (the one with `Manifest.plist` and `Manifest.db`) into `backups`.
Usual places: `~/Library/Application Support/MobileSync/Backup` on a Mac; `%AppData%\Apple Computer\MobileSync\Backup` or
`%UserProfile%\Apple\MobileSync\Backup` on Windows.

### Folders

| In the container | What it is |
| --- | --- |
| `/backups` | iPhone backups. Unpacking only reads here. |
| `/output` | Unpacked files. You choose folders below it. You can also mount several folders, such as `/output/pictures`. |
| `/copy` | Optional: second copies. Use another disk, otherwise one broken disk takes both. |
| `/data` | Settings, the lists of what was unpacked, and decrypted temporary files while a job runs. |

You can only choose folders below these mounts. A folder that is not on a mount is refused, because it would be lost with the next update.

### USB

The phone reaches the container through the two "USB only" parts of the compose file. The container starts as root only to run `usbmuxd`
(the USB service); the page itself runs as `PUID:PGID`. If the server already runs its own `usbmuxd`, the two compete for the phone. Stop the server's,
or set `USB: "0"`, remove the two USB parts and mount the server's socket: `/var/run/usbmuxd:/var/run/usbmuxd`.
Rootless Docker or Podman often may not open USB devices; then only unpacking works.

**Turning on backup encryption.** The phone must have it on, otherwise the backup would lie readable on your server, without saved
passwords and health data. Do it once in Finder or Apple Devices ("Encrypt local backup"). Without a Mac or Windows PC, run this
yourself; it asks for the new password without showing it (not tested with a real phone either):

```sh
docker compose exec iphone-unpack idevicebackup2 -i encryption on /backups
```

Do not lose that password: without it nobody can open the backup.

## Good to know

* **Photos kept only in iCloud are not in a backup.** With "Optimize iPhone Storage" on, or with iCloud Photos, a backup does not hold your full-size photos.
* Photos come out as originals from the Camera Roll. Edits made on the phone are not applied.
* A photo's month comes from the file's date in the backup.
* WhatsApp files the phone never downloaded are not in the backup.
* If you change a folder later, old files stay where they are and only new files go to the new folder. A file you delete from the output
  is not unpacked again. To start over for a phone, move its list out of `data/unpacked`.
* The same content is written only once per photo folder, and once per chat.
* The second copy goes to `/copy/<your folder>/<phone>/<date>/`. Each has a `SHA256SUMS` list, so you can check it yourself with
  `sha256sum -c SHA256SUMS`. Unchanged files share disk space with the previous copy where the disk allows hard links;
  such a file exists once on that disk, so damage to it shows in every copy that shares it. Old copies are never removed; that is up to you.
  The "same disk" warning compares file systems, so two partitions of one disk look like two disks.

## Security

* The backup password is sent once from the page and used in memory. It is not logged, stored, or passed to another program.
  The USB backup does not need it. The page has no HTTPS of its own: on a network you do not trust, put it behind a proxy with HTTPS.
* Set `IPHONE_UNPACK_PAGE_PASSWORD` or keep the page behind a sign-in. Without either, anyone who can reach it can see your phones' names and start jobs.
* Requests from other websites are refused. If you open the page by a full domain name, list it in `IPHONE_UNPACK_HOSTS` (comma separated).
* Decrypted temporary files live in `/data/temp`, readable only by the program, and are removed after each job, also after an error.
  After a power cut they are removed when the next job starts.
* Unpacked files are ordinary, unencrypted files. Protect that folder accordingly.
* No analytics, and the program never connects to the internet.

## Command line

Needs Python 3.12 or newer. For USB backups also install libimobiledevice (Debian: `libimobiledevice-utils usbmuxd`).

```sh
pip install git+https://github.com/caniskeceli-svg/iphone-unpack
export IPHONE_UNPACK_BACKUPS=~/backups IPHONE_UNPACK_OUTPUT=~/unpacked IPHONE_UNPACK_DATA=~/iphone-unpack
export IPHONE_UNPACK_COPIES=/mnt/other-disk/copies   # optional

iphone-unpack setup            # asks the setup questions; also: setup --no-copy --photos Pictures --layout year
iphone-unpack list
iphone-unpack device  BACKUP   # where this phone's files go
iphone-unpack preview BACKUP
iphone-unpack unpack  BACKUP   # asks for the password; or --password-stdin
iphone-unpack serve            # the web page, on this computer only
```

`copy`, `phones`, `pair` and `backup` do what the buttons on the page do. In the container: `docker compose exec -u 1000 iphone-unpack iphone-unpack list`.

## My Own Data Center

[store/iphone-unpack](store/iphone-unpack) holds the listing for the Modc App Store. There, unpacked files go to your Pictures and Documents folders,
and backups and second copies to the app's own folder (`backups` and `copies`). That is usually one disk, and the setup page says so.
To put second copies on another disk, mount that disk at the app's `copies` folder and restart the app.

## Development

```sh
pip install -e ".[test]"
pytest
python tests/fake_backup.py play   # two made-up backups to try the page with
```

Pushing a tag such as `v0.1.0` builds and publishes the image `ghcr.io/caniskeceli-svg/iphone-unpack:0.1.0`.

## Licences

This program: [MIT](LICENSE). It uses [iphone_backup_decrypt](https://github.com/jsharkey13/iphone_backup_decrypt) by James Sharkey (MIT) and
[PyCryptodome](https://www.pycryptodome.org) (BSD and public domain). The container image also holds Debian's unchanged packages of
[libimobiledevice](https://github.com/libimobiledevice/libimobiledevice) (LGPL-2.1) and [usbmuxd](https://github.com/libimobiledevice/usbmuxd) (GPL);
they run as separate programs, and their source is available from Debian.

Not connected to Apple or WhatsApp. iPhone, iPad and iTunes are trademarks of Apple Inc.
