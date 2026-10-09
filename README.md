# Clickvert

Right-click a file in Windows File Explorer and convert it to another format.
Free, open source (MIT), and powered by [FFmpeg](https://ffmpeg.org/).

> **Status:** early development. Works from the terminal and from File
> Explorer's right-click menu.

## Supported conversions

| From | To  | Notes |
|------|-----|-------|
| MP4  | GIF | 12 fps, up to 480 px wide (smaller videos are not enlarged) |
| MP4  | MP3 | Extracts the audio track |
| GIF  | MP4 | H.264, plays everywhere |
| MP4  | MP4 for Discord | Shrinks to under 20 MB: saved as `clip_discord.mp4` |
| GIF  | GIF for Discord | Shrinks to under 20 MB: saved as `clip_discord.gif` |

The converted file is saved **next to the original**. The original is never
modified, and existing files are never overwritten: if `clip.gif` already
exists, the new file is named `clip (1).gif`.

## Discord optimization

Discord lets free accounts upload files up to 20 MB. "Optimize for Discord"
makes a copy that fits, keeping as much quality as it can. The result is
always checked: Clickvert never saves a file over 20,000,000 bytes, and aims
for 19 MB to leave a safety margin.

**MP4:**

- Already under 20 MB and in a format Discord plays (H.264 + AAC)? It's copied
  without re-encoding, so there's no quality loss.
- Under 20 MB but in another format (such as HEVC from an iPhone)? It's
  re-encoded at high quality to H.264 + AAC.
- Otherwise, Clickvert divides the 19 MB budget by the video's length to get a
  bitrate. It keeps the original resolution if that bitrate can keep it sharp,
  and otherwise steps down (1080p → 720p → 540p ...). It uses two-pass
  encoding to land close to the target size. 60 fps videos drop to 30 fps
  only when space is tight.
- Videos longer than about 11 minutes can't fit with watchable quality.
  Clickvert says so instead of producing a blurry mess.

**GIF:**

- Already under 20 MB? Copied unchanged.
- Slightly too big? First it tries a better color palette at the original size
  and frame rate, which is sometimes enough on its own.
- Otherwise it reduces the frame rate (not below about 15 fps) and the
  resolution together, a little at a time, checking the real size after each
  try. Fewer colors and lower frame rates are last resorts.
- GIF is a very inefficient format. If a GIF can't fit, Clickvert suggests
  converting it to MP4 instead, which is usually 5-10× smaller.

## Requirements

- Windows 10 or 11
- Python 3.10 or newer
- FFmpeg (including ffprobe, which comes with it): `winget install Gyan.FFmpeg`

Clickvert finds FFmpeg on your `PATH`. To use a specific copy, set the
`CLICKVERT_FFMPEG` environment variable to the full path of `ffmpeg.exe`.

## Right-click menu

Add Clickvert to File Explorer's right-click menu (no admin rights needed):

```powershell
python src\clickvert install --dry-run   # preview the registry changes
python src\clickvert install             # add the menu
python src\clickvert uninstall           # remove it again
```

Then right-click an MP4 or GIF file and choose **Clickvert**. Only conversions
that work for that file type are listed. On **Windows 11**, choose
**Show more options** first, or hold **Shift** while right-clicking.

What `install` does:

- It writes only under `HKEY_CURRENT_USER\Software\Classes\SystemFileAssociations\<.ext>\shell\Clickvert`,
  for your Windows account only.
- It does not change which app opens your files, and it does not change Windows'
  right-click menu settings.
- The menu runs Clickvert from this folder. If you move the folder or change
  Python versions, run `install` again.

`uninstall` deletes those `Clickvert` keys and any parent keys it leaves empty.
It never touches other apps' entries.

## Usage from the terminal

From the project folder:

```powershell
$env:PYTHONPATH = "src"
python -m clickvert convert --to gif "C:\Videos\holiday.mp4"
python -m clickvert convert --to gif --window "C:\Videos\holiday.mp4"
python -m clickvert convert --to discord "C:\Videos\holiday.mp4"
python -m clickvert formats
```

## How a conversion works

1. Clickvert checks that the file exists, can be read, and has a supported type.
2. It creates an empty placeholder next to the original, for example
   `clip.clickvert-tmp-1a2b3c4d.gif`. FFmpeg writes into this file.
3. When FFmpeg finishes successfully, the placeholder is renamed to
   `clip.gif` (or `clip (1).gif` if that name is taken).
4. If anything fails, or the conversion is cancelled, the placeholder is deleted.

If Windows itself is shut down mid-conversion, a `.clickvert-tmp-` file may
remain. It's safe to delete.

## Project layout

| File | Purpose |
|------|---------|
| `src/clickvert/conversions.py` | The table of supported conversions and their FFmpeg settings |
| `src/clickvert/discord_optimize.py` | Discord optimization: size budget, resolution and frame rate choices |
| `src/clickvert/converter.py` | Runs one conversion start to finish, with progress and cancel |
| `src/clickvert/ffmpeg.py` | Finds FFmpeg and runs it safely |
| `src/clickvert/paths.py` | Input checks, temp files, and no-overwrite naming |
| `src/clickvert/errors.py` | Error types with plain-language messages |
| `src/clickvert/progress_window.py` | The progress window (tkinter): progress bar, Cancel, result |
| `src/clickvert/shell_integration.py` | The right-click menu: registry install / uninstall / dry run |
| `src/clickvert/cli.py` | The `python -m clickvert` command |

## Known limitations

- Paths longer than 260 characters need Windows' long path support turned on
  (`LongPathsEnabled`, on by default on many Windows 11 PCs).
- Very long videos take a while to become GIFs. GIF is an inefficient format.
- Discord optimization takes longer than a plain conversion: two-pass MP4
  encoding runs the video twice, and big GIFs may need a few tries.
- Selecting several files converts each one in its own window. Windows shows
  the menu for at most 15 selected files.

## Running the tests

```powershell
python -m unittest -v
```

The end-to-end tests generate tiny sample videos with FFmpeg as they run. If
FFmpeg isn't installed, those tests are skipped.

## License

MIT. See [LICENSE](LICENSE). FFmpeg is a separate project with its own license
and is not included with Clickvert.
