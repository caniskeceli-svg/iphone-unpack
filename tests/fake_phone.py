"""Stands in for the libimobiledevice programs: python fake_phone.py MODE PROGRAM ARGS..."""

import plistlib
import sys
import time
from pathlib import Path

from fake_backup import UDID, make_backup

mode, program, *args = sys.argv[1:]
if program == "idevice_id":
    print(UDID)
elif program == "idevicepair":
    print("SUCCESS")
elif program == "ideviceinfo":
    print({"DeviceName": "Test Phone", "ProductVersion": "18.5",
           "WillEncrypt": "false" if mode == "unencrypted" else "true"}[args[-1]])
elif program == "idevicebackup2":
    assert "backup" in args and args[args.index("-u") + 1] == UDID
    print("Backup will be encrypted.\n[====      ]  41%", flush=True)
    if mode == "slow":
        time.sleep(30)
    if mode == "halfway":
        Path(args[-1], UDID, "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "uploading"}))
        sys.exit(1)
    if mode == "broken":
        print("ErrorCode 105: Insufficient free disk space\nBackup Failed (Error Code 105).", flush=True)
        sys.exit(1)
    make_backup(args[-1], True)
    print("\r[==========] 100%\nBackup Successful.", flush=True)
