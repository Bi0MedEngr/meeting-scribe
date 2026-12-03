# Meeting Scribe

One-button meeting recorder and email-thread summarizer for macOS 14.2+ (Apple silicon).
It runs entirely on your Mac. No bot joins the call, and it does not use Zoom's or Teams' own transcription.

## What it does

- **Online calls:** a Swift helper (`capture/main.swift`) records your mic plus everything the Mac plays, through a Core Audio process tap. It follows Bluetooth headsets when they switch between call mode (16 kHz) and stereo mode (44.1 kHz).
- **In person:** records the mic only, and groups everyone in the room by voice.
- **Live transcription:** whisper.cpp (`whisper-server`, large-v3-turbo q5_0 + Silero VAD) on short segments, so each one falls inside a single speaker's turn. An optional vocabulary field helps it spell names and part numbers.
- **Speakers:** after Stop, sherpa-onnx (pyannote segmentation 3.0 + WeSpeaker ResNet34) groups the voices as Person 1, 2, …, numbered by talk time. Every voice is kept, however little it says. The Speakers dialog lets you name them (with suggested names) and play up to three clean clips of each voice from different parts of the meeting. You can also regroup with a known head count: the voices are over-split, then merged down by mean-centered voice prints, so that in a room the small fragments join their nearest voice first. Giving two groups the same name merges them.
- **During a meeting:** Mute mic (records silence, so the tracks stay aligned), Flag, Notes, and "Catch me up" (a summary of the last few minutes).
- **Summary:** `claude -p` (Claude Code, on your subscription) writes `summary.md` and `summary.docx`. A `.docx` you have opened or edited is never overwritten.
- **Email threads:** paste a thread into the Email thread tab, or choose "Summarize Copied Email" from the menu-bar icon. The summary covers the bottom line, what is waiting on you, decisions, action items, open questions, a timeline and key details. It can also answer a question you ask about the thread.
- **Always available:** runs in the menu bar and can open at login. "Transcribe Audio File…" handles recordings made elsewhere, such as on a phone.
- **Desk recorder (optional):** polls a networked desk recorder's `/status` (default `http://claude-ring.local:8080`, an ESP32 board with a mic that records conversations to its SD card) every 5 s. The menu-bar menu shows whether it is listening or recording, and notifications say when a conversation starts and when it has been saved; clicking one opens the recorder's page. `.local` names are looked up as IPv4 only, because macOS otherwise waits ~5 s for an IPv6 answer the board never sends. Set the address, or turn it off, in Settings. **Desk Recordings** (from that menu line, a desk notification, or automatically when the window opens and meetings are waiting) groups the recorder's files into meetings (parts < 2 min apart; a part ended by a swipe on the board always ends its meeting), ticks the meetings ended by a swipe that are not yet transcribed (the others are listed and counted as waiting, ≥ 60 s, but left for you to tick), and Transcribe queues the ticked ones: each is downloaded, joined, and run through the normal in-person pipeline as "Desk meeting", dated at its start, one after another. Dismiss takes a meeting off the list; Delete… removes the ticked meetings' audio from the board's SD card (after a confirmation; transcripts are kept).
- **Drag and drop:** drop an audio or video file on the window to transcribe it. Drop a past meeting's folder, or any file in it, to open that meeting.

### Global hotkeys

These use Carbon (`capture/hotkeys.swift`), so they need no Accessibility permission.

| Keys | Action |
|---|---|
| ⌃⌥⌘R | Record (online) |
| ⌃⌥⌘P | Record (in person) |
| ⌃⌥⌘M | Mute / unmute mic |
| ⌃⌥⌘K | Flag this moment |
| ⌃⌥⌘J | Catch me up |

## Requirements

- macOS 14.2 or later on Apple silicon, with Xcode Command Line Tools (`swiftc`)
- System Python 3 with `PySide6`, `numpy` and `sherpa-onnx`
- Homebrew: `whisper-cpp`, `ffmpeg`, `pandoc`
- [Claude Code](https://claude.com/claude-code) on your `PATH`, for summaries

The speech, VAD and speaker models (about 0.6 GB in total) download automatically on first use to `~/Library/Application Support/Meeting Scribe/models`.

## Build and install

```bash
./build.sh
```

This compiles the two Swift helpers and installs `/Applications/Meeting Scribe.app`, an arm64 launcher bundle around the system Python. The script will not install while the app is running. Quit it from the menu bar first, but not while a recording is in progress.

On first use, macOS asks for microphone and system-audio recording permission. Because the bundle launches Python, the prompt may say "Python".

## Output

Each meeting is saved to its own folder in `~/Documents/Meeting Notes/` (you can change this in Settings). The folder holds the audio, the transcript, `summary.md` and `summary.docx`. Email summaries go to `Meeting Notes/Email Summaries/`.

## Files

| File | Purpose |
|---|---|
| `meeting_scribe.py` | PySide6 app: UI, transcription, diarization, summaries |
| `capture/main.swift` | Audio capture helper (mic + process tap) |
| `capture/hotkeys.swift` | Global hotkey helper |
| `build.sh` | Builds and installs the app bundle |
| `make_icon.py` | Generates `AppIcon.png` |
