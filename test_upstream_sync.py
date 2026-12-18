#!/usr/bin/env python3
"""Tests for the upstream sync decisions. Run: python3 -m unittest test_upstream_sync"""
import json
import contextlib, datetime, errno, fcntl, hashlib, importlib.util, io, os, subprocess, tempfile, time, unittest
from unittest import mock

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


@contextlib.contextmanager
def patched(**replacements):
    """Module names swapped for the length of a test."""
    saved = {name: getattr(us, name) for name in replacements}
    try:
        for name, value in replacements.items():
            setattr(us, name, value)
        yield
    finally:
        for name, value in saved.items():
            setattr(us, name, value)


class Queue(unittest.TestCase):
    def test_the_queue_is_beside_the_watchers_files_and_outside_the_system_temp_folder(self):
        self.assertEqual(us.WATCH_DIR, os.path.dirname(us.PENDING))
        for temp in {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}:
            for spelled in (us.PENDING, os.path.realpath(us.PENDING)):
                self.assertNotEqual(temp, os.path.commonpath([temp, spelled]))

    def test_a_download_goes_to_the_queue_unless_told_otherwise(self):
        with tempfile.TemporaryDirectory() as root, patched(PENDING=root):
            self.assertEqual(os.path.join(root, "P"), os.path.dirname(us.queue_folder("P")))

    def test_each_download_gets_a_folder_of_its_own_under_the_plugins_name(self):
        with tempfile.TemporaryDirectory() as root:
            first, second = us.queue_folder("P", root), us.queue_folder("P", root)
            self.assertNotEqual(first, second)
            self.assertEqual(os.path.join(root, "P"), os.path.dirname(first))
            self.assertTrue(os.path.isdir(first) and os.path.isdir(second))


class Sweep(unittest.TestCase):
    now = 1_800_000_000

    def test_only_a_folder_no_waiting_build_names_and_long_unchanged_is_stale(self):
        old, young = self.now - us.QUEUE_REST - 1, self.now - us.QUEUE_REST + 1
        folders = [("/q/P/unnamed-old", old), ("/q/P/named-old", old), ("/q/P/unnamed-young", young)]
        self.assertEqual(["/q/P/unnamed-old"], us.stale_queue(folders, ["/q/P/named-old"], self.now))
        self.assertEqual([], us.stale_queue(folders, ["/q/P/named-old", "/q/P/../P/unnamed-old"], self.now))
        self.assertEqual([], us.stale_queue([], [], self.now))

    def test_a_sweep_removes_the_stale_folders_and_leaves_a_waiting_build_and_a_fresh_download(self):
        with tempfile.TemporaryDirectory() as root:
            stale, waiting, fresh = us.queue_folder("P", root), us.queue_folder("P", root), us.queue_folder("Q", root)
            for path in (stale, waiting):
                os.utime(path, (self.now - us.QUEUE_REST - 60,) * 2)
            os.utime(fresh, (self.now - 60,) * 2)
            state = {"P": {"pending_install": {"dest": waiting, "upstream": "u", "sha": "s"}}, "Q": {}, "books_refreshed": "2026-11-29"}
            self.assertEqual(([stale], []), us.sweep_queue(state, self.now, root))
            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.isdir(waiting) and os.path.isdir(fresh))
            self.assertEqual(([], []), us.sweep_queue(state, self.now, os.path.join(root, "no such folder")))

    def test_a_folder_that_could_not_be_removed_is_not_reported_as_removed(self):
        with tempfile.TemporaryDirectory() as root:
            stale = us.queue_folder("P", root)
            os.utime(stale, (self.now - us.QUEUE_REST - 60,) * 2)

            class Stuck:
                rmtree = staticmethod(lambda path, ignore_errors=False: None)
            with patched(shutil=Stuck):
                self.assertEqual(([], [stale]), us.sweep_queue({"P": {}}, self.now, root))

    def test_a_waiting_build_outside_the_queue_is_left_alone(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as elsewhere:
            os.utime(elsewhere, (self.now - us.QUEUE_REST - 60,) * 2)
            state = {"P": {"pending_install": {"dest": elsewhere, "upstream": "u", "sha": "s"}}}
            self.assertEqual(([], []), us.sweep_queue(state, self.now, root))
            self.assertTrue(os.path.isdir(elsewhere))

    def test_a_stray_file_in_the_queue_is_not_a_queued_download(self):
        with tempfile.TemporaryDirectory() as root:
            queued = us.queue_folder("P", root)
            for stray in (os.path.join(root, ".DS_Store"), os.path.join(root, "P", ".DS_Store")):
                open(stray, "w").close()
            self.assertEqual([queued], [path for path, _ in us.queued_folders(root)])


class BuildAndQueue(unittest.TestCase):
    plugin = {"name": "P", "manifest": "P.json", "fork": "someone/P", "branch": "patches"}

    @staticmethod
    def build(level=15, commit="c" * 40):
        def write(dest):
            with open(os.path.join(dest, "P.json"), "w") as f:
                json.dump({"DalamudApiLevel": level}, f)
            open(os.path.join(dest, "SHA256SUMS"), "w").close()
            if commit is not None:
                with open(os.path.join(dest, "COMMIT"), "w") as f:
                    f.write(commit + "\n")
        return write

    def queue(self, root, download, bad=(), st=None):
        """What a build left behind: (state, builds handed on for install, the error raised, the queue's folders)."""
        st, placed, error = {} if st is None else st, [], None
        with patched(PENDING=root, dispatch_and_wait=lambda plugin: ("success", 7),
                     download_artifact=lambda plugin, run_id, dest: download(dest),
                     verify_hashes=lambda sums, read: list(bad), local_api_level=lambda: 15, branch_head=lambda plugin: "b" * 40,
                     log=lambda line: None, notify=lambda *a: None, set_attention=lambda *a: None,
                     finish_install=lambda plugin, st, pending: placed.append(dict(pending))):
            try:
                us.build_and_queue(self.plugin, st, "u" * 40)
            except Exception as ex:
                error = ex
        return st, placed, error, [path for path, _ in us.queued_folders(root)]

    def test_a_checked_build_is_queued_in_the_queue_and_handed_on(self):
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, self.build())
            self.assertIsNone(error)
            dest = st["pending_install"]["dest"]
            self.assertEqual({"dest": dest, "upstream": "u" * 40, "sha": "c" * 40}, st["pending_install"])
            self.assertEqual(os.path.join(root, "P"), os.path.dirname(dest))
            self.assertEqual([dest], folders)
            self.assertEqual([st["pending_install"]], placed)

    def test_a_checked_build_after_runs_no_runner_took_ends_the_count_and_the_note(self):
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, self.build(), st={"no_runner": 6, "note": "no GitHub runner took it"})
            self.assertIsNone(error)
            self.assertEqual((None, None), (st.get("no_runner"), st.get("note")))

    def test_a_build_that_fails_its_hash_list_is_removed_and_noted(self):
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, self.build(), bad=["P.dll"])
            self.assertEqual((None, [], []), (error, placed, folders))
            self.assertNotIn("pending_install", st)
            self.assertEqual("u" * 40, st["failed_upstream"])
            self.assertIn("hash check", st["note"])

    def test_a_build_for_another_api_level_is_removed_and_noted(self):
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, self.build(level=14))
            self.assertEqual((None, [], []), (error, placed, folders))
            self.assertNotIn("pending_install", st)
            self.assertEqual(15, st["failed_api_level"])

    def test_a_download_that_fails_leaves_nothing_in_the_queue(self):
        def broken(dest):
            open(os.path.join(dest, "half.dll"), "w").close()
            raise RuntimeError("gh run download: connection reset")
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, broken)
            self.assertIsInstance(error, RuntimeError)
            self.assertEqual(({}, [], []), (st, placed, folders))

    def test_a_build_without_its_commit_file_leaves_nothing_in_the_queue(self):
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, self.build(commit=None))
            self.assertIsInstance(error, OSError)
            self.assertEqual(({}, [], []), (st, placed, folders))

    def test_a_manifest_that_cannot_be_read_names_no_level(self):
        with tempfile.TemporaryDirectory() as dest:
            for content in ("[]", '{"DalamudApiLevel": null}', "{}", "not json"):
                with open(os.path.join(dest, "P.json"), "w") as f:
                    f.write(content)
                self.assertIsNone(us.artifact_api_level(dest, "P.json"), content)

    def test_a_byte_order_mark_does_not_hide_the_level(self):
        with tempfile.TemporaryDirectory() as dest:
            with open(os.path.join(dest, "P.json"), "wb") as f:
                f.write(b"\xef\xbb\xbf" + json.dumps({"DalamudApiLevel": 15}).encode())
            self.assertEqual(15, us.artifact_api_level(dest, "P.json"))

    def test_a_build_whose_manifest_names_no_level_is_removed_and_noted(self):
        with tempfile.TemporaryDirectory() as root:
            st, placed, error, folders = self.queue(root, self.build(level=None))
            self.assertEqual((None, [], []), (error, placed, folders))
            self.assertNotIn("pending_install", st)
            self.assertEqual("u" * 40, st["failed_upstream"])
            self.assertIn("names no Dalamud API level", st["note"])


class NoRunner(unittest.TestCase):
    plugin = {"name": "P", "manifest": "P.json", "fork": "someone/P", "branch": "patches", "upstream": "up/P"}
    unclaimed = [{"runner_id": 0, "runner_name": "", "steps": [], "status": "completed", "conclusion": "cancelled"}]
    queued = [{"runner_id": 0, "runner_name": "", "steps": [], "status": "queued", "conclusion": None}]
    ran = [{"runner_id": 5, "runner_name": "GitHub Actions 5", "steps": [{"name": "Rebase onto upstream"}],
            "status": "completed", "conclusion": "failure"}]

    def build(self, st, jobs, result=("failure", 9), cancel_fails=False):
        """(what build_and_queue returned, notes shown, run ids whose jobs were read, run ids cancelled, log lines)."""
        notes, read, cancelled, lines = [], [], [], []

        def read_jobs(plugin, run_id):
            read.append(run_id)
            if isinstance(jobs, Exception):
                raise jobs
            return jobs

        def sh(args, **kw):
            if cancel_fails:
                raise RuntimeError("gh: offline")
            cancelled.append(args[3])
            return ""
        with patched(dispatch_and_wait=lambda plugin: result, run_jobs=read_jobs, sh=sh, branch_head=lambda plugin: "b" * 40,
                     log=lines.append, notify=lambda *a: None, set_attention=lambda source, note: notes.append(note)):
            returned = us.build_and_queue(self.plugin, st, "u" * 40)
        return returned, notes, read, cancelled, lines

    def test_a_by_hand_build_of_a_synced_head_that_no_runner_took_is_tried_again(self):
        st = {"synced_upstream": "u" * 40}
        self.assertFalse(us.needs_sync(st, "u" * 40, 15, "b" * 40))
        returned, notes = self.build(st, self.unclaimed)[:2]
        self.assertEqual((us.NO_RUNNER, []), (returned, notes))
        self.assertNotIn("failed_upstream", st)
        self.assertNotIn("note", st)
        self.assertEqual(1, st["no_runner"])
        self.assertTrue(us.needs_sync(st, "u" * 40, 15, "b" * 40))

    def test_an_api_retry_that_no_runner_took_is_tried_again_at_the_next_look(self):
        note = "an upstream build for Dalamud API 15 is waiting; this Mac runs API 14"
        state = {"P": {"failed_upstream": "u" * 40, "failed_branch": "b" * 40, "failed_api_level": 14, "note": note}}
        with patched(upstream_head=lambda plugin: "u" * 40, branch_head=lambda plugin: "b" * 40, local_api_level=lambda: 15,
                     dispatch_and_wait=lambda plugin: ("failure", 9), run_jobs=lambda plugin, run_id: self.unclaimed,
                     log=lambda line: None, notify=lambda *a: None, set_attention=lambda *a: None):
            self.assertEqual(us.NO_RUNNER, us.sync_one(self.plugin, state))
        st = state["P"]
        self.assertEqual(("u" * 40, "b" * 40, note), (st["failed_upstream"], st["failed_branch"], st["note"]))
        self.assertTrue(us.needs_sync(st, "u" * 40, 15, "b" * 40))

    def test_misses_in_a_row_keep_the_note_until_the_limit_and_a_run_that_ran_ends_the_count(self):
        st = {"note": "earlier"}
        for _ in range(us.NO_RUNNER_NOTE_AFTER - 1):
            self.assertEqual((us.NO_RUNNER, []), self.build(st, self.unclaimed)[:2])
            self.assertEqual("earlier", st["note"])
        self.assertEqual(1, len(self.build(st, self.unclaimed)[1]))
        self.assertIn("no GitHub runner", st["note"])
        self.assertIsNone(self.build(st, self.ran)[0])
        self.assertNotIn("no_runner", st)
        self.assertIn("needs a hand", st["note"])
        self.assertFalse(us.needs_sync(st, "u" * 40, 15, "b" * 40))

    def test_a_run_that_did_not_start_or_could_not_be_seen_is_a_miss(self):
        cases = {"cancelled": (self.unclaimed, ("failure", 9)), "still queued at the timeout": (self.queued, ("timeout", 9)),
                 "a dependent job skipped": (self.unclaimed + [{"runner_id": 0, "steps": [], "conclusion": "skipped"}], ("failure", 9)),
                 "jobs unreadable": (RuntimeError("gh: offline"), ("failure", 9))}
        for case, (jobs, result) in cases.items():
            st = {}
            returned, notes, read = self.build(st, jobs, result)[:3]
            self.assertEqual((us.NO_RUNNER, [9]), (returned, read), case)
            self.assertEqual((1, None), (st["no_runner"], st.get("failed_upstream")), case)

    def test_a_run_that_never_showed_is_a_miss_without_asking_for_its_jobs(self):
        st = {"no_runner": us.NO_RUNNER_NOTE_AFTER - 1}
        returned, notes, read, cancelled, lines = self.build(st, self.unclaimed, ("timeout", None))
        self.assertEqual((us.NO_RUNNER, [], []), (returned, read, cancelled))
        self.assertNotIn("None", st["note"])
        self.assertIn("never showed", st["note"])

    def test_a_run_still_queued_at_the_timeout_is_cancelled_and_one_that_ended_is_not(self):
        self.assertEqual(["9"], self.build({}, self.queued, ("timeout", 9))[3])
        self.assertEqual([], self.build({}, self.unclaimed, ("failure", 9))[3])
        st = {}
        returned, notes, read, cancelled, lines = self.build(st, self.queued, ("timeout", 9), cancel_fails=True)
        self.assertEqual((us.NO_RUNNER, 1), (returned, st["no_runner"]))
        self.assertTrue(any("could not be cancelled" in line for line in lines))

    def test_a_run_the_fork_has_to_fix_is_its_failure(self):
        cases = {"ran": self.ran, "one job ran": self.unclaimed + self.ran,
                 "steps without a runner id": [{"runner_id": 0, "steps": [{"name": "Set up job"}], "status": "completed", "conclusion": "cancelled"}],
                 "a runner without steps": [{"runner_id": 5, "steps": [], "status": "completed", "conclusion": "cancelled"}],
                 "no jobs": [], "only skipped": [{"runner_id": 0, "steps": [], "conclusion": "skipped"}],
                 "refused, not cancelled": [{"runner_id": 0, "steps": [], "status": "completed", "conclusion": "failure"}]}
        for case, jobs in cases.items():
            st = {"no_runner": 2}
            self.assertIsNone(self.build(st, jobs)[0], case)
            self.assertEqual("u" * 40, st["failed_upstream"], case)
            self.assertIn("needs a hand", st["note"], case)
            self.assertNotIn("no_runner", st, case)

    def test_a_failure_mended_by_a_push_is_withdrawn_when_no_runner_takes_the_new_build(self):
        hand = "upstream sync needs a hand (workflow run 7 failure)"
        st = {"failed_upstream": "u" * 40, "failed_branch": "a" * 40, "note": hand}
        returned, notes = self.build(st, self.unclaimed)[:2]
        self.assertEqual((us.NO_RUNNER, [None]), (returned, notes))
        self.assertEqual((1, None, None, None), (st["no_runner"], st.get("note"), st.get("failed_branch"), st.get("failed_upstream")))
        self.assertTrue(us.needs_sync(st, "u" * 40, 15, "b" * 40))
        # the branch as it failed: the note still asks for what is owed
        st = {"failed_upstream": "u" * 40, "failed_branch": "b" * 40, "note": hand}
        returned, notes = self.build(st, self.unclaimed)[:2]
        self.assertEqual((us.NO_RUNNER, [], hand, "b" * 40), (returned, notes, st["note"], st["failed_branch"]))
        # a build that waits for this Mac's Dalamud is not a matter of the branch
        api = "an upstream build for Dalamud API 15 is waiting; this Mac runs API 14"
        st = {"failed_upstream": "u" * 40, "failed_branch": "a" * 40, "failed_api_level": 14, "note": api}
        returned, notes = self.build(st, self.unclaimed)[:2]
        self.assertEqual((us.NO_RUNNER, [], api), (returned, notes, st["note"]))

    def test_a_download_that_fails_after_misses_keeps_them_and_the_retry(self):
        st = {"failed_upstream": "u" * 40, "failed_branch": "b" * 40, "no_runner": 6, "note": "no GitHub runner took it"}

        def broken(plugin, run_id, dest):
            raise RuntimeError("download cut short")
        with tempfile.TemporaryDirectory() as root, \
                patched(PENDING=root, dispatch_and_wait=lambda plugin: ("success", 7), download_artifact=broken,
                        log=lambda line: None, notify=lambda *a: None, set_attention=lambda *a: None):
            with self.assertRaises(RuntimeError):
                us.build_and_queue(self.plugin, st, "u" * 40)
        self.assertEqual(6, st["no_runner"])
        self.assertTrue(us.needs_sync(st, "u" * 40, 15, "b" * 40))

    def test_after_one_fork_missed_the_others_wait_and_the_one_missing_most_goes_last(self):
        plugins = [dict(self.plugin, name=n) for n in ("A", "B", "C", "D")]
        state = {"A": {"no_runner": 4}, "C": {"pending_install": {"dest": "d"}}}
        built, placed, lines = [], [], []

        def build_and_queue(plugin, st, head):
            built.append(plugin["name"])
            return us.NO_RUNNER
        with patched(PLUGINS=plugins, build_and_queue=build_and_queue, save_state=lambda state: None,
                     finish_install=lambda plugin, st, pending: placed.append(plugin["name"]),
                     upstream_head=lambda plugin: "u" * 40, branch_head=lambda plugin: "b" * 40, local_api_level=lambda: 15,
                     log=lines.append):
            us.sync_forks(state)
        self.assertEqual((["B"], ["C"]), (built, placed))
        left = [name for name in "ABCD" if any(line.startswith(f"{name}: left for the next look") for line in lines)]
        self.assertEqual(["A", "D"], left)

    def test_a_hold_restarts_the_count_but_keeps_the_retry(self):
        for hold in (lambda st: us.start_hold(st, datetime.datetime(2026, 12, 7), "v"), us.end_hold):
            st = {"no_runner": 7, "hold": {"until": "x"}}
            hold(st)
            self.assertEqual(1, st["no_runner"])
            st = {"hold": {"until": "x"}}
            hold(st)
            self.assertNotIn("no_runner", st)


class FinishInstall(unittest.TestCase):
    plugin = {"name": "P", "manifest": "P.json", "install_dir": "/nonexistent/install"}

    def finish(self, dest, running, while_running=False, clone=lambda plugin, sha: "clone synced"):
        open(os.path.join(dest, "P.json"), "w").close()
        st = {"pending_install": {"dest": dest, "upstream": "u" * 40, "sha": "s" * 40}, "installed_sha": "old"}
        installed, logged = [], []
        with patched(game_running=lambda: running, game_version=lambda: "2026.11.25.0000.0000", game_listing=lambda: "",
                     version_written=lambda: 0.0, install=lambda plugin, dest: installed.append(dest), sync_clone=clone,
                     log=logged.append, notify=lambda *a: None, set_attention=lambda *a: None):
            us.finish_install(self.plugin, st, st["pending_install"], while_running=while_running)
        return st, installed, logged

    def test_a_build_is_placed_and_recorded_while_the_game_is_closed(self):
        with tempfile.TemporaryDirectory() as dest:
            st, installed, logged = self.finish(dest, running=False)
            self.assertEqual([dest], installed)
            self.assertEqual(("s" * 40, "u" * 40), (st["installed_sha"], st["synced_upstream"]))
            self.assertNotIn("pending_install", st)
            self.assertIn("loads at the next launch; clone synced", logged[0])

    def test_a_placed_build_is_recorded_even_when_the_clone_cannot_be_synced(self):
        def offline(plugin, sha):
            raise RuntimeError("git fetch fork patches: no answer within 600 s")
        with tempfile.TemporaryDirectory() as dest:
            st, installed, logged = self.finish(dest, running=False, clone=offline)
            self.assertEqual([dest], installed)
            self.assertEqual("s" * 40, st["installed_sha"])
            self.assertNotIn("pending_install", st)
            self.assertIn("clone not synced: RuntimeError: git fetch fork patches: no answer", logged[0])

    def test_a_removal_cut_short_leaves_nothing_that_passes_for_a_waiting_build(self):
        with tempfile.TemporaryDirectory() as root:
            dest = os.path.join(root, "build")
            os.mkdir(dest)
            for name in ("P.json", "P.dll"):
                open(os.path.join(dest, name), "w").close()

            class Cut:
                rmtree = staticmethod(lambda path, ignore_errors=False: None)
            with patched(shutil=Cut):
                us.remove_placed(dest, "P.json")
            self.assertEqual(["P.dll"], os.listdir(dest))
            self.assertFalse(us.waiting_build_present(dest, "P.json"))

    def test_a_placed_builds_folder_is_gone_so_an_older_copy_of_the_state_cannot_place_it_again(self):
        with tempfile.TemporaryDirectory() as root:
            dest = os.path.join(root, "build")
            os.mkdir(dest)
            st, installed, logged = self.finish(dest, running=False)
            self.assertEqual([dest], installed)
            self.assertFalse(os.path.exists(dest))
            stale = {"pending_install": {"dest": dest, "upstream": "u" * 40, "sha": "s" * 40}, "installed_sha": "old"}
            again, logged = [], []
            with patched(game_running=lambda: False, install=lambda plugin, dest: again.append(dest), log=logged.append):
                us.finish_install(self.plugin, stale, stale["pending_install"])
            self.assertEqual([], again)
            self.assertNotIn("pending_install", stale)
            self.assertIn("is gone from", logged[0])

    def test_a_build_waits_while_the_game_runs_unless_it_is_placed_by_hand(self):
        with tempfile.TemporaryDirectory() as dest:
            st, installed, logged = self.finish(dest, running=True)
            self.assertEqual([], installed)
            self.assertEqual("old", st["installed_sha"])
            self.assertIn("pending_install", st)
            self.assertIn("waiting for the game to close", logged[0])
            self.assertTrue(os.path.isfile(os.path.join(dest, "P.json")))
            st, installed, logged = self.finish(dest, running=True, while_running=True)
            self.assertEqual([dest], installed)
            self.assertIn("while the game runs", logged[0])


class RefusedBuild(unittest.TestCase):
    game = "2026.11.25.0000.0000"
    WINDOW = 'Z:\\Users\\x\\Library\\Application Support\\XIV on Mac\\ffxiv\\game\\ffxiv_dx11.exe //**sqex0003token'
    NATIVE = '/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe //**sqex0003token'
    SHELL = '/bin/zsh -c echo Z:\\x\\game\\ffxiv_dx11.exe //token'

    def manifest(self, folder, applicable, raw=None):
        path = os.path.join(folder, "P.json")
        with open(path, "wb") as f:
            f.write(raw if raw is not None else json.dumps({"ApplicableVersion": applicable, "DalamudApiLevel": 15}).encode())
        return path

    def test_a_game_version_compares_by_its_numbers(self):
        self.assertEqual((2026, 11, 25, 0, 0), us.version_key("2026.11.25.0000.0000"))
        self.assertLess(us.version_key("2026.11.03.0000.0000"), us.version_key("2026.11.25.0000.0000"))
        self.assertLess(us.version_key("2026.9.30.0000.0000"), us.version_key("2026.10.01.0000.0000"))
        for text in ("any", "ANY", "", None, "2026.11.25", "2026.11.25.0000", "2026.11.25.0000.x", "2026.11.25.0000.0000.1",
                     "2026.11.25.0000. 0", "2026.11.25.0000.\u00b2", "2026.11.25.0000.\u0663"):
            self.assertIsNone(us.version_key(text), text)

    def test_only_a_build_for_an_older_game_version_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(us.refused_by_game(self.manifest(folder, "2026.11.03.0000.0000"), self.game))
            self.assertFalse(us.refused_by_game(self.manifest(folder, "2026.11.25.0000.0000"), self.game))
            self.assertFalse(us.refused_by_game(self.manifest(folder, "2026.12.09.0000.0000"), self.game))
            for other in ("any", "ANY", None, 7, "2026.11.03"):
                self.assertFalse(us.refused_by_game(self.manifest(folder, other), self.game), other)
            self.assertFalse(us.refused_by_game(self.manifest(folder, None, raw=b'{"DalamudApiLevel": 15}'), self.game))

    def test_what_cannot_be_read_is_not_taken_for_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertFalse(us.refused_by_game(os.path.join(folder, "missing.json"), self.game))
            self.assertFalse(us.refused_by_game(self.manifest(folder, None, raw=b"not json"), self.game))
            self.assertFalse(us.refused_by_game(self.manifest(folder, None, raw=b"[]"), self.game))
            older = self.manifest(folder, "2026.11.03.0000.0000")
            for game in (None, "", "unknown"):
                self.assertFalse(us.refused_by_game(older, game), game)

    def test_a_byte_order_mark_does_not_hide_the_version(self):
        with tempfile.TemporaryDirectory() as folder:
            raw = b"\xef\xbb\xbf" + json.dumps({"ApplicableVersion": "2026.11.03.0000.0000"}).encode()
            self.assertTrue(us.refused_by_game(self.manifest(folder, None, raw=raw), self.game))

    def test_the_elapsed_time_of_a_process_is_read_in_every_shape(self):
        self.assertEqual(5, us.elapsed_seconds("00:05"))
        self.assertEqual(1522, us.elapsed_seconds("25:22"))
        self.assertEqual(8722, us.elapsed_seconds("02:25:22"))
        self.assertEqual(93784, us.elapsed_seconds("1-02:03:04"))

    def test_only_game_windows_are_aged(self):
        listing = "\n".join(["   02:25:22 " + self.WINDOW, "      25:22 " + self.NATIVE, "      00:01 " + self.SHELL,
                             " 3-00:00:00 /usr/sbin/cfprefsd agent", ""])
        self.assertEqual([8722, 1522], us.game_ages(listing))
        self.assertEqual([], us.game_ages(""))

    def test_a_window_from_before_the_version_file_was_written_counts_against(self):
        self.assertTrue(us.all_started_since([8722, 8720], 54000))
        self.assertFalse(us.all_started_since([8722, 60000], 54000))
        self.assertFalse(us.all_started_since([54000], 54000))
        self.assertFalse(us.all_started_since([53999], 54000))
        self.assertTrue(us.all_started_since([53997], 54000))
        self.assertFalse(us.all_started_since([], 54000))

    def placed(self, installed="2026.11.03.0000.0000", waiting=None, ages=("02:25:22", "02:25:20"), since_patch=54000, by_hand=False,
               hold=False, through=None):
        """(what was installed, the log, the state) for a waiting build while the game runs."""
        with tempfile.TemporaryDirectory() as root:
            install_dir, dest = os.path.join(root, "install"), os.path.join(root, "build")
            os.mkdir(install_dir), os.mkdir(dest)
            self.manifest(install_dir, installed)
            self.manifest(dest, waiting or self.game)
            plugin = {"name": "P", "manifest": "P.json", "install_dir": install_dir, "upstream": "someone/P"}
            st = {"pending_install": {"dest": dest, "upstream": "u" * 40, "sha": "s" * 40}, "installed_sha": "old"}
            if hold:
                st["hold"] = {"until": "2999-01-01T00:00:00", "game_version": self.game, "reason": None, "note": None}
            done, logged = [], []
            now = time.time()
            with patched(game_running=lambda: True, game_version=lambda: self.game,
                         game_listing=lambda: "\n".join(f"   {age} {self.WINDOW}" for age in ages),
                         version_written=lambda: now - since_patch, install=lambda plugin, dest: done.append(dest),
                         sync_clone=lambda plugin, sha: "clone synced", log=logged.append, notify=lambda *a: None,
                         set_attention=lambda *a: None):
                if by_hand:
                    us.finish_install(plugin, st, st["pending_install"], while_running=True)
                elif through == "sync":
                    us.sync_one(plugin, {"P": st})
                else:
                    us.place_waiting(plugin, {"P": st})
            return [os.path.basename(path) for path in done], logged, st

    def test_a_waiting_build_goes_in_at_once_while_the_game_refuses_the_installed_one(self):
        for through in (None, "sync"):
            installed, logged, st = self.placed(through=through)
            self.assertEqual(["build"], installed, through)
            self.assertEqual("s" * 40, st["installed_sha"])
            self.assertNotIn("pending_install", st)
            self.assertIn("in place of a build this game version refuses; /helper overlays fix loads it", logged[0])

    def test_it_waits_while_the_game_can_have_the_installed_build_loaded(self):
        for applicable in ("2026.11.25.0000.0000", "any"):
            installed, logged, st = self.placed(installed=applicable)
            self.assertEqual(([], []), (installed, logged), applicable)
            self.assertIn("pending_install", st)
        installed, logged, st = self.placed(installed="2026.11.25.0000.0000", through="sync")
        self.assertEqual([], installed)
        self.assertIn("waiting for the game to close", logged[0])

    def test_it_waits_while_a_window_from_before_the_patch_is_open(self):
        installed, logged, st = self.placed(ages=("02:25:22", "16:00:00"))
        self.assertEqual(([], []), (installed, logged))
        self.assertIn("pending_install", st)
        installed, logged, st = self.placed(ages=("02:25:22", "16:00:00"), through="sync")
        self.assertEqual([], installed)
        self.assertIn("waiting for the game to close", logged[0])
        self.assertIn("pending_install", st)

    def test_it_waits_when_the_waiting_build_would_be_refused_too(self):
        installed, logged, st = self.placed(waiting="2026.11.03.0000.0000")
        self.assertEqual(([], []), (installed, logged))

    def test_it_waits_when_the_windows_cannot_be_told(self):
        installed, logged, st = self.placed(ages=())
        self.assertEqual(([], []), (installed, logged))
        installed, logged, st = self.placed(ages=("soon",))
        self.assertEqual(([], []), (installed, logged))

    def test_a_hold_keeps_a_refused_build_in_place(self):
        installed, logged, st = self.placed(hold=True)
        self.assertEqual(([], []), (installed, logged))
        self.assertIn("pending_install", st)

    def test_a_build_placed_by_hand_says_how_to_load_it_in_the_windows_that_are_open(self):
        installed, logged, st = self.placed(by_hand=True)
        self.assertEqual(["build"], installed)
        self.assertIn("/helper overlays fix loads it", logged[0])
        for old_window_or_loadable in ({"ages": ("16:00:00",)}, {"installed": "any"}):
            installed, logged, st = self.placed(by_hand=True, **old_window_or_loadable)
            self.assertEqual(["build"], installed)
            self.assertIn("it loads when the plugin is switched off and on", logged[0])

    def test_with_the_game_closed_it_is_placed_as_before_and_no_window_is_looked_for(self):
        with tempfile.TemporaryDirectory() as root:
            dest = os.path.join(root, "build")
            os.mkdir(dest)
            self.manifest(dest, self.game)
            self.manifest(root, "2026.11.03.0000.0000")
            plugin = {"name": "P", "manifest": "P.json", "install_dir": root}
            st = {"pending_install": {"dest": dest, "upstream": "u" * 40, "sha": "s" * 40}}
            asked, done, logged = [], [], []

            def listing():
                asked.append("listing")
                return ""
            with patched(game_running=lambda: False, game_version=lambda: self.game, game_listing=listing, version_written=lambda: 0.0,
                         install=lambda plugin, dest: done.append(os.path.basename(dest)), sync_clone=lambda plugin, sha: "clone synced",
                         log=logged.append, notify=lambda *a: None, set_attention=lambda *a: None):
                us.finish_install(plugin, st, st["pending_install"])
            self.assertEqual(["build"], done)
            self.assertIn("loads at the next launch", logged[0])
            self.assertEqual([], asked)


class PlaceWaiting(unittest.TestCase):
    plugin = {"name": "P", "manifest": "P.json", "install_dir": "/nonexistent/install"}
    pending = {"dest": "/nonexistent/build", "upstream": "u" * 40, "sha": "s" * 40}

    def placed(self, state, running):
        calls = []
        with patched(finish_install=lambda plugin, st, pending: calls.append((plugin["name"], st, pending)),
                     game_running=lambda: running, game_version=lambda: "2026.11.25.0000.0000", game_listing=lambda: "",
                     version_written=lambda: 0.0):
            us.place_waiting(self.plugin, state)
        return calls

    def test_a_waiting_build_is_placed_while_the_game_is_closed(self):
        st = {"pending_install": self.pending}
        self.assertEqual([("P", st, self.pending)], self.placed({"P": st}, running=False))

    def test_nothing_is_placed_while_the_game_runs_or_a_hold_stands_or_nothing_waits(self):
        self.assertEqual([], self.placed({"P": {"pending_install": self.pending}}, running=True))
        self.assertEqual([], self.placed({"P": {"pending_install": self.pending, "hold": {"until": "2026-12-31T00:00:00"}}}, running=False))
        self.assertEqual([], self.placed({"P": {}}, running=False))
        self.assertEqual([], self.placed({}, running=False))

    def test_one_build_that_fails_leaves_the_others_alone_and_each_is_saved(self):
        plugins = [{"name": name} for name in ("A", "B", "C")]
        state = {"A": {"pending_install": self.pending}, "B": {}, "C": {"pending_install": self.pending}}
        tried, saved, logged = [], [], []

        def place(plugin, state):
            tried.append(plugin["name"])
            if plugin["name"] == "A":
                raise RuntimeError("disk full")
        with patched(place_waiting=place, save_state=lambda state: saved.append(1), log=logged.append):
            us.place_all_waiting(state, plugins)
        self.assertEqual(["A", "C"], tried)
        self.assertEqual(2, len(saved))
        self.assertEqual(["A: placing the waiting build: RuntimeError: disk full"], logged)


class OpenRun(unittest.TestCase):
    def opened(self, state, sweep=lambda state: (["/q/P/old"], ["/q/P/stuck"])):
        steps, logged = [], []

        def swept(state):
            steps.append("sweep")
            return sweep(state)
        with patched(place_all_waiting=lambda state: steps.append("place"), sweep_queue=swept, log=logged.append, PENDING="/q"):
            us.open_run(state)
        return steps, logged

    def test_waiting_builds_are_placed_before_the_queue_is_swept(self):
        steps, logged = self.opened({"P": {}})
        self.assertEqual(["place", "sweep"], steps)
        self.assertEqual(["queue: removed P/old, which no waiting build names",
                          "queue: P/stuck is named by no waiting build and could not be removed"], logged)

    def test_the_run_opens_with_it_before_any_chore(self):
        class Stop(BaseException):
            """Ends the run at its first save, before anything real is touched, whatever order the code has."""

        def stop(state):
            raise Stop()
        steps = []
        with tempfile.TemporaryDirectory() as folder, \
                patched(STATE=os.path.join(folder, "state.json"), load_state=lambda: {}, reassert_notes=lambda state: [], save_state=stop,
                        open_run=lambda state: steps.append("open"), snapshot_logs=lambda state: steps.append("snapshot") or [],
                        prune_captures=lambda: steps.append("prune") or [], log=lambda line: None):
            with self.assertRaises(Stop):
                us.main()
        self.assertEqual(["open", "snapshot", "prune"], steps)

    def test_a_sweep_that_fails_is_logged_and_the_run_goes_on(self):
        def broken(state):
            raise OSError("permission denied")
        steps, logged = self.opened({"P": {}}, sweep=broken)
        self.assertEqual(["queue sweep: OSError: permission denied"], logged)


class Lock(unittest.TestCase):
    def test_a_lock_that_cannot_be_had_for_another_reason_is_an_error_not_another_run(self):
        real = fcntl.flock

        def refuse(code):
            def flock(held, how):
                raise OSError(code, os.strerror(code))
            return flock
        with tempfile.TemporaryDirectory() as folder:
            try:
                fcntl.flock = refuse(errno.EWOULDBLOCK)
                self.assertIsNone(us.take_lock(os.path.join(folder, "lock")))
                fcntl.flock = refuse(errno.ENOLCK)
                with self.assertRaises(OSError):
                    us.take_lock(os.path.join(folder, "lock"))
            finally:
                fcntl.flock = real

    def test_a_second_run_gets_no_lock_until_the_first_has_ended(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "lock")
            first = us.take_lock(path)
            self.assertIsNotNone(first)
            self.assertIsNone(us.take_lock(path))
            first.close()
            again = us.take_lock(path)
            self.assertIsNotNone(again)
            again.close()


class Dispatch(unittest.TestCase):
    plugin = {"fork": "someone/P", "branch": "patches"}

    class Clock:
        sleep = staticmethod(lambda seconds: None)
        time = staticmethod(time.time)

    def dispatch(self, listings):
        calls = []

        def sh(args, **kw):
            calls.append(args[1:3])
            return json.dumps(listings.pop(0)) if args[1:3] == ["run", "list"] else ""
        with patched(sh=sh, time=self.Clock):
            return us.dispatch_and_wait(self.plugin), calls

    def test_the_run_before_this_one_is_not_taken_for_it(self):
        done = {"databaseId": 7, "status": "completed", "conclusion": "success"}
        result, calls = self.dispatch([[done], [done], [{"databaseId": 8, "status": "in_progress", "conclusion": ""}],
                                       [{"databaseId": 8, "status": "completed", "conclusion": "failure"}]])
        self.assertEqual(("failure", 8), result)
        self.assertEqual([["run", "list"], ["workflow", "run"]], calls[:2])

    def test_a_first_run_ever_is_taken(self):
        result, _ = self.dispatch([[], [{"databaseId": 1, "status": "completed", "conclusion": "success"}]])
        self.assertEqual(("success", 1), result)

    def test_a_run_that_never_shows_up_ends_as_a_timeout_without_a_run(self):
        done = {"databaseId": 7, "status": "completed", "conclusion": "success"}
        with patched(RUN_TIMEOUT=0):
            result, calls = self.dispatch([[done]])
        self.assertEqual(("timeout", None), result)

    def test_nothing_is_dispatched_when_the_runs_cannot_be_listed(self):
        calls = []

        def sh(args, **kw):
            calls.append(args[1:3])
            raise RuntimeError("gh run list: error connecting to api.github.com")
        with patched(sh=sh, time=self.Clock), self.assertRaises(RuntimeError):
            us.dispatch_and_wait(self.plugin)
        self.assertEqual([["run", "list"]], calls)


class Shell(unittest.TestCase):
    def test_a_command_answers_with_its_output_and_a_failure_with_its_error(self):
        self.assertEqual("x", us.sh(["echo", "x"]))
        self.assertEqual("", us.sh(["false"], check=False))
        with self.assertRaises(RuntimeError) as raised:
            us.sh(["sh", "-c", "echo broken >&2; exit 3"])
        self.assertIn("broken", str(raised.exception))

    def test_a_command_that_never_answers_is_given_up(self):
        started = time.time()
        with self.assertRaises(RuntimeError) as raised:
            us.sh(["sleep", "30"], timeout=0.2)
        self.assertIn("no answer within 0.2 s", str(raised.exception))
        self.assertLess(time.time() - started, 5)

    def test_a_command_that_will_not_end_when_asked_is_killed(self):
        started = time.time()
        with patched(SH_GRACE=0.3), self.assertRaises(RuntimeError):
            us.sh(["sh", "-c", "trap '' TERM; sleep 4 & wait"], timeout=0.2)
        self.assertLess(time.time() - started, 2)


class Limits(unittest.TestCase):
    def calls(self, run):
        made = []

        def sh(args, **kw):
            made.append((args, kw))
            return "[]" if args[:2] == ["gh", "api"] else ""
        with patched(sh=sh):
            try:
                run()
            except RuntimeError:
                pass
        return made

    def test_the_clone_fetch_has_its_own_limit(self):
        plugin = {"clone": "/nonexistent/clone", "branch": "patches"}
        args, kw = self.calls(lambda: us.sync_clone(plugin, "s" * 40))[0]
        self.assertEqual(["git", "fetch", "fork", "patches"], args)
        self.assertEqual({"cwd": "/nonexistent/clone", "timeout": us.FETCH_TIMEOUT}, kw)

    def test_a_download_gets_the_long_limit(self):
        plugin = {"name": "P", "fork": "someone/P"}
        with patched(json=type("J", (), {"loads": staticmethod(lambda text: [{"name": "P-abc"}])})):
            made = self.calls(lambda: us.download_artifact(plugin, 7, "/q/P/x"))
        self.assertEqual(["gh", "run", "download", "7", "-R", "someone/P", "-n", "P-abc", "-D", "/q/P/x"], made[-1][0])
        self.assertEqual({"timeout": us.DOWNLOAD_TIMEOUT}, made[-1][1])
        self.assertGreater(us.DOWNLOAD_TIMEOUT, us.SH_TIMEOUT)


class Notification(unittest.TestCase):
    def test_the_notification_is_sent_with_its_text_quoted(self):
        sent = []

        class Runner:
            run = staticmethod(lambda args, **kw: sent.append(args))
        with patched(subprocess=Runner):
            us.notify('P: "sync"', 'fatal: "x"')
        self.assertEqual([["osascript", "-e", 'display notification "fatal: \\"x\\"" with title "P: \\"sync\\""']], sent)

    def test_a_quote_or_a_backslash_in_the_text_stays_inside_the_string(self):
        self.assertEqual('"plain"', us.quoted("plain"))
        self.assertEqual('"fatal: unable to access \\"https://x\\""', us.quoted('fatal: unable to access "https://x"'))
        self.assertEqual('"a\\\\b"', us.quoted("a\\b"))


class Holds2(unittest.TestCase):
    def test_a_hold_that_has_ended_is_lifted_and_its_waiting_build_placed(self):
        pending = {"dest": "/q/P/x", "upstream": "u" * 40, "sha": "s" * 40}
        state = {"P": {"pending_install": pending, "hold": {"until": "2026-11-01T00:00:00", "game_version": "g", "reason": None, "note": None}}}
        placed, logged = [], []
        with patched(game_version=lambda: "g", notify=lambda *a: None, log=logged.append,
                     finish_install=lambda plugin, st, pending: placed.append(pending)):
            us.sync_one({"name": "P"}, state)
        self.assertEqual([pending], placed)
        self.assertNotIn("hold", state["P"])
        self.assertIn("hold over", logged[0])


class SaveState(unittest.TestCase):
    def test_a_save_leaves_the_whole_state_and_no_temp_file_behind(self):
        with tempfile.TemporaryDirectory() as folder, patched(STATE=os.path.join(folder, "state.json")):
            us.save_state({"P": {"installed_sha": "a"}})
            us.save_state({"P": {"installed_sha": "b"}})
            self.assertEqual({"P": {"installed_sha": "b"}}, us.load_state())
            self.assertEqual(["state.json"], os.listdir(folder))

    def test_a_save_that_fails_leaves_the_file_as_it_was_and_no_temp_file(self):
        with tempfile.TemporaryDirectory() as folder, patched(STATE=os.path.join(folder, "state.json")):
            us.save_state({"P": {"installed_sha": "a"}})
            with self.assertRaises(TypeError):
                us.save_state({"P": object()})
            self.assertEqual({"P": {"installed_sha": "a"}}, us.load_state())
            self.assertEqual(["state.json"], os.listdir(folder))

    def test_two_saves_do_not_share_a_temp_file(self):
        made = []
        real = tempfile.mkstemp

        class Temp:
            @staticmethod
            def mkstemp(**kw):
                handle, path = real(**kw)
                made.append(path)
                return handle, path
        with tempfile.TemporaryDirectory() as folder, patched(STATE=os.path.join(folder, "state.json"), tempfile=Temp):
            us.save_state({})
            us.save_state({})
        self.assertEqual(2, len(set(made)))
        self.assertTrue(all(os.path.dirname(path) == folder for path in made))


class SaveEntry(unittest.TestCase):
    def test_only_the_named_entry_is_written_over_what_the_file_holds_now(self):
        with tempfile.TemporaryDirectory() as folder, patched(STATE=os.path.join(folder, "state.json")):
            placed = {"installed_sha": "new", "synced_upstream": "u2"}
            us.save_state({"A": placed, "B": {"hold": None}, "Gear plan": {"items": 1}})
            copy = {"A": {"installed_sha": "old", "pending_install": {"dest": "/q/A/x"}}, "B": {"hold": {"until": "2026-12-31"}}}
            us.save_entry(copy, "B")
            self.assertEqual({"A": placed, "B": {"hold": {"until": "2026-12-31"}}, "Gear plan": {"items": 1}}, us.load_state())
            us.save_entry({}, "Gear plan")
            self.assertEqual({"A": placed, "B": {"hold": {"until": "2026-12-31"}}}, us.load_state())


class ByHand(unittest.TestCase):
    def test_a_command_by_hand_writes_back_only_its_own_plugin(self):
        held = {"hold": {"until": "2026-12-31T00:00:00"}}
        with tempfile.TemporaryDirectory() as folder, patched(STATE=os.path.join(folder, "state.json"), PLUGINS=[{"name": "P"}, {"name": "Q"}]):
            us.save_state({"P": held, "Q": {"pending_install": {"dest": "/q/Q/x"}}})

            def release(st):
                # a run saves meanwhile: it placed what waited for the other plugin
                us.save_state({"P": held, "Q": {"installed_sha": "new"}})
                st.pop("hold")
            with patched(end_hold=release, log=lambda line: None), contextlib.redirect_stdout(io.StringIO()):
                us.by_hand("--release", "P")
            self.assertEqual({"P": {}, "Q": {"installed_sha": "new"}}, us.load_state())

    def test_a_placement_by_hand_that_fails_is_still_saved(self):
        state, saved = {"P": {"pending_install": {"dest": "/q/P/x", "upstream": "u" * 40, "sha": "s" * 40}}}, []

        def finish(plugin, st, pending, while_running=False):
            st["installed_sha"] = "half"
            raise OSError("disk full")
        with patched(PLUGINS=[{"name": "P"}], load_state=lambda: state, save_state=lambda state: saved.append(json.dumps(state)),
                     finish_install=finish):
            with self.assertRaises(OSError):
                us.by_hand("--install-now", "P")
        self.assertEqual(["half"], [json.loads(text)["P"]["installed_sha"] for text in saved])

    def test_a_build_queued_before_a_later_step_failed_is_still_saved(self):
        state, saved = {}, []

        def build(plugin, st, head):
            st["pending_install"] = {"dest": "/q/P/x", "upstream": head, "sha": "s" * 40}
            raise RuntimeError("install: disk full")
        with patched(PLUGINS=[{"name": "P"}], load_state=lambda: state, save_state=lambda state: saved.append(json.dumps(state)),
                     build_and_queue=build, branch_head=lambda plugin: "b" * 40, upstream_head=lambda plugin: "u" * 40,
                     log=lambda line: None):
            with self.assertRaises(RuntimeError):
                us.by_hand("--build", "P")
        self.assertEqual(1, len(saved))
        self.assertEqual("/q/P/x", json.loads(saved[0])["P"]["pending_install"]["dest"])


class CommandLine(unittest.TestCase):
    def test_no_words_is_a_run_and_the_known_ones_keep_their_meaning(self):
        self.assertEqual("run", us.command([]))
        for word in ("--build", "--install-now", "--hold", "--release"):
            self.assertEqual("by hand", us.command([word, "IINACT"]))
        self.assertEqual("by hand", us.command(["--hold", "IINACT", "14", "a", "reason"]))
        self.assertEqual("baseline", us.command(["--gear-plan-updated"]))
        self.assertEqual("verdict", us.command(["--launcher-judged", "196", "important", "starts", "the", "game"]))
        for args in (["--help"], ["-h"], ["--build", "IINACT", "--help"], ["--hold", "IINACT", "-h"]):
            self.assertEqual("help", us.command(args), args)

    def test_words_it_does_not_know_are_not_understood(self):
        for args in (["--nonsense"], ["--build"], ["--install-now"], ["--hold"], ["--gear-plan-updated", "x"], ["IINACT"], [""],
                     ["--build", "IINACT", "extra"], ["--install-now", "IINACT", "extra"], ["--release", "IINACT", "extra"],
                     ["--launcher-judged"], ["--launcher-judged", "196", "important"], ["--launcher-judged", "196", "important", " "],
                     ["--launcher-judged", "5.7.2", "important", "why"], ["--launcher-judged", "196", "fine", "why"], ["--launcher-judged", "\u00b2", "important", "why"]):
            self.assertIsNone(us.command(args), args)

    def test_the_usage_names_every_option(self):
        for word in ("--build", "--install-now", "--hold", "--release", "--gear-plan-updated", "--launcher-judged"):
            self.assertIn(word, us.USAGE)

    def test_only_a_run_and_a_build_by_hand_share_the_lock(self):
        self.assertTrue(us.builds("run", []))
        self.assertTrue(us.builds("by hand", ["--build", "P"]))
        for args in (["--install-now", "P"], ["--hold", "P"], ["--release", "P"]):
            self.assertFalse(us.builds("by hand", args), args)
        self.assertFalse(us.builds("baseline", ["--gear-plan-updated"]))
        self.assertFalse(us.builds("verdict", ["--launcher-judged", "196", "important", "why"]))

    def started(self, args, lock="free"):
        """What a command line set going: (calls, printed, the exit it ended with)."""
        calls, printed, ended = [], io.StringIO(), None

        class Held:
            close = staticmethod(lambda: calls.append("unlock"))

        def take():
            calls.append("lock")
            if lock == "broken":
                raise OSError(errno.ENOLCK, "no locks available")
            return Held() if lock == "free" else None
        with patched(main=lambda: calls.append("run"), by_hand=lambda *a: calls.append(a), log=lambda line: calls.append(line),
                     take_lock=take, load_state=lambda: {us.GEAR_SOURCE: {}}, save_entry=lambda state, key: calls.append("saved " + key),
                     gear_plan_updated=lambda *a: calls.append("baseline"), xivapi_key=lambda: "k", game_version=lambda: "g"), \
                contextlib.redirect_stdout(printed):
            try:
                us.cli(args)
            except SystemExit as ex:
                ended = str(ex.code)
        return calls, printed.getvalue(), ended

    def test_help_prints_the_usage_and_starts_nothing(self):
        self.assertEqual(([], us.USAGE + "\n", None), self.started(["--help"]))

    def test_a_word_it_does_not_know_starts_nothing_and_ends_in_an_error(self):
        calls, printed, ended = self.started(["--nonsense"])
        self.assertEqual(([], ""), (calls, printed))
        self.assertTrue(ended.startswith("not understood: --nonsense\n"))

    def test_no_words_start_one_run_under_the_lock_which_is_let_go_after_it(self):
        self.assertEqual((["lock", "run", "unlock"], "", None), self.started([]))

    def test_a_run_leaves_the_work_to_one_that_holds_the_lock(self):
        self.assertEqual((["lock", "another run is under way; this one leaves the work to it"], "", None), self.started([], lock="held"))

    def test_a_build_by_hand_waits_its_turn_and_the_short_commands_do_not(self):
        calls, _, ended = self.started(["--build", "P"], lock="held")
        self.assertEqual(["lock"], calls)
        self.assertIn("a sync run is under way", ended)
        self.assertEqual((["lock", ("--build", "P", []), "unlock"], "", None), self.started(["--build", "P"]))
        for args in (["--install-now", "P"], ["--hold", "P", "3"], ["--release", "P"]):
            self.assertEqual(([(args[0], "P", args[2:])], "", None), self.started(args, lock="held"), args)
        calls, printed, ended = self.started(["--gear-plan-updated"], lock="held")
        self.assertEqual((["baseline", "saved " + us.GEAR_SOURCE], None), (calls, ended))

    def test_a_lock_that_cannot_be_taken_is_said_and_the_run_goes_ahead(self):
        calls, _, ended = self.started([], lock="broken")
        self.assertEqual("lock", calls[0])
        self.assertIn("the run lock could not be taken", calls[1])
        self.assertEqual(("run", None), (calls[2], ended))

    def test_the_lock_is_held_for_as_long_as_the_run_lasts(self):
        seen = []
        with tempfile.TemporaryDirectory() as folder, patched(LOCK=os.path.join(folder, "lock")):
            with patched(main=lambda: seen.append(us.take_lock())):
                us.cli([])
            after = us.take_lock()
            self.assertEqual([None], seen)
            self.assertIsNotNone(after)
            after.close()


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
        self.assertEqual("2026-09-29T12:00:00", state["books_refreshed"])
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
        self.assertFalse(us.books_refresh_due({}, self.NOW))
        self.assertFalse(us.books_refresh_due({"books_refreshed": "2026-09-23T12:00:01"}, self.NOW))
        self.assertTrue(us.books_refresh_due({"books_refreshed": "2026-09-22T12:00:00"}, self.NOW))

    def test_the_last_refresh_is_carried_over_from_codex(self):
        state = {"codex_refreshed": "2026-09-27T08:00:00"}
        us.seed(state, None, None, self.NOW)
        self.assertEqual({"books_refreshed": "2026-09-27T08:00:00"}, {k: v for k, v in state.items() if k.endswith("refreshed")})
        us.seed(state, None, None, self.NOW + datetime.timedelta(days=1))
        self.assertEqual("2026-09-27T08:00:00", state["books_refreshed"])

    def test_a_refresh_goes_to_the_plugins_folder_and_a_failed_one_is_tried_again_the_next_day(self):
        ran, told, code = [], [], 0

        def run(args, **_):
            ran.append(args[1:])
            return subprocess.CompletedProcess(args, code, "Done", "spells missing: 5\n" if code else "")

        with mock.patch.object(us.subprocess, "run", run), mock.patch.object(us, "notify", lambda *a: told.append(a)), mock.patch.object(us, "log", lambda *_: None):
            state = {}
            us.refresh_books(state, self.NOW)
            self.assertEqual([[us.BOOKS_PIPELINE, us.BOOKS_LIVE]], ran)
            self.assertEqual(("2026-09-29T12:00:00", []), (state["books_refreshed"], told))
            code = 1
            us.refresh_books(state, self.NOW)
        self.assertEqual([("Limited jobs data refresh failed", "spells missing: 5")], told)
        self.assertFalse(us.books_refresh_due(state, self.NOW + datetime.timedelta(hours=23)))
        self.assertTrue(us.books_refresh_due(state, self.NOW + datetime.timedelta(days=1)))


class Launcher(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 18, 9, 0, 0)

    @staticmethod
    def feed(*versions):
        items = "".join(f"<item><title>{v}</title><sparkle:version>{b}</sparkle:version><sparkle:shortVersionString>{v}</sparkle:shortVersionString>"
                        f"<description><![CDATA[ <h2>Changelog</h2> <ul> <li>{c}</li> </ul> ]]></description></item>" for b, v, c in versions)
        return f'<?xml version="1.0" standalone="yes"?><rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle" version="2.0"><channel>{items}</channel></rss>'

    OLD = ((193, "5.6.2", "New Wine"), (195, "5.7.1", "Fixed a start"))
    NEW = OLD + ((196, "5.7.2", "Fixed the mouse."),)
    OUT = "XIV on Mac 5.7.2 is out and 5.6.2 is installed; it waits for a verdict on whether it matters and whether it still loses the camera drag. Changelog: Fixed the mouse. (noted Dec 18 at 9:00 AM)"

    def check(self, state, feed, now=None, here=(193, "5.6.2"), judged=(195,)):
        """One tick: (what it returned as new, the line it left in the notes file)."""
        notes = []

        def fetch(_):
            if isinstance(feed, Exception):
                raise feed
            return feed

        def installed():
            if isinstance(here, Exception):
                raise here
            return here

        with patched(set_attention=lambda source, note: notes.append((source, note)), log=lambda *_: None):
            new = us.launcher_check(state, now or self.NOW, fetch, installed, lambda: [{"build": build} for build in judged])
        self.assertEqual(["Launcher"], [source for source, _ in notes])
        return new, notes[0][1]

    def later(self, **passed):
        return self.NOW + datetime.timedelta(**passed)

    def test_the_highest_build_counts_wherever_it_stands_in_the_feed(self):
        self.assertEqual((196, "5.7.2", "Fixed the mouse."), us.newest_launcher(self.feed(self.NEW[2], self.NEW[0], self.NEW[1])))

    def test_a_judged_version_is_no_news_installed_or_not(self):
        self.assertEqual((None, None), self.check({}, self.feed(*self.OLD)))
        self.assertEqual((None, None), self.check({}, self.feed(*self.OLD), here=(195, "5.7.1")))

    def test_a_version_nobody_judged_is_told_once_and_stands_word_for_word(self):
        state = {}
        self.assertEqual((self.OUT, self.OUT), self.check(state, self.feed(*self.NEW)))
        for hours in (1, 7, 30):
            self.assertEqual((None, self.OUT), self.check(state, self.feed(*self.NEW), self.later(hours=hours)), hours)

    def test_installing_it_unjudged_changes_the_note_and_does_not_end_it(self):
        state = {}
        self.check(state, self.feed(*self.NEW))
        installed = "XIV on Mac 5.7.2 is installed without a verdict on whether it still loses the camera drag. Changelog: Fixed the mouse. (noted Dec 18 at 9:00 AM)"
        self.assertEqual((installed, installed), self.check(state, self.feed(*self.NEW), self.later(days=1), here=(196, "5.7.2")))
        self.assertEqual((None, installed), self.check(state, self.feed(*self.NEW), self.later(days=2), here=(196, "5.7.2")))

    def test_only_a_verdict_on_it_ends_the_note(self):
        state = {}
        self.check(state, self.feed(*self.NEW))
        self.assertEqual((None, self.OUT), self.check(state, self.feed(*self.NEW), self.later(hours=1), judged=(194, 195)))
        self.assertEqual((None, None), self.check(state, self.feed(*self.NEW), self.later(hours=2), judged=(195, 196)))
        self.assertNotIn("told", state["Launcher"])
        self.assertEqual([], us.reassert_notes(state))

    def test_the_version_after_a_judged_one_is_told_with_its_own_time(self):
        state = {}
        self.check(state, self.feed(*self.NEW))
        self.check(state, self.feed(*self.NEW), self.later(days=1), judged=(196,))
        new, stands = self.check(state, self.feed(*self.NEW, (200, "5.8", "")), self.later(days=2), judged=(196,))
        self.assertEqual("XIV on Mac 5.8 is out and 5.6.2 is installed; it waits for a verdict on whether it matters and whether it still loses the camera drag. Changelog: none (noted Dec 20 at 9:00 AM)", new)
        self.assertEqual(new, stands)

    def test_with_no_verdict_at_all_the_newest_is_told_installed_or_not(self):
        self.assertIn("XIV on Mac 5.7.1 is out and 5.6.2 is installed", self.check({}, self.feed(*self.OLD), judged=())[0])
        self.assertIn("XIV on Mac 5.7.1 is installed without a verdict", self.check({}, self.feed(*self.OLD), here=(195, "5.7.1"), judged=())[0])

    def test_an_installed_build_the_feed_does_not_have_is_told_until_it_is_judged(self):
        beta = "XIV on Mac 5.7.3 is installed without a verdict on whether it still loses the camera drag (noted Dec 18 at 9:00 AM)"
        for judged in ((), (195,), (196,)):
            self.assertEqual((beta, beta), self.check({}, self.feed(*self.NEW), here=(197, "5.7.3"), judged=judged), judged)
        self.assertEqual((None, None), self.check({}, self.feed(*self.NEW), here=(197, "5.7.3"), judged=(197,)))
        state = {}
        self.check(state, self.feed(*self.NEW))
        self.assertEqual((beta.replace("Dec 18", "Dec 19"), ) * 2, self.check(state, self.feed(*self.NEW), self.later(days=1), here=(197, "5.7.3")))

    def test_the_feed_is_read_every_six_hours(self):
        state = {}
        self.check(state, self.feed(*self.OLD))
        self.assertEqual((None, None), self.check(state, self.feed(*self.NEW), self.later(hours=5)))
        self.assertEqual(self.OUT.replace("9:00 AM", "3:00 PM"), self.check(state, self.feed(*self.NEW), self.later(hours=6))[0])

    def test_a_feed_that_stays_unreadable_is_told_after_a_week_and_taken_back_once_it_answers(self):
        state = {}
        self.assertEqual((None, None), self.check(state, OSError("no route")))
        self.assertEqual((None, None), self.check(state, OSError("no route"), self.later(days=6)))
        silent = "the launcher's update feed has not answered since Dec 18 at 9:00 AM, so a newer XIV on Mac would not be told here"
        self.assertEqual((silent, silent), self.check(state, OSError("no route"), self.later(days=7)))
        self.assertEqual((None, silent), self.check(state, "<rss/>", self.later(days=8)))
        self.assertEqual((None, None), self.check(state, self.feed(*self.OLD), self.later(days=9)))
        self.assertEqual((None, None), self.check(state, OSError("no route"), self.later(days=10)))

    def test_a_note_of_an_unjudged_version_outlives_a_feed_that_fails(self):
        state = {}
        self.check(state, self.feed(*self.NEW))
        self.assertEqual((None, self.OUT), self.check(state, OSError("no route"), self.later(days=9)))
        self.assertEqual((None, self.OUT), self.check(state, self.feed(*self.NEW), self.later(days=10)))

    def test_an_installed_launcher_that_cannot_be_read_is_told_until_it_can(self):
        state = {}
        blind = "the XIV on Mac on this Mac cannot be read (FileNotFoundError: no app), so a newer one would not be told here"
        self.assertEqual((blind, blind), self.check(state, self.feed(*self.OLD), here=FileNotFoundError("no app")))
        self.assertEqual((None, blind), self.check(state, self.feed(*self.OLD), self.later(hours=1), here=FileNotFoundError("no app")))
        self.assertEqual((None, None), self.check(state, self.feed(*self.OLD), self.later(hours=2)))

    def test_an_unjudged_version_is_told_also_while_the_installed_one_cannot_be_read(self):
        state = {}
        self.assertEqual((self.OUT, self.OUT), self.check(state, self.feed(*self.NEW)))
        halfway = self.OUT.replace("and 5.6.2 is installed", "and one that cannot be read (FileNotFoundError: no app) is installed")
        self.assertEqual((halfway, halfway), self.check(state, self.feed(*self.NEW), self.later(hours=1), here=FileNotFoundError("no app")))
        self.assertEqual((self.OUT, self.OUT), self.check(state, self.feed(*self.NEW), self.later(hours=2)))

    def test_verdicts_are_kept_in_their_order_and_a_broken_file_counts_as_none(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "judged.json")
            self.assertEqual([], us.launcher_verdicts(path))
            us.launcher_judge(195, "unimportant", "nothing needed", self.NOW, path)
            us.launcher_judge(196, "important", "starts the game after the patch", self.later(days=3), path, version="5.7.2")
            self.assertEqual([{"build": 195, "version": None, "verdict": "unimportant", "why": "nothing needed", "when": "2026-12-18T09:00:00"},
                              {"build": 196, "version": "5.7.2", "verdict": "important", "why": "starts the game after the patch", "when": "2026-12-21T09:00:00"}], us.launcher_verdicts(path))
            self.assertEqual(["judged.json"], os.listdir(folder))
            for broken in ("{ not json", '{"build": 196}', '[{"build": "196"}, 7]', '[{"build": true}]'):
                with open(path, "w") as f:
                    f.write(broken)
                self.assertEqual([], us.launcher_verdicts(path), broken)

    def test_a_verdict_is_not_written_over_a_file_that_is_not_a_clean_list(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "judged.json")
            for broken in ("{ not json", '{"build": 196}', '[{"build": 195, "why": "kept"}, {"build": "196"}]', '[{"build": 195}, 7]'):
                with open(path, "w") as f:
                    f.write(broken)
                with self.assertRaises(ValueError, msg=broken):
                    us.launcher_judge(197, "important", "why", self.NOW, path)
                with open(path) as f:
                    self.assertEqual(broken, f.read())
                self.assertEqual(["judged.json"], os.listdir(folder))

    def by_hand(self, folder, build, feed=None, here=(193, "5.6.2"), look=None, log=None):
        """The command on a folder of its own: (the line it printed or the words it ended with, the builds on file)."""
        def fetch(url):
            if isinstance(feed, Exception):
                raise feed
            return feed or self.feed(*self.NEW)

        def installed():
            if here is None:
                raise OSError("no app")
            return here
        swaps = dict(STATE=os.path.join(folder, "state.json"), LAUNCHER_JUDGED=os.path.join(folder, "judged.json"), log=log or (lambda *_: None),
                     installed_launcher=installed, http_text=fetch, set_attention=lambda source, note: True)
        if look:
            swaps["launcher_check"] = look
        with patched(**swaps):
            try:
                said = us.judge_by_hand(build, "important", "a reason", self.NOW)
            except SystemExit as ex:
                said = str(ex.code)
            return said, [v["build"] for v in us.launcher_verdicts()]

    def test_a_build_that_is_neither_in_the_feed_nor_installed_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(("not recorded: build 1960 is neither in the launcher's feed nor the installed one; the feed's newest are 193 (5.6.2), 195 (5.7.1), 196 (5.7.2)", []),
                             self.by_hand(folder, 1960))
            self.assertEqual([], os.listdir(folder))
            self.assertEqual(("Launcher: build 196 judged important; no note stands", [196]), self.by_hand(folder, 196))
            self.assertEqual("Launcher: build 197 judged important; no note stands", self.by_hand(folder, 197, here=(197, "5.7.3"))[0])
            self.assertEqual("5.7.3", us.launcher_verdicts(os.path.join(folder, "judged.json"))[-1]["version"])
            self.assertEqual("not recorded: build 198 is neither in the launcher's feed nor the installed one; the feed's newest are 193 (5.6.2), 195 (5.7.1), 196 (5.7.2)",
                             self.by_hand(folder, 198, here=None)[0])

    def test_a_feed_that_cannot_be_read_refuses_the_verdict(self):
        with tempfile.TemporaryDirectory() as folder:
            said, on_file = self.by_hand(folder, 196, feed=OSError("no route"))
            self.assertEqual(("not recorded: the launcher's feed cannot be read to check build 196 against (OSError: no route)", []), (said, on_file))

    def test_a_verdict_file_that_cannot_be_added_to_refuses_the_verdict_and_stays(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "judged.json")
            with open(path, "w") as f:
                f.write("{ not json")
            said, _ = self.by_hand(folder, 196)
            self.assertTrue(said.startswith(f"not recorded: {path} cannot be added to ("), said)
            self.assertTrue(said.endswith("; mend or remove it first"), said)
            with open(path) as f:
                self.assertEqual("{ not json", f.read())

    def test_a_look_that_fails_after_the_verdict_is_said_and_the_verdict_stays(self):
        def look(state, now):
            raise OSError("disk full")
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(("Launcher: build 196 judged important; the note could not be looked at (OSError: disk full), the next hourly run does", [196]),
                             self.by_hand(folder, 196, look=look))

    def test_a_log_that_cannot_be_written_is_said_the_same_way(self):
        def log(line):
            raise OSError("log closed")
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(("Launcher: build 196 judged important; the note could not be looked at (OSError: log closed), the next hourly run does", [196]),
                             self.by_hand(folder, 196, log=log))

    def test_a_feed_entry_without_a_version_keeps_its_empty_name_and_takes_no_other(self):
        nameless = '<?xml version="1.0"?><rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle" version="2.0"><channel><item><sparkle:version>198</sparkle:version></item></channel></rss>'
        with tempfile.TemporaryDirectory() as folder:
            for here in ((193, "5.6.2"), None):
                self.assertTrue(self.by_hand(folder, 198, feed=nameless, here=here)[0].startswith("Launcher: build 198 judged important; "), here)
            self.assertEqual(["", ""], [v["version"] for v in us.launcher_verdicts(os.path.join(folder, "judged.json"))])

    def test_the_command_records_the_verdict_and_the_note_goes_at_once(self):
        with tempfile.TemporaryDirectory() as folder:
            notes, printed, write = os.path.join(folder, "attention.txt"), io.StringIO(), us.set_attention
            with patched(STATE=os.path.join(folder, "state.json"), LAUNCHER_JUDGED=os.path.join(folder, "judged.json"), log=lambda *_: None,
                         installed_launcher=lambda: (193, "5.6.2"), http_text=lambda url: self.feed(*self.NEW),
                         set_attention=lambda source, note: write(source, note, notes)):
                state = {"Other": {"kept": True}}
                us.launcher_check(state, self.NOW)
                us.save_state(state)
                with open(notes) as f:
                    self.assertEqual("Launcher: " + self.OUT + "\n", f.read())
                with contextlib.redirect_stdout(printed):
                    us.cli(["--launcher-judged", "195", "unimportant", "nothing", "needed"])
                self.assertIn("a note stands: XIV on Mac 5.7.2 is out", printed.getvalue())
                self.assertTrue(os.path.exists(notes))
                with contextlib.redirect_stdout(printed):
                    us.cli(["--launcher-judged", "196", "important", "the mouse is fixed"])
                self.assertTrue(printed.getvalue().endswith("Launcher: build 196 judged important; no note stands\n"))
                self.assertFalse(os.path.exists(notes))
                self.assertEqual([195, 196], [v["build"] for v in us.launcher_verdicts()])
                self.assertEqual({"kept": True}, us.load_state()["Other"])
                self.assertNotIn("told", us.load_state()["Launcher"])


class AttentionNotes(unittest.TestCase):
    def test_a_note_is_written_replaced_and_cleared_per_source(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("attention", os.path.join(os.path.dirname(os.path.abspath(__file__)), "attention.py"))
        att = importlib.util.module_from_spec(spec); spec.loader.exec_module(att)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "attention.txt")
            self.assertTrue(att.set_attention("Boot", "a boot wedged on a black screen on Sep 29 at 10:02 AM; capture wedge-sample-100200.txt", path))
            self.assertTrue(att.set_attention("IINACT", "the parser stalled on Sep 29 at 10:05 AM", path))
            self.assertTrue(att.set_attention("Boot", "a boot wedged on a black screen on Sep 29 at 10:09 AM", path))
            with open(path) as f:
                self.assertEqual(["IINACT: the parser stalled on Sep 29 at 10:05 AM", "Boot: a boot wedged on a black screen on Sep 29 at 10:09 AM"], f.read().splitlines())
            att.set_attention("IINACT", None, path); att.set_attention("Boot", None, path)
            self.assertFalse(os.path.exists(path))
        when = datetime.datetime(2026, 9, 29, 10, 2)
        self.assertEqual("a boot wedged on a black screen on Sep 29 at 10:02 AM; capture wedge-sample-100200.txt",
                         att.event_note("a boot wedged on a black screen", "/x/wedge-sample-100200.txt", when))
        self.assertEqual("the parser stalled on Sep 29 at 10:02 AM", att.event_note("the parser stalled", None, when))
        # the form XIV Helper uses for a kept moment: the date, a twelve-hour clock, no leading zeros but the minutes'
        for (hour, minute), said in {(0, 0): "12:00 AM", (0, 5): "12:05 AM", (9, 7): "9:07 AM", (12, 0): "12:00 PM", (14, 5): "2:05 PM", (23, 59): "11:59 PM"}.items():
            self.assertEqual(f"Dec 3 at {said}", att.kept(datetime.datetime(2026, 12, 3, hour, minute)))
        self.assertEqual("Jan 1 at 12:00 AM", att.kept(datetime.datetime(2027, 1, 1)))
        # a standing state says when it was noted, so the moment is not read as part of the state
        self.assertEqual("the review has waited 7 days (noted Sep 29 at 10:02 AM)", att.event_note("the review has waited 7 days", None, when, noted=True))
        self.assertEqual("2 settings differ (noted Sep 29 at 10:02 AM); capture x.txt", att.event_note("2 settings differ", "/y/x.txt", when, noted=True))
        # left without a time, a note takes this moment's
        self.assertRegex(att.event_note("the parser stalled"), r"^the parser stalled on [A-Z][a-z]{2} \d{1,2} at \d{1,2}:\d\d [AP]M$")
        before = datetime.datetime.now().replace(second=0, microsecond=0)
        self.assertIn(att.event_note("x")[len("x on "):], {att.kept(before), att.kept(before + datetime.timedelta(minutes=1))})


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
    # the launcher can start the game by its Unix path (missed here until 2026-11-10)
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
