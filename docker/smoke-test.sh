#!/bin/sh
# Starts an image and checks its page, its user and its programs: smoke-test.sh IMAGE PLATFORM
set -eu
name="iphone-unpack-try-$$"
dir="$(mktemp -d)"
mkdir "$dir/data" "$dir/backups" "$dir/output"
trap 'docker logs "$name" || true; docker rm -f "$name" >/dev/null' EXIT
docker run -d --name "$name" --platform "$2" -e USB=1 -e PUID="$(id -u)" -e PGID="$(id -g)" -p 127.0.0.1:18480:8480 \
    -v "$dir/data:/data" -v "$dir/backups:/backups" -v "$dir/output:/output" "$1"
for _ in $(seq 60); do
    curl -fs http://127.0.0.1:18480/health >/dev/null && break
    sleep 1
done
curl -fs http://127.0.0.1:18480/ | grep -q "iPhone Unpack"
state="$(curl -fs http://127.0.0.1:18480/api/state)"
echo "$state" | grep -q '"usb": true'       # all libimobiledevice programs are there
echo "$state" | grep -q '"copy": null'      # /copy was not mounted
docker exec "$name" idevicebackup2 --version
docker exec "$name" awk '/^Uid:/ { exit ($2 == 0) }' /proc/1/status   # the page does not run as root
echo "$1 works"
