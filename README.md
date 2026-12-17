# Yank - LAN Clipboard Sync

Clipboard synchronization between Windows and macOS over your LAN, in any combination.

Copy files or text on one machine, instantly paste on the other.

**Features:**
- Secure PIN pairing with AES-256-GCM encryption
- Files over 10 MB are streamed in chunks
- Text, files, and images
- No cloud. No internet. LAN only.

## Installation

**macOS (Homebrew):**
```bash
brew install nasiridrishi/tap/yank
```

**Windows (winget):**
```powershell
winget install nasiridrishi.Yank
```

**Linux (apt - Ubuntu/Debian):** builds are published, but the sync agent does not currently start on Linux.
```bash
curl -fsSL https://nasiridrishi.github.io/yank/gpg.key | sudo gpg --dearmor -o /usr/share/keyrings/yank.gpg
echo "deb [signed-by=/usr/share/keyrings/yank.gpg] https://nasiridrishi.github.io/yank yank main" | sudo tee /etc/apt/sources.list.d/yank.list
sudo apt update && sudo apt install yank-clipboard
```

---

## Quick Start

### 1. Pair Devices (One-Time)

**On machine A:**
```bash
yank pair
```
Shows a 6-digit PIN and your IP.

**On machine B:**
```bash
yank join 192.168.1.x 123456
```
Replace with actual IP and PIN. Update yank on both devices first:
1.0.x and 1.1 cannot pair with each other, though existing pairings keep working after an upgrade.

That's it. The service starts automatically and survives reboots. Copy on one machine, paste on the other.

---

## Usage

| Action | Windows | macOS | Linux |
|--------|---------|-------|-------|
| Copy files | Ctrl+C | Cmd+C | Ctrl+C |
| Copy text | Ctrl+C | Cmd+C | Ctrl+C |
| Paste | Ctrl+V | Cmd+V | Ctrl+V |

### Large Files

Files over 10 MB are announced first, then streamed in the background. The other
machine's clipboard is set when the download finishes, so wait a moment before pasting.

---

## Commands

```bash
# Pairing (one-time)
yank pair                   # Show PIN for pairing (auto-starts service)
yank join <IP> <PIN>        # Pair with another device (auto-starts service)
yank unpair --yes           # Remove pairing and uninstall service

# Service management
yank status                 # Show service and pairing status
yank stop                   # Stop the service
yank start                  # Start the service
yank logs                   # View last 50 log lines
yank logs -f                # Follow logs in real-time

# Configuration
yank config                 # Show configuration
yank config --set KEY VAL   # Change setting
yank --help                 # Show all options
```

---

## Configuration

`yank config` shows the current settings and where the file is:

- macOS: `~/Library/Application Support/Yank/config.json`
- Windows: `%LOCALAPPDATA%\Yank\config.json`

```json
{
  "sync_files": true,
  "sync_text": true,
  "sync_images": true,
  "max_file_size_mb": 100,
  "max_total_size_mb": 500
}
```

### Ignore Patterns

Edit `.syncignore` in the same folder (created on first run):
```
*.log
*.tmp
node_modules/
.git/
```

---

## Firewall

Allow TCP ports **9876** (sync) and **9877** (pairing):

**Windows (Admin PowerShell):**
```powershell
netsh advfirewall firewall add rule name="Yank" dir=in action=allow protocol=tcp localport=9876,9877
```

**Linux:**
```bash
sudo ufw allow 9876:9877/tcp
```

**macOS:** Click **Allow** when macOS asks to let "Python" (Homebrew install) or "yank" find devices on
local networks. Until then this Mac can receive but not send. If you missed the prompt, turn it on in
System Settings > Privacy & Security > Local Network, then run `yank stop` and `yank start`.

---

## Security

- **PIN Pairing**: SPAKE2 key exchange; the PIN and the key never cross the network
- **AES-256-GCM**: All data encrypted
- **LAN Only**: Never touches the internet

---

## Building from Source

For developers who want to build the executable:

```bash
# Clone and setup
git clone https://github.com/nasiridrishi/yank.git
cd yank
python -m venv venv
source venv/bin/activate  # or .\venv\Scripts\activate on Windows
pip install -e ".[dev,macos]"  # or [dev,windows] or [dev,linux]

# Build standalone executable
./build.sh      # macOS/Linux
.\build.ps1     # Windows

# Output: dist/yank (or dist/yank.exe)
```

---

## Architecture

```
┌─────────────────────┐                    ┌─────────────────────┐
│   Windows Client    │                    │     Mac Client      │
│                     │                    │                     │
│  ┌───────────────┐  │                    │  ┌───────────────┐  │
│  │   Clipboard   │  │                    │  │   Clipboard   │  │
│  │   Monitor     │  │                    │  │   Monitor     │  │
│  └───────┬───────┘  │                    │  └───────┬───────┘  │
│          │          │                    │          │          │
│          ▼          │    Encrypted TCP   │          ▼          │
│  ┌───────────────┐  │    (AES-256-GCM)   │  ┌───────────────┐  │
│  │   Sync Agent  │◄─┼────────────────────┼─►│   Sync Agent  │  │
│  └───────────────┘  │    Port 9876       │  └───────────────┘  │
│                     │                    │                     │
└─────────────────────┘                    └─────────────────────┘
```
