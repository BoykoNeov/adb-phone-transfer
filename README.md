# Phone Transfer

A small Windows app that copies files between an Android phone and a PC over adb.

- Start it by double-clicking `Phone Transfer.exe`.
- **Copy to PC** copies the selected files and folders to the "Save to" folder.
- **Send files / Send folder** copies from the PC into the phone folder on screen.
- Existing files are never overwritten. Identical files (same size and date) are
  skipped; different files with the same name are saved as `name (1)`.
- Empty folders are not copied.

## Requirements

- adb: `winget install Google.PlatformTools`
- USB debugging turned on, and this PC allowed on the phone

## Building

The exe is not stored in git. Run `build.ps1` to create it (needs Python 3.8+),
or run the source directly with `pythonw phone_transfer.pyw`.
