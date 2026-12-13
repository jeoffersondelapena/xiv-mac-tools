import datetime, os, sqlite3, subprocess, tempfile, unittest, unittest.mock

import xivbackup

NOW = datetime.datetime(2026, 12, 12, 15, 0)


class WhatIsKept(unittest.TestCase):
    def test_settings_and_companies_are_kept_logs_pictures_locks_and_the_key_are_not(self):
        for kept in ("settings.json", "companies/9233505136016359495.json", "character-0040000002D790C3.json", "job-ranks.json"):
            self.assertTrue(xivbackup.kept(kept), kept)
        for left in ("diag/helper-2026-12-11.log", "crests/B123.png", "faces/7-20261213090000.jpg", "player-reads/a.json", "fflogs-key.txt", "attention.txt", "job-ranks.lock", "companies/9.claim",
                     "settings.json.new", "companies/companies.lock"):
            self.assertFalse(xivbackup.kept(left), left)

    def test_the_folder_walk_keeps_the_same_and_skips_whole_folders(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("settings.json", "fflogs-key.txt", "companies/1.json", "companies/1.claim", "diag/a.log", "crests/x.png"):
                os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
                open(os.path.join(root, name), "w").close()
            self.assertEqual(["companies/1.json", "settings.json"], xivbackup.helper_files(root))


class TheMirror(unittest.TestCase):
    def test_the_copy_holds_exactly_the_kept_files_changed_ones_updated_gone_ones_removed(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as target:
            def write(root, name, text):
                os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
                with open(os.path.join(root, name), "w") as f:
                    f.write(text)
            write(source, "settings.json", "new")
            write(source, "companies/1.json", "one")
            write(target, "settings.json", "old")
            write(target, "companies/2.json", "a company no longer there")
            write(target, "old/folder.json", "gone")
            xivbackup.mirror_helper(target, source)
            self.assertEqual(["companies/1.json", "settings.json"], xivbackup.helper_files(target))
            with open(os.path.join(target, "settings.json")) as f:
                self.assertEqual("new", f.read())
            self.assertFalse(os.path.exists(os.path.join(target, "old")))


class TheNote(unittest.TestCase):
    def state(self, **times):
        return {key: (NOW - age).isoformat() for key, age in times.items()}

    def failing(self, hours, error="git push: rejected", half="push"):
        return {half: {"since": (NOW - datetime.timedelta(hours=hours)).isoformat(), "error": error}}

    def test_a_failure_says_nothing_for_a_day_then_says_since_when_and_why(self):
        state = self.state(last_success=datetime.timedelta(days=2))
        self.assertIsNone(xivbackup.note_for({**state, "failing": self.failing(23)}, NOW))
        note = xivbackup.note_for({**state, "failing": self.failing(24)}, NOW)
        self.assertIn("not been backed up since Dec 10 at 3:00 PM", note)
        self.assertIn("the last try failed: git push: rejected", note)
        # of two halves failing, the one that failed first
        both = {**self.failing(30, "the database is damaged", "copy"), **self.failing(26)}
        self.assertIn("the database is damaged", xivbackup.note_for({**state, "failing": both}, NOW))

    def test_a_week_of_the_game_open_at_every_try_is_said_and_a_shorter_wait_is_not(self):
        self.assertIsNone(xivbackup.note_for(self.state(waiting_since=datetime.timedelta(days=6)), NOW))
        note = xivbackup.note_for(self.state(waiting_since=datetime.timedelta(days=7)), NOW)
        self.assertIn("not been backed up yet: a game window was open at every hourly try for a week", note)

    def test_nothing_wrong_clears_the_note(self):
        self.assertIsNone(xivbackup.note_for(self.state(last_success=datetime.timedelta(hours=1)), NOW))


class ARun(unittest.TestCase):
    """Whole runs against a real repository and a stand-in for GitHub beside it."""

    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = held.name
        self.remote, self.repo = os.path.join(self.root, "github.git"), os.path.join(self.root, "xiv-data")
        self.helper, self.track = os.path.join(self.root, "XIVHelper"), os.path.join(self.root, "PlayerTrack")
        os.makedirs(self.helper)
        os.makedirs(self.track)
        self.sh("git", "init", "-q", "--bare", "-b", "main", self.remote, cwd=self.root)
        self.sh("git", "clone", "-q", self.remote, self.repo, cwd=self.root)
        for key, value in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false")):
            self.sh("git", "config", key, value)
        self.write("README.md", "restore steps", self.repo)
        self.sh("git", "checkout", "-q", "-B", "main")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "start")
        self.sh("git", "push", "-q", "-u", "origin", "main")
        self.settings("one")
        con = sqlite3.connect(os.path.join(self.track, "data.db"))
        con.execute("CREATE TABLE players (name TEXT)")
        con.commit()
        con.close()
        self.notes, self.slept, self.playing = [], [], False
        patched = unittest.mock.patch.multiple(
            xivbackup, REPO=self.repo, HELPER=self.helper, PLAYERTRACK=self.track, STATE=os.path.join(self.root, "state.json"),
            LOG=os.path.join(self.root, "log"), game_running=lambda: self.playing)
        patched.start()
        self.addCleanup(patched.stop)
        told = unittest.mock.patch.object(xivbackup.attention, "set_attention", lambda source, note: self.notes.append((source, note)))
        told.start()
        self.addCleanup(told.stop)

    def sh(self, *command, cwd=None):
        return subprocess.run(command, cwd=cwd or self.repo, check=True, capture_output=True, text=True).stdout

    def write(self, name, text, root):
        with open(os.path.join(root, name), "w") as f:
            f.write(text)

    def settings(self, text):
        self.write("settings.json", text, self.helper)

    def run_at(self, hours, sleep=None):
        return xivbackup.run(NOW + datetime.timedelta(hours=hours), sleep=sleep or self.slept.append)

    def pushed(self):
        """What GitHub has: how many commits, and the settings in the last."""
        count = int(self.sh("git", "rev-list", "--count", "main", cwd=self.remote))
        return count, self.sh("git", "show", "main:XIVHelper/settings.json", cwd=self.remote) if count > 1 else None

    def offline(self):
        os.rename(self.remote, self.remote + ".away")

    def online(self):
        os.rename(self.remote + ".away", self.remote)

    def at(self, hours):
        return (NOW + datetime.timedelta(hours=hours)).isoformat()

    def test_a_backup_is_pushed_and_one_with_nothing_new_makes_no_commit(self):
        state = self.run_at(0)
        self.assertEqual((2, "one"), self.pushed())
        self.assertEqual((self.at(0), {}), (state["last_success"], state["failing"]))
        self.assertIn("CREATE TABLE players", self.sh("git", "show", "main:PlayerTrack/data.sql", cwd=self.remote))
        self.run_at(1)
        self.assertEqual(2, self.pushed()[0])
        self.settings("two")
        self.run_at(2)
        self.assertEqual((3, "two"), self.pushed())
        self.assertEqual([("Backup", None)] * 3, self.notes)

    def test_a_push_that_failed_goes_out_at_the_next_run_with_the_game_open(self):
        self.offline()
        state = self.run_at(0)
        self.assertNotIn("last_success", state)
        self.assertIn("git push", state["failing"]["push"]["error"])
        self.assertNotIn("\n", state["failing"]["push"]["error"])
        self.online()
        self.playing = True
        self.settings("changed while playing")
        state = self.run_at(1)
        # what was copied before the game opened is safe now; what changed since waits for it to close
        self.assertEqual((2, "one"), self.pushed())
        self.assertEqual((self.at(0), {}, self.at(1)), (state["last_success"], state["failing"], state["waiting_since"]))

    def test_a_push_that_failed_is_not_taken_for_a_backup_when_nothing_changed_since(self):
        self.offline()
        self.run_at(0)
        state = self.run_at(1)
        self.assertNotIn("last_success", state)
        self.assertEqual(self.at(0), state["failing"]["push"]["since"])
        note = xivbackup.note_for(state, NOW + datetime.timedelta(hours=24))
        self.assertIn("not been backed up yet; the last try failed: git push", note)
        self.online()
        state = self.run_at(2)
        self.assertEqual((2, "one"), self.pushed())
        self.assertEqual((self.at(0), {}), (state["last_success"], state["failing"]))

    def test_a_push_before_the_network_is_up_is_tried_again_within_the_run(self):
        self.offline()

        def wait(seconds):
            self.slept.append(seconds)
            if len(self.slept) == 2:
                self.online()
        state = self.run_at(0, sleep=wait)
        self.assertEqual([60, 60], self.slept)
        self.assertEqual((2, "one"), self.pushed())
        self.assertEqual({}, state["failing"])

    def test_a_day_of_failing_reaches_the_note_and_the_first_push_that_works_clears_it(self):
        self.offline()
        self.run_at(0)
        self.run_at(23)
        self.assertEqual([("Backup", None)] * 2, self.notes)
        self.run_at(24)
        self.assertIn("not been backed up yet; the last try failed: git push", self.notes[-1][1])
        self.online()
        self.run_at(25)
        self.assertEqual(("Backup", None), self.notes[-1])

    def test_a_push_that_hangs_is_given_up_and_counted_as_failing(self):
        real = subprocess.run

        def hanging(command, **more):
            if "push" in command:
                raise subprocess.TimeoutExpired(command, 300)
            return real(command, **more)
        with unittest.mock.patch.object(xivbackup.subprocess, "run", hanging):
            state = self.run_at(0)
        self.assertIn("timed out", state["failing"]["push"]["error"])
        self.assertEqual([60, 60], self.slept)
        self.assertEqual(1, self.pushed()[0])

    def test_a_push_goes_in_one_piece_whatever_its_size(self):
        """GitHub turned the chunks down that git makes of more than its buffer holds."""
        real, pushes = subprocess.run, []

        def watched(command, **more):
            if "push" in command:
                pushes.append(command)
            return real(command, **more)
        with unittest.mock.patch.object(xivbackup.subprocess, "run", watched):
            self.run_at(0)
        self.assertEqual([["git", "-c", "http.postBuffer=67108864", "push", "-q"]], pushes)
        self.assertEqual((2, "one"), self.pushed())

    def test_a_damaged_database_replaces_nothing_and_holds_no_earlier_push_back(self):
        self.offline()
        self.run_at(0)
        self.online()
        with open(os.path.join(self.track, "data.db"), "wb") as f:
            f.write(b"not a database at all" * 100)
        self.settings("two")
        state = self.run_at(1)
        self.assertEqual((2, "one"), self.pushed())
        self.assertEqual(["copy"], list(state["failing"]))
        self.assertIn("CREATE TABLE players", self.sh("git", "show", "main:PlayerTrack/data.sql", cwd=self.remote))
        # a run that only waits for the game has not shown that the copy works again
        self.playing = True
        self.assertEqual(self.at(1), self.run_at(2)["failing"]["copy"]["since"])

    def test_a_copy_ends_the_wait_for_the_game_to_close(self):
        self.playing = True
        self.run_at(0)
        self.assertEqual(self.at(0), self.run_at(1)["waiting_since"])
        self.playing = False
        self.assertNotIn("waiting_since", self.run_at(2))
        self.assertEqual((2, "one"), self.pushed())

    def test_a_missing_repository_is_a_failure(self):
        with unittest.mock.patch.object(xivbackup, "REPO", os.path.join(self.root, "nowhere")):
            state = self.run_at(0)
        self.assertIn("the backup repo is not at", state["failing"]["copy"]["error"])


class TheGame(unittest.TestCase):
    def test_a_game_window_by_either_path_counts_and_a_shell_naming_it_does_not(self):
        self.assertTrue(xivbackup.game_running("C:\\Program Files\\game\\ffxiv_dx11.exe DEV.DataPathType=1\n"))
        self.assertTrue(xivbackup.game_running("/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe //**token\n"))
        self.assertFalse(xivbackup.game_running("/bin/zsh -c python3 tool.py C:\\game\\ffxiv_dx11.exe DEV.TestSID=1\n"))
        self.assertFalse(xivbackup.game_running(""))


if __name__ == "__main__":
    unittest.main()
