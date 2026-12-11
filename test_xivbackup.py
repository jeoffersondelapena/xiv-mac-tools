import datetime, os, tempfile, unittest

import xivbackup

NOW = datetime.datetime(2026, 12, 12, 15, 0)


class WhatIsKept(unittest.TestCase):
    def test_settings_and_companies_are_kept_logs_pictures_locks_and_the_key_are_not(self):
        for kept in ("settings.json", "companies/9233505136016359495.json", "character-0040000002D790C3.json", "job-ranks.json"):
            self.assertTrue(xivbackup.kept(kept), kept)
        for left in ("diag/helper-2026-12-11.log", "crests/B123.png", "fflogs-key.txt", "job-ranks.lock", "companies/9.claim",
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

    def test_a_failure_says_nothing_for_a_day_then_says_since_when_and_why(self):
        state = self.state(last_success=datetime.timedelta(days=2), failing_since=datetime.timedelta(hours=23))
        self.assertIsNone(xivbackup.note_for(state, NOW))
        state = self.state(last_success=datetime.timedelta(days=2), failing_since=datetime.timedelta(hours=24))
        state["last_error"] = "git push: rejected"
        note = xivbackup.note_for(state, NOW)
        self.assertIn("not been backed up since Dec 10 at 3:00 PM", note)
        self.assertIn("the last try failed: git push: rejected", note)

    def test_a_week_of_the_game_open_at_every_try_is_said_and_a_shorter_wait_is_not(self):
        self.assertIsNone(xivbackup.note_for(self.state(waiting_since=datetime.timedelta(days=6)), NOW))
        note = xivbackup.note_for(self.state(waiting_since=datetime.timedelta(days=7)), NOW)
        self.assertIn("not been backed up yet: a game window was open at every hourly try for a week", note)

    def test_nothing_wrong_clears_the_note(self):
        self.assertIsNone(xivbackup.note_for(self.state(last_success=datetime.timedelta(hours=1)), NOW))


class TheGame(unittest.TestCase):
    def test_a_game_window_by_either_path_counts_and_a_shell_naming_it_does_not(self):
        self.assertTrue(xivbackup.game_running("C:\\Program Files\\game\\ffxiv_dx11.exe DEV.DataPathType=1\n"))
        self.assertTrue(xivbackup.game_running("/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe //**token\n"))
        self.assertFalse(xivbackup.game_running("/bin/zsh -c python3 tool.py C:\\game\\ffxiv_dx11.exe DEV.TestSID=1\n"))
        self.assertFalse(xivbackup.game_running(""))


if __name__ == "__main__":
    unittest.main()
