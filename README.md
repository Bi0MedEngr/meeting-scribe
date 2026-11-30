# Meeting Scribe

One-button meeting recorder and email-thread summarizer for macOS 14.2+ (Apple silicon).
It runs entirely on your Mac. No bot joins the call, and it does not use Zoom's or Teams' own transcription.

## What it does

- **Online calls:** a Swift helper (`capture/main.swift`) records your mic plus everything the Mac plays, through a Core Audio process tap. It follows Bluetooth headsets when they switch between call mode (16 kHz) and stereo mode (44.1 kHz).
- **In person:** records the mic only, and groups everyone in the room by voice.
- **Live transcription:** whisper.cpp (`whisper-server`, large-v3-turbo q5_0 + Silero VAD) on short segments, so each one falls inside a single speaker's turn. An optional vocabulary field helps it spell names and part numbers.
- **Speakers:** after Stop, sherpa-onnx (pyannote segmentation 3.0 + WeSpeaker ResNet34) labels the voices Person 1, 2, …. The Speakers dialog lets you name them (with suggested names), play a clip of each voice, and regroup with a known head count. Giving two groups the same name merges them.
- **During a meeting:** Mute mic (records silence, so the tracks stay aligned), Flag, Notes, and "Catch me up" (a summary of the last few minutes).
- **Summary:** `claude -p` (Claude Code, on your subscription) writes `summary.md` and `summary.docx`. A `.docx` you have opened or edited is never overwritten. If Ollama is installed, a "Summarize with" toggle also lets you use a local model (see below).
- **Email threads:** paste a thread into the Email thread tab, or choose "Summarize Copied Email" from the menu-bar icon. The summary covers the bottom line, what is waiting on you, decisions, action items, open questions, a timeline and key details. It can also answer a question you ask about the thread.
- **Always available:** runs in the menu bar and can open at login. "Transcribe Audio File…" handles recordings made elsewhere, such as on a phone.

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

### Optional: local summaries with Ollama

You don't need Ollama. Without it, the app uses Claude and doesn't show the "Summarize with" toggle. If you want summaries that never leave the Mac, install [Ollama](https://ollama.com) and pull a model:

```bash
brew install ollama && brew services start ollama
ollama pull qwen3:4b-instruct-2507-q4_K_M      # default, about 2.5 GB
```

The toggle then appears at the bottom right of the window, and Settings gets a "Local model" field. Bigger models write better summaries but need much more disk and memory. For example, `qwen3:30b-a3b-instruct-2507-q4_K_M` is about 18 GB and needs 32 GB of RAM or more. Claude is still more accurate than either.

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
