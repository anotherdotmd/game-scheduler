# Game Download Scheduler

A tiny, dependency-free Windows tool that runs your game downloads on a
schedule. At a **start time** it opens **Steam** and the **Epic Games Launcher**
so queued downloads run; at a **stop time** it closes them and puts the PC into
**sleep**. Control it from a **system-tray icon** or a **web UI** reachable on
your LAN.

No installer, no admin rights, no third-party packages — just Python's standard
library plus a couple of PowerShell scripts.

## Features

- Scheduled start/stop with **overnight windows** (e.g. `23:00` → `07:00`).
- Opens Steam and/or Epic Games Launcher to resume queued downloads.
- Three Steam install modes: resume what's already queued (no dialog), prompt
  via `steam://install/<appid>`, or install unattended with SteamCMD.
- Closes the launchers at the stop time (pausing downloads) and sleeps the PC.
- **System-tray icon** (no console window) with quick actions.
- **Web UI** bound to your LAN IP, auto-detected — works on any IP / subnet.
- **Starts at logon** via a per-user scheduled task (limited privilege).
- Sleep-grace guard: won't surprise-sleep if the PC wakes long after the stop time.
- Optional HTTP Basic auth for the web UI.

## Requirements

- Windows 10/11 with Steam and/or the Epic Games Launcher installed.
- Python 3.9+ (with `pythonw.exe`). No `pip install` needed.
- PowerShell 5.1 (built into Windows).

## Install

1. Copy this folder anywhere, e.g. `C:\tools\game-scheduler`.
2. Run once (PowerShell):

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

   This registers a logon task and (if run elevated) adds a firewall rule for
   TCP 8787 scoped to your current subnet. Then start it now:

   ```powershell
   Start-ScheduledTask -TaskName GameDownloadScheduler
   ```

3. Look for the **tray icon** (right-click for options) and open the web UI from
   there, or browse to the printed LAN URL (default `http://<your-ip>:8787/`).

To remove everything:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
```

## Usage

- **Tray icon** (right-click): Open web UI · Start downloads now · Stop downloads ·
  Sleep PC · Exit. Double-click opens the web UI.
- **Web UI**: set start/stop times, enable the schedule, toggle Steam/Epic,
  add Steam app IDs, and trigger actions manually. Settings save to
  `config.json` next to the scripts.

### Configuration

`config.json` is created on first save (see `config.example.json` for defaults):

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Master switch for the scheduled start/stop. |
| `start_time` / `stop_time` | `01:00` / `07:00` | 24h `HH:MM`. `start > stop` = overnight. |
| `launch_steam` / `launch_epic` | `true` | Open that launcher at the start time. |
| `steam_apps` | `[]` | Steam app IDs used by the `prompt` and `steamcmd` install modes. |
| `steam_install_mode` | `queue` | `queue` = only open Steam (no dialog); `prompt` = `steam://install/<id>` (asks for the drive); `steamcmd` = unattended install via SteamCMD. |
| `steamcmd_path` | `""` | Path to `steamcmd.exe`; blank = auto-detect. |
| `steamcmd_install_dir` | `""` | Base folder for SteamCMD installs (each app goes into `<dir>\<appid>`); blank = SteamCMD's default. |
| `steamcmd_username` | `""` | Steam account for SteamCMD; blank = `anonymous`. No password is stored (see below). |
| `close_launchers_on_stop` | `true` | Close launchers at the stop time. |
| `sleep_on_stop` | `true` | Sleep the PC at the stop time. |
| `sleep_grace_minutes` | `60` | Only sleep if within this many minutes of the stop time. |
| `bind_host` | `auto` | `auto` = this PC's LAN IP; or `127.0.0.1`; or a specific IP. |
| `auth_user` / `auth_password` | `admin` / `""` | HTTP Basic login. Empty password = no login. |
| `port` | `8787` | Web UI port (restart to apply). |

## How it works

- **Steam** is launched from its install path; queued downloads resume
  automatically. How `steam_apps` is handled depends on `steam_install_mode`
  (see [Steam installs](#steam-installs-without-the-drive-dialog)). Steam is
  stopped gracefully with `steam.exe -shutdown` (falls back to `taskkill`).
- **Epic Games Launcher** is launched directly; queued downloads resume
  automatically. Epic has no documented unattended-install URI, so queue installs
  once in the launcher — the scheduler then resumes them unattended.
- **Sleep** uses `powrprof.dll!SetSuspendState(FALSE, FALSE, FALSE)` — a
  non-admin call that puts the PC into S3 standby (true sleep; hibernation off).
- **Scheduler**: a background thread checks every 15s. A window is `[start, stop)`.
  On entering it runs the start action once; on leaving it runs the stop action
  once. State is persisted in `state.json` so a reboot mid-window re-opens the
  launchers and a wake long after the stop time does not re-sleep.

## Steam installs without the drive dialog

`steam://install/<appid>` always makes the Steam client ask which drive to
install to, and there is no supported way to suppress that dialog. Pick one of:

1. **Queue once (`steam_install_mode: queue`, the default).** In Steam, start
   the download once and pick the drive. Steam remembers it and resumes that
   download by itself every time it starts, so the scheduler only has to open
   Steam. Leave `steam_apps` empty in this mode.
2. **SteamCMD (`steam_install_mode: steamcmd`).** SteamCMD downloads and
   installs `steam_apps` unattended, with no dialog at all.
3. **Prompt (`steam_install_mode: prompt`).** Sends `steam://install/<appid>`
   for each app ID, which is the old behaviour and does show the drive dialog.

### Setting up SteamCMD mode

1. Install SteamCMD (e.g. unzip the [Valve zip](https://developer.valvesoftware.com/wiki/SteamCMD)
   into `C:\steamcmd`). `steamcmd_path` is auto-detected from there,
   `%LOCALAPPDATA%\steamcmd` and `PATH`; set it explicitly if yours lives
   elsewhere.
2. **Log in once, by hand**, so SteamCMD caches the session itself:

   ```powershell
   C:\steamcmd\steamcmd.exe +login <your-steam-account> +quit
   ```

   Enter the password and Steam Guard code in that console. SteamCMD stores the
   session in its own profile; the scheduler never sees or stores your Steam
   password, and the web UI has no field for it. Set `steamcmd_username` to that
   account name. Leave it blank to install anonymously (works only for apps
   that allow anonymous downloads, e.g. dedicated servers).
3. Set `steamcmd_install_dir` to a Steam library folder (e.g. `D:\SteamLibrary`)
   so the Steam client also sees the games as installed, or leave it blank for
   SteamCMD's default `steamapps` folder. Each app goes into `<dir>\<appid>`.
4. Set `steam_install_mode` to `steamcmd` and list the app IDs in `steam_apps`.

At the start time the scheduler runs `force_install_dir`, `login` and
`app_update <appid> validate` for each app in a background thread, so the
scheduler keeps ticking. At the stop time it terminates SteamCMD along with the
launchers. If SteamCMD's cached session has expired it fails that run and logs
it; log in once more by hand.

## Autostart (no admin)

`install.ps1` creates a per-user Task Scheduler entry `GameDownloadScheduler`:

- Trigger: **At log on** (current user)
- Principal: **Interactive**, **RunLevel Limited** (no elevation prompt)
- Action: `wscript.exe //nologo launch-tray.vbs` → hidden `tray.ps1` → starts
  `pythonw.exe server.py` (no console window)

A machine-level "at startup" trigger requires admin, so the task starts at
**logon**. On an auto-login PC this is effectively "on boot".

## Networking

- The web UI binds to the single LAN IP resolved from `bind_host: auto` (not
  `0.0.0.0`), so it isn't exposed on other interfaces.
- `install.ps1` opens TCP 8787 only to the **current subnet** (auto-detected
  CIDR), so it works on any IP range without hardcoding.
- The `Host` header is checked against private IPs / local hostnames to block
  DNS-rebinding from other local pages.
- LAN access is **unauthenticated** by default. Set `auth_password` to require
  HTTP Basic login; the password is redacted from `/api/state`.

## Files

| File | Purpose |
| --- | --- |
| `server.py` | Web UI + background scheduler (stdlib only). |
| `index.html` | Web UI page served at `/`. |
| `tray.ps1` | System-tray controller (WinForms NotifyIcon, no window). |
| `launch-tray.vbs` | Hidden launcher used by the logon task. |
| `install.ps1` | Registers/removes the logon task + firewall rule. |
| `config.example.json` | Default settings reference. |
| `config.json` / `state.json` / `*.log` | Local runtime files (git-ignored). |

## License

[MIT](LICENSE)
