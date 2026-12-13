"""The game data worth keeping, copied into a private repo and pushed while no game window runs, so a new Mac does not
start empty: PlayerTrack's sightings (its database, as SQL text, which git stores as changes) and XIV Helper's own files
(settings, stars, notes, saved views, the companies it recorded). Run hourly by the launch agent
com.jeoffersondelapena.xivbackup; run by hand it does the same once, and `--dry` only logs what it would do.

With a game window open a run copies nothing: PlayerTrack may be halfway through a write. A backup whose push failed is
pushed by the next run all the same. PlayerTrack's files are only read: they are copied first and the copy is dumped.
A backup that keeps failing, or that has waited a week for the game to close, leaves a note in the game through XIV
Helper's attention file."""
import datetime, fcntl, hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, time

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
# logs and pictures come back by themselves, and a read not ended is over by the next copy
SKIP_DIRS = {"diag", "crests", "faces", "player-reads"}
# a secret, and notes that are about today: the backup's own would make every hour a change
SKIP_FILES = {"fflogs-key.txt", "attention.txt"}
SKIP_ENDINGS = (".lock", ".claim", ".new", ".tmp")
FAILING_FOR = datetime.timedelta(hours=24)
WAITING_FOR = datetime.timedelta(days=7)
PUSH_TRIES = 3
PUSH_AGAIN_AFTER = 60
# git sends what its buffer (1 MB) cannot hold in chunks, which GitHub answered with HTTP 400 on the first real backup
PUSH_BUFFER = 64 * 1024 * 1024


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


def git(*args, config=()):
    settings = [part for setting in config for part in ("-c", setting)]
    done = subprocess.run(["git", *settings, *args], cwd=REPO, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {(done.stderr or done.stdout).strip()[:200]}")
    return done.stdout


def copy(state, now, dry=False):
    """Commits the data as it is now. True when the last commit holds it, False while a game window keeps it waiting."""
    mark = fingerprint(HELPER, PLAYERTRACK)
    if mark == state.get("fingerprint"):
        log("unchanged since the last backup", now)
        state.pop("waiting_since", None)
        return True
    if game_running():
        log("changed, but a game window is open: waiting for it to close", now)
        state.setdefault("waiting_since", now.isoformat())
        return False
    if dry:
        log(f"would back up {len(helper_files(HELPER))} XIV Helper files and PlayerTrack's database", now)
        return False
    os.makedirs(os.path.join(REPO, "PlayerTrack"), exist_ok=True)
    dump_playertrack(os.path.join(REPO, "PlayerTrack", "data.sql"), PLAYERTRACK)
    mirror_helper(os.path.join(REPO, "XIVHelper"), HELPER)
    git("add", "-A")
    differs = bool(git("status", "--porcelain").strip())
    if differs:
        git("commit", "-q", "-m", f"Backup {now.strftime('%Y-%m-%d %H:%M')}")
    log("copied" if differs else "copied: nothing differed from the last one", now)
    state.update(fingerprint=mark, copied_at=now.isoformat())
    state.pop("waiting_since", None)
    return True


def send(state, now, dry=False, sleep=time.sleep):
    """Pushes every commit GitHub lacks, this run's or an earlier one's whose push failed: that needs the network, not the game
    closed. An hourly run can come the moment the Mac wakes, before its network does, so a failed push is tried twice more."""
    waiting = int(git("rev-list", "--count", "@{upstream}..HEAD"))
    if waiting and dry:
        log(f"would push {waiting} backup(s)", now)
        return False
    if waiting:
        for more in range(PUSH_TRIES - 1, -1, -1):
            try:
                git("push", "-q", config=[f"http.postBuffer={PUSH_BUFFER}"])
                break
            except (RuntimeError, subprocess.TimeoutExpired):
                if not more:
                    raise
                sleep(PUSH_AGAIN_AFTER)
        log(f"pushed {waiting} backup(s)", now)
    if state.get("copied_at"):
        state["last_success"] = state["copied_at"]
    return True


def attempt(state, half, now, work):
    """Runs one half of a backup, "copy" or "push", and keeps since when it has been failing, until it works again."""
    failing = state.setdefault("failing", {})
    try:
        if work():
            failing.pop(half, None)
    except (OSError, RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as ex:
        # git words an error in several lines; a note is one
        failing[half] = {"since": failing.get(half, {}).get("since", now.isoformat()), "error": " ".join(str(ex).split())[:200]}
        log(f"FAILED ({half}): {failing[half]['error']}", now)


def note_for(state, now):
    """The note a run leaves after it: failing for a day, or a week of waiting for the game to close; None clears it."""
    def at(text):
        return datetime.datetime.fromisoformat(text) if text else None
    success, waiting = at(state.get("last_success")), at(state.get("waiting_since"))
    since = f"since {attention.kept(success)}" if success else "yet"
    failing = [half for half in state.get("failing", {}).values() if now - at(half["since"]) >= FAILING_FOR]
    if failing:
        return attention.event_note(f"the game data has not been backed up {since}; the last try failed: {min(failing, key=lambda h: h['since'])['error']}",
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


def run(now=None, dry=False, sleep=time.sleep):
    now = now or datetime.datetime.now()
    state = load_state()
    if os.path.isdir(os.path.join(REPO, ".git")):
        attempt(state, "copy", now, lambda: copy(state, now, dry))
        attempt(state, "push", now, lambda: send(state, now, dry, sleep))
    else:
        def missing():
            raise RuntimeError(f"the backup repo is not at {REPO}")
        attempt(state, "copy", now, missing)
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
