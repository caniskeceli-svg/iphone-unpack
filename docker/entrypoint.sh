#!/bin/sh
# Prepares the folders, starts the USB service if asked, then gives up root.
set -eu
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" != 0 ]; then
    exec "$@"   # started with "user:"; USB then needs the server's own usbmuxd (see the README)
fi

# A folder Docker has just made belongs to root. Only such empty folders change owner.
for folder in /data /backups /output /copy; do
    if [ "$(stat -c %u "$folder")" = 0 ] && [ -z "$(ls -A "$folder")" ]; then
        chown "$PUID:$PGID" "$folder" || true
    fi
done

if [ "${USB:-0}" = 1 ]; then
    mkdir -p /data/lockdown /run/iphone-unpack   # lockdown keeps the phone's trust over restarts
    chmod 700 /data/lockdown
    chown "$PUID:$PGID" /run/iphone-unpack
    export IPHONE_UNPACK_RESCAN=/run/iphone-unpack/rescan
    usb-watch.sh &
fi

exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups --no-new-privs "$@"
