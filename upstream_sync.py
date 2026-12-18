#!/usr/bin/env python3
"""Keep the plugin forks current with their upstreams, using each fork's upstream-sync workflow.

Once an hour (launchd): if an upstream's default branch moved since the last sync, dispatch the fork's
workflow, wait for it, then download the build it published, check the hash list, install it into the
dev-plugin folder (only while no game window runs), and fast-forward the local clone. A failed run, a
dirty clone or a Dalamud API mismatch is reported and left alone.

The same tick also copies Dalamud's log files aside while no game runs: Dalamud keeps one session back
and only its first 10 MB, so a relaunch before a log was read loses lines. The watchers' captures are
pruned to the newest few of each kind.

Two more chores ride on the tick: after a game patch, once the game-data source has caught up, the
GatherBuddy Reborn lists are regenerated and the settings policy re-applied (game closed); and once a
week the wiki data of XIV Helper's limited jobs page is rebuilt and handed to the plugin. When GatherBuddy Reborn or Wrath Combo changes
version, its settings policy is checked again and re-applied with the game closed.

A launcher newer than every judged one is told in the game too, until a verdict on it is recorded with
`--launcher-judged`: it no longer updates itself, since 5.7 and 5.7.1 lose the camera drag, and a version that is
skipped unread could be one that matters.

By hand, for a change made in a fork itself (pushed first): `--build NAME` runs the fork's workflow and
queues the verified build exactly as a sync would; `--install-now NAME` places a queued build while the game
runs, for the player to switch the plugin off and on.
"""
import datetime, errno, glob, hashlib, json, os, plistlib, re, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ElementTree
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from attention import ATTENTION, attention_lines, event_note, kept, set_attention  # noqa: E402,F401

import portwatch

BASE = os.path.expanduser("~/Library/Application Support/XIV on Mac")
STATE = os.path.join(BASE, "wedge-watch", "upstream-sync-state.json")
LOG = os.path.join(BASE, "wedge-watch", "upstream-sync.log")
WORKFLOW = "upstream-sync.yml"
USAGE = """upstream_sync.py                               one run, as the hourly agent makes it
upstream_sync.py --build NAME                  run the fork's workflow for a change made in the fork, queue the build
upstream_sync.py --install-now NAME            place a queued build while the game runs
upstream_sync.py --hold NAME [DAYS] [REASON]   park a fork's sync
upstream_sync.py --release NAME                end a hold
upstream_sync.py --gear-plan-updated           take a new baseline for the gear note
upstream_sync.py --launcher-judged BUILD important|unimportant WHY
                                               record the verdict on a launcher build; its note goes"""
HOLD_DAYS = 14   # a parked fork sync wakes on this date, or sooner when the game moves to a new version
LOG_DIR = os.path.join(BASE, "logs")
LOG_ARCHIVE = os.path.join(BASE, "wedge-watch", "log-archive")
LOG_ARCHIVE_KEEP = 30
LOG_SOURCES = ("dalamud.log", "dalamud.old.log")
WATCH_DIR = os.path.join(BASE, "wedge-watch")
# builds waiting for the game to close; the system temp folder is emptied at a restart, which lost one
PENDING = os.path.join(WATCH_DIR, "pending")
# a queued folder no waiting build names is left this long: a download under way is named only once it is checked
QUEUE_REST = 6 * 3600
LOCK = os.path.join(WATCH_DIR, "upstream-sync.lock")
SH_TIMEOUT = 900
DOWNLOAD_TIMEOUT = 1800
FETCH_TIMEOUT = 600
SH_GRACE = 10   # a command past its limit is asked to end and given this long before it is killed
# the watchers' captures, newest kept per kind (an httpfail event is one report plus up to two samples)
CAPTURE_KEEP = {"boot-*.txt": 30, "wedge-sample-*.txt": 5, "hang-sample-*.txt": 5, "stall-sample-*.txt": 5, "httpfail-*.txt": 15,
                "iinact-stall*.txt": 2, "exit-stuck-*.txt": 10,
                "exit-sample-*.txt": 3}
GAME_VER = os.path.join(BASE, "ffxiv", "game", "ffxivgame.ver")
XIVAPI_PROBE = "https://v2.xivapi.com/api/sheet/Item?limit=1&fields=Name"   # its "version" is the key of the patch it serves
LISTS_TOOL = os.path.expanduser("~/.claude/skills/gbr-lists/gbr_lists.py")
SETTINGS_TOOL = os.path.expanduser("~/.claude/skills/gbr-settings/gbr_check.py")
BOOKS_PIPELINE = os.path.expanduser("~/Projects/xiv-helper/tools/limited_jobs/run_all.py")
BOOKS_LIVE = os.path.join(BASE, "pluginConfigs", "XIVHelper", "limited-jobs.json")
BOOKS_REFRESH_DAYS = 7
LAUNCHER_SOURCE = "Launcher"
LAUNCHER_APP = "/Applications/XIV on Mac.app"
LAUNCHER_JUDGED = os.path.join(BASE, "wedge-watch", "launcher-judged.json")
LAUNCHER_VERDICTS = ("important", "unimportant")
LAUNCHER_FEED = "https://softwareupdate.xivmac.com/sites/default/files/update_data/xivonmac_appcast.xml"
LAUNCHER_HOURS = 6
LAUNCHER_SILENT_DAYS = 7
WRATH_TOOL = os.path.expanduser("~/.claude/skills/wrath-settings/wrath_check.py")
GEAR_SOURCE = "Gear plan"
# each kind's floor follows the data: the top item level seen minus this, so a new expansion raises it by itself
GEAR_BELOW_TOP = 10
GEAR_FLOORS = {"gear": 790, "food": 770, "potions": 770, "materia": 690}   # the first look's starting floors (patch 7.5x)
GEAR_SEARCH = ("https://v2.xivapi.com/api/search?sheets=Item&limit=500&fields=Name,LevelItem@as(raw),EquipSlotCategory@as(raw),"
               "BaseParam[].Name,BaseParamValue,BaseParamSpecial[].Name,BaseParamValueSpecial,ItemAction.Data,ClassJobCategory.Name&query=")
ITEM_FOOD = "https://v2.xivapi.com/api/sheet/ItemFood/{}?fields=BaseParam[].Name,IsRelative,Value,Max,ValueHQ,MaxHQ"
MATERIA_SHEET = "https://v2.xivapi.com/api/sheet/Materia?limit=100&fields=BaseParam.Name,Item[].Name,Value"
# the plan's consumables too: a new food or potion tier, or a new materia grade, moves the best melds
GEAR_KINDS = {"gear": "", "food": "+ItemUICategory=46 ", "potions": "+ItemUICategory=44 ", "materia": "+ItemUICategory=58 "}
# xivgear's job sims decide the gear skill's rankings, so a change to them is as good as a patch; what counts is the
# build xivgear.app runs (it publishes that commit), not GitHub's main, which runs ahead of the site for days
XIVGEAR_DEPLOYED = "https://xivgear.app/version_info.txt"
XIVGEAR_COMPARE = "https://api.github.com/repos/xiv-gear-planner/gear-planner/compare/{}...{}"
# everything that can move a solved set's score: the job sims, the meld solver and the stat formulas
XIVGEAR_PATHS = ("packages/sims/src/", "packages/core/src/solving/", "packages/xivmath/src/")
LODESTONE = "https://na.finalfantasyxiv.com"
LODESTONE_LOG = LODESTONE + "/lodestone/special/patchnote_log/"
GEAR_TERMS = ("bygone brass", "thundersteep", "universal tomestone", "mnemonics", "treno rain", "courtly lover",
              "everkeep certificate", "phantom vision", "occultum", "eclipticum", r"sacks? of nuts",
              r"(ordelle|montiont|ranperre) coin", "heavy holoblade", "final final fixative", "enlightenment silver",
              r"materia xii", r"materia xiii", "gemdraught")
# settings policies re-checked when their plugin's installed version changes
POLICIES = [
    {"name": "GatherBuddyReborn", "tool": SETTINGS_TOOL,
     "manifest": os.path.expanduser("~/Projects/gbr-fork/GatherBuddy/bin/Release/GatherBuddyReborn.json")},
    {"name": "WrathCombo", "tool": WRATH_TOOL,
     "manifest": os.path.join(BASE, "installedPlugins", "WrathCombo", "*", "WrathCombo.json")},
]
TOOL_TIMEOUT = 40 * 60
RUN_TIMEOUT = 25 * 60
NO_RUNNER_NOTE_AFTER = 6
NO_RUNNER = "no runner"

PLUGINS = [
    {"name": "IINACT", "fork": "jeoffersondelapena/IINACT", "upstream": "marzent/IINACT", "upstream_branch": "main",
     "clone": os.path.expanduser("~/Projects/iinact-fork"), "branch": "macos",
     "install_dir": os.path.expanduser("~/Projects/iinact-fork/IINACT/bin/Release/win-x64"), "manifest": "IINACT.json"},
    {"name": "Browsingway", "fork": "jeoffersondelapena/Browsingway", "upstream": "Styr1x/Browsingway", "upstream_branch": "main",
     "clone": os.path.expanduser("~/Projects/browsingway-fork"), "branch": "macos",
     "install_dir": os.path.expanduser("~/Projects/browsingway-fork/out"), "manifest": "Browsingway.json"},
    {"name": "GatherBuddyReborn", "fork": "jeoffersondelapena/GatherBuddyReborn", "upstream": "FFXIV-CombatReborn/GatherBuddyReborn", "upstream_branch": "main",
     "clone": os.path.expanduser("~/Projects/gbr-fork"), "branch": "patches",
     "install_dir": os.path.expanduser("~/Projects/gbr-fork/GatherBuddy/bin/Release"), "manifest": "GatherBuddyReborn.json"},
    {"name": "ICE", "fork": "jeoffersondelapena/Ices-Cosmic-Exploration", "upstream": "LeontopodiumNivale14/Ices-Cosmic-Exploration", "upstream_branch": "Main-Branch",
     "clone": os.path.expanduser("~/Projects/ice-fork"), "branch": "patches",
     "install_dir": os.path.expanduser("~/Projects/ice-fork/ICE/bin/Release"), "manifest": "ICE.json"},
    {"name": "PvpStats", "fork": "jeoffersondelapena/PvpStats", "upstream": "wrath16/PvpStats", "upstream_branch": "master",
     "clone": os.path.expanduser("~/Projects/pvpstats-fork"), "branch": "patches",
     "install_dir": os.path.expanduser("~/Projects/pvpstats-fork/PvpStats/bin/Release"), "manifest": "PvpStats.json"},
]


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def quoted(text):
    """Text as an AppleScript string; a quote in it would otherwise end the string and the notification never shows."""
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify(title, text):
    subprocess.run(["osascript", "-e", f"display notification {quoted(text)} with title {quoted(title)}"], capture_output=True)


def text_of(path):
    # a byte-order mark at the start, which some tools write, is not part of the text
    with open(path, encoding="utf-8-sig") as f:
        return f.read()


def sh(args, cwd=None, check=True, timeout=SH_TIMEOUT):
    proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException as ex:
        # asked to end before it is killed: git then removes its lock files, which a kill leaves behind in the clone
        proc.terminate()
        try:
            proc.wait(timeout=SH_GRACE)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        # not read to the end: a helper the command started can hold them open long after it
        proc.stdout.close()
        proc.stderr.close()
        if isinstance(ex, subprocess.TimeoutExpired):
            raise RuntimeError(f"{' '.join(args)}: no answer within {timeout} s") from None
        raise
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}: {err.strip() or out.strip()}")
    return out.strip()


def game_in_listing(out):
    """True when a `ps -Ao command=` listing holds the game. Through the Dalamud injector it runs by
    its Windows path; started by XIV on Mac itself (no Dalamud, as on patch day) by its Unix path."""
    return any((p := portwatch.wine_exe_path(l)) and p.endswith(("\\ffxiv_dx11.exe", "/ffxiv_dx11.exe")) for l in out.splitlines())


def game_running():
    return game_in_listing(subprocess.run(["ps", "-Ao", "command="], capture_output=True, text=True).stdout)


# --- pure decisions -------------------------------------------------------------------------------

def needs_sync(state, upstream_head, local_api_level=None, branch_head=None):
    """A new upstream head means work. A head that already failed is retried when the fork's branch has
    been pushed since (a conflict resolved by hand) or, for an API mismatch, when this Mac's Dalamud changed.
    A run no runner took told nothing, so it is always tried again, a by-hand build of a synced head included."""
    if state.get("no_runner"):
        return True
    if upstream_head == state.get("synced_upstream"):
        return False
    if upstream_head == state.get("failed_upstream"):
        if branch_head is not None and branch_head != state.get("failed_branch"):
            return True
        failed_level = state.get("failed_api_level")
        return failed_level is not None and failed_level != local_api_level
    return True


def artifact_name(plugin, sha):
    return f"{plugin}-{sha}"


SOLVER = os.path.expanduser("~/Projects/gbr-fork/GatherBuddy/bin/Release/raphael-cli.exe")
SOLVER_SOURCE = "GatherBuddyReborn solver"


def sha256_of(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def solver_sha_from_sums(sums_text):
    for line in sums_text.splitlines():
        digest, _, name = line.partition("  ")
        if name.strip().lstrip("./") == "raphael-cli.exe":
            return digest.strip()
    return None


def check_solver(state, path=SOLVER, attention_path=None):
    """GatherBuddy's quality solver is a separate binary beside the plugin; without it, or with one that is not what the
    last installed build shipped, the recipes that need it are skipped with only a passing chat line. Returns the problem."""
    expected = (state.get("GatherBuddyReborn") or {}).get("solver_sha256")
    if not os.path.exists(path):
        problem = "the Raphael solver (raphael-cli.exe) is missing next to GatherBuddy Reborn; recipes that need it are skipped"
    elif expected and sha256_of(path) != expected:
        problem = "the Raphael solver beside GatherBuddy Reborn is not the one its last installed build shipped; recipes that need it may fail"
    else:
        problem = None
    st = state.setdefault(SOLVER_SOURCE, {})
    if problem:
        st["note"] = problem
    else:
        st.pop("note", None)
    set_attention(SOLVER_SOURCE, problem, *([attention_path] if attention_path else []))
    return problem


def verify_hashes(sums_text, read_file):
    """Every line of SHA256SUMS must match the file it names; returns the list of mismatches."""
    bad = []
    for line in sums_text.splitlines():
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        name = name.strip().lstrip("./")
        data = read_file(name)
        if data is None or hashlib.sha256(data).hexdigest() != digest.strip():
            bad.append(name)
    return bad


def api_level_compatible(manifest_level, local_level):
    return manifest_level is None or local_level is None or manifest_level == local_level


def clone_is_clean(status_short, unpushed):
    return status_short.strip() == "" and unpushed == 0


def version_key(text):
    """A game version such as 2026.11.25.0000.0000 as numbers to compare; None for "any" and for what is not one."""
    parts = str(text or "").strip().split(".")
    if len(parts) != 5 or not all(part.isascii() and part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def refused_by_game(manifest_path, game):
    """Whether Dalamud refuses the installed build outright: its manifest names a game version older than the one
    installed. Such a build is loaded in no game window, so the build that replaces it need not wait for the game to
    close."""
    try:
        applicable = json.loads(text_of(manifest_path)).get("ApplicableVersion")
    except (OSError, ValueError, AttributeError):
        return False
    built_for, runs = version_key(applicable), version_key(game)
    return built_for is not None and runs is not None and built_for < runs


def refused_swap(plugin, dest):
    """Whether the build in `dest` loads on this game version while the installed one is refused."""
    game = game_version()
    return (refused_by_game(os.path.join(plugin["install_dir"], plugin["manifest"]), game)
            and not refused_by_game(os.path.join(dest, plugin["manifest"]), game))


def elapsed_seconds(etime):
    """`ps`'s elapsed time, [[days-]hours:]minutes:seconds, in seconds."""
    days, _, clock = etime.rpartition("-")
    fields = [int(field) for field in clock.split(":")]
    return int(days or 0) * 86400 + sum(value * 60 ** place for place, value in enumerate(reversed(fields)))


def game_ages(listing):
    """How long each game window has been running, from a `ps -Ao etime=,command=` listing."""
    ages = []
    for line in listing.splitlines():
        etime, _, command = line.strip().partition(" ")
        path = portwatch.wine_exe_path(command.strip())
        if path and path.endswith(("\\ffxiv_dx11.exe", "/ffxiv_dx11.exe")):
            ages.append(elapsed_seconds(etime))
    return ages


def all_started_since(ages, since_written, slack=2):
    """Whether every game window was started after the game's version file was last written. Dalamud judges a plugin
    by the game version its window started with, so a window from before a patch still has the old build loaded.
    `ps` gives whole seconds, hence the slack."""
    return bool(ages) and all(age < since_written - slack for age in ages)


def game_listing():
    return subprocess.run(["ps", "-Ao", "etime=,command="], capture_output=True, text=True).stdout


def version_written():
    return os.path.getmtime(GAME_VER)


def placeable_while_running(plugin, dest):
    """Whether a waiting build may go in while the game runs: it replaces a build no open window can have loaded.
    What cannot be read counts as no."""
    try:
        return refused_swap(plugin, dest) and all_started_since(game_ages(game_listing()), time.time() - version_written())
    except (OSError, ValueError):
        return False


def waiting_build_present(dest, manifest):
    """Whether a queued build is still on disk; one queued by an older version sits in a temp folder the system clears."""
    return os.path.isfile(os.path.join(dest, manifest))


def queue_folder(name, root=None):
    """A new folder for one plugin's download."""
    home = os.path.join(root or PENDING, name)
    os.makedirs(home, exist_ok=True)
    return tempfile.mkdtemp(dir=home)


def queued_folders(root=None):
    """Every queued download as (path, time of its last change)."""
    root, out = root or PENDING, []
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        home = os.path.join(root, name)
        for entry in sorted(os.listdir(home)) if os.path.isdir(home) else []:
            path = os.path.join(home, entry)
            # Finder leaves a file of its own in a folder that was looked at
            if os.path.isdir(path):
                out.append((path, os.path.getmtime(path)))
    return out


def stale_queue(folders, named, now, rest=QUEUE_REST):
    """The queued folders to remove: named by no waiting build and unchanged for `rest` seconds."""
    named = {os.path.realpath(path) for path in named}
    return [path for path, changed in folders if os.path.realpath(path) not in named and now - changed > rest]


def sweep_queue(state, now=None, root=None):
    """Remove what was left behind in the queue; returns (removed, could not be removed). A folder a waiting build names
    is never removed here; it goes when its build is placed."""
    named = [st["pending_install"].get("dest") for st in state.values() if isinstance(st, dict) and st.get("pending_install")]
    stale = stale_queue(queued_folders(root), [path for path in named if path], time.time() if now is None else now)
    for path in stale:
        shutil.rmtree(path, ignore_errors=True)
    return [path for path in stale if not os.path.exists(path)], [path for path in stale if os.path.exists(path)]


def take_lock(path=None):
    """The lock one run holds from start to end, or None while another run holds it; it ends with the process.
    Two runs would each write back their own copy of the state."""
    import fcntl
    held = open(path or LOCK, "w")
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as ex:
        held.close()
        if ex.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return None
        raise
    return held


# --- github --------------------------------------------------------------------------------------

def upstream_head(plugin):
    return sh(["gh", "api", f"repos/{plugin['upstream']}/commits/{plugin['upstream_branch']}", "--jq", ".sha"])


def branch_head(plugin):
    return sh(["gh", "api", f"repos/{plugin['fork']}/commits/{plugin['branch']}", "--jq", ".sha"])


def latest_run(plugin):
    runs = json.loads(sh(["gh", "run", "list", "-R", plugin["fork"], "--workflow", WORKFLOW, "-L", "1",
                          "--json", "databaseId,status,conclusion"]))
    return runs[0] if runs else None


def dispatch_and_wait(plugin):
    """Run the fork's workflow and return (conclusion, run id) of the run this call started."""
    before = latest_run(plugin)
    sh(["gh", "workflow", "run", WORKFLOW, "-R", plugin["fork"], "--ref", plugin["branch"]])
    time.sleep(10)
    run_id = None
    deadline = time.time() + RUN_TIMEOUT
    while time.time() < deadline:
        run = latest_run(plugin)
        # the list can show the run before this one for a while yet, and its build is not this head's
        if run and not (before and run["databaseId"] == before["databaseId"]):
            run_id = run["databaseId"]
            if run["status"] == "completed":
                return run["conclusion"], run_id
        time.sleep(30)
    return "timeout", run_id


def cancel_run(plugin, run_id):
    # left queued, it would start beside the next look's run once runners come back
    try:
        sh(["gh", "run", "cancel", str(run_id), "-R", plugin["fork"]])
    except Exception as ex:
        log(f"{plugin['name']}: run {run_id} could not be cancelled ({ex})")


def run_jobs(plugin, run_id):
    return json.loads(sh(["gh", "api", f"repos/{plugin['fork']}/actions/runs/{run_id}/jobs", "--jq", ".jobs"]))


def unclaimed(job):
    """Cancelled before a runner took it (GitHub gives up after about 15 minutes), or still queued at RUN_TIMEOUT."""
    return (not job.get("runner_id") and not job.get("steps")
            and (job.get("conclusion") == "cancelled" or job.get("status") in ("queued", "waiting", "pending")))


def never_ran(jobs):
    """The run then reads as failed, though nothing of the fork ran. No jobs at all (a broken workflow file), only
    skipped ones, or a job refused for another reason (billing) is the fork's to fix."""
    return any(unclaimed(job) for job in jobs) and all(unclaimed(job) or job.get("conclusion") == "skipped" for job in jobs)


def download_artifact(plugin, run_id, dest):
    """The single artifact of the run; its COMMIT file names the rebased head."""
    arts = json.loads(sh(["gh", "api", f"repos/{plugin['fork']}/actions/runs/{run_id}/artifacts", "--jq", ".artifacts"]))
    names = [a["name"] for a in arts if a["name"].startswith(plugin["name"] + "-")]
    if len(names) != 1:
        raise RuntimeError(f"expected one artifact, found {names}")
    sh(["gh", "run", "download", str(run_id), "-R", plugin["fork"], "-n", names[0], "-D", dest], timeout=DOWNLOAD_TIMEOUT)
    return names[0]


def local_api_level():
    try:
        version = json.load(open(os.path.join(BASE, "logs", "dalamud.troubleshooting.json")))["DalamudVersion"]
        return int(version.split(".")[0])
    except (OSError, ValueError, KeyError):
        return None


def artifact_api_level(dest, manifest):
    try:
        return int(json.loads(text_of(os.path.join(dest, manifest)))["DalamudApiLevel"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def install(plugin, dest):
    """Copy the build over the dev folder; extra files there (the parser DLLs IINACT fetched) are kept.
    Each file is swapped in whole under its name: a process that has the old one mapped (Browsingway's
    renderer runs from this folder) keeps it, where writing in place would change it underneath."""
    os.makedirs(plugin["install_dir"], exist_ok=True)
    for root, _, files in os.walk(dest):
        for name in files:
            if name in ("SHA256SUMS", "COMMIT", "UPSTREAM"):
                continue
            src = os.path.join(root, name)
            rel = os.path.relpath(src, dest)
            target = os.path.join(plugin["install_dir"], rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            staged = target + ".installing"
            shutil.copy2(src, staged)
            os.replace(staged, target)


def sync_clone(plugin, sha):
    """Fast-forward the local clone to the rebased branch, only when nothing local would be lost."""
    clone, branch = plugin["clone"], plugin["branch"]
    sh(["git", "fetch", "fork", branch], cwd=clone, timeout=FETCH_TIMEOUT)
    status = sh(["git", "status", "--short"], cwd=clone)
    # A rebase rewrites every commit, so compare patches, not hashes: only work that is truly absent upstream counts.
    unpushed = sum(1 for l in sh(["git", "cherry", f"fork/{branch}", branch], cwd=clone, check=False).splitlines() if l.startswith("+"))
    if not clone_is_clean(status, unpushed):
        return f"clone not synced: {'uncommitted changes' if status.strip() else f'{unpushed} unpushed commit(s)'}"
    sh(["git", "checkout", "-q", branch], cwd=clone)
    sh(["git", "reset", "-q", "--hard", f"fork/{branch}"], cwd=clone)
    head = sh(["git", "rev-parse", "HEAD"], cwd=clone)
    return "clone synced" if head == sha else f"clone at {head[:7]}, build is {sha[:7]}"


# --- main ----------------------------------------------------------------------------------------

def snapshot_name(source, mtime):
    """dalamud-<last write>.log; -old marks the file Dalamud rolled over at a launch."""
    stamp = datetime.datetime.fromtimestamp(mtime).strftime("%Y%m%d-%H%M%S")
    return f"dalamud-{stamp}{'-old' if source.endswith('.old.log') else ''}.log"


def file_digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def prune_archive(archive, keep):
    files = sorted((os.path.getmtime(p), p) for p in glob.glob(os.path.join(archive, "dalamud-*.log")))
    for _, path in files[:max(0, len(files) - keep)]:
        os.remove(path)


def prune_captures(folder=WATCH_DIR, rules=CAPTURE_KEEP):
    """Delete the older captures beyond each kind's keep count; returns the names removed."""
    removed = []
    for pattern, keep in rules.items():
        files = sorted(glob.glob(os.path.join(folder, pattern)), key=os.path.getmtime)
        for path in files[:max(0, len(files) - keep)]:
            os.remove(path)
            removed.append(os.path.basename(path))
    return removed


def snapshot_logs(state, running=None, log_dir=LOG_DIR, archive=LOG_ARCHIVE, keep=LOG_ARCHIVE_KEEP):
    """Copy each changed Dalamud log file into the archive while no game runs; returns the names written.
    A rolled-over .old.log that repeats an earlier copy byte for byte is skipped."""
    if (running or game_running)():
        return []
    st = state.setdefault("log_snapshots", {})
    digests, seen = st.setdefault("digests", []), st.setdefault("seen", {})
    written = []
    for source in LOG_SOURCES:
        path = os.path.join(log_dir, source)
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            continue
        stat = os.stat(path)
        if seen.get(source) == [stat.st_mtime, stat.st_size]:
            continue
        digest = file_digest(path)
        if digest not in digests:
            os.makedirs(archive, exist_ok=True)
            name = snapshot_name(source, stat.st_mtime)
            shutil.copy2(path, os.path.join(archive, name))
            digests.append(digest)
            del digests[:-2 * keep]
            written.append(name)
        seen[source] = [stat.st_mtime, stat.st_size]
    if written:
        prune_archive(archive, keep)
    return written


def game_version():
    try:
        return text_of(GAME_VER).strip() or None
    except OSError:
        return None


def xivapi_key():
    try:
        req = urllib.request.Request(XIVAPI_PROBE, headers={"User-Agent": "xiv-mac-tools/1"})
        return json.load(urllib.request.urlopen(req, timeout=30)).get("version") or None
    except Exception:
        return None


def seed(state, version, api_key, now, plugin_versions=()):
    """First tick with this feature: the present is the baseline, nothing is regenerated or re-checked for it."""
    st = state.setdefault("patch", {})
    if version and "game_version" not in st:
        st["game_version"], st["api_key"] = version, api_key
    # until 2026-12-17 the data was Codex's, under that name
    state.setdefault("books_refreshed", state.pop("codex_refreshed", None) or now.isoformat(timespec="seconds"))
    policies = state.setdefault("policies", {})
    for name, pv in plugin_versions:
        if pv and name not in policies:
            policies[name] = pv


def plugin_version(manifest_glob):
    """AssemblyVersion of the newest manifest the pattern matches; Dalamud keeps old plugin folders around."""
    vers = []
    for path in glob.glob(manifest_glob):
        try:
            with open(path) as f:
                v = json.load(f).get("AssemblyVersion")
        except (OSError, ValueError):
            continue
        if v:
            vers.append(v)
    return max(vers, key=lambda v: tuple(int(x) for x in re.findall(r"\d+", v))) if vers else None


def policy_check_needed(state, name, version):
    seen = (state.get("policies") or {}).get(name)
    return bool(version) and seen is not None and seen != version


def check_policy(state, policy, version):
    name, tool = policy["name"], policy["tool"]
    code, result, err = run_tool([tool])
    if result.startswith("RESULT: matches policy"):
        outcome = "matches the policy"
    elif "DRIFT" in result or "differ" in result:
        if game_running():
            log(f"{name} {version}: settings drifted; waiting for the game to close to re-apply the policy")
            return
        run_tool([tool, "--write"])
        code, again, err = run_tool([tool])
        if again.startswith("RESULT: matches policy"):
            outcome = "re-applied"
        else:
            outcome = f"re-apply did not stick ({again or err})"
            notify(f"{name} settings need a hand", f"After the update to {version}: {again or err}"[:200])
            state.setdefault("policy_notes", {})[name] = f"the settings policy needs a look after the update to {version}"
    else:
        outcome = f"needs a hand ({result or err})"
        notify(f"{name} settings need a hand", f"After the update to {version}: {result or err}"[:200])
        state.setdefault("policy_notes", {})[name] = f"the settings policy needs a look after the update to {version}"
    if outcome in ("matches the policy", "re-applied"):
        (state.get("policy_notes") or {}).pop(name, None)
        set_attention(name, None)
    state.setdefault("policies", {})[name] = version
    log(f"{name} {version}: policy check: {outcome}")


def patch_regen_needed(state, version, api_key, running):
    """The game moved to a new version and the data source moved since the lists were built, while no game runs."""
    st = state.get("patch") or {}
    if running or not version or not api_key or "game_version" not in st:
        return False
    return version != st["game_version"] and api_key != st.get("api_key")


def books_refresh_due(state, now, days=BOOKS_REFRESH_DAYS):
    last = state.get("books_refreshed")
    if not last:
        return False
    return (now - datetime.datetime.fromisoformat(last)).days >= days


def run_tool(args, cwd=None):
    """(exit code, the tool's RESULT line, last stderr line)."""
    r = subprocess.run([sys.executable, *args], cwd=cwd, capture_output=True, text=True, timeout=TOOL_TIMEOUT)
    result = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), "")
    return r.returncode, result, (r.stderr.strip().splitlines() or [""])[-1]


def regenerate_after_patch(state, version, api_key):
    log(f"game moved to {version}; regenerating the GatherBuddy Reborn lists")
    code, result, err = run_tool([LISTS_TOOL, "--write"])
    if code != 0 or not result.startswith("RESULT: written"):
        log(f"list regeneration failed: {result or err}")
        notify("GatherBuddy Reborn lists need a hand", f"Regeneration for game {version} failed: {result or err}"[:200])
        set_attention("GatherBuddyReborn", f"the lists could not be regenerated for game {version}")
        return
    # an earlier failed try's note must not outlive the success; a note the state still holds stays
    set_attention("GatherBuddyReborn", standing_note(state, "GatherBuddyReborn"))
    code, settings, err = run_tool([SETTINGS_TOOL])
    if "differ" in settings:
        code, settings, err = run_tool([SETTINGS_TOOL, "--write"])
    if settings.startswith("RESULT: BLOCKED") or not settings:
        notify("GatherBuddy Reborn settings need a hand", f"After game {version}: {settings or err}"[:200])
        set_attention("GatherBuddyReborn", f"the settings policy needs a look after game {version}")
    state["patch"] = {"game_version": version, "api_key": api_key, "at": datetime.datetime.now().isoformat(timespec="seconds")}
    log(f"lists regenerated for game {version}; settings: {settings}")
    notify("Lists regenerated for the new patch", f"Game {version}. {result[8:120]}")


def refresh_books(state, now):
    log("refreshing the limited jobs' data from the wiki")
    # it hands nothing over that lost something against the data the plugin ships, and says why
    r = subprocess.run([sys.executable, BOOKS_PIPELINE, BOOKS_LIVE], capture_output=True, text=True, timeout=TOOL_TIMEOUT)
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or r.stdout.strip().splitlines() or [""])[-1]
        log(f"limited jobs data refresh failed: {tail}")
        notify("Limited jobs data refresh failed", tail[:200])
        # try again tomorrow rather than every hour
        state["books_refreshed"] = (now - datetime.timedelta(days=BOOKS_REFRESH_DAYS - 1)).isoformat(timespec="seconds")
        return
    state["books_refreshed"] = now.isoformat(timespec="seconds")
    log("limited jobs data refreshed; the plugin takes it up by itself")


def launcher_items(feed):
    """(build, version, changelog in one line) of every version in the launcher's update feed."""
    sparkle = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
    found = []
    for item in ElementTree.fromstring(feed).iter("item"):
        build = item.findtext(sparkle + "version") or ""
        if build.strip().isdigit():
            words = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
            found.append((int(build), (item.findtext(sparkle + "shortVersionString") or item.findtext("title") or "").strip(),
                          re.sub(r"^Changelog\b\s*", "", re.sub(r"\s+", " ", words).strip())))
    return found


def newest_launcher(feed):
    """The highest build of the feed, as launcher_items gives it."""
    return max(launcher_items(feed))


def installed_launcher(app=LAUNCHER_APP):
    """(build, version) of the launcher on this Mac."""
    with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
        info = plistlib.load(f)
    return int(info["CFBundleVersion"]), info["CFBundleShortVersionString"]


def is_verdict(record):
    return isinstance(record, dict) and type(record.get("build")) is int


def launcher_verdicts(path=None):
    """The verdicts recorded on launcher builds, oldest first. A file that cannot be read counts as none, which brings
    the note back and never hides one."""
    try:
        with open(path or LAUNCHER_JUDGED) as f:
            found = json.load(f)
    except (OSError, ValueError):
        return []
    return [v for v in found if is_verdict(v)] if isinstance(found, list) else []


def launcher_judge(build, verdict, why, now, path=None, version=None):
    """Record a verdict; the note on that build and on every older one goes with the next look. A file that is there
    and is not a list of verdicts is left as it is and the verdict refused: written over, it would lose the earlier ones."""
    path = path or LAUNCHER_JUDGED
    records = []
    if os.path.exists(path):
        with open(path) as f:
            records = json.load(f)
        if not isinstance(records, list) or not all(is_verdict(v) for v in records):
            raise ValueError("it is not a list of verdicts")
    records.append({"build": build, "version": version, "verdict": verdict, "why": why, "when": now.isoformat(timespec="seconds")})
    handle, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as f:
            json.dump(records, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def judge_by_hand(build, verdict, why, now):
    """The --launcher-judged command; returns the line to print. Only a build the feed has, or the installed one, is
    taken: a mistyped number above them would hide every note until the feed had passed it."""
    try:
        known = {found: version for found, version, _ in launcher_items(http_text(LAUNCHER_FEED))}
    except Exception as ex:
        sys.exit(f"not recorded: the launcher's feed cannot be read to check build {build} against ({type(ex).__name__}: {ex})")
    try:
        here = installed_launcher()
    except Exception:
        here = None
    if build not in known and (here is None or build != here[0]):
        sys.exit(f"not recorded: build {build} is neither in the launcher's feed nor the installed one; the feed's newest are "
                 + ", ".join(f"{found} ({known[found]})" for found in sorted(known)[-3:]))
    try:
        launcher_judge(build, verdict, why, now, version=known[build] if build in known else here[1])
    except (OSError, ValueError) as ex:
        sys.exit(f"not recorded: {LAUNCHER_JUDGED} cannot be added to ({ex}); mend or remove it first")
    state = load_state()
    try:
        log(f"launcher: build {build} judged {verdict}: {why}")
        launcher_check(state, now)
        save_entry(state, LAUNCHER_SOURCE)
    except Exception as ex:
        return f"{LAUNCHER_SOURCE}: build {build} judged {verdict}; the note could not be looked at ({type(ex).__name__}: {ex}), the next hourly run does"
    told = state[LAUNCHER_SOURCE].get("told")
    return f"{LAUNCHER_SOURCE}: build {build} judged {verdict}; " + (f"a note stands: {told}" if told else "no note stands")


def launcher_note(st, here, judged, now):
    """What stands about the launcher, or None. `here` is (build, version) of the installed one, or the reason it
    cannot be read. Installing or skipping a version does not end its note: only a verdict does."""
    newest, about = st.get("newest"), None
    if isinstance(here, str):
        if not (newest and newest[0] > judged):
            return f"the XIV on Mac on this Mac cannot be read ({here}), so a newer one would not be told here"
        # the unjudged one the feed has is still told: an app caught halfway through an update reads as none
        here = (0, f"one that cannot be read ({here})")
    if newest and newest[0] > max(judged, here[0]):
        about, changes = newest[0], newest[2]
        what = f"XIV on Mac {newest[1]} is out and {here[1]} is installed; it waits for a verdict on whether it matters and whether it still loses the camera drag"
    elif here[0] > judged:
        # also one the feed does not have, a beta put there by hand
        about, changes = here[0], newest[2] if newest and newest[0] == here[0] else None
        what = f"XIV on Mac {here[1]} is installed without a verdict on whether it still loses the camera drag"
    if about is not None:
        if st.get("unjudged") != about:
            st["unjudged"], st["since"] = about, now.isoformat(timespec="seconds")
        return event_note(what if changes is None else f"{what}. Changelog: {changes[:200] or 'none'}", when=datetime.datetime.fromisoformat(st["since"]), noted=True)
    st.pop("unjudged", None), st.pop("since", None)
    silent = st.get("silent_since")
    if silent and (now - datetime.datetime.fromisoformat(silent)).days >= LAUNCHER_SILENT_DAYS:
        return f"the launcher's update feed has not answered since {kept(datetime.datetime.fromisoformat(silent))}, so a newer XIV on Mac would not be told here"
    return None


def launcher_check(state, now, fetch=None, installed=None, verdicts=None):
    """The note on the launcher when it is new or has changed, None otherwise. The feed is read every six hours; what
    stands is looked at, and written again, at every tick."""
    st = state.setdefault(LAUNCHER_SOURCE, {})
    last = st.get("checked")
    if not last or (now - datetime.datetime.fromisoformat(last)).total_seconds() >= LAUNCHER_HOURS * 3600:
        try:
            st["newest"] = list(newest_launcher((fetch or http_text)(LAUNCHER_FEED)))
            st["checked"] = now.isoformat(timespec="seconds")
            st.pop("silent_since", None)
        except Exception as ex:
            st.setdefault("silent_since", now.isoformat(timespec="seconds"))
            log(f"launcher feed: {type(ex).__name__}: {ex}")
    try:
        here = (installed or installed_launcher)()
    except Exception as ex:
        here = f"{type(ex).__name__}: {ex}"
    note = launcher_note(st, here, max((v["build"] for v in (verdicts or launcher_verdicts)()), default=0), now)
    changed = note != st.get("told")
    if note:
        st["told"] = note
    else:
        st.pop("told", None)
    set_attention(LAUNCHER_SOURCE, note)
    return note if changed else None


def xivapi_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "xiv-mac-tools/1"})
    return json.load(urllib.request.urlopen(req, timeout=60))


def raw(fields, name):
    """A column asked for @as(raw) comes back under that suffixed key; a plain one as a dict with a value."""
    value = fields.get(name + "@as(raw)", fields.get(name))
    return value.get("value") if isinstance(value, dict) else value


def param_text(names, values):
    return ",".join(f"{n['fields']['Name'] if isinstance(n, dict) else n}:{v}" for n, v in zip(names, values) if v)


def food_fingerprint(fetch, fields):
    """The meal's or potion's bonuses, read from the ItemFood row its action points at."""
    data = (fields.get("ItemAction") or {}).get("fields", {}).get("Data") or []
    if len(data) < 2 or not data[1]:
        return ""
    f = fetch(ITEM_FOOD.format(data[1])).get("fields", {})
    return ",".join(f"{p['fields'].get('Name')}:{'%' if rel else ''}{v}/{m}/{vh}/{mh}"
                    for p, rel, v, m, vh, mh in zip(f.get("BaseParam", []), f.get("IsRelative", []), f.get("Value", []),
                                                     f.get("Max", []), f.get("ValueHQ", []), f.get("MaxHQ", [])) if p.get("fields", {}).get("Name"))


def materia_values(fetch):
    """{materia item name: stat value} from the Materia sheet."""
    out = {}
    for row in fetch(MATERIA_SHEET).get("rows", []):
        f = row["fields"]
        for item, value in zip(f.get("Item", []), f.get("Value", [])):
            name = item.get("fields", {}).get("Name") if isinstance(item, dict) else None
            if name:
                out[name] = f"{f.get('BaseParam', {}).get('fields', {}).get('Name')}:{value}"
    return out


def gear_items(fetch=xivapi_json, floors=None):
    """({name: [item level, stat fingerprint, job category]}, floors) for every equippable item, food, potion and materia
    within GEAR_BELOW_TOP of its kind's top item level; the fingerprint is how a stat change to a known item is noticed.
    The fetch starts at the last look's floors (or GEAR_FLOORS), so a new tier above them is seen and raises the floor."""
    items, materia, new_floors = {}, None, {}
    for kind, filt in GEAR_KINDS.items():
        floor = (floors or {}).get(kind, GEAR_FLOORS[kind])
        base = GEAR_SEARCH + urllib.parse.quote(f"{filt}+LevelItem>={floor}")
        url, rows = base, []
        for _ in range(10):
            page = fetch(url)
            rows += [row["fields"] for row in page.get("results", []) if kind != "gear" or raw(row["fields"], "EquipSlotCategory")]
            if not page.get("next"):
                break
            url = base + "&cursor=" + urllib.parse.quote(str(page["next"]))
        top = max([raw(f, "LevelItem") for f in rows] + [floor + GEAR_BELOW_TOP])
        new_floors[kind] = top - GEAR_BELOW_TOP   # follows a new tier up, never drops below the floor it started from
        for f in rows:
            if raw(f, "LevelItem") < new_floors[kind]:
                continue
            if kind == "gear":
                print_ = param_text(f.get("BaseParam", []), f.get("BaseParamValue", [])) + "|" + param_text(f.get("BaseParamSpecial", []), f.get("BaseParamValueSpecial", []))
            elif kind == "materia":
                materia = materia_values(fetch) if materia is None else materia
                print_ = materia.get(f["Name"], "")
            else:
                print_ = food_fingerprint(fetch, f)
            entry = [raw(f, "LevelItem"), print_]
            if kind == "gear":
                entry.append(((f.get("ClassJobCategory") or {}).get("fields") or {}).get("Name", ""))
            items[f["Name"]] = entry
    return items, new_floors


def level_of(entry):
    return entry[0] if isinstance(entry, list) else entry


TRACKED_SHEETS = os.path.expanduser("~/.claude/skills/xivgear-bis/runs/sheets.json")   # {JOB: [sheet keys]}


def tracked_jobs():
    """The jobs the gear skill keeps a sheet for; a note is only worth leaving for these."""
    try:
        return sorted(json.load(open(TRACKED_SHEETS)))
    except (OSError, ValueError):
        return []


def affected_jobs(categories, everyone=False):
    """The job codes a set of ClassJobCategory names spells out; None means every job (also for unknown categories)."""
    if everyone or not categories or any(c.startswith(("All Classes", "Disciples")) for c in categories):
        return None
    return {j for c in categories for j in c.split() if j.isupper()} or None


def jobs_to_rerun(affected):
    """The tracked jobs among the affected ones (None = all of them) as text, or None when no tracked job is affected."""
    tracked = tracked_jobs()
    hit = tracked if affected is None else [j for j in tracked if j in affected]
    return ", ".join(hit) if hit else None


def gear_note(version, known, items, floor=GEAR_FLOORS["gear"]):
    """The note for items the data source gained or changed since the snapshot, or None."""
    new = sorted(n for n in items if n not in known)
    changed = sorted(n for n in items if n in known and isinstance(known[n], list) and known[n][1] != items[n][1])
    if not new and not changed:
        return None
    parts = []
    if new:
        parts.append(f"added {len(new)} (highest item level {max(level_of(items[n]) for n in new)}, e.g. {new[0]})")
    if changed:
        parts.append(f"changed the stats of {len(changed)} (e.g. {changed[0]})")
    # food, potions and materia carry no job category: a change to them concerns every job
    affected = affected_jobs({items[n][2] for n in new + changed if len(items[n]) > 2 and items[n][2]},
                             everyone=any(len(items[n]) < 3 for n in new + changed))
    jobs = jobs_to_rerun(affected)
    if jobs is None:   # nothing the user keeps a sheet for
        return None
    return (f"the game data for {version or 'the new patch'} {' and '.join(parts)} among the items the gear plan cares about, gear at item level "
            f"{floor} or above, food, potions and materia; the gear skill's picks may be out of date; re-run it for {jobs}")


def gear_check(state, version, api_key, fetch=xivapi_json):
    """Each new data-source version: compare the high-level items with the snapshot; the first look is the baseline."""
    st = state.setdefault(GEAR_SOURCE, {})
    if not api_key or api_key == st.get("api_key"):
        return None
    items, floors = gear_items(fetch, st.get("floors"))
    if not items:
        return None
    known = st.get("items")
    st["api_key"], st["items"], st["floors"] = api_key, items, floors
    note = gear_note(version, known, items, floors["gear"]) if known is not None else None
    if note:
        remember_note(st, GEAR_SOURCE, note)
    return note


def http_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 xiv-mac-tools/1"})
    return urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")


def newest_patch_notes(log_html):
    """(patch, url) of the highest-numbered 'Patch X.Y Notes' link; the log page is not in date order."""
    best = None
    for href, text in re.findall(r'<a[^>]+href="(/lodestone/topics/detail/[0-9a-f]+/)"[^>]*>(.*?)</a>', log_html, re.S):
        m = re.search(r"Patch (\d+\.\d+)", re.sub(r"<[^>]+>", "", text))
        if m and (best is None or float(m.group(1)) > float(best[0])):
            best = (m.group(1), LODESTONE + href)
    return best


def notes_terms(html, names=()):
    """The plan's currencies and mechanics, and every item name the snapshot holds, that the notes mention."""
    text = re.sub(r"<[^>]+>", " ", html).lower()
    patterns = list(GEAR_TERMS) + [re.escape(n.lower()) for n in names]
    found = []
    for m in (re.search(t, text) for t in patterns):
        if m and m.group(0) not in found:
            found.append(m.group(0))
    return found


def gear_notes_check(state, version, fetch_text=http_text):
    """Each new game version: scan the newest patch notes for the plan's names; the first look is the baseline."""
    st = state.setdefault(GEAR_SOURCE, {})
    if not version or version == st.get("notes_version"):
        return None
    newest = newest_patch_notes(fetch_text(LODESTONE_LOG))
    if not newest:
        return None
    patch, url = newest
    first, previous = "notes_url" not in st, st.get("notes_url")
    st["notes_version"], st["notes_url"] = version, url
    if first or url == previous:
        return None
    hits = notes_terms(fetch_text(url), st.get("items", {}).keys())
    jobs = jobs_to_rerun(None)
    if not hits or jobs is None:
        return None
    note = f"the patch {patch} notes mention {', '.join(hits[:4])}; the gear skill's picks may be out of date; re-run it for {jobs}"
    remember_note(st, GEAR_SOURCE, note)
    return note


def sim_jobs(files):
    """The jobs whose sims a xivgear build touched; None when anything shared moved (sim code for every job, the meld
    solver or the stat formulas), which counts for every job."""
    jobs, shared = set(), False
    for path in files:
        m = re.match(r"packages/sims/src/(?:tank|healer|melee|ranged|caster|blu)/([a-z]{3})", path)
        if m:
            jobs.add(m.group(1).upper())
        elif path.startswith(XIVGEAR_PATHS):
            shared = True
    return None if shared or not jobs else jobs


def xivgear_deployed(fetch_text=http_text):
    """The commit xivgear.app runs (the first line of its version file), or None."""
    first = fetch_text(XIVGEAR_DEPLOYED).strip().split("\n", 1)[0].strip()
    return first if re.fullmatch(r"[0-9a-f]{40}", first) else None


def xivgear_build_files(previous, sha, fetch_text=http_text):
    """The files the deployed build changed since the previous one. A rollback or a build off another branch also
    counts what it undid, and a range too long for one answer (GitHub lists 300 files at most) counts as touching
    everything watched."""
    compare = json.loads(fetch_text(XIVGEAR_COMPARE.format(previous, sha)))
    files = [f["filename"] for f in compare.get("files", [])]
    if compare.get("status") in ("behind", "diverged"):
        undone = json.loads(fetch_text(XIVGEAR_COMPARE.format(sha, previous)))
        files += [f["filename"] for f in undone.get("files", [])]
    return files if len(files) < 300 else list(XIVGEAR_PATHS)


def xivgear_sims_check(state, fetch_text=http_text, today=None):
    """Every tick: does xivgear.app run a different build than at the last look, and did that build touch its sims,
    solver or formulas? The first look is the baseline."""
    st = state.setdefault(GEAR_SOURCE, {})
    sha = xivgear_deployed(fetch_text)
    if not sha:
        return None
    previous = st.get("sims_sha")
    if sha == previous:
        return None
    st["sims_sha"] = sha
    if previous is None:
        return None
    files = [f for f in xivgear_build_files(previous, sha, fetch_text) if f.startswith(XIVGEAR_PATHS)]
    if not files:
        return None
    changed = sim_jobs(files)
    jobs = jobs_to_rerun(changed)
    if jobs is None:
        return None
    if changed:
        what = f"its {', '.join(sorted(changed))} sim"
    elif any(f.startswith("packages/core/src/solving/") for f in files):
        what = "its meld-solver code"
    elif any(f.startswith("packages/xivmath/src/") for f in files):
        what = "its stat-formula code"
    else:
        what = "sim code shared by every job"
    date = today or datetime.date.today().isoformat()
    note = f"xivgear.app deployed a build on {date} (commit {sha[:7]}) that touched {what}; re-run it for {jobs}"
    remember_note(st, GEAR_SOURCE, note)
    return note


def gear_plan_updated(state, api_key, version, fetch=xivapi_json, fetch_text=http_text):
    """The plan page was re-checked: the present becomes the baseline and the note goes."""
    st = state.setdefault(GEAR_SOURCE, {})
    items, floors = gear_items(fetch, st.get("floors"))
    if items:
        st["api_key"], st["items"], st["floors"] = api_key, items, floors
    newest = newest_patch_notes(fetch_text(LODESTONE_LOG))
    if newest:
        st["notes_version"], st["notes_url"] = version, newest[1]
    try:
        sha = xivgear_deployed(fetch_text)
        if sha:
            st["sims_sha"] = sha
    except Exception as ex:
        log(f"xivgear sims baseline: {type(ex).__name__}: {ex}")
    st.pop("note", None)
    set_attention(GEAR_SOURCE, None)


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    # a temp file of its own: a by-hand command and a run saving at once would write into each other's
    handle, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE), prefix=os.path.basename(STATE) + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def save_entry(state, key):
    """Write one entry back over what the file holds now. A by-hand command works on a copy read when it started, and
    all of that copy written back would undo what a run saved meanwhile, a placed build among it."""
    fresh = load_state()
    if key in state:
        fresh[key] = state[key]
    else:
        fresh.pop(key, None)
    save_state(fresh)


def standing_note(state, source):
    """The note the state would re-assert for `source` at the next tick, if any."""
    return (state.get(source) or {}).get("note") or (state.get("policy_notes") or {}).get(source)


def remember_note(st, source, note):
    """A standing problem's note is kept in state and re-asserted every tick; an in-game ack only hides it until then."""
    st["note"] = note
    set_attention(source, note)


def start_hold(st, now, version, days=HOLD_DAYS, reason=None):
    """Park a fork's sync: no workflow runs and its note rests until the date passes or the game moves on."""
    st["hold"] = {"until": (now + datetime.timedelta(days=days)).isoformat(timespec="seconds"), "game_version": version,
                  "reason": reason, "note": st.pop("note", None)}
    restart_misses(st)
    return st["hold"]


def restart_misses(st):
    """A miss still owed a retry keeps it, but the count toward the note starts again."""
    if st.get("no_runner"):
        st["no_runner"] = 1


def hold_over(hold, now, version):
    """Why a hold has ended, or None while it stands."""
    if now >= datetime.datetime.fromisoformat(hold["until"]):
        return f"the hold's date ({hold['until'][:10]}) passed"
    if version and hold.get("game_version") and version != hold["game_version"]:
        return f"the game moved to {version}"
    return None


def end_hold(st):
    """The sync runs again at the next look: the failed head no longer counts as tried."""
    st.pop("hold", None)
    st.pop("failed_upstream", None)
    st.pop("failed_branch", None)
    restart_misses(st)


def failure_over(st):
    """A build that passed its checks ends the failure before it; returns whether a note stood.
    Without this a sync fixed by hand kept asking for a hand in-game until the game closed and the build installed."""
    for key in ("failed_upstream", "failed_branch", "failed_api_level"):
        st.pop(key, None)
    return st.pop("note", None) is not None


def reassert_notes(state):
    """Every note still standing, as (source, note); called each tick before the chores."""
    notes = [(name, st["note"]) for name, st in state.items() if isinstance(st, dict) and st.get("note")]
    notes += [(name, note) for name, note in (state.get("policy_notes") or {}).items() if note]
    return notes


def sync_one(plugin, state, runners_short=False):
    name = plugin["name"]
    st = state.setdefault(name, {})
    hold = st.get("hold")
    if hold:
        why = hold_over(hold, datetime.datetime.now(), game_version())
        if why is None:
            return
        end_hold(st)
        log(f"{name}: hold over, {why}; the upstream sync runs again")
        notify(f"{name}: sync hold over", f"{why[0].upper()}{why[1:]}; the upstream sync runs again and says so in-game if it still needs a hand.")
    pending = st.get("pending_install")
    if pending:
        return finish_install(plugin, st, pending)
    head = upstream_head(plugin)
    if not needs_sync(st, head, local_api_level(), branch_head(plugin)):
        return
    if runners_short:
        log(f"{name}: left for the next look, since no GitHub runner took the fork's build before it")
        return
    st.pop("failed_api_level", None)
    if st.get("no_runner"):
        log(f"{name}: no runner took the last run; running the fork's workflow again")
    else:
        log(f"{name}: upstream {plugin['upstream']} moved to {head[:7]}; running the fork's workflow")
    return build_and_queue(plugin, st, head)


def build_and_queue(plugin, st, head):
    """Run the fork's workflow, check what it published and queue it for install; `head` is the upstream head it sits on."""
    name = plugin["name"]
    conclusion, run_id = dispatch_and_wait(plugin)
    if conclusion != "success":
        if run_id is None:
            missed = True
        else:
            try:
                missed = never_ran(run_jobs(plugin, run_id))
            except Exception as ex:
                log(f"{name}: the jobs of run {run_id} could not be read ({ex}); taken as a run that did not start")
                missed = True
        if missed:
            # the failure and note from before still stand: this run says nothing about the fork.
            # A failure whose branch was pushed since is another matter: its note asks for a hand already given
            if st.get("failed_api_level") is None and st.get("failed_branch") not in (None, branch_head(plugin)) and failure_over(st):
                set_attention(name, None)
                log(f"{name}: the fork's branch was pushed since its failure; that note is withdrawn while no runner takes the build")
            misses = st.get("no_runner", 0) + 1
            st["no_runner"] = misses
            if conclusion == "timeout" and run_id is not None:
                cancel_run(plugin, run_id)
            what = f"run {run_id}" if run_id is not None else "a run that never showed on GitHub"
            log(f"{name}: no GitHub runner took {what} ({misses} in a row); the next hourly look tries again")
            if misses >= NO_RUNNER_NOTE_AFTER:
                remember_note(st, name, f"no GitHub runner took the fork's build {misses} times in a row ({what}); the sync keeps trying hourly")
            return NO_RUNNER
        st["failed_upstream"] = head
        st["failed_branch"] = branch_head(plugin)
        st.pop("no_runner", None)
        log(f"{name}: workflow run {run_id} ended with {conclusion}; the branch was left alone")
        notify(f"{name}: upstream sync needs a hand", f"The rebase or build failed (run {run_id}).")
        remember_note(st, name, f"upstream sync needs a hand (workflow run {run_id} {conclusion})")
        return
    dest = queue_folder(name)
    try:
        download_artifact(plugin, run_id, dest)
        bad = verify_hashes(text_of(os.path.join(dest, "SHA256SUMS")),
                            lambda rel: open(os.path.join(dest, rel), "rb").read() if os.path.exists(os.path.join(dest, rel)) else None)
        level, local = None if bad else artifact_api_level(dest, plugin["manifest"]), local_api_level()
        sha = None if bad else text_of(os.path.join(dest, "COMMIT")).strip()
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    # only now: a download that fails keeps the misses, and with them the retry
    st.pop("no_runner", None)
    if bad:
        shutil.rmtree(dest, ignore_errors=True)
        st["failed_upstream"] = head
        st["failed_branch"] = branch_head(plugin)
        log(f"{name}: artifact hash mismatch on {bad}; not installed")
        notify(f"{name}: build rejected", "Downloaded files did not match their hash list.")
        remember_note(st, name, "a downloaded build failed its hash check and was not installed")
        return
    if level is None:
        # Dalamud loads no plugin without one, and the build before it may still load
        shutil.rmtree(dest, ignore_errors=True)
        st["failed_upstream"] = head
        st["failed_branch"] = branch_head(plugin)
        log(f"{name}: the build's manifest names no Dalamud API level; not installed")
        notify(f"{name}: build rejected", "Its manifest names no Dalamud API level.")
        remember_note(st, name, "a downloaded build's manifest names no Dalamud API level and was not installed")
        return
    if not api_level_compatible(level, local):
        shutil.rmtree(dest, ignore_errors=True)
        st["failed_upstream"] = head
        st["failed_branch"] = branch_head(plugin)
        st["failed_api_level"] = local
        log(f"{name}: build targets Dalamud API {level}, this Mac runs {local}; not installed")
        notify(f"{name}: build not installed", f"Built for Dalamud API {level}; this Mac runs {local}.")
        remember_note(st, name, f"an upstream build for Dalamud API {level} is waiting; this Mac runs API {local}")
        return
    st["pending_install"] = {"dest": dest, "upstream": head, "sha": sha}
    if failure_over(st):
        set_attention(name, None)
        log(f"{name}: the earlier failure is over; its note is cleared")
    return finish_install(plugin, st, st["pending_install"])


def place_waiting(plugin, state, running=None):
    """Install a plugin's waiting build when no hold stands and the game is closed, or runs with an installed build it
    refuses; the sync pass does everything else."""
    st = state.get(plugin["name"]) or {}
    if not st.get("pending_install") or st.get("hold"):
        return
    if not (game_running() if running is None else running) or placeable_while_running(plugin, st["pending_install"]["dest"]):
        finish_install(plugin, st, st["pending_install"])


def place_all_waiting(state, plugins=None):
    """Place every waiting build that can be placed now. Each is saved as it is done, and one that fails leaves the
    others alone."""
    for plugin in PLUGINS if plugins is None else plugins:
        if not (state.get(plugin["name"]) or {}).get("pending_install"):
            continue
        try:
            place_waiting(plugin, state)
        except Exception as ex:
            log(f"{plugin['name']}: placing the waiting build: {type(ex).__name__}: {ex}")
        save_state(state)


def open_run(state):
    """What a run does before its chores: place the waiting builds, then tidy the queue."""
    place_all_waiting(state)
    try:
        removed, left = sweep_queue(state)
        for path in removed:
            log(f"queue: removed {os.path.relpath(path, PENDING)}, which no waiting build names")
        for path in left:
            log(f"queue: {os.path.relpath(path, PENDING)} is named by no waiting build and could not be removed")
    except Exception as ex:
        log(f"queue sweep: {type(ex).__name__}: {ex}")


def finish_install(plugin, st, pending, while_running=False):
    name = plugin["name"]
    if not waiting_build_present(pending["dest"], plugin["manifest"]):
        # installing from an emptied folder would record a build that never arrived
        st.pop("pending_install", None)
        log(f"{name}: the waiting build {pending['sha'][:7]} is gone from {pending['dest']}; it is built again when the sync "
            f"next takes up this plugin, and a build asked for with --build has to be asked for again")
        return
    running = game_running()
    # nothing has a refused build loaded, and without its replacement the plugin stays off until the game is closed
    refused = running and placeable_while_running(plugin, pending["dest"])
    if running and not while_running and not refused:
        log(f"{name}: build {pending['sha'][:7]} ready; waiting for the game to close before installing")
        return
    install(plugin, pending["dest"])
    sums = os.path.join(pending["dest"], "SHA256SUMS")
    if os.path.exists(sums) and solver_sha_from_sums(text_of(sums)) is not None:
        st["solver_sha256"] = solver_sha_from_sums(text_of(sums))
    try:
        note = sync_clone(plugin, pending["sha"])
    except Exception as ex:
        # the build is placed; without the network the clone waits for the next install
        note = f"clone not synced: {type(ex).__name__}: {str(ex)[:160]}"
    st["synced_upstream"] = pending["upstream"]
    st["installed_sha"] = pending["sha"]
    st.pop("pending_install", None)
    st.pop("failed_upstream", None)
    st.pop("failed_api_level", None)
    st.pop("failed_branch", None)
    st.pop("note", None)
    set_attention(name, None)
    when = ("while the game runs, in place of a build this game version refuses; /helper overlays fix loads it in each game window"
            if refused else "while the game runs; it loads when the plugin is switched off and on" if running
            else "loads at the next launch")
    log(f"{name}: installed build {pending['sha'][:7]} (upstream {pending['upstream'][:7]}), {when}; {note}")
    notify(f"{name} updated", f"Build {pending['sha'][:7]} on upstream {pending['upstream'][:7]}; {when}. {note}.")
    remove_placed(pending["dest"], plugin["manifest"])


def remove_placed(dest, manifest):
    """A placed build's folder goes, so an older copy of the state that still names it finds nothing to place again.
    The manifest goes first: a removal cut short then leaves nothing that passes for a waiting build."""
    try:
        os.remove(os.path.join(dest, manifest))
    except OSError:
        pass
    shutil.rmtree(dest, ignore_errors=True)


def main():
    state = load_state()
    for source, note in reassert_notes(state):
        set_attention(source, note)
    # before the slow chores: a run cut short by a shutdown has then still placed what was waiting
    open_run(state)
    try:
        for name in snapshot_logs(state):
            log(f"dalamud log copied to log-archive/{name}")
    except Exception as ex:
        log(f"log snapshot: {type(ex).__name__}: {ex}")
    try:
        gone = prune_captures()
        if gone:
            log(f"pruned {len(gone)} old capture(s): {', '.join(gone[:6])}{'...' if len(gone) > 6 else ''}")
    except Exception as ex:
        log(f"capture pruning: {type(ex).__name__}: {ex}")
    save_state(state)
    now = datetime.datetime.now()
    version, key = game_version(), xivapi_key()
    plugin_versions = [(pol["name"], plugin_version(pol["manifest"])) for pol in POLICIES]
    seed(state, version, key, now, plugin_versions)
    try:
        note = gear_check(state, version, key)
        if note:
            log(f"gear plan: {note}")
            notify("Gear picks may be out of date", note[:200])
    except Exception as ex:
        log(f"gear check: {type(ex).__name__}: {ex}")
    try:
        note = gear_notes_check(state, version)
        if note:
            log(f"gear plan: {note}")
            notify("Gear picks may be out of date", note[:200])
    except Exception as ex:
        log(f"patch notes check: {type(ex).__name__}: {ex}")
    try:
        note = xivgear_sims_check(state)
        if note:
            log(f"gear plan: {note}")
            notify("Gear picks may be out of date", note[:200])
    except Exception as ex:
        log(f"xivgear sims check: {type(ex).__name__}: {ex}")
    try:
        if patch_regen_needed(state, version, key, game_running()):
            regenerate_after_patch(state, version, key)
    except Exception as ex:
        log(f"patch regeneration: {type(ex).__name__}: {ex}")
    try:
        if books_refresh_due(state, now):
            refresh_books(state, now)
    except Exception as ex:
        log(f"limited jobs refresh: {type(ex).__name__}: {ex}")
    try:
        note = launcher_check(state, now)
        if note:
            log(f"launcher: {note}")
            notify("XIV on Mac launcher", note[:200])
    except Exception as ex:
        log(f"launcher check: {type(ex).__name__}: {ex}")
    for pol, (_, pv) in zip(POLICIES, plugin_versions):
        try:
            if policy_check_needed(state, pol["name"], pv):
                check_policy(state, pol, pv)
        except Exception as ex:
            log(f"{pol['name']} policy check: {type(ex).__name__}: {ex}")
    try:
        if check_solver(state):
            log(f"solver check: {state[SOLVER_SOURCE]['note']}")
    except Exception as ex:
        log(f"solver check: {type(ex).__name__}: {ex}")
    save_state(state)
    sync_forks(state)


def sync_forks(state):
    """Every fork builds on the same macOS runners, and each miss costs GitHub's 15 minutes: after one, the rest wait.
    Forks with the fewest misses go first, so one that keeps missing for a reason of its own cannot hold the others back."""
    runners_short = False
    for plugin in sorted(PLUGINS, key=lambda p: (state.get(p["name"]) or {}).get("no_runner", 0)):
        try:
            if sync_one(plugin, state, runners_short) == NO_RUNNER:
                runners_short = True
        except Exception as ex:
            log(f"{plugin['name']}: {type(ex).__name__}: {ex}")
        save_state(state)


def by_hand(action, name, rest=()):
    plugin = next((p for p in PLUGINS if p["name"] == name), None)
    if plugin is None:
        sys.exit(f"unknown plugin {name}; known: {', '.join(p['name'] for p in PLUGINS)}")
    state = load_state()
    st = state.setdefault(name, {})
    try:
        if action == "--hold":
            days = int(rest[0]) if rest and rest[0].isdigit() else HOLD_DAYS
            reason = " ".join(rest[1:] if rest and rest[0].isdigit() else rest) or None
            hold = start_hold(st, datetime.datetime.now(), game_version(), days, reason)
            set_attention(name, None)
            log(f"{name}: sync held until {hold['until'][:10]} or the next game version; the note rests ({reason or 'no reason given'})")
            print(f"{name}: held until {hold['until'][:10]} or the next game version; the in-game note rests until then")
        elif action == "--release":
            if not st.get("hold"):
                print(f"{name}: no hold stands")
            else:
                end_hold(st)
                log(f"{name}: hold released by hand; the upstream sync runs at the next tick")
                print(f"{name}: hold released; the sync runs at the next hourly tick")
        elif action == "--build":
            log(f"{name}: running the fork's workflow for {branch_head(plugin)[:7]}, a change made in the fork itself")
            build_and_queue(plugin, st, upstream_head(plugin))
        elif st.get("pending_install"):
            finish_install(plugin, st, st["pending_install"], while_running=True)
        else:
            print(f"{name}: no build is waiting")
    finally:
        # a build queued before a later step failed must stay named, or nothing would place it
        save_entry(state, name)


def command(args):
    """What the words after the script's name ask for, or None when they are not understood."""
    if not args:
        return "run"
    if any(word in ("-h", "--help") for word in args):
        return "help"
    if len(args) == 2 and args[0] in ("--build", "--install-now", "--release"):
        return "by hand"
    if len(args) >= 2 and args[0] == "--hold":
        return "by hand"
    if args == ["--gear-plan-updated"]:
        return "baseline"
    if len(args) >= 4 and args[0] == "--launcher-judged" and args[1].isascii() and args[1].isdigit() and args[2] in LAUNCHER_VERDICTS and " ".join(args[3:]).strip():
        return "verdict"
    return None


def builds(asked, args):
    """Whether the command can run a fork's workflow. Two of those at once would each take the other's run for its own,
    so they share a lock; the short by-hand commands stay usable while a run is under way."""
    return asked == "run" or (asked == "by hand" and args[0] == "--build")


def cli(args):
    asked = command(args)
    if asked == "help":
        print(USAGE)
        return
    if asked is None:
        # a word it does not know must not start a whole run
        sys.exit(f"not understood: {' '.join(args)}\n{USAGE}")
    held = None
    if builds(asked, args):
        try:
            held = take_lock()
        except OSError as ex:
            log(f"the run lock could not be taken ({ex}); working without it")
            held = False
        if held is None:
            if asked == "run":
                log("another run is under way; this one leaves the work to it")
                return
            sys.exit("a sync run is under way (minutes as a rule, hours on a patch day); try again when it has ended")
    try:
        if asked == "run":
            main()
        elif asked == "by hand":
            by_hand(args[0], args[1], args[2:])
        elif asked == "verdict":
            print(judge_by_hand(int(args[1]), args[2], " ".join(args[3:]).strip(), datetime.datetime.now()))
        else:
            state = load_state()
            gear_plan_updated(state, xivapi_key(), game_version())
            save_entry(state, GEAR_SOURCE)
            print(f"{GEAR_SOURCE}: baseline of {len(state[GEAR_SOURCE].get('items', {}))} items taken, note cleared")
    finally:
        if held:
            held.close()


if __name__ == "__main__":
    cli(sys.argv[1:])
