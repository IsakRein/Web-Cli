"""Create the debug Chrome that web-cli drives (macOS).

web-cli talks to a Chrome listening on 127.0.0.1:9222 and, when nothing
answers there, launches /Applications/Chrome.app. This command builds that
app: a small launcher bundle that execs the real Google Chrome with
--remote-debugging-port and a profile of its own (`Chrome-Debug`). Chrome
ignores the debug flag on its default profile since Chrome 136, hence the
separate profile. The launcher execs rather than wraps Chrome, so Chrome's
code signature and Keychain access stay intact.

Steps, each safe to repeat (run it again after changing a flag):
  1. Seed the Chrome-Debug profile once from the normal Chrome profile, so
     logins, extensions and bookmarks carry over (quits a running Chrome
     first). --no-seed starts from an empty profile instead.
  2. Turn background mode off in that profile: with it on, Cmd-Q leaves
     Chrome running and it relaunches outside the launcher, without the port.
  3. (Re)build /Applications/Chrome.app, ad-hoc sign it and register it.
  4. Optional: --hide-google-chrome hides the real Google Chrome.app, so
     only the debuggable one is started by hand (undo: chflags nohidden).
  5. Optional: --default-browser makes it the default browser, so every
     clicked link lands in the debuggable profile (macOS asks once).
"""

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from ..discovery import APP, DEFAULT_PORT, PORTFILE
from ..output import console, die, emit_json

REAL_APP = "/Applications/Google Chrome.app"
REAL_PROFILE = Path("~/Library/Application Support/Google/Chrome").expanduser()
DEBUG_PROFILE = Path(PORTFILE).parent
DEFAULT_BUNDLE_ID = "io.github.isakrein.web-cli.chrome"

_INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>{bundle_id}</string>
  <key>CFBundleName</key><string>Chrome</string>
  <key>CFBundleExecutable</key><string>droplet</string>
  <key>CFBundleIconFile</key><string>droplet</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleDevelopmentRegion</key><string>en</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <!-- http/https handler: required to be offered as the default browser -->
  <key>CFBundleURLTypes</key>
  <array>
    <dict>
      <key>CFBundleURLName</key><string>Web site URL</string>
      <key>CFBundleTypeRole</key><string>Viewer</string>
      <key>CFBundleURLSchemes</key>
      <array><string>http</string><string>https</string></array>
    </dict>
  </array>
</dict>
</plist>
"""

_SET_DEFAULT_BROWSER = """
import AppKit
let ws = NSWorkspace.shared
let appURL = URL(fileURLWithPath: CommandLine.arguments[1])
let cur = ws.urlForApplication(toOpen: URL(string: "https://example.com")!)
if cur?.standardizedFileURL != appURL.standardizedFileURL {
  for scheme in ["http", "https"] {
    let sem = DispatchSemaphore(value: 0)
    ws.setDefaultApplication(at: appURL, toOpenURLsWithScheme: scheme) { _ in sem.signal() }
    sem.wait()
  }
}
"""

_LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
               "LaunchServices.framework/Support/lsregister")


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def _debug_chrome_running():
    return _run(["pgrep", "-qf", f"user-data-dir={DEBUG_PROFILE}"]).returncode == 0


def _seed_profile(done):
    if DEBUG_PROFILE.exists():
        done.append(("profile", f"kept {DEBUG_PROFILE}"))
        return
    if not REAL_PROFILE.exists():
        done.append(("profile", "new, empty (no Chrome profile to copy)"))
        return
    _run(["osascript", "-e", 'quit app "Google Chrome"'])
    _run(["ditto", str(REAL_PROFILE), str(DEBUG_PROFILE)], check=True)
    done.append(("profile", f"copied from {REAL_PROFILE}"))


def _background_mode_off(done):
    state = DEBUG_PROFILE / "Local State"
    if not state.exists():
        return
    if _debug_chrome_running():  # Chrome rewrites Local State on exit
        done.append(("background mode", "unchanged (debug Chrome is running; rerun with it closed)"))
        return
    data = json.loads(state.read_text())
    if data.get("background_mode", {}).get("enabled") is not False:
        data["background_mode"] = {"enabled": False}
        state.write_text(json.dumps(data))
        done.append(("background mode", "turned off"))


def _build_app(bundle_id, icon, done):
    app = Path(APP)
    macos, res = app / "Contents/MacOS", app / "Contents/Resources"
    macos.mkdir(parents=True, exist_ok=True)
    res.mkdir(parents=True, exist_ok=True)
    # arch -arm64: a bash-launched Chrome can otherwise pick the x86_64 slice.
    arch = 'arch -arm64 ' if platform.machine() == "arm64" else ""
    launcher = macos / "droplet"
    launcher.write_text(
        "#!/usr/bin/env bash\n"
        f'exec {arch}"{REAL_APP}/Contents/MacOS/Google Chrome" \\\n'
        f"  --remote-debugging-port={DEFAULT_PORT} \\\n"
        '  --user-data-dir="$HOME/Library/Application Support/Google/Chrome-Debug" \\\n'
        '  "$@"\n')
    launcher.chmod(0o755)
    (app / "Contents/Info.plist").write_text(_INFO_PLIST.format(bundle_id=bundle_id))
    src = Path(icon).expanduser() if icon else Path(REAL_APP) / "Contents/Resources/app.icns"
    if src.exists():
        shutil.copyfile(src, res / "droplet.icns")
    elif icon:
        die(f"icon not found: {src}")
    _run(["codesign", "--force", "-s", "-", str(app)])
    _run([_LSREGISTER, "-f", str(app)])
    done.append(("app", f"{APP} (port {DEFAULT_PORT}, bundle id {bundle_id})"))


def _hide_real_chrome(done):
    r = _run(["chflags", "hidden", REAL_APP])
    if r.returncode == 0:
        done.append(("Google Chrome.app", "hidden (undo: chflags nohidden)"))
    else:
        done.append(("Google Chrome.app", "could not hide it: give this terminal App Management "
                                          "in System Settings > Privacy & Security"))


def _make_default_browser(done):
    if not shutil.which("swift"):
        done.append(("default browser", "not set: swift not found (install the Xcode command line "
                                        "tools, or set it in System Settings > Desktop & Dock)"))
        return
    _run(["swift", "-", APP], input=_SET_DEFAULT_BROWSER)
    done.append(("default browser", f"{APP} (macOS may ask to confirm)"))


async def run(args, conn):
    if sys.platform != "darwin":
        die("setup-chrome is macOS only; elsewhere start Chrome with "
            f"--remote-debugging-port={DEFAULT_PORT} and a separate --user-data-dir")
    if not os.path.isdir(REAL_APP):
        die(f"{REAL_APP} not found: install Google Chrome first (brew install --cask google-chrome)")
    done = []
    if not args.no_seed:
        _seed_profile(done)
    _background_mode_off(done)
    _build_app(args.bundle_id, args.icon, done)
    if args.hide_google_chrome:
        _hide_real_chrome(done)
    if args.default_browser:
        _make_default_browser(done)

    if args.json:
        emit_json({"app": APP, "port": DEFAULT_PORT, "profile": str(DEBUG_PROFILE),
                   "steps": [{"step": k, "result": v} for k, v in done]})
        return
    for k, v in done:
        console.print(f"[green]ok[/] [bold]{k}[/]: {v}")
    if not _debug_chrome_running():
        console.print(f"[dim]start it with: open -a {APP}[/]")
