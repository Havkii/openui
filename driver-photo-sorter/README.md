# Driver Photo Sorter

Sorts a folder of event photos into one folder per driver, using the number on each vehicle.
It runs on your own computer, in your browser.

## Start it

1. Install Python 3.10 or newer from [python.org](https://www.python.org/downloads/).
2. Double-click `start-mac-linux.command` (Mac) or `start-windows.bat` (Windows). The first start
   takes a minute while it installs what it needs. If your Mac blocks the file, open Terminal, type
   `sh ` (with the space), drag the file in, and press Enter.

## Use it

1. **Photos:** choose the folder. Subfolders are included.
2. **Drivers:** paste your entry list, one per line, such as `23, Alex Smith`.
3. **Read numbers:** Claude reads the number in each photo. Anything unsure is marked for review.
4. **Check:** choose "Needs review", type the right number and press Enter to go to the next photo.
   Use commas for several drivers. Pressing Enter without typing accepts what is there.
5. **Sort:** photos are copied into a new folder next to the original, named "… - Sorted".

```
Saturday - Sorted/
  7 - Sam Jones/
  23 - Alex Smith/
  _Needs review/
```

A photo with several drivers is copied into each driver's folder. RAW files and `.xmp` sidecars stay
with their JPEG. Originals are never moved or changed, and each sort makes a fresh folder.

## Reading numbers automatically

This uses the Claude API, which is billed separately from a Claude subscription. Either sign in, or
create a key at [platform.claude.com](https://platform.claude.com) and paste it into the app:

```sh
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

A pasted key is kept only until you close the app. The app shows a rough cost before you start. A
reduced copy of each photo and your driver list are sent to Claude. The "Most accurate" reader
(Claude Opus 5.6) needs 30-day data retention on your API account. If it declines a photo, another
Claude model may be tried automatically.

Without a key, you can type the numbers yourself and sort the same way.

Progress is saved in `.driver-photo-sorter` in your home folder, so photos aren't read or billed
twice. It is safe to delete.

## Tests

```sh
pip install -r requirements.txt pytest && pytest
```
