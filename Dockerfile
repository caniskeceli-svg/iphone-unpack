FROM python:3.13-slim

# idevicebackup2 and friends talk to the phone; usbmuxd carries that over USB.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libimobiledevice-utils usbmuxd \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE /build/
COPY src /build/src
RUN pip install --no-cache-dir /build && rm -rf /build

COPY docker/entrypoint.sh docker/usb-watch.sh /usr/local/bin/
RUN chmod 755 /usr/local/bin/entrypoint.sh /usr/local/bin/usb-watch.sh \
    && mkdir -p /backups /output /data /copy \
    && rm -rf /var/lib/lockdown && ln -s /data/lockdown /var/lib/lockdown

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 USB=0 \
    IPHONE_UNPACK_CONTAINER=1 IPHONE_UNPACK_ADDRESS=0.0.0.0 IPHONE_UNPACK_PORT=8480 \
    IPHONE_UNPACK_BACKUPS=/backups IPHONE_UNPACK_OUTPUT=/output IPHONE_UNPACK_COPIES=/copy IPHONE_UNPACK_DATA=/data

EXPOSE 8480
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8480/health', timeout=4)"

# Starts as root only to start usbmuxd and to hand over to PUID:PGID; the page never runs as root.
ENTRYPOINT ["entrypoint.sh"]
CMD ["iphone-unpack", "serve"]
