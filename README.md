# Phone Transfer

A small Windows app that copies files between an Android phone and a PC over
USB, using adb. It never overwrites or deletes your files on either side.

## Features

- Browse the phone, sort by name, size or date, and search the current folder.
- **Copy to PC**: copies the selected files and folders to the "Save to" folder.
- **Send files / Send folder**, or drag them from Explorer onto the window:
  copies into the phone folder on screen.
- Shows progress, speed and time left. Can be cancelled at any time.
- Files that are already there (same size and date) are skipped. A different
  file with the same name is saved as `name (1)`.
- Small files are copied in batches, which is several times faster than one by one.
- If the USB connection drops, it tries to reconnect and retry before giving up.

Empty folders are not copied. Dragging files out of the window is not supported.

## Requirements

- Windows and adb: `winget install Google.PlatformTools`
- On the phone: turn on USB debugging, connect the cable and allow this PC

## Getting started

Download `PhoneTransfer.exe` from the
[latest release](https://github.com/BoykoNeov/adb-phone-transfer/releases/latest)
and double-click it. Python is not needed. The exe is not signed, so Windows may
show a warning the first time.

To build it yourself with Python 3.8 or newer, run this in PowerShell:

    .\build.ps1

To run from source instead (`tkinterdnd2` is only needed for drag and drop):

    pip install tkinterdnd2
    python phone_transfer.py

## Tests

    python -m unittest discover -s tests -t .

`test_logic.py` needs no phone. `test_phone.py` runs against a connected phone
and is skipped without one; it only touches temporary folders that it creates
under `Download`. Set `PHONE_DROP_TEST=1` to also test a dropped connection,
after which the phone may need to be unplugged and plugged back in.

## License

[MIT](LICENSE)
