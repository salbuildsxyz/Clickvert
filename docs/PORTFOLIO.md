# Clickvert

**A Windows File Explorer extension for everyday media edits**

I built Clickvert to convert, compress, and trim media without opening a separate editor. Right-click a clip, choose an action, and the new file appears beside the original.

The hardest part of trimming was keeping sound and video together after a seek. The preview uses Windows audio playback as its clock and skips late frames so the picture can catch up. I tested synchronization with generated clips that flash and beep at the same instant.

For size-limited uploads, Clickvert calculates a bitrate from the duration, encodes the video, and checks the actual file size. In the demo, it reduced a 37.0 MB MP4 to 18.4 MB while keeping the original resolution.

**Built with** Python, FFmpeg, Tkinter, Windows Shell, PyInstaller, and Inno Setup.

[Watch the demo](clickvert-demo.mp4) · [Source code](https://github.com/salbuildsxyz/Clickvert)
