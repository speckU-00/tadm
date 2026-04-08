# TADM — Termux Advanced Download Manager
## *The "Aria-Plus" System*

A Python-based CLI daemon that wraps `aria2c` and `yt-dlp` with:
- Persistent SQLite queue that survives Termux session kills
- Automatic Android wake lock management
- Smart URL routing (YouTube → yt-dlp, binaries → aria2c)
- Dead session recovery after Android's OOM killer
- Android Share menu integration via `termux-url-opener`
- Clipboard monitor for downloadable links

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    tadm/__main__.py                      │
│              CLI parser + command dispatch               │
└─────────────────┬───────────────────────────────────────┘
                  │
┌─────────────────▼───────────────────────────────────────┐
│                    tadm/core.py                          │
│              DownloadManager (orchestrator)              │
│                                                          │
│  ┌──────────────┐  ┌──────────────┐  ┌───────────────┐  │
│  │   db.py      │  │ android_hooks│  │   aria2c.py   │  │
│  │  SQLite      │  │ WakeLock     │  │  JSON-RPC     │  │
│  │  State       │  │ Storage      │  │  Controller   │  │
│  │  Machine     │  │ Paths        │  │               │  │
│  └──────────────┘  └──────────────┘  └───────────────┘  │
│                                                          │
│  ┌──────────────┐  ┌──────────────────────────────────┐  │
│  │  router.py   │  │  Clipboard Monitor (daemon thread)│  │
│  │  URL         │  │  termux-clipboard-get polling     │  │
│  │  Heuristics  │  └──────────────────────────────────┘  │
│  └──────────────┘                                        │
└─────────────────────────────────────────────────────────┘
                  │
         ┌────────▼────────┐
         │    aria2c        │  ← Single daemon, RPC-controlled
         │  (child process) │
         └─────────────────┘
```

---

## Installation

### Prerequisites

```bash
# In Termux
pkg update && pkg upgrade
pkg install python aria2 ffmpeg termux-api git

# Install yt-dlp
pip install yt-dlp --break-system-packages

# Grant storage access (required once)
termux-setup-storage
```

### Install TADM

```bash
git clone https://github.com/yourname/tadm.git
cd tadm
pip install -e . --break-system-packages

# First-time setup
tadm init
```

---

## Quick Start

```bash
# Queue a YouTube video (auto-routes to yt-dlp, 720p)
tadm add https://youtube.com/watch?v=dQw4w9WgXcQ

# Queue a direct file download
tadm add https://releases.ubuntu.com/24.04/ubuntu-24.04-desktop-amd64.iso

# Queue multiple URLs at once
tadm add https://example.com/file1.zip https://example.com/file2.apk

# Start the download daemon (foreground, shows progress)
tadm run

# Start daemon in background (survives terminal close)
tadm start

# Check status
tadm list

# Schedule downloads for off-peak hours (e.g., 2 AM)
tadm schedule --when=02:00
```

---

## Android Background Download: The Full Picture

### Why downloads die

Android's Low Memory Killer (LMK) operates on a priority system:
```
Foreground UI     → almost never killed
Visible Process   → killed under high memory pressure
Service Process   → killed under moderate pressure
Background App    → killed freely
Empty Process     → killed immediately
```

A Termux session running in the background (swiped away) is a **background app**. Android kills it without SIGTERM — it sends **SIGKILL directly**, giving our code zero cleanup time.

### How TADM survives this

1. **SQLite writes after every state change** — not batched. When aria2c reports 50% progress, we write that to disk immediately. If killed at 51%, we resume from 50%.

2. **aria2c session file** — aria2c writes its own recovery file every 5 seconds independently of TADM. Even if our DB is slightly behind, aria2c's `.aria2` control files have the exact byte offset.

3. **Orphan detection on startup** — `startup_check()` cross-references DB state vs. aria2c session file and prompts resume.

4. **Wake lock via subprocess** — `termux-wake-lock` is our child process. If Android kills TADM, the child dies too, releasing the wake lock automatically. No leaked power state.

### Maximizing background survival

For best results, enable Termux's own foreground service:
1. Pull down notification shade
2. Find the "Termux" notification
3. Tap **"Acquire Wakelock"**

This elevates Termux to a foreground service, giving it much higher OOM priority. Combined with TADM's wake lock, downloads will run reliably overnight.

---

## URL Routing Logic

```
URL received
     │
     ├─ magnet:?   → aria2c (BitTorrent mode)
     │
     ├─ youtube.com / youtu.be / twitter.com
     │  instagram.com / tiktok.com / vimeo.com
     │  twitch.tv / soundcloud.com / bandcamp.com
     │  ... (20+ sites)               → yt-dlp (720p mobile-optimized)
     │
     ├─ *.mp4 / *.mkv / *.zip / *.apk
     │  *.tar.gz / *.deb / *.pdf ...  → aria2c (4-connection segmented)
     │
     ├─ github.com/*/releases/download/*  → aria2c + Firefox UA
     │
     └─ Unknown                       → aria2c (direct attempt)
```

### yt-dlp quality format

The default mobile format string:
```
bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best
```

Override max height in config:
```toml
[download]
ytdlp_max_height = 1080
```

---

## Output Directory Structure

```
~/storage/downloads/
├── Videos/         ← mp4, mkv, avi, webm, yt-dlp output
├── Music/          ← mp3, flac, m4a, SoundCloud/Bandcamp
├── Archives/       ← zip, tar.gz, 7z, rar
├── Packages/       ← apk, deb, rpm
├── Documents/      ← pdf, epub, txt
├── Torrents/       ← magnet/torrent downloads
└── Misc/           ← everything else
```

### Scoped Storage fallback chain

```
/sdcard/Download   → fails on Android 10+ without MANAGE_EXTERNAL_STORAGE
        ↓ (EACCES)
~/storage/downloads   → FUSE bridge, always works in Termux ✓
        ↓ (if FUSE broken)
~/Downloads        ← internal Termux home, no MediaStore sync
```

TADM detects and falls back automatically with a log warning.

---

## Configuration Reference

`~/.config/tadm/config.toml`

```toml
[download]
download_dir = ""          # Empty = auto-detect best writable path
ytdlp_max_height = 720    # Max video height for yt-dlp downloads
max_concurrent = 3         # Parallel downloads in aria2c
split_connections = 4      # Connections per file (segmented HTTP)

[behavior]
clipboard_monitor = true   # Watch clipboard for download URLs
smart_share = true         # Enable URL heuristics engine
max_retries = 5            # Retries before marking as FAILED

[aria2c]
rpc_port = 6800
save_session_interval = 5  # Session write frequency (SIGKILL recovery window)

[logging]
level = "INFO"             # DEBUG | INFO | WARNING | ERROR
log_file = ""              # Empty = stderr only
```

---

## Cookies for Authenticated Downloads

Save cookies from your Android browser using the "cookies.txt" extension,
then place at any of these paths (TADM auto-detects):

```
~/storage/downloads/cookies.txt   ← preferred
~/.config/tadm/cookies.txt
~/cookies.txt
```

TADM passes the cookies file to yt-dlp automatically for all streaming
site downloads (YouTube Premium, Instagram private accounts, etc.).

---

## Commands Reference

| Command | Description |
|---|---|
| `tadm init` | First-time setup |
| `tadm add <url>` | Queue a URL |
| `tadm run` | Start daemon (foreground) |
| `tadm start` | Start daemon (background) |
| `tadm list` | Show queue |
| `tadm pause <id>` | Pause download |
| `tadm cancel <id>` | Cancel download |
| `tadm retry <id>` | Re-queue failed download |
| `tadm schedule --when=02:30` | Schedule queue start |
| `tadm url-opener-setup` | Install Share menu hook |
| `tadm status` | Show daemon + queue stats |
| `tadm clear-completed` | Remove finished entries |

---

## Debugging

```bash
# Verbose logging
tadm --debug run

# Watch aria2c log
tail -f ~/.config/tadm/aria2.log

# Watch TADM daemon log (if started with `tadm start`)
tail -f ~/.config/tadm/daemon.log

# Inspect the SQLite queue directly
sqlite3 ~/.config/tadm/queue.db "SELECT id,status,progress_bytes,total_bytes,url FROM downloads;"

# Check aria2c RPC health
curl -s "http://127.0.0.1:6800/jsonrpc" \
  -d '{"jsonrpc":"2.0","method":"aria2.getVersion","params":["token:$(cat ~/.config/tadm/rpc.secret)"],"id":1}'
```

---

## Dependencies

| Tool | Install | Purpose |
|---|---|---|
| `aria2c` | `pkg install aria2` | Core download engine |
| `yt-dlp` | `pip install yt-dlp` | Streaming site support |
| `ffmpeg` | `pkg install ffmpeg` | Audio/video merging for yt-dlp |
| `termux-api` | `pkg install termux-api` + Android app | Wake lock, notifications, clipboard |
| Python 3.8+ | `pkg install python` | Runtime (stdlib only, no extra pip deps) |

TADM itself has **zero Python dependencies beyond the standard library**.
