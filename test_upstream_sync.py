#!/usr/bin/env python3
"""Tests for the upstream sync decisions. Run: python3 -m unittest test_upstream_sync"""
import json
import datetime, hashlib, importlib.util, os, tempfile, unittest

spec = importlib.util.spec_from_file_location("us", os.path.join(os.path.dirname(os.path.abspath(__file__)), "upstream_sync.py"))
us = importlib.util.module_from_spec(spec)
spec.loader.exec_module(us)


class Holds(unittest.TestCase):
    now = datetime.datetime(2026, 11, 14, 9, 0)

    def test_a_hold_rests_the_note_and_ends_on_its_date_or_a_new_game_version(self):
        st = {"note": "upstream sync needs a hand (workflow run 1 failure)", "failed_upstream": "bbb", "failed_branch": "f1"}
        hold = us.start_hold(st, self.now, "2026.11.04.0000.0000", days=14, reason="UI rewrite upstream")
        self.assertNotIn("note", st)
        self.assertEqual(hold["note"], "upstream sync needs a hand (workflow run 1 failure)")
        self.assertEqual(hold["until"], "2026-11-28T09:00:00")
        self.assertEqual([], us.reassert_notes({"GatherBuddyReborn": st}))
        self.assertIsNone(us.hold_over(hold, self.now + datetime.timedelta(days=13), "2026.11.04.0000.0000"))
        self.assertIsNone(us.hold_over(hold, self.now, None))
        self.assertEqual("the hold's date (2026-11-28) passed", us.hold_over(hold, self.now + datetime.timedelta(days=14), "2026.11.04.0000.0000"))
        self.assertEqual("the game moved to 2026.11.20.0000.0000", us.hold_over(hold, self.now, "2026.11.20.0000.0000"))

    def test_ending_a_hold_makes_the_failed_head_count_as_untried(self):
        st = {"hold": {"until": "2026-11-28T09:00:00"}, "failed_upstream": "bbb", "failed_branch": "f1", "synced_upstream": "aaa"}
        us.end_hold(st)
        self.assertEqual({"synced_upstream": "aaa"}, st)
        self.assertTrue(us.needs_sync(st, "bbb"))


class WhenToSync(unittest.TestCase):
    def test_a_new_upstream_head_means_work(self):
        self.assertTrue(us.needs_sync({"synced_upstream": "aaa"}, "bbb"))
        self.assertTrue(us.needs_sync({}, "bbb"))

    def test_the_head_already_synced_or_already_failed_is_left_alone(self):
        self.assertFalse(us.needs_sync({"synced_upstream": "aaa"}, "aaa"))
        self.assertFalse(us.needs_sync({"failed_upstream": "bbb"}, "bbb"))

    def test_a_failed_head_is_retried_once_the_fork_branch_was_pushed_by_hand(self):
        state = {"failed_upstream": "bbb", "failed_branch": "f1"}
        self.assertFalse(us.needs_sync(state, "bbb", branch_head="f1"))
        self.assertTrue(us.needs_sync(state, "bbb", branch_head="f2"))

    def test_an_api_mismatch_is_retried_once_this_macs_dalamud_changed(self):
        state = {"failed_upstream": "bbb", "failed_api_level": 15}
        self.assertFalse(us.needs_sync(state, "bbb", local_api_level=15))
        self.assertTrue(us.needs_sync(state, "bbb", local_api_level=16))


class AttentionLines(unittest.TestCase):
    def test_each_plugin_keeps_one_line(self):
        text = us.attention_lines("", "IINACT", "needs a hand")
        text = us.attention_lines(text, "Browsingway", "build waiting")
        text = us.attention_lines(text, "IINACT", "still needs a hand")
        self.assertEqual("Browsingway: build waiting\nIINACT: still needs a hand\n", text)

    def test_clearing_removes_only_that_plugin(self):
        text = "IINACT: a\nBrowsingway: b\n"
        self.assertEqual("Browsingway: b\n", us.attention_lines(text, "IINACT", None))
        self.assertEqual("", us.attention_lines("IINACT: a\n", "IINACT", None))


class Artifacts(unittest.TestCase):
    def test_artifact_names_carry_the_plugin_and_commit(self):
        self.assertEqual("IINACT-abc123", us.artifact_name("IINACT", "abc123"))

    def test_every_listed_file_must_match_its_hash(self):
        files = {"IINACT.dll": b"one", "sub/Other.dll": b"two"}
        sums = "\n".join(f"{hashlib.sha256(data).hexdigest()}  ./{name}" for name, data in files.items()) + "\n"
        self.assertEqual([], us.verify_hashes(sums, files.get))
        files["IINACT.dll"] = b"tampered"
        self.assertEqual(["IINACT.dll"], us.verify_hashes(sums, files.get))

    def test_a_missing_file_is_a_mismatch(self):
        sums = f"{hashlib.sha256(b'x').hexdigest()}  ./gone.dll\n"
        self.assertEqual(["gone.dll"], us.verify_hashes(sums, lambda name: None))


class FailureNote(unittest.TestCase):
    def test_a_checked_build_ends_the_failure_before_it(self):
        st = {"failed_upstream": "u", "failed_branch": "b", "note": "upstream sync needs a hand (workflow run 1 failure)",
              "installed_sha": "old"}
        self.assertTrue(us.failure_over(st))
        self.assertEqual({"installed_sha": "old"}, st)
        self.assertFalse(us.failure_over(st))


class WaitingBuild(unittest.TestCase):
    def test_a_build_whose_folder_was_cleared_is_not_installed(self):
        with tempfile.TemporaryDirectory() as dest:
            self.assertFalse(us.waiting_build_present(dest, "Plugin.json"))
            open(os.path.join(dest, "Plugin.json"), "w").close()
            self.assertTrue(us.waiting_build_present(dest, "Plugin.json"))
        self.assertFalse(us.waiting_build_present(dest, "Plugin.json"))

    def test_a_cleared_build_is_dropped_so_the_next_tick_builds_again(self):
        logged = []
        log, us.log = us.log, logged.append
        try:
            st = {"pending_install": {"dest": "/nonexistent/build", "upstream": "u" * 40, "sha": "s" * 40}, "installed_sha": "old"}
            us.finish_install({"name": "P", "manifest": "P.json", "install_dir": "/nonexistent/install"}, st, st["pending_install"])
        finally:
            us.log = log
        self.assertNotIn("pending_install", st)
        self.assertEqual("old", st["installed_sha"])
        self.assertEqual(1, len(logged))


class Compatibility(unittest.TestCase):
    def test_same_api_level_installs(self):
        self.assertTrue(us.api_level_compatible(15, 15))

    def test_a_different_api_level_does_not(self):
        self.assertFalse(us.api_level_compatible(16, 15))

    def test_unknown_levels_do_not_block(self):
        self.assertTrue(us.api_level_compatible(None, 15))
        self.assertTrue(us.api_level_compatible(15, None))


class CloneSafety(unittest.TestCase):
    def test_a_clean_pushed_clone_may_be_reset(self):
        self.assertTrue(us.clone_is_clean("", 0))

    def test_local_work_blocks_the_reset(self):
        self.assertFalse(us.clone_is_clean(" M portwatch.py\n", 0))
        self.assertFalse(us.clone_is_clean("", 2))


class LogSnapshots(unittest.TestCase):
    T0 = datetime.datetime(2026, 9, 28, 16, 0, 0).timestamp()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = os.path.join(self.tmp.name, "logs")
        self.archive = os.path.join(self.tmp.name, "archive")
        os.makedirs(self.logs)
        self.state = {}

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text, mtime):
        path = os.path.join(self.logs, name)
        with open(path, "w") as f:
            f.write(text)
        os.utime(path, (mtime, mtime))

    def snap(self, running=False):
        return us.snapshot_logs(self.state, running=lambda: running, log_dir=self.logs, archive=self.archive, keep=3)

    def archived(self):
        return sorted(os.listdir(self.archive)) if os.path.isdir(self.archive) else []

    def test_a_new_log_is_copied_and_named_by_its_last_write(self):
        self.write("dalamud.log", "line 1\n", self.T0)
        self.assertEqual(["dalamud-20260928-160000.log"], self.snap())
        with open(os.path.join(self.archive, "dalamud-20260928-160000.log")) as f:
            self.assertEqual("line 1\n", f.read())

    def test_an_unchanged_log_is_not_copied_twice(self):
        self.write("dalamud.log", "line 1\n", self.T0)
        self.snap()
        self.assertEqual([], self.snap())
        self.assertEqual(1, len(self.archived()))

    def test_a_grown_log_is_copied_again(self):
        self.write("dalamud.log", "line 1\n", self.T0)
        self.snap()
        self.write("dalamud.log", "line 1\nline 2\n", self.T0 + 3600)
        self.assertEqual(["dalamud-20260928-170000.log"], self.snap())
        self.assertEqual(2, len(self.archived()))

    def test_the_rolled_over_copy_of_a_known_session_is_skipped(self):
        self.write("dalamud.log", "session A\n", self.T0)
        self.snap()
        # a relaunch moved the same bytes into .old.log and started a fresh .log
        self.write("dalamud.old.log", "session A\n", self.T0 + 60)
        self.write("dalamud.log", "session B\n", self.T0 + 120)
        self.assertEqual(["dalamud-20260928-160200.log"], self.snap())

    def test_an_old_log_with_unseen_content_is_kept_with_a_marker(self):
        self.write("dalamud.old.log", "older session\n", self.T0)
        self.assertEqual(["dalamud-20260928-160000-old.log"], self.snap())

    def test_nothing_happens_while_the_game_runs(self):
        self.write("dalamud.log", "live\n", self.T0)
        self.assertEqual([], self.snap(running=True))
        self.assertEqual([], self.archived())
        self.assertEqual({}, self.state)

    def test_only_the_newest_copies_are_kept(self):
        for i in range(5):
            self.write("dalamud.log", f"session {i}\n", self.T0 + i * 3600)
            self.snap()
        self.assertEqual(["dalamud-20260928-180000.log", "dalamud-20260928-190000.log", "dalamud-20260928-200000.log"],
                         self.archived())

    def test_captures_are_pruned_to_the_newest_of_each_kind(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(4):
                for kind in ("boot-%d.txt", "hang-sample-%d.txt", "notes-%d.txt"):
                    path = os.path.join(d, kind % i)
                    with open(path, "w") as f:
                        f.write("x")
                    os.utime(path, (self.T0 + i, self.T0 + i))
            removed = us.prune_captures(d, {"boot-*.txt": 2, "hang-sample-*.txt": 1})
            self.assertEqual(["boot-0.txt", "boot-1.txt", "hang-sample-0.txt", "hang-sample-1.txt", "hang-sample-2.txt"], sorted(removed))
            self.assertEqual(["boot-2.txt", "boot-3.txt", "hang-sample-3.txt", "notes-0.txt", "notes-1.txt", "notes-2.txt", "notes-3.txt"],
                             sorted(os.listdir(d)))

    def test_snapshot_names(self):
        self.assertEqual("dalamud-20260928-160000.log", us.snapshot_name("dalamud.log", self.T0))
        self.assertEqual("dalamud-20260928-160000-old.log", us.snapshot_name("dalamud.old.log", self.T0))


class PatchAndWikiChores(unittest.TestCase):
    NOW = datetime.datetime(2026, 9, 29, 12, 0, 0)

    def test_the_first_tick_records_the_present_and_regenerates_nothing(self):
        state = {}
        us.seed(state, "2026.09.15.0000.0000", "key-a", self.NOW)
        self.assertEqual({"game_version": "2026.09.15.0000.0000", "api_key": "key-a"}, state["patch"])
        self.assertEqual("2026-09-29T12:00:00", state["codex_refreshed"])
        self.assertFalse(us.patch_regen_needed(state, "2026.09.15.0000.0000", "key-a", running=False))

    def test_a_patch_waits_for_the_data_source_and_a_closed_game(self):
        state = {"patch": {"game_version": "2026.09.15.0000.0000", "api_key": "key-a"}}
        self.assertFalse(us.patch_regen_needed(state, "2026.10.20.0000.0000", "key-a", running=False))
        self.assertFalse(us.patch_regen_needed(state, "2026.10.20.0000.0000", "key-b", running=True))
        self.assertTrue(us.patch_regen_needed(state, "2026.10.20.0000.0000", "key-b", running=False))

    def test_a_successful_regeneration_clears_the_failed_try_note_but_keeps_a_standing_one(self):
        calls = []
        orig_run, orig_set, orig_notify, orig_log = us.run_tool, us.set_attention, us.notify, us.log
        us.run_tool = lambda args: (0, "RESULT: written 3 lists", "")
        us.set_attention = lambda source, note, *a: calls.append((source, note))
        us.notify = lambda *a, **k: None
        us.log = lambda msg: None
        try:
            us.regenerate_after_patch({}, "2026.10.16.0000.0000", "key-b")
            self.assertIn(("GatherBuddyReborn", None), calls)
            calls.clear()
            state = {"policy_notes": {"GatherBuddyReborn": "the settings policy needs a look after the update to 7.6"}}
            us.regenerate_after_patch(state, "2026.10.16.0000.0000", "key-b")
            self.assertIn(("GatherBuddyReborn", "the settings policy needs a look after the update to 7.6"), calls)
            self.assertNotIn(("GatherBuddyReborn", None), calls)
        finally:
            us.run_tool, us.set_attention, us.notify, us.log = orig_run, orig_set, orig_notify, orig_log

    def test_a_data_source_update_alone_or_unknown_values_change_nothing(self):
        state = {"patch": {"game_version": "2026.09.15.0000.0000", "api_key": "key-a"}}
        self.assertFalse(us.patch_regen_needed(state, "2026.09.15.0000.0000", "key-b", running=False))
        self.assertFalse(us.patch_regen_needed(state, None, "key-b", running=False))
        self.assertFalse(us.patch_regen_needed(state, "2026.10.20.0000.0000", None, running=False))
        self.assertFalse(us.patch_regen_needed({}, "2026.10.20.0000.0000", "key-b", running=False))

    def test_a_policy_is_rechecked_only_when_its_plugin_changed_version(self):
        state = {}
        us.seed(state, "2026.09.15.0000.0000", "key-a", self.NOW, [("WrathCombo", "1.0.4.26"), ("GatherBuddyReborn", None)])
        self.assertEqual({"WrathCombo": "1.0.4.26"}, state["policies"])
        self.assertFalse(us.policy_check_needed(state, "WrathCombo", "1.0.4.26"))
        self.assertTrue(us.policy_check_needed(state, "WrathCombo", "1.0.4.27"))
        self.assertFalse(us.policy_check_needed(state, "WrathCombo", None))
        self.assertFalse(us.policy_check_needed(state, "GatherBuddyReborn", "7.5.6.1"))

    def test_the_newest_installed_manifest_wins_and_broken_ones_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            for ver, text in (("1.0.4.25", '{"AssemblyVersion": "1.0.4.25"}'), ("1.0.4.26", '{"AssemblyVersion": "1.0.4.26"}'), ("junk", "{")):
                os.makedirs(os.path.join(d, ver))
                with open(os.path.join(d, ver, "WrathCombo.json"), "w") as f:
                    f.write(text)
            self.assertEqual("1.0.4.26", us.plugin_version(os.path.join(d, "*", "WrathCombo.json")))
            self.assertIsNone(us.plugin_version(os.path.join(d, "*", "Other.json")))

    def test_the_wiki_refresh_is_weekly_from_the_last_one(self):
        self.assertFalse(us.codex_refresh_due({}, self.NOW))
        self.assertFalse(us.codex_refresh_due({"codex_refreshed": "2026-09-23T12:00:01"}, self.NOW))
        self.assertTrue(us.codex_refresh_due({"codex_refreshed": "2026-09-22T12:00:00"}, self.NOW))


class AttentionNotes(unittest.TestCase):
    def test_a_note_is_written_replaced_and_cleared_per_source(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("attention", os.path.join(os.path.dirname(os.path.abspath(__file__)), "attention.py"))
        att = importlib.util.module_from_spec(spec); spec.loader.exec_module(att)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "attention.txt")
            self.assertTrue(att.set_attention("Boot", "a boot wedged on a black screen at 10:02; capture wedge-sample-100200.txt", path))
            self.assertTrue(att.set_attention("IINACT", "the parser stalled at 10:05", path))
            self.assertTrue(att.set_attention("Boot", "a boot wedged on a black screen at 10:09", path))
            with open(path) as f:
                self.assertEqual(["IINACT: the parser stalled at 10:05", "Boot: a boot wedged on a black screen at 10:09"], f.read().splitlines())
            att.set_attention("IINACT", None, path); att.set_attention("Boot", None, path)
            self.assertFalse(os.path.exists(path))
        when = datetime.datetime(2026, 9, 29, 10, 2)
        self.assertEqual("a boot wedged on a black screen at 10:02; capture wedge-sample-100200.txt",
                         att.event_note("a boot wedged on a black screen", "/x/wedge-sample-100200.txt", when))
        self.assertEqual("the parser stalled at 10:02", att.event_note("the parser stalled", None, when))


class SolverCheck(unittest.TestCase):
    def test_a_missing_or_foreign_solver_leaves_a_note_and_a_matching_one_clears_it(self):
        with tempfile.TemporaryDirectory() as d:
            exe, att = os.path.join(d, "raphael-cli.exe"), os.path.join(d, "attention.txt")
            state = {"GatherBuddyReborn": {}}
            self.assertIn("missing", us.check_solver(state, exe, att))
            self.assertIn("missing", state[us.SOLVER_SOURCE]["note"])
            with open(exe, "wb") as f:
                f.write(b"solver")
            self.assertIsNone(us.check_solver(state, exe, att))
            self.assertNotIn("note", state[us.SOLVER_SOURCE])
            self.assertFalse(os.path.exists(att))
            state["GatherBuddyReborn"]["solver_sha256"] = "0" * 64
            self.assertIn("not the one", us.check_solver(state, exe, att))
            state["GatherBuddyReborn"]["solver_sha256"] = us.sha256_of(exe)
            self.assertIsNone(us.check_solver(state, exe, att))
        self.assertEqual("abc", us.solver_sha_from_sums("abc  ./raphael-cli.exe\ndef  ./GatherBuddyReborn.dll\n"))
        self.assertIsNone(us.solver_sha_from_sums("def  ./GatherBuddyReborn.dll\n"))


class StandingNotes(unittest.TestCase):
    def test_notes_kept_in_state_are_reasserted_and_dropped_when_solved(self):
        state = {"IINACT": {"failed_upstream": "abc", "note": "upstream sync needs a hand (workflow run 1 failure)"},
                 "Browsingway": {"synced_upstream": "def"},
                 "policy_notes": {"WrathCombo": "the settings policy needs a look after the update to 1.0.4.27"}}
        self.assertEqual([("IINACT", "upstream sync needs a hand (workflow run 1 failure)"),
                          ("WrathCombo", "the settings policy needs a look after the update to 1.0.4.27")], us.reassert_notes(state))
        state["IINACT"].pop("note"); state["policy_notes"].pop("WrathCombo")
        self.assertEqual([], us.reassert_notes(state))


class Installing(unittest.TestCase):
    def build(self):
        dest, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        os.makedirs(os.path.join(dest, "renderer"))
        os.makedirs(os.path.join(out, "renderer"))
        for folder, files in ((dest, {"Plugin.dll": "new", "renderer/Renderer.exe": "new exe", "SHA256SUMS": "x", "COMMIT": "abc", "UPSTREAM": "def"}),
                              (out, {"Plugin.dll": "old", "renderer/Renderer.exe": "old exe", "fetched.dll": "kept"})):
            for rel, text in files.items():
                with open(os.path.join(folder, rel), "w") as f:
                    f.write(text)
        return dest, out

    def read(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()

    def test_a_build_replaces_its_files_and_keeps_the_others(self):
        dest, out = self.build()
        us.install({"install_dir": out}, dest)
        self.assertEqual(("new", "new exe", "kept"), (self.read(out, "Plugin.dll"), self.read(out, "renderer", "Renderer.exe"), self.read(out, "fetched.dll")))
        left = sorted(os.path.relpath(os.path.join(root, n), out) for root, _, names in os.walk(out) for n in names)
        self.assertEqual(["Plugin.dll", "fetched.dll", "renderer/Renderer.exe"], left)

    def test_a_process_holding_the_old_file_keeps_the_old_file(self):
        dest, out = self.build()
        target = os.path.join(out, "renderer", "Renderer.exe")
        before = os.stat(target).st_ino
        with open(target) as held:
            us.install({"install_dir": out}, dest)
            self.assertEqual("old exe", held.read())
        self.assertEqual("new exe", self.read(target))
        self.assertNotEqual(before, os.stat(target).st_ino)


class GearPlan(unittest.TestCase):
    RING = {"Name": "Augmented Bygone Brass Ring of Aiming", "LevelItem": 790, "EquipSlotCategory": 12,
            "BaseParam": [{"fields": {"Name": "Dexterity"}}, {"fields": {"Name": "Critical Hit"}}], "BaseParamValue": [402, 148],
            "BaseParamSpecial": [], "BaseParamValueSpecial": []}
    PAGE = {"results": [{"fields": RING}, {"fields": {"Name": "Rose Garnet", "LevelItem": 790, "EquipSlotCategory": 0}}]}
    RING_PRINT = "Dexterity:402,Critical Hit:148|"

    def setUp(self):
        self.calls = []
        self.orig = us.set_attention, us.log, us.tracked_jobs
        us.set_attention = lambda source, note, *a: self.calls.append((source, note))
        us.log = lambda msg: None
        us.tracked_jobs = lambda: ["DNC", "VPR"]

    def tearDown(self):
        us.set_attention, us.log, us.tracked_jobs = self.orig

    @staticmethod
    def gear_only(page):
        """A data source whose food, potion and materia queries come back empty."""
        return lambda url: {"results": []} if "ItemUICategory" in url else page

    def test_gear_food_and_materia_each_get_a_stat_fingerprint_and_paging_follows_the_cursor(self):
        first = dict(self.PAGE, next="abc")
        second = {"results": [{"fields": {"Name": "Phantom Sword Occultum", "LevelItem@as(raw)": 795, "EquipSlotCategory@as(raw)": 1,
                                          "BaseParam": [{"fields": {"Name": "Strength"}}], "BaseParamValue": [500]}}]}
        food = {"results": [{"fields": {"Name": "Nachos", "LevelItem@as(raw)": 770, "EquipSlotCategory@as(raw)": 0, "ItemAction": {"fields": {"Data": [48, 702]}}}}]}
        food_row = {"fields": {"BaseParam": [{"fields": {"Name": "Critical Hit"}}], "IsRelative": [True], "Value": [8], "Max": [120], "ValueHQ": [10], "MaxHQ": [151]}}
        materia = {"results": [{"fields": {"Name": "Savage Aim Materia XII", "LevelItem@as(raw)": 690, "EquipSlotCategory@as(raw)": 0}}]}
        sheet = {"rows": [{"fields": {"BaseParam": {"fields": {"Name": "Critical Hit"}}, "Item": [{"fields": {"Name": "Savage Aim Materia XI"}}, {"fields": {"Name": "Savage Aim Materia XII"}}], "Value": [18, 54]}}]}
        urls = []

        def fetch(url):
            urls.append(url)
            if "ItemFood/702" in url:
                return food_row
            if "sheet/Materia" in url:
                return sheet
            if "ItemUICategory%3D46" in url:
                return food
            if "ItemUICategory%3D58" in url:
                return materia
            if "ItemUICategory" in url:
                return {"results": []}
            return second if "cursor=abc" in url else first
        items, floors = us.gear_items(fetch)
        self.assertEqual({"Augmented Bygone Brass Ring of Aiming": [790, self.RING_PRINT, ""], "Phantom Sword Occultum": [795, "Strength:500|", ""],
                          "Nachos": [770, "Critical Hit:%8/120/10/151"], "Savage Aim Materia XII": [690, "Critical Hit:54"]}, items)
        self.assertEqual({"gear": 790, "food": 770, "potions": 770, "materia": 690}, floors)   # never below the starting floors
        self.assertEqual(7, len(urls))

    def test_a_stat_change_to_a_known_item_leaves_a_note_too(self):
        state = {"Gear plan": {"api_key": "key-a", "items": {"Augmented Bygone Brass Ring of Aiming": [790, "Dexterity:402,Critical Hit:140|"]}}}
        note = us.gear_check(state, "2026.11.10.0000.0000", "key-b", self.gear_only(self.PAGE))
        self.assertEqual("the game data for 2026.11.10.0000.0000 changed the stats of 1 (e.g. Augmented Bygone Brass Ring of Aiming) among the items "
                         "the gear plan cares about, gear at item level 790 or above, food, potions and materia; the gear skill's picks may be out of date; "
                         "re-run it for DNC, VPR", note)

    def test_the_first_look_is_the_baseline_and_an_unmoved_data_source_is_not_fetched(self):
        state = {}
        self.assertIsNone(us.gear_check(state, "2026.10.16.0000.0000", "key-a", self.gear_only(self.PAGE)))
        self.assertEqual({"Augmented Bygone Brass Ring of Aiming": [790, self.RING_PRINT, ""]}, state["Gear plan"]["items"])

        def no_fetch(url):
            raise AssertionError("fetched although the data source did not move")
        self.assertIsNone(us.gear_check(state, "2026.10.16.0000.0000", "key-a", no_fetch))
        self.assertEqual([], self.calls)

    def test_new_high_level_gear_after_a_patch_leaves_a_standing_note(self):
        state = {"Gear plan": {"api_key": "key-a", "items": {"Augmented Bygone Brass Ring of Aiming": [790, self.RING_PRINT]}}}
        page = {"results": self.PAGE["results"] + [
            {"fields": {"Name": "Eighth Umbral Ring of Aiming", "LevelItem": 800, "EquipSlotCategory": 12}},
            {"fields": {"Name": "Eighth Umbral Hat of Aiming", "LevelItem": 800, "EquipSlotCategory": 3}}]}
        note = us.gear_check(state, "2026.11.10.0000.0000", "key-b", self.gear_only(page))
        self.assertIn("added 2 (highest item level 800, e.g. Eighth Umbral Hat of Aiming) among the items the gear plan cares about", note)
        self.assertEqual(note, state["Gear plan"]["note"])
        self.assertEqual([("Gear plan", note)], self.calls)
        self.assertIn(("Gear plan", note), us.reassert_notes(state))

    LOG = ('<a href="/lodestone/topics/detail/aaa/">Patch 7.5 Notes</a> <a href="/lodestone/topics/detail/bbb/"><span>Patch 7.57 Notes</span></a>'
           ' <a href="/lodestone/topics/detail/ccc/">Patch 7.56 Notes</a> <a href="/lodestone/topics/detail/ddd/">Patch 7.4 Notes</a>')
    LOG_NEXT = LOG + ' <a href="/lodestone/topics/detail/eee/">Patch 7.6 Notes</a>'
    NOTES = "<p>The following items have been added to the <b>Sacks of Nuts</b> exchange: Thundersteeped Twine.</p><p>Nothing about rings.</p>"

    def test_the_newest_notes_are_the_highest_patch_number_not_the_first_link(self):
        self.assertEqual(("7.57", "https://na.finalfantasyxiv.com/lodestone/topics/detail/bbb/"), us.newest_patch_notes(self.LOG))
        self.assertEqual(("7.6", "https://na.finalfantasyxiv.com/lodestone/topics/detail/eee/"), us.newest_patch_notes(self.LOG_NEXT))
        self.assertIsNone(us.newest_patch_notes("<p>maintenance</p>"))
        self.assertEqual(["thundersteep", "sacks of nuts"], us.notes_terms(self.NOTES))
        self.assertEqual(["prune ponzecake"], us.notes_terms("<p>The effects of Prune Ponzecake have been adjusted.</p>", ["Prune Ponzecake", "Nachos"]))

    def test_patch_notes_naming_the_plan_leave_a_note_only_for_notes_not_seen_before(self):
        pages = {us.LODESTONE_LOG: self.LOG}
        state = {"Gear plan": {"items": {"Quickarm Materia XII": [690, "Skill Speed:54"]}}}
        self.assertIsNone(us.gear_notes_check(state, "2026.10.13.0000.0000", pages.__getitem__))
        self.assertEqual("https://na.finalfantasyxiv.com/lodestone/topics/detail/bbb/", state["Gear plan"]["notes_url"])
        self.assertIsNone(us.gear_notes_check(state, "2026.10.16.0000.0000", pages.__getitem__))
        self.assertEqual("2026.10.16.0000.0000", state["Gear plan"]["notes_version"])
        pages[us.LODESTONE_LOG] = self.LOG_NEXT
        pages["https://na.finalfantasyxiv.com/lodestone/topics/detail/eee/"] = self.NOTES + "<p>Quickarm Materia XII now grants more skill speed.</p>"
        note = us.gear_notes_check(state, "2026.11.10.0000.0000", pages.__getitem__)
        self.assertEqual("the patch 7.6 notes mention thundersteep, sacks of nuts, materia xii, quickarm materia xii; the gear skill's picks may be out of date; "
                         "re-run it for DNC, VPR", note)
        self.assertEqual([("Gear plan", note)], self.calls)
        self.assertIsNone(us.gear_notes_check(state, "2026.11.10.0000.0000", lambda url: self.fail("fetched again")))

    def test_an_updated_plan_resets_both_baselines_and_clears_the_note(self):
        state = {"Gear plan": {"api_key": "key-a", "items": {}, "note": "stale", "notes_url": "old"}}
        us.gear_plan_updated(state, "key-b", "2026.11.10.0000.0000", self.gear_only(self.PAGE), lambda url: self.LOG_NEXT)
        self.assertNotIn("note", state["Gear plan"])
        self.assertEqual("key-b", state["Gear plan"]["api_key"])
        self.assertEqual("https://na.finalfantasyxiv.com/lodestone/topics/detail/eee/", state["Gear plan"]["notes_url"])
        self.assertEqual("2026.11.10.0000.0000", state["Gear plan"]["notes_version"])
        self.assertEqual([("Gear plan", None)], self.calls)


class GearSkill(unittest.TestCase):
    """The notes name the jobs whose gear skill run is due, and xivgear's own sim changes count as a trigger."""

    def setUp(self):
        self.calls = []
        self.orig = us.set_attention, us.log, us.tracked_jobs
        us.set_attention = lambda source, note, *a: self.calls.append((source, note))
        us.log = lambda msg: None
        us.tracked_jobs = lambda: ["DNC", "VPR"]

    def tearDown(self):
        us.set_attention, us.log, us.tracked_jobs = self.orig

    @staticmethod
    def gear_only(page):
        return lambda url: {"results": []} if "ItemUICategory" in url else page

    def test_new_gear_names_the_jobs_its_categories_spell_out(self):
        state = {"Gear plan": {"api_key": "key-a", "items": {"Augmented Bygone Brass Ring of Aiming": [790, "Dexterity:402|", "BRD MCH DNC"]}}}
        page = {"results": [
            {"fields": {"Name": "Augmented Bygone Brass Ring of Aiming", "LevelItem": 790, "EquipSlotCategory": 12, "BaseParam": [{"fields": {"Name": "Dexterity"}}],
                        "BaseParamValue": [402], "BaseParamSpecial": [], "BaseParamValueSpecial": [], "ClassJobCategory": {"fields": {"Name": "BRD MCH DNC"}}}},
            {"fields": {"Name": "Eighth Umbral Ring of Aiming", "LevelItem": 800, "EquipSlotCategory": 12, "ClassJobCategory": {"fields": {"Name": "BRD MCH DNC"}}}},
            {"fields": {"Name": "Eighth Umbral Hat of Scouting", "LevelItem": 800, "EquipSlotCategory": 3, "ClassJobCategory": {"fields": {"Name": "NIN VPR"}}}}]}
        note = us.gear_check(state, "2026.11.10.0000.0000", "key-b", self.gear_only(page))
        self.assertTrue(note.endswith("; re-run it for DNC, VPR"), note)

    def test_all_classes_or_a_new_food_means_every_tracked_job_and_untracked_jobs_leave_no_note(self):
        known = {"Augmented Bygone Brass Ring of Aiming": [790, "Dexterity:402|", "BRD MCH DNC"]}
        self.assertTrue(us.gear_note("x", known, dict(known, **{"Eighth Umbral Ring": [800, "", "All Classes"]})).endswith("for DNC, VPR"))
        self.assertTrue(us.gear_note("x", known, dict(known, **{"Spicy Nachos": [780, "Critical Hit:%8/120/10/151"]})).endswith("for DNC, VPR"))
        self.assertIsNone(us.gear_note("x", known, dict(known, **{"Eighth Umbral Shield": [800, "", "PLD"]})))
        us.tracked_jobs = lambda: []
        self.assertIsNone(us.gear_note("x", known, dict(known, **{"Eighth Umbral Ring": [800, "", "All Classes"]})))

    @staticmethod
    def deployed(current, builds):
        """A fake xivgear.app and GitHub: the version file names the live commit; a compare lists a build's files."""
        def fetch_text(url):
            if url == us.XIVGEAR_DEPLOYED:
                return current["sha"] + "\nSome commit message (#1)\n"
            base, head = url.rsplit("/", 1)[1].split("...")
            if head in builds:
                return json.dumps({"status": "ahead", "files": [{"filename": f} for f in builds[head]]})
            return json.dumps({"status": "behind", "files": []})
        return fetch_text

    def test_a_deployed_xivgear_build_names_the_job_and_the_first_look_is_the_baseline(self):
        builds = {"b" * 40: ["packages/sims/src/melee/vpr/vpr_sheet_sim.ts", "packages/sims/src/ranged/dnc_sim.ts", "packages/frontend/src/x.ts"],
                  "c" * 40: ["packages/sims/src/buffs.ts"], "d" * 40: ["packages/sims/src/tank/pld/pld_sheet_sim.ts"],
                  "e" * 40: ["packages/core/src/solving/gearset_generation.ts"], "f" * 40: ["packages/xivmath/src/geartypes.ts"],
                  "9" * 40: ["packages/frontend/src/only.ts", "packages/sims/package.json"]}
        current = {"sha": "a" * 40}
        fetch_text = self.deployed(current, builds)
        state = {}
        self.assertIsNone(us.xivgear_sims_check(state, fetch_text, "2026-10-27"))
        self.assertEqual("a" * 40, state["Gear plan"]["sims_sha"])
        self.assertIsNone(us.xivgear_sims_check(state, fetch_text, "2026-10-27"))
        current["sha"] = "b" * 40
        expected = "xivgear.app deployed a build on 2026-10-27 (commit bbbbbbb) that touched its DNC, VPR sim; re-run it for DNC, VPR"
        self.assertEqual(expected, us.xivgear_sims_check(state, fetch_text, "2026-10-27"))
        self.assertEqual([("Gear plan", expected)], self.calls)
        current["sha"] = "c" * 40
        self.assertIn("that touched sim code shared by every job; re-run it for DNC, VPR", us.xivgear_sims_check(state, fetch_text, "2026-10-27"))
        self.assertIsNone(us.sim_jobs(["packages/sims/package.json"]))
        self.assertEqual({"BLU", "PLD"}, us.sim_jobs(["packages/sims/src/tank/pld/pld_sheet_sim.ts", "packages/sims/src/blu/blu_winged120.ts"]))
        current["sha"] = "d" * 40
        self.assertIsNone(us.xivgear_sims_check(state, fetch_text, "2026-10-27"))   # a job without a sheet: the baseline moves, no note
        self.assertEqual("d" * 40, state["Gear plan"]["sims_sha"])
        current["sha"] = "e" * 40
        self.assertIn("that touched its meld-solver code", us.xivgear_sims_check(state, fetch_text, "2026-10-27"))
        current["sha"] = "f" * 40
        self.assertIn("that touched its stat-formula code", us.xivgear_sims_check(state, fetch_text, "2026-10-27"))
        current["sha"] = "9" * 40
        self.assertIsNone(us.xivgear_sims_check(state, fetch_text, "2026-10-27"))   # a build that left the sims alone
        self.assertEqual("9" * 40, state["Gear plan"]["sims_sha"])

    def test_a_rollback_counts_what_it_undid_and_a_broken_version_file_changes_nothing(self):
        builds = {"b" * 40: ["packages/sims/src/melee/vpr/vpr_sheet_sim.ts"]}
        state = {"Gear plan": {"sims_sha": "b" * 40}}
        note = us.xivgear_sims_check(state, self.deployed({"sha": "a" * 40}, builds), "2026-10-27")
        self.assertEqual("xivgear.app deployed a build on 2026-10-27 (commit aaaaaaa) that touched its VPR sim; re-run it for VPR", note)
        self.assertEqual("a" * 40, state["Gear plan"]["sims_sha"])
        self.assertIsNone(us.xivgear_sims_check(state, lambda url: "<html>503</html>", "2026-10-27"))
        self.assertEqual("a" * 40, state["Gear plan"]["sims_sha"])

    def test_an_updated_plan_takes_the_deployed_commit_as_the_baseline(self):
        state = {"Gear plan": {"sims_sha": "a" * 40, "note": "old"}}

        def fetch_text(url):
            if url == us.XIVGEAR_DEPLOYED:
                return "b" * 40 + "\nSome commit message (#1)\n"
            return "<html></html>"
        us.gear_plan_updated(state, "key", "2026.10.16.0000.0000", lambda url: {"results": []}, fetch_text)
        self.assertEqual("b" * 40, state["Gear plan"]["sims_sha"])
        self.assertNotIn("note", state["Gear plan"])

    def test_the_floors_follow_the_top_item_level_so_a_new_expansion_needs_no_edit(self):
        state = {"Gear plan": {"api_key": "key-a", "items": {"Augmented Bygone Brass Ring of Aiming": [790, "Dexterity:402|", "BRD MCH DNC"]},
                               "floors": {"gear": 780, "food": 760, "potions": 760, "materia": 680}}}
        page = {"results": [
            {"fields": {"Name": "Augmented Bygone Brass Ring of Aiming", "LevelItem": 790, "EquipSlotCategory": 12, "BaseParam": [{"fields": {"Name": "Dexterity"}}],
                        "BaseParamValue": [402], "BaseParamSpecial": [], "BaseParamValueSpecial": [], "ClassJobCategory": {"fields": {"Name": "BRD MCH DNC"}}}},
            {"fields": {"Name": "Eighth Umbral Ring of Aiming", "LevelItem": 850, "EquipSlotCategory": 12, "ClassJobCategory": {"fields": {"Name": "BRD MCH DNC"}}}}]}
        urls = []

        def fetch(url):
            urls.append(url)
            return {"results": []} if "ItemUICategory" in url else page
        note = us.gear_check(state, "2027.01.10.0000.0000", "key-b", fetch)
        self.assertIn("LevelItem%3E%3D780", urls[0])
        self.assertEqual(840, state["Gear plan"]["floors"]["gear"])
        self.assertEqual(["Eighth Umbral Ring of Aiming"], list(state["Gear plan"]["items"]))
        self.assertTrue(note.startswith("the game data for 2027.01.10.0000.0000 added 1 (highest item level 850, e.g. Eighth Umbral Ring of Aiming)"), note)
        self.assertIn("gear at item level 840 or above", note)


class GameDetection(unittest.TestCase):
    # the 2026-09-08 portwatch fix (a game XIV on Mac starts itself runs by its Unix path) was missing
    # here, so on 2026-11-10 the lists were regenerated beside a running game
    WIN = 'Z:\\\\Users\\\\x\\\\Library\\\\Application Support\\\\XIV on Mac\\\\ffxiv\\\\game\\\\ffxiv_dx11.exe //**sqex0003token'
    UNIX = '/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe //**sqex0003token'
    HANDLER = 'Z:\\\\Users\\\\x\\\\Library\\\\Application Support\\\\XIV on Mac\\\\dalamud\\\\Hooks\\\\15.0.4.0\\\\DalamudCrashHandler.exe --process-handle=404 --log-directory=Z:\\\\x\\\\logs ffxiv_dx11.exe'
    SHELL = '/bin/zsh -c echo Z:\\\\x\\\\game\\\\ffxiv_dx11.exe //token'

    def test_both_launch_shapes_are_the_game(self):
        self.assertTrue(us.game_in_listing(self.WIN))
        self.assertTrue(us.game_in_listing(self.UNIX))

    def test_the_crash_handler_and_a_shell_naming_the_exe_are_not(self):
        self.assertFalse(us.game_in_listing(self.HANDLER + "\n" + self.SHELL))


if __name__ == "__main__":
    unittest.main(verbosity=1)
