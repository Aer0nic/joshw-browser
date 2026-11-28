"""
hoot_backend.py - runs the hoot sound emulator (DMP SOFT) for the Hoot archive.

hoot is a Windows program; the only published source is from 2001 and covers
about 55 of the archive's ~6,500 sets, so on Linux the current hoot.exe runs
under Wine, hidden, and the hoot player window (hoot_player.py) drives it
through hoot's own remote-control interface (hootserv.dll / hootclient.exe).

Setup (done once, by setup_hoot()):
  * download hoot (pinned release, sha256-checked) and joshw's hoot XML pack
    (the game lists for arcade, SG-1000, Spectrum, Mega Drive, ... sets)
  * merge the two game lists and convert every Shift_JIS XML to UTF-8
    (Wine's MSXML can't read Shift_JIS)
  * make hootq.exe: hootclient.exe with its "Success." message box call
    patched out (the box waits for a click, so every command would hang)
  * create a private Wine prefix with the Visual C++ runtime (hoot needs
    mfc140.dll) and unmanaged X11 windows (no taskbar entry)
  * build index.json: archive name -> games -> song codes and titles

Control (HootServer):
  * hoot.exe runs with its window off-screen; the set's .zip is copied into
    its data folder
  * "title" loads a game. hootclient reads title="..." from the raw command
    line, and Wine escapes quotes when it builds one from argv, so these
    commands go through a Shift_JIS .bat file run by cmd.exe
  * "code N" plays song N, "volume" sets the level (0x100 = 100%)
  * pause/stop suspend the hoot process (most hoot drivers ignore "stop")

Run `python3 hoot_backend.py --setup` to set hoot up from a terminal.
"""
import hashlib
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

HOOT_URL = "https://dmpsoft.s17.xrea.com/data/hoot20251231.7z"
HOOT_SHA256 = "41e2eced89696c5077e18cd84e188361462aa7100f946fa74ee657feb4c12c57"
XML_PACK_URL = "http://hoot.joshw.info/hoot_2024-06-21.7z"
XML_PACK_SHA256 = "1368912188dc33601d9e0bb804b68ab7590257a6e3c909dc327ddc9faaeb3c42"
VCREDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
SETUP_VERSION = "hoot20251231+xml20240621/1"
INDEX_VERSION = 2  # bump when parse_games() changes: the index is rebuilt

# hootclient.exe (x64, 2025-12-31): the call to MessageBoxA that reports
# "Success." / errors after a command. Replaced with NOPs.
CLIENT_PATCH_OFFSET = 0x58A
CLIENT_PATCH_ORIGINAL = bytes.fromhex("ff1580510700")

USER_AGENT = "joshw-browser"
# Folders of hoot.joshw.info that are not hoot sets
NON_HOOT_FOLDERS = {"!mdscene_arcade_vgm", "qsf"}

_index_cache = None


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def _cache_dir():
    if IS_WINDOWS:
        base = Path(os.path.expanduser("~/Documents")) / "joshw"
    else:
        base = Path(os.path.expanduser("~/.config")) / "joshw"
    base.mkdir(parents=True, exist_ok=True)
    return base


def hoot_dir():
    return _cache_dir() / "hoot"


def app_dir():
    """hoot's program folder (hoot.exe, xml/, xml2/, hoot.ini, data/)."""
    return hoot_dir() / "app"


def prefix_dir():
    return hoot_dir() / "prefix"


def index_path():
    return hoot_dir() / "index.json"


def _marker_path():
    return hoot_dir() / "installed.txt"


def is_installed():
    try:
        return (_marker_path().read_text(encoding="utf-8").strip() == SETUP_VERSION
                and (app_dir() / "x64" / "hoot.exe").exists()
                and (app_dir() / "x64" / "hootq.exe").exists()
                and index_path().exists())
    except OSError:
        return False


def wine_path():
    return shutil.which("wine") or shutil.which("wine64")


def missing_requirements():
    """Programs setup needs that aren't installed, as a list of names."""
    missing = []
    if not IS_WINDOWS and not wine_path():
        missing.append("wine")
    if not _find_7z():
        missing.append("7z")
    return missing


def _find_7z():
    for name in ("7z", "7za", "7zz"):
        p = shutil.which(name)
        if p:
            return p
    for p in (_cache_dir() / "7z", _cache_dir() / "7za"):
        if p.exists():
            return str(p)
    return None


# ---------------------------------------------------------------------------
# Recognising hoot sets
# ---------------------------------------------------------------------------
def is_hoot_set_url(url):
    """True for a hoot set on hoot.joshw.info (a .zip inside a system folder),
    False for the VGM packs, QSF packs and the files at the site root."""
    import urllib.parse
    parsed = urllib.parse.urlparse(url)
    if not (parsed.hostname or "").lower().startswith("hoot."):
        return False
    parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
    if len(parts) < 2 or not parts[-1].lower().endswith(".zip"):
        return False
    return parts[0].lower() not in NON_HOOT_FOLDERS


def load_index():
    """archive name -> [game dicts]. Rebuilt from hoot's game lists when it
    was made by an older version of this module."""
    global _index_cache
    if _index_cache is None:
        data = {}
        try:
            with open(index_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            pass
        if data.get("version") == INDEX_VERSION:
            _index_cache = data.get("sets", {})
        elif (app_dir() / "xml").is_dir():
            _index_cache = build_index(app_dir())
            save_index(_index_cache)
        else:
            _index_cache = {}
    return _index_cache


def save_index(index):
    tmp = index_path().with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": INDEX_VERSION, "sets": index}, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, index_path())


def archive_name(zip_path):
    return Path(str(zip_path)).stem.lower()


def games_for(zip_path):
    """Game entries (dicts) for this set, from index.json; [] if unknown."""
    return list(load_index().get(archive_name(zip_path), []))


def looks_like_hoot_set(path):
    """For routing local files: a .zip that hoot knows, or one the browser
    stored as a hoot set (before hoot was set up, the index doesn't exist)."""
    p = str(path)
    if not p.lower().endswith(".zip"):
        return False
    if games_for(p):
        return True
    return f"{os.sep}hoot_sets{os.sep}" in p


# ---------------------------------------------------------------------------
# Game list parsing
# ---------------------------------------------------------------------------
_GAME_RE = re.compile(r"<game>(.*?)</game>", re.S)
_NAME_RE = re.compile(r"<name>(.*?)</name>", re.S)
_DRIVER_RE = re.compile(r'<driver(?:\s+type\s*=\s*"([^"]*)")?\s*>(.*?)</driver>', re.S)
_ALIAS_RE = re.compile(r'<driveralias(?:\s+type\s*=\s*"([^"]*)")?\s*>(.*?)</driveralias>', re.S)
_ROMLIST_RE = re.compile(r'<romlist[^>]*\barchive\s*=\s*"([^"]+)"')
_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def _text(s):
    return html.unescape((s or "").strip())


def _int(s):
    try:
        return int(str(s).strip(), 0)
    except (TypeError, ValueError):
        try:
            return int(str(s).strip(), 16)
        except (TypeError, ValueError):
            return None


# Song-list entries that only silence the driver ("[STOP]", "Stop the Music",
# "05 : STOP", "BGM Stop", ...). Real songs such as "Time Stop" or
# "Don't Stop" don't match: the whole label (after a "FILE.EXT :" or number
# prefix) must be the stop command.
_TITLE_PREFIX = re.compile(r"^(?:[^\s:]+\s*:\s*)?(?:#?[0-9a-f]{2,4}\s*:?\s+)?", re.I)
_STOP_TITLE = re.compile(
    r"[\s\-\[(]*(?:command:\s*sound\s+|music\s+|bgm\s+|se\s+|effect\s+|sound\s+)?stop"
    r"(?:\s+(?:the\s+)?music)?(?:\s*\(演奏停止\))?[\s\-\])]*(?:※.*)?", re.I)
# <range> banks of sound effects (kept only when a game has nothing else)
_SFX_RANGE = re.compile(r"^\s*(?:sfx|se|s\.e\.|effects?|voices?|jingles?)\b", re.I)
_TITLELIST_ITEM_RE = re.compile(
    r'<title\s+code\s*=\s*"([^"]+)"[^>]*>(.*?)</title>|<range\s+([^>]*)>(.*?)</range>', re.S)
MAX_RANGE_ENTRIES = 256


def is_stop_entry(label):
    return bool(_STOP_TITLE.fullmatch(_TITLE_PREFIX.sub("", label.strip(), count=1)))


def _song_list(block):
    """[[code, title]] from a game's <titlelist>: <title>s and <range>s in
    order, without stop entries, and without sound-effect ranges unless the
    game has nothing else."""
    songs, sfx = [], []
    for code, label, range_attrs, range_label in _TITLELIST_ITEM_RE.findall(block):
        if range_attrs:
            a = dict(_ATTR_RE.findall(range_attrs))
            lo, hi = _int(a.get("min")), _int(a.get("max"))
            if lo is None or hi is None or hi < lo:
                continue
            fmt = " ".join(_text(range_label).split())
            target = sfx if _SFX_RANGE.match(fmt) else songs
            for n in range(lo, min(hi, lo + MAX_RANGE_ENTRIES - 1) + 1):
                try:
                    text = fmt % n
                except (TypeError, ValueError):
                    text = f"{fmt} {n:02X}"
                target.append([n, text])
        else:
            n = _int(code)
            text = " ".join(_text(label).split())
            if n is not None and not is_stop_entry(text):
                songs.append([n, text])
    return songs or sfx


def parse_games(xml_text, xml_name=""):
    """[(archive, game dict)] for every <game> with a romlist archive."""
    out = []
    for block in _GAME_RE.findall(_COMMENT_RE.sub("", xml_text)):
        arc = _ROMLIST_RE.search(block)
        name = _NAME_RE.search(block)
        drv = _DRIVER_RE.search(block)
        if not (arc and name and drv):
            continue
        alias = _ALIAS_RE.search(block)
        if alias:
            major, sub = _text(alias.group(2)), _text(alias.group(1))
        else:
            major, sub = _text(drv.group(2)), _text(drv.group(1))
        titles = _song_list(block)
        out.append((arc.group(1).lower(), {
            "name": _text(name.group(1)), "major": major, "sub": sub,
            "driver": _text(drv.group(2)), "type": _text(drv.group(1)),
            "xml": xml_name, "titles": titles,
        }))
    return out


def build_index(app):
    index = {}
    for folder in ("xml", "xml2"):
        d = app / folder
        if not d.is_dir():
            continue
        for xml in sorted(d.glob("*.xml")):
            try:
                text = xml.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for arc, game in parse_games(text, f"{folder}/{xml.name}"):
                index.setdefault(arc, []).append(game)
    return index


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
class SetupError(Exception):
    pass


def _wine_env():
    env = dict(os.environ)
    env.update({
        "WINEPREFIX": str(prefix_dir()),
        "WINEDEBUG": "-all",
        # No Mono/Gecko install prompts; hoot needs neither
        "WINEDLLOVERRIDES": "mscoree,mshtml=",
        # Japanese ANSI code page (932): hoot and hootclient compare titles as
        # Shift_JIS. Wine uses its own tables, so the locale needn't be installed.
        "LANG": "ja_JP.UTF-8",
        "LC_ALL": "ja_JP.UTF-8",
    })
    env.pop("WINEARCH", None)
    return env


def _download(url, dest, progress=None, label=""):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress and total:
                progress(f"Downloading {label}... {done * 100 // total}%")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_7z(archive, dest):
    seven = _find_7z()
    if not seven:
        raise SetupError("7-Zip (7z) is needed to unpack hoot. Install it (Debian/Ubuntu/Mint: "
                         "sudo apt install p7zip-full) and try again.")
    subprocess.run([seven, "x", "-y", f"-o{dest}", str(archive)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


_ENC_RE = re.compile(rb'^\s*<\?xml[^>]*encoding\s*=\s*"([^"]+)"', re.I)


def _to_utf8(path):
    """Rewrite a Shift_JIS XML file as UTF-8 (declaration included)."""
    data = path.read_bytes()
    m = _ENC_RE.match(data)
    enc = m.group(1).decode("ascii", "replace").lower() if m else "utf-8"
    if enc in ("utf-8", "utf8"):
        return False
    text = data.decode("cp932", errors="replace")
    text = re.sub(r'encoding\s*=\s*"[^"]+"', 'encoding="UTF-8"', text, count=1)
    path.write_bytes(text.encode("utf-8"))
    return True


def _merge_childlists(app, pack_hoot_xml):
    """hoot.xml lists the game-list files to load: keep the release's list and
    add the pack's extra ones (xml2/..., and xml/ files only the pack has)."""
    main_xml = app / "hoot.xml"
    main = main_xml.read_bytes().decode("utf-8")
    extra = pack_hoot_xml.read_bytes()
    m = _ENC_RE.match(extra)
    extra = extra.decode("cp932" if m and m.group(1).lower() != b"utf-8" else "utf-8", errors="replace")
    lists = []
    for entry in re.findall(r"<list>([^<]*)</list>", main) + re.findall(r"<list>([^<]*)</list>", extra):
        if entry not in lists and (app / entry.replace("\\", "/")).exists():
            lists.append(entry)
    start, end = main.index("<childlists>"), main.index("</childlists>")
    body = "".join(f"\t\t<list>{entry}</list>\r\n" for entry in lists)
    main_xml.write_bytes((main[:start] + "<childlists>\r\n" + body + "\t" + main[end:]).encode("utf-8"))


def _patch_client(app):
    src = app / "x64" / "hootclient.exe"
    data = bytearray(src.read_bytes())
    end = CLIENT_PATCH_OFFSET + len(CLIENT_PATCH_ORIGINAL)
    if bytes(data[CLIENT_PATCH_OFFSET:end]) != CLIENT_PATCH_ORIGINAL:
        raise SetupError("hootclient.exe is not the expected version; can't patch it.")
    data[CLIENT_PATCH_OFFSET:end] = b"\x90" * len(CLIENT_PATCH_ORIGINAL)
    (app / "x64" / "hootq.exe").write_bytes(bytes(data))


def write_ini(app, position=(-8000, -8000)):
    """hoot.ini with our settings. ASCII only: hoot rewrites it as Shift_JIS."""
    settings = {
        "data_dir": "data", "wave_dir": "outs", "sampling_rate": "44100", "buffer": "16",
        "language": "", "title_cache_file": "hoot.xc", "name_cache_file": "",
        "search_recursive": "0", "save_window": "1", "startup_screen_size": "1",
    }
    template = app / "hoot.ini.orig"
    lines = []
    if template.exists():
        for raw in template.read_bytes().decode("cp932", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith(";") or not line.isascii():
                continue
            lines.append(line)
    out, seen, section = [], set(), None
    for line in lines:
        if line.startswith("["):
            if section == "config":
                out += [f"{k}={v}" for k, v in settings.items() if k not in seen]
            section = line.strip("[]").lower()
            out.append(line)
            if section == "window":
                out.append(f"position={position[0]},{position[1]}")
            continue
        key = line.split("=", 1)[0].strip().lower()
        if section == "window" and key == "position":
            continue
        if section == "config" and key in settings:
            seen.add(key)
            line = f"{key}={settings[key]}"
        out.append(line)
    if "[config]" not in [l.lower() for l in out]:
        out = ["[config]"] + [f"{k}={v}" for k, v in settings.items()] + out
    if "[window]" not in [l.lower() for l in out]:
        out += ["[window]", f"position={position[0]},{position[1]}"]
    (app / "hoot.ini").write_bytes(("\r\n".join(out) + "\r\n").encode("ascii", "replace"))


def _run_wine(args, timeout=600, cwd=None):
    return subprocess.run([wine_path()] + list(args), env=_wine_env(), cwd=cwd, timeout=timeout,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _wineserver_wait():
    ws = shutil.which("wineserver")
    if ws:
        try:
            subprocess.run([ws, "-w"], env=_wine_env(), timeout=120,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            pass


def _setup_prefix(work, progress):
    system32 = prefix_dir() / "drive_c" / "windows" / "system32"
    if not (prefix_dir() / "system.reg").exists():
        progress("Creating the Wine prefix (about a minute the first time)...")
        _run_wine(["wineboot", "-i"], timeout=600)
        _wineserver_wait()
    if not (system32 / "mfc140.dll").exists():
        progress("Downloading the Visual C++ runtime hoot needs...")
        redist = work / "vc_redist.x64.exe"
        _download(VCREDIST_URL, redist, progress, "Visual C++ runtime")
        progress("Installing the Visual C++ runtime into the Wine prefix...")
        _run_wine([str(redist), "/install", "/quiet", "/norestart"], timeout=600)
        _wineserver_wait()
        if not (system32 / "mfc140.dll").exists():
            raise SetupError("The Visual C++ runtime did not install into the Wine prefix.")
    progress("Configuring Wine...")
    key = r"HKEY_CURRENT_USER\Software\Wine\X11 Driver"
    # Unmanaged windows: hoot's (off-screen) window gets no taskbar entry
    _run_wine(["reg", "add", key, "/v", "Managed", "/t", "REG_SZ", "/d", "N", "/f"], timeout=120)
    _run_wine(["reg", "add", key, "/v", "Decorated", "/t", "REG_SZ", "/d", "N", "/f"], timeout=120)
    _wineserver_wait()


def setup_hoot(progress=print):
    """Download and prepare hoot. Raises SetupError (or OSError) on failure."""
    global _index_cache
    if IS_WINDOWS:
        raise SetupError("The hoot player currently runs on Linux only.")
    missing = missing_requirements()
    if missing:
        raise SetupError("Missing: " + ", ".join(missing) + ".\nInstall them (Debian/Ubuntu/Mint: "
                         "sudo apt install wine p7zip-full) or run Options > Install Dependencies.")
    stop_hoot()
    hoot_dir().mkdir(parents=True, exist_ok=True)
    for stale in list(hoot_dir().glob("hootsetup_*")) + list(hoot_dir().glob("hootctl_*")):
        shutil.rmtree(stale, ignore_errors=True)  # left by an interrupted run
    work = Path(tempfile.mkdtemp(prefix="hootsetup_", dir=str(hoot_dir())))
    try:
        progress("Downloading hoot...")
        hoot_7z = work / "hoot.7z"
        _download(HOOT_URL, hoot_7z, progress, "hoot")
        if _sha256(hoot_7z) != HOOT_SHA256:
            raise SetupError("The hoot download doesn't match the expected file.")
        progress("Downloading the hoot game lists...")
        pack_7z = work / "xmlpack.7z"
        _download(XML_PACK_URL, pack_7z, progress, "game lists")
        if _sha256(pack_7z) != XML_PACK_SHA256:
            raise SetupError("The hoot game-list download doesn't match the expected file.")

        progress("Unpacking...")
        new_app = work / "app"
        pack = work / "pack"
        _extract_7z(hoot_7z, new_app)
        _extract_7z(pack_7z, pack)
        # Game lists: the release's xml/ wins; add the pack's xml2/ and the
        # xml/ files only the pack has
        for sub in ("xml", "xml2"):
            src = pack / sub
            if not src.is_dir():
                continue
            (new_app / sub).mkdir(exist_ok=True)
            for f in src.glob("*.xml"):
                target = new_app / sub / f.name
                if not target.exists():
                    shutil.copy2(f, target)
        _merge_childlists(new_app, pack / "hoot.xml")

        progress("Converting game lists to UTF-8...")
        for f in list((new_app / "xml").glob("*.xml")) + list((new_app / "xml2").glob("*.xml")):
            _to_utf8(f)

        _patch_client(new_app)
        shutil.copy2(new_app / "hoot.ini", new_app / "hoot.ini.orig")
        write_ini(new_app)
        (new_app / "data").mkdir(exist_ok=True)

        progress("Building the game index...")
        index = build_index(new_app)
        if not index:
            raise SetupError("No games found in hoot's game lists.")

        old = hoot_dir() / "app"
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
        shutil.move(str(new_app), str(old))
        save_index(index)
        _index_cache = None

        _setup_prefix(work, progress)

        progress("Building hoot's title cache...")
        server = HootServer()
        try:
            server.start()
        finally:
            server.shutdown()
        _marker_path().write_text(SETUP_VERSION + "\n", encoding="utf-8")
        progress(f"hoot is ready ({len(index)} sets known).")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Running hoot
# ---------------------------------------------------------------------------
def _hoot_exe_windows_path():
    return "Z:" + str(app_dir() / "x64" / "hoot.exe").replace("/", "\\")


def prepare_data_dir():
    """hoot only accepts "title" requests for games in its title cache, and
    caches only games whose .zip is in its data folder when it starts. So the
    data folder holds an empty placeholder .zip for every known set (hoot
    checks names, not contents); a set's real .zip is copied over its
    placeholder just before it is loaded. Sets copied in earlier are emptied
    again here so the folder doesn't grow."""
    data = app_dir() / "data"
    data.mkdir(exist_ok=True)
    present = {}
    for f in data.iterdir():
        present[f.name] = f
    for arc in load_index():
        name = arc + ".zip"
        f = present.pop(name, None)
        try:
            if f is None:
                (data / name).touch()
            elif f.stat().st_size:
                f.write_bytes(b"")
        except OSError:
            pass
    for f in present.values():  # not a known set
        try:
            f.unlink()
        except OSError:
            pass


def find_hoot_pids():
    """PIDs of hoot.exe processes started from our install (Linux)."""
    target = _hoot_exe_windows_path().lower()
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                first = f.read().split(b"\0", 1)[0].decode("utf-8", "replace").lower()
        except OSError:
            continue
        if first == target:
            pids.append(int(entry))
    return pids


def stop_hoot():
    """End every process in our Wine prefix (only hoot runs there)."""
    if IS_WINDOWS or not prefix_dir().exists():
        return
    for pid in find_hoot_pids():
        try:
            os.kill(pid, signal.SIGCONT)  # a suspended process can't exit
        except OSError:
            pass
    ws = shutil.which("wineserver")
    if ws:
        try:
            subprocess.run([ws, "-k"], env=_wine_env(), timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            pass
    # A hoot whose prefix was deleted or recreated has a wineserver -k can't
    # reach: end it directly
    for pid in find_hoot_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0] != b"Z"
    except (OSError, IndexError):
        return True


class HootError(Exception):
    pass


def _bat_quote(value):
    if '"' in value:
        raise HootError("This title contains a quote character, which hoot's remote control can't pass.")
    return value.replace("%", "%%")


class HootServer:
    """One hidden hoot.exe and the commands to drive it.

    Methods block (each command starts a short-lived Wine process, ~0.3 s), so
    the player calls them from a worker thread.
    """
    READY_TIMEOUT = 90.0

    def __init__(self):
        self.proc = None
        self.pid = None
        self.paused = False
        self.closed = False
        self.loaded = None  # (archive, game name) currently loaded
        self._lock = threading.RLock()
        self._tmp = Path(tempfile.mkdtemp(prefix="hootctl_", dir=str(hoot_dir())))

    # ------------------------------------------------------------ process
    def is_running(self):
        # proc is Wine's launcher (it waits while hoot runs); pid is hoot itself
        if self.proc is None or self.proc.poll() is not None:
            return False
        return self.pid is None or _pid_alive(self.pid)

    def start(self, data_files=()):
        """(Re)start hoot with these .zip files in its data folder and wait
        until it has loaded its game lists."""
        with self._lock:
            if self.closed:
                raise HootError("closed")
            stop_hoot()
            self.proc, self.pid, self.paused, self.loaded = None, None, False, None
            # Control folders of earlier players (their hoot was just stopped)
            for stale in hoot_dir().glob("hootctl_*"):
                if stale != self._tmp:
                    shutil.rmtree(stale, ignore_errors=True)
            self._tmp.mkdir(parents=True, exist_ok=True)
            prepare_data_dir()
            for f in data_files:
                self.add_data(f)
            write_ini(app_dir())
            before = set(find_hoot_pids())
            self.proc = subprocess.Popen(
                [wine_path(), str(app_dir() / "x64" / "hoot.exe")], cwd=str(app_dir()), env=_wine_env(),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            self._wait_ready()
            # Wine starts hoot as a separate process: find the one that's new
            new = [p for p in find_hoot_pids() if p not in before]
            if not new:
                raise HootError("Could not find the hoot process.")
            self.pid = max(new)

    def _wait_ready(self):
        listing = self._tmp / "list.txt"
        deadline = time.time() + self.READY_TIMEOUT
        while time.time() < deadline:
            if self.closed:
                raise HootError("closed")
            if self.proc.poll() is not None:
                raise HootError("hoot exited while starting.")
            try:
                listing.unlink()
            except OSError:
                pass
            self._client(["list", "Z:" + str(listing).replace("/", "\\")], timeout=20)
            try:
                ready = listing.stat().st_size > 0
                listing.unlink()  # every known title: tens of MB
            except OSError:
                ready = False
            if ready:
                return
            time.sleep(0.3)
        raise HootError("hoot did not become ready.")

    def add_data(self, zip_path):
        """Put a set's .zip over its placeholder in hoot's data folder (hoot
        opens it when the game is loaded)."""
        src = Path(zip_path)
        dest = app_dir() / "data" / (archive_name(src) + ".zip")
        try:
            if dest.exists() and dest.stat().st_size == src.stat().st_size:
                return
            shutil.copyfile(src, dest)
        except OSError as e:
            raise HootError(f"Could not copy {src.name} for hoot: {e}")

    def shutdown(self):
        """Stop hoot. Doesn't wait for the lock: a start() in progress sees
        `closed` (or hoot exiting) and gives up."""
        self.closed = True
        stop_hoot()
        self.proc, self.pid, self.paused, self.loaded = None, None, False, None
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ------------------------------------------------------------ commands
    def _client(self, args, timeout=15):
        try:
            return subprocess.run([wine_path(), str(app_dir() / "x64" / "hootq.exe")] + list(args),
                                  cwd=str(app_dir()), env=_wine_env(), timeout=timeout,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL).returncode
        except subprocess.TimeoutExpired:
            return None

    def _ensure_awake(self):
        if self.paused:
            self.resume()

    def load_game(self, zip_path, game):
        """Load a game (a games_for() entry) from this set."""
        with self._lock:
            if not self.is_running():
                raise HootError("hoot is not running.")
            self._ensure_awake()
            self.add_data(zip_path)
            line = ('@x64\\hootq.exe title title="{}" major="{}" sub="{}"\r\n'.format(
                _bat_quote(game["name"]), _bat_quote(game["major"]), _bat_quote(game["sub"])))
            bat = self._tmp / "title.bat"
            bat.write_bytes(line.encode("cp932", errors="replace"))
            cmd_exe = "C:\\windows\\system32\\cmd.exe"  # never a "cmd.bat" in the cwd
            subprocess.run([wine_path(), cmd_exe, "/c", "Z:" + str(bat).replace("/", "\\")],
                           cwd=str(app_dir()), env=_wine_env(), timeout=30,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.loaded = (archive_name(zip_path), game["name"])
            time.sleep(0.3)  # let the driver start before the first song request

    def play_code(self, code):
        with self._lock:
            self._ensure_awake()
            self._client(["code", f"0x{int(code):x}"])

    def set_volume(self, fraction):
        """0.0 - 1.5 of hoot's normal level."""
        with self._lock:
            if not self.is_running() or self.paused:
                return
            level = max(0, min(0x180, int(round(0x100 * float(fraction)))))
            self._client(["volume", f"0x{level:x}"])

    def pause(self):
        with self._lock:
            if self.pid and not self.paused:
                try:
                    os.kill(self.pid, signal.SIGSTOP)
                    self.paused = True
                except OSError:
                    pass

    def resume(self):
        with self._lock:
            if self.pid and self.paused:
                try:
                    os.kill(self.pid, signal.SIGCONT)
                except OSError:
                    pass
                self.paused = False


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    if "--setup" in sys.argv:
        if is_installed() and "--force" not in sys.argv:
            print("hoot is already set up.")
            sys.exit(0)
        try:
            setup_hoot(print)
        except Exception as e:
            print(f"hoot setup failed: {e}")
            sys.exit(1)
    elif "--stop" in sys.argv:
        stop_hoot()
    else:
        print(__doc__)
