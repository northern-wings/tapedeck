# Tapedeck

Paste YouTube links, get MP3 or MP4 files. Runs entirely on your PC.

## What you need

Windows 10 or 11, 64-bit, and about 2 GB of free space (more for speech models). Any PC works. An NVIDIA
card speeds up both video and transcripts. AMD and Intel graphics speed up video, with transcripts on the CPU.

## Start

Unzip the folder somewhere permanent and double-click `Tapedeck.bat`. The first run installs what's
missing (Python, FFmpeg and the app's own components) and takes a few minutes. It also
puts a Tapedeck shortcut on your Desktop and in the Start menu, so use that from then on. If Windows SmartScreen appears, choose More info, then Run anyway.

## Getting the most speed

- **MP4, Original** copies YouTube's streams without re-encoding. Nothing is faster or better quality.
- **MP4, H.264** re-encodes on the GPU only when needed. YouTube usually has H.264 up to 1080p, so
  those are copied. 1440p and 4K come as VP9 or AV1 and go through the GPU.
- **MP4, HEVC** always re-encodes on the GPU, unless the source is already HEVC.
- **MP3** runs on the CPU, one thread per file, so a playlist spreads across all your cores.
  GPUs can't encode MP3.

If GPU decoding fails on a video, Tapedeck retries with CPU decoding, then with a full CPU encode.

## Transcripts

Click **Speech models** and install the engine (whisper.cpp) and at least one model. Both are downloaded
from their official pages on GitHub and Hugging Face and checked against the published checksums. After
that, transcription runs entirely on your PC.

- **Add transcript** writes a `.txt` and/or `.srt` next to the MP3 or MP4, with the same name, so video
  players pick up the subtitles.
- **Text only** keeps just the transcript.
- **Transcribe files** works on audio and video you already have.

Already have `ggml-*.bin` models? Click the folder button in **Speech models** and choose their folder.
Transcripts run one at a time, on the GPU when
possible. A small speech detector skips music and silence first, because Whisper invents lines over them.
If a finished job says "got stuck at 15:12", Whisper looped there and lines are missing after that point:
try another model, or pick the language instead of detecting it.

**Timed text** starts each line of the `.txt` with when it was said, like `[02:30]`.

## Copied links and alerts

- **Catch copied links** adds any YouTube link you copy to the list, from any app, so you can collect a
  batch while you browse. It's off until you turn it on, and it ignores everything that isn't a YouTube link.
- **Alert when done** shows a Windows notification when the whole list has finished, unless you're already
  looking at Tapedeck.

## Updating

Tapedeck asks GitHub for a newer release when it starts. If there is one, the button at the bottom turns
orange: click **Install**, and Tapedeck restarts on the new version. The download is checked against
GitHub's checksum and test-started on your PC before any file is replaced. The files it replaced are kept
in `update\previous`. To go back, close Tapedeck and copy them over the new ones.

**Update yt-dlp** is separate. It updates the part that talks to YouTube.

## What the times mean

**Download** covers reading the video page and downloading. **Convert** is the MP3 or MP4 step. **Wait**
appears only when a file had to queue for a free conversion slot. **Total** covers all of it.

## If something goes wrong

| Problem | Try |
|---|---|
| Downloads suddenly fail | Click **Update yt-dlp**, then restart the app |
| "YouTube wants a sign-in" | Sign in to YouTube in Firefox and set **Sign-in** to Firefox. Heavy use can get an account flagged, so leave it on None normally |
| GPU isn't detected | Update your graphics driver. Hover over the status line to see the exact error |
| A shortcut stopped working, or you moved the folder | Run `Tapedeck.bat` again. If it still fails, delete `.venv` first |
| Transcripts say "transcribed on CPU" | Update your graphics driver, then click Check for update next to the engine in **Speech models** |
| Setup broke halfway | Delete the `.venv` folder and run `Tapedeck.bat` again |

To remove it, delete the folder and the two shortcuts. Python and FFmpeg can be uninstalled from Windows Settings.

## Mac and Linux

Install Python 3.11+ and FFmpeg, then run `pip install -r requirements.txt` and `python app.py`.

Download only what you have the right to. YouTube's terms restrict downloading outside its own features.

Fonts: Michroma and IBM Plex Mono, under the SIL Open Font License (see `assets`).
