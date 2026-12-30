#!/bin/sh
# Keeps usbmuxd running. Inside a container it does not notice a phone plugged in later,
# so the page asks for a restart (by making the file below) when it finds no phone.
flag=/run/iphone-unpack/rescan
while :; do
    rm -f "$flag"
    usbmuxd --foreground &
    pid=$!
    while kill -0 "$pid" 2>/dev/null && [ ! -e "$flag" ]; do sleep 1; done
    kill "$pid" 2>/dev/null
    wait "$pid"
    sleep 1
done
