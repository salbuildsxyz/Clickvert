# Install

**Windows:** install [Python](https://www.python.org/downloads/), then run this in PowerShell from the Clickvert folder. Open a new window after the first line.

~~~powershell
winget install Gyan.FFmpeg
python src\clickvert install
~~~

Right-click an MP4 or GIF. On Windows 11, pick **Show more options** first.

**Mac:** install [Homebrew](https://brew.sh), then run this in Terminal from the Clickvert folder.

~~~sh
brew install ffmpeg python python-tk
python3 src/clickvert install
~~~

Right-click an MP4 or GIF and look under **Quick Actions**.

To remove it, run the last command again with `uninstall`.

# Build the Windows installer

Use x64 CPython 3.12 from python.org with Tk 8.6 and Inno Setup 6.7.3. Run PowerShell at the project root.

~~~powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r packaging/requirements.txt
.\packaging\build.ps1 -Compiler "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
~~~

If ISCC.exe is on PATH, omit the compiler argument. The script uses PyInstaller to freeze the windowed launcher and Inno Setup to produce a per-user installer. The build writes the executable, installer, runtime notices, and SHA-256 checksums to dist. Build intermediates stay under build.

## Distribution

- **Clickvert-Setup-1.0.0-x64.exe** is the recommended download. It registers Explorer commands and downloads Gyan's FFmpeg Essentials ZIP over HTTPS, checks its SHA-256, and extracts it privately under the installation directory. It leaves PATH alone.
- **Clickvert.exe** includes Python and Tk. For manual deployment, keep NOTICES.txt with it and supply ffmpeg.exe and ffprobe.exe beside it or on PATH. Run the executable with the install argument to register the menu and uninstall to remove it before moving or deleting the executable. Double-clicking shows usage instructions.
- **SHA256SUMS.txt** lists the hashes of the two executables and NOTICES.txt. Verify with Get-FileHash. These builds are unsigned.

## Maintenance

Keep the package and module versions, Windows version resource, installer metadata, and output filename in sync. When updating FFmpeg, update the archive URL, byte count and SHA-256 in setup.iss, the extracted folder in src/clickvert/ffmpeg.py, the setup notice, and the Windows workflow. Check the archive layout before testing.

On a clean Windows account, install, inspect the MP4 and GIF submenus, trim and convert sample media, and uninstall. Verify the originals remain and both Clickvert menu keys disappear. Reinstalling replaces existing Clickvert registrations. Avoid testing against someone else's active installation.
