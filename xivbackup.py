"""The game data worth keeping, copied into a private repo and pushed while no game window runs, so a new Mac does not
start empty: PlayerTrack's sightings (its database, as SQL text, which git stores as changes) and XIV Helper's own files
(settings, stars, notes, saved views, the companies it recorded). Run hourly by the launch agent
com.jeoffersondelapena.xivbackup; run by hand it does the same once, and `--dry` only logs what it would do.

A run with a game window open does nothing: PlayerTrack may be halfway through a write. PlayerTrack's files are only read:
they are copied first and the copy is dumped. A backup that keeps failing, or that has waited a week for the game to
close, leaves a note in the game through XIV Helper's attention file."""
import datetime, fcntl, hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile

import attention
import portwatch

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIGS = os.path.join(attention.BASE, "pluginConfigs")
PLAYERTRACK = os.path.join(CONFIGS, "PlayerTrack")
HELPER = os.path.join(CONFIGS, "XIVHelper")
REPO = os.path.expanduser("~/Projects/xiv-data")
STATE = os.path.join(HERE, "xivbackup-state.json")
LOG = os.path.join(HERE, "xivbackup.log")
LOCK = os.path.join(HERE, "xivbackup.lock")
SOURCE = "Backup"
DB_FILES = ("data.db", "data.db-wal", "data.db-shm")
# logs and the crest pictures come back by themselves; the FF Logs key is a secret
SKIP_DIRS = {"diag", "crests"}
SKIP_FILES = {"fflogs-key.txt"}
SKIP_ENDINGS = (".lock", ".claim", ".new", ".tmp")
FAILING_FOR = datetime.timedelta(hours=24)
WAITING_FOR = datetime.timedelta(days=7)


def log(line, now=None):
    stamp = (now or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a") as f:
        f.write(f"{stamp} {line}\n")


def game_running(listing=None):
    """True while any game window runs (its Windows path through Dalamud, its Unix path without)."""
    if listing is None:
        listing = subprocess.run(["ps", "-Ao", "command="], capture_output=True, text=True).stdout
    for line in listing.splitlines():
        path = portwatch.wine_exe_path(line)
        if path and path.endswith(("\\ffxiv_dx11.exe", "/ffxiv_dx11.exe")):
            return True
    return False


def kept(relative):
    """Whether a file of XIV Helper's folder, by its path inside it, goes into the backup."""
    parts = relative.replace("\\", "/").split("/")
    if parts[0] in SKIP_DIRS or parts[-1] in SKIP_FILES:
        return False
    return not parts[-1].endswith(SKIP_ENDINGS)


def helper_files(root=HELPER):
    """Paths inside XIV Helper's folder to back up, sorted."""
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if os.path.relpath(os.path.join(folder, d), root).split(os.sep)[0] not in SKIP_DIRS)
        for name in files:
            relative = os.path.relpath(os.path.join(folder, name), root)
            if kept(relative):
                found.append(relative)
    return sorted(found)


def fingerprint(helper_root=HELPER, playertrack_root=PLAYERTRACK):
    """Changes when any file the backup reads changes: its name, size and time."""
    digest = hashlib.sha1()
    for root, names in ((playertrack_root, [n for n in DB_FILES if os.path.exists(os.path.join(playertrack_root, n))]),
                        (helper_root, helper_files(helper_root))):
        for name in names:
            info = os.stat(os.path.join(root, name))
            digest.update(f"{root}|{name}|{info.st_size}|{info.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def dump_playertrack(target, source=PLAYERTRACK):
    """PlayerTrack's database as SQL text, read from a copy so its own files are never opened for writing. Raises when the
    copy fails its integrity check: a damaged database must not replace a good backup."""
    with tempfile.TemporaryDirectory(prefix="xivbackup-") as scratch:
        for name in DB_FILES:
            if os.path.exists(os.path.join(source, name)):
                shutil.copy2(os.path.join(source, name), os.path.join(scratch, name))
        if not os.path.exists(os.path.join(scratch, "data.db")):
            raise RuntimeError("PlayerTrack's data.db is missing")
        con = sqlite3.connect(os.path.join(scratch, "data.db"))
        try:
            verdict = con.execute("PRAGMA integrity_check").fetchone()[0]
            if verdict != "ok":
                raise RuntimeError(f"PlayerTrack's database failed its integrity check ({verdict[:80]})")
            fresh = target + ".new"
            with open(fresh, "w", encoding="utf-8") as f:
                for line in con.iterdump():
                    f.write(line + "\n")
            os.replace(fresh, target)
        finally:
            con.close()


def mirror_helper(target, source=HELPER):
    """XIV Helper's kept files into target, which ends up holding exactly those."""
    wanted = set(helper_files(source))
    for relative in sorted(wanted):
        src, dst = os.path.join(source, relative), os.path.join(target, relative)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(src, "rb") as f:
            data = f.read()
        if os.path.exists(dst):
            with open(dst, "rb") as f:
                if f.read() == data:
                    continue
        with open(dst + ".new", "wb") as f:
            f.write(data)
        os.replace(dst + ".new", dst)
    for folder, _, files in os.walk(target, topdown=False):
        for name in files:
            relative = os.path.relpath(os.path.join(folder, name), target)
            if relative not in wanted:
                os.remove(os.path.join(folder, name))
        if folder != target and not os.listdir(folder):
            os.rmdir(folder)


def git(*args, repo=REPO):
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {(done.stderr or done.stdout).strip()[:200]}")
    return done.stdout


def note_for(state, now):
    """The note a run leaves after it: failing for a day, or a week of waiting for the game to close; None clears it."""
    def at(key):
        return datetime.datetime.fromisoformat(state[key]) if state.get(key) else None
    success, failing, waiting = at("last_success"), at("failing_since"), at("waiting_since")
    since = f"since {attention.kept(success)}" if success else "yet"
    if failing and now - failing >= FAILING_FOR:
        return attention.event_note(f"the game data has not been backed up {since}; the last try failed: {state.get('last_error', 'unknown')}",
                                    when=now, noted=True)
    if waiting and now - waiting >= WAITING_FOR:
        return attention.event_note(f"the game data has not been backed up {since}: a game window was open at every hourly try for a week",
                                    when=now, noted=True)
    return None


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    with open(STATE + ".new", "w") as f:
        json.dump(state, f, indent=2)
    os.replace(STATE + ".new", STATE)


def run(now=None, dry=False):
    now = now or datetime.datetime.now()
    state = load_state()
    if not os.path.isdir(os.path.join(REPO, ".git")):
        state.setdefault("failing_since", now.isoformat())
        state["last_error"] = f"the backup repo is not at {REPO}"
        log(f"FAILED: {state['last_error']}", now)
    else:
        mark = fingerprint()
        if mark == state.get("fingerprint"):
            log("unchanged since the last backup", now)
            state.pop("waiting_since", None)
        elif game_running():
            log("changed, but a game window is open: waiting for it to close", now)
            state.setdefault("waiting_since", now.isoformat())
        elif dry:
            log(f"would back up {len(helper_files())} XIV Helper files and PlayerTrack's database", now)
            return state
        else:
            try:
                os.makedirs(os.path.join(REPO, "PlayerTrack"), exist_ok=True)
                dump_playertrack(os.path.join(REPO, "PlayerTrack", "data.sql"))
                mirror_helper(os.path.join(REPO, "XIVHelper"))
                git("add", "-A")
                if git("status", "--porcelain").strip():
                    git("commit", "-q", "-m", f"Backup {now.strftime('%Y-%m-%d %H:%M')}")
                    git("push", "-q")
                    log("backed up and pushed", now)
                else:
                    log("backed up: nothing differed from the last one", now)
                state.update(fingerprint=mark, last_success=now.isoformat())
                for key in ("failing_since", "waiting_since", "last_error"):
                    state.pop(key, None)
            except (OSError, RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as ex:
                state.setdefault("failing_since", now.isoformat())
                state["last_error"] = str(ex)[:200]
                log(f"FAILED: {state['last_error']}", now)
    if not dry:
        save_state(state)
        attention.set_attention(SOURCE, note_for(state, now))
    return state


def main():
    dry = "--dry" in sys.argv
    unknown = [a for a in sys.argv[1:] if a != "--dry"]
    if unknown:
        print(__doc__)
        return 2
    with open(LOCK, "w") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another run is under way")
            return 0
        run(dry=dry)
    return 0


if __name__ == "__main__":
    sys.exit(main())
