# Clickvert

Convert, compress, and trim media from the right-click menu in Windows File Explorer, or in Finder on a Mac. Clickvert runs FFmpeg locally and saves each result beside the original.

[Watch the 32-second demo](docs/clickvert-demo.mp4) · [Build for Windows](packaging/README.md) · [MIT license](LICENSE)

![Clickvert previewing a seven-second selection in the trim window](docs/trim.png)

## Use Clickvert

1. Run `Clickvert-Setup-1.0.0-x64.exe` on Windows 10 or 11 x64. Setup downloads a checksum-verified copy of FFmpeg Essentials, so you need internet access during installation. Python is included.
2. Right-click an MP4 or GIF in Explorer. On Windows 11, select **Show more options** first.
3. Open **Clickvert** and choose an action. Use **Show in folder** to find the result.

Setup registers the menu for your Windows account. It replaces previous Clickvert entries and leaves default file associations alone. Remove Clickvert from **Settings → Apps → Installed apps**. Your media stays in place.

| Input | Action | Result |
| --- | --- | --- |
| MP4 | Convert to GIF | 12 fps, up to 480 px wide, with no upscaling |
| MP4 | Convert to MP3 | Audio track saved as an MP3 |
| GIF | Convert to MP4 | H.264 video |
| MP4 or GIF | Optimize for Discord | A separate `_discord` copy under 20 MB, or 10 or 50 MB if you choose |
| MP4 | Trim Video | A new `_trimmed.mp4` containing the selected section |

![MP4 actions in the Windows Shell submenu](docs/menu.png)

### Trim a clip

Drag the green handles or enter start and end times. Press **Space** to play or pause, **←** and **→** to seek by one second, and **I** or **O** to mark the start or end. Choose **Play selection** before saving.

- **Exact** starts and ends on the frames you chose. It re-encodes the selection.
- **Quick** copies the video without re-encoding, so it is almost instant. It can start a few seconds early, at the preceding keyframe.

### Fit an upload budget

By default, Clickvert targets 19 MB for encoding and checks the result against a 20,000,000-byte ceiling. Choose 10 or 50 MB in the window instead, even after it has started. Check your own upload limit before sharing. The demo clip went from **37.0 MB to 18.4 MB** at its original resolution.

When it finishes, drag the picture straight into Discord, an email or a folder.

![Conversion in progress](docs/progress.png)
![Completed optimization with original and final sizes](docs/result.png)

For MP4, Clickvert uses duration to budget video and audio bitrate. It can reduce resolution or frame rate and use two-pass H.264 encoding. Compatible small files can skip re-encoding. For GIF, it adjusts dimensions and frame rate. If the result cannot fit at usable quality, Clickvert explains why. Try trimming first or converting a GIF to MP4.

## Run from source

Use Python 3.10+ with Tkinter and FFmpeg with ffprobe. Run these commands from the repository root in PowerShell.

```powershell
winget install Gyan.FFmpeg
# Open a new terminal after installing FFmpeg.
python src\clickvert formats
python src\clickvert install --dry-run
python src\clickvert install
```

The menu runs from this folder via `pythonw.exe`. If you move the checkout or change Python installations, run install again. To remove the menu, run `python src\clickvert uninstall`. Source and packaged installations share the same menu keys under `HKEY_CURRENT_USER\Software\Classes\SystemFileAssociations\<extension>\shell\Clickvert`.

To override FFmpeg discovery, set `CLICKVERT_FFMPEG` to the absolute path to `ffmpeg.exe` with `ffprobe.exe` beside it.

```powershell
python src\clickvert convert --to gif --window "C:\Videos\holiday.mp4"
python src\clickvert convert --to mp3 "C:\Videos\holiday.mp4"
python src\clickvert convert --to discord "C:\Videos\holiday.mp4"
python src\clickvert convert --to discord --size 10 "C:\Videos\holiday.mp4"
python src\clickvert trim "C:\Videos\holiday.mp4"
python src\clickvert trim --start 0:05 --end 0:12.5 "C:\Videos\holiday.mp4"
```

## Use it on a Mac

There is no Mac installer yet, so Clickvert runs from this folder. You need [Homebrew](https://brew.sh). Run these commands from the repository root in Terminal.

```sh
brew install ffmpeg python python-tk
python3 src/clickvert install
```

Right-click an MP4 or GIF in Finder and look under **Quick Actions**. If Clickvert isn't there, turn it on in **System Settings** under the Finder extensions. If you move this folder, run install again. To remove it, run `python3 src/clickvert uninstall`.

Mac support is new. The trim preview plays without sound there (saved clips keep theirs), and you can't drag the finished file out of the window. Use **Show in folder** instead.

## How it works

- [Shell integration](src/clickvert/shell_integration.py) builds per-user Explorer commands for each supported extension.
- [Finder integration](src/clickvert/finder_integration.py) writes one Quick Action per menu entry to `~/Library/Services` on a Mac.
- [Conversion jobs](src/clickvert/converter.py) run FFmpeg in the background. The [progress window](src/clickvert/progress_window.py) handles updates and cancellation on the Tk event loop.
- [Output handling](src/clickvert/paths.py) writes to a temporary file and renames it after success. If `clip.gif` exists, the next output is `clip (1).gif`. Cancellation and failures clean up partial output.
- [Media preview](src/clickvert/media_preview.py) decodes frames and audio on worker threads. The [trim window](src/clickvert/trim_window.py) follows the playback clock to keep them synchronized.

Very long paths depend on Windows long-path support. Selecting multiple files opens separate jobs and Explorer can limit the number of selections. An unexpected shutdown can leave a `.clickvert-tmp-` file beside the source.

## Test

```powershell
python -m unittest discover -v
```

Tests generate temporary media and use a simulated registry. Some checks require Windows, Tk, FFmpeg, or an audio device and skip when unavailable. The [Windows workflow](.github/workflows/windows.yml) runs the suite on pushes and pull requests. The [Mac workflow](.github/workflows/macos.yml) runs the parts that apply to a Mac.

Clickvert is [MIT licensed](LICENSE). [FFmpeg](https://ffmpeg.org/) is a separate project distributed under its own license. The pictures and demo show a clip from [Spring](https://studio.blender.org/films/spring/) by Andy Goralczyk / Blender Foundation, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), cut and resized. The Mac desktop in the demo is drawn; the app windows are recordings of Clickvert, with waits shortened.
