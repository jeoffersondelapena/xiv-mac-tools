#!/usr/bin/env python3
"""Tests for portwatch's port-arming policy. Run: python3 test_portwatch.py"""
import datetime, importlib.util, json, os, shutil, sys, tempfile, unittest

spec = importlib.util.spec_from_file_location("pw", os.path.join(os.path.dirname(os.path.abspath(__file__)), "portwatch.py"))
pw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pw)


class CreditUnowned(unittest.TestCase):
    def test_single_game_gets_the_wineserver_held_listener(self):
        # 10:20 2026-09-05: after `/xldisableplugintemp IINACT` + enable, lsof showed 10501 LISTEN only under wineserver.
        self.assertEqual(pw.credit_unowned({10501}, {46949}, {}), {10501: 46949})

    def test_two_games_stay_unattributed(self):
        self.assertEqual(pw.credit_unowned({10501}, {1, 2}, {}), {})

    def test_never_overrides_a_direct_attribution(self):
        self.assertEqual(pw.credit_unowned({10501}, {7}, {10501: 3}), {10501: 3})



class Orphans(unittest.TestCase):
    def _match(self, games, renderers):
        pw.procs = lambda exe: games if "ffxiv" in exe else (renderers if "Renderer" in exe else [])
        return [r[0] for r in pw.orphan_renderers()]

    def test_a_healthy_pair_is_left_alone(self):
        self.assertEqual(self._match([(1, 100, 0, "")], [(11, 105, 0, "")]), [])

    def test_a_renderer_whose_game_is_gone_is_flagged(self):
        self.assertEqual(self._match([(2, 200, 0, "")], [(11, 105, 0, ""), (12, 205, 0, "")]), [11])

    def test_a_game_whose_renderer_has_not_started_is_not_a_false_positive(self):
        self.assertEqual(self._match([(1, 100, 0, ""), (2, 200, 0, "")], [(11, 105, 0, "")]), [])

    def test_a_restarted_renderer_is_not_flagged(self):
        self.assertEqual(self._match([(1, 100, 0, "")], [(13, 300, 0, "")]), [])


class CrashHandlerOrphans(unittest.TestCase):
    def _match(self, games, handlers):
        pw.procs = lambda exe: games if "ffxiv" in exe else (handlers if "CrashHandler" in exe else [])
        return [h[0] for h in pw.orphans_of("DalamudCrashHandler.exe")]

    def test_a_live_game_keeps_its_handler(self):
        self.assertEqual(self._match([(1, 100, 0, "")], [(11, 103, 0, "")]), [])

    def test_a_handler_with_no_game_at_all_is_an_orphan(self):
        # Seen 2026-09-05 06:00: the handler outlived the game AND the wineserver after a freeze.
        self.assertEqual(self._match([], [(11, 103, 0, "")]), [11])

    def test_two_games_two_handlers_none_flagged(self):
        self.assertEqual(self._match([(1, 100, 0, ""), (2, 200, 0, "")], [(11, 103, 0, ""), (12, 203, 0, "")]), [])

    def test_the_dead_games_handler_is_flagged_but_the_live_ones_is_not(self):
        self.assertEqual(self._match([(2, 200, 0, "")], [(11, 103, 0, ""), (12, 203, 0, "")]), [11])


class WineserverMatch(unittest.TestCase):
    def test_the_real_server_line(self):
        self.assertTrue(pw.is_wineserver_line("/Applications/XIV on Mac.app/Contents/Resources/wine/lib/wine/../../bin/wineserver"))
        self.assertTrue(pw.is_wineserver_line("/opt/wine/bin/wineserver -p0"))

    def test_a_script_mentioning_the_name_is_not_the_server(self):
        # 2026-09-05 06:52: my own tool call's shell text matched, and the verdict stayed silent on a dead server.
        self.assertFalse(pw.is_wineserver_line('bash -c python3 - <<EOF any("bin/wineserver" in line for line in out) EOF'))
        self.assertFalse(pw.is_wineserver_line("grep bin/wineserver | grep -v grep"))


class ExtraServers(unittest.TestCase):
    def test_a_games_own_server_started_before_it_is_kept(self):
        self.assertEqual(pw.extra_servers([100.0], [(1, 98.0)]), [])

    def test_servers_started_after_the_newest_game_are_extra(self):
        # 09:05 2026-09-05: window 1 (08:44:07) on server 08:44:05; servers 08:53:45 and 09:05:56 were cascade leftovers.
        self.assertEqual(pw.extra_servers([100.0], [(1, 98.0), (2, 600.0), (3, 1300.0)]), [2, 3])

    def test_two_games_keep_their_shared_server(self):
        self.assertEqual(pw.extra_servers([100.0, 400.0], [(1, 98.0)]), [])

    def test_a_dead_windows_older_server_is_extra_while_the_live_windows_is_kept(self):
        # 09:30 2026-09-05: window 1 (server 09:17:32) force-quit; window 2 (09:22:53) on server 09:22:51; the old server lingered.
        self.assertEqual(pw.extra_servers([1373.0], [(40739, 1052.0), (42502, 1371.0)]), [40739])

    def test_no_game_means_every_server_is_extra(self):
        self.assertEqual(pw.extra_servers([], [(1, 98.0), (2, 600.0)]), [1, 2])


class SweepPlan(unittest.TestCase):
    def test_nothing_to_sweep_when_a_game_runs(self):
        self.assertIsNone(pw.sweep_plan(1, 1, 30))

    def test_nothing_to_sweep_when_the_prefix_is_empty(self):
        self.assertIsNone(pw.sweep_plan(0, 0, 0))

    def test_lingering_server_after_the_last_game_is_swept(self):
        # 08:08:45 server still alive 4 min after its game exited, with the old session's services attached.
        self.assertIn("1 wineserver", pw.sweep_plan(0, 1, 6))


class SocketVerdict(unittest.TestCase):
    def test_listening_server_is_fine(self):
        self.assertIsNone(pw.socket_verdict(1, True))

    def test_no_server_is_fine(self):
        self.assertIsNone(pw.socket_verdict(0, False))
        self.assertIsNone(pw.socket_verdict(0, None))

    def test_detector_is_disabled_until_the_method_is_validated(self):
        # 09:18 2026-09-05: it fired on a fresh prefix with one healthy server - the netstat check cannot see the socket.
        self.assertIsNone(pw.socket_verdict(1, False))
        self.assertIsNone(pw.socket_verdict(2, False))


class LaunchVerdict(unittest.TestCase):
    def test_clean_state_is_silent(self):
        self.assertIsNone(pw.launch_verdict(0, 0))
        self.assertIsNone(pw.launch_verdict(1, 1))
        self.assertIsNone(pw.launch_verdict(2, 1))

    def test_lingering_server_with_no_game_means_wait(self):
        self.assertIn("WAIT", pw.launch_verdict(0, 1))

    def test_two_servers_beside_a_game_is_flagged(self):
        # 08:11 2026-09-05: relaunch right after EXIT, old server still alive, native crash before first frame.
        self.assertIn("2 wineservers", pw.launch_verdict(1, 2))


class WineserverVerdict(unittest.TestCase):
    def test_silent_when_nothing_is_running(self):
        self.assertIsNone(pw.server_verdict(0, False))

    def test_silent_when_the_server_is_up(self):
        self.assertIsNone(pw.server_verdict(2, True))

    def test_names_the_dead_server_when_windows_are_up(self):
        # 2026-09-05 06:23: two windows, 64/65 threads each spinning in msync waits, no wineserver process.
        self.assertIn("WINESERVER GONE", pw.server_verdict(2, False))


class ProcessScan(unittest.TestCase):
    LINE = "{pid} Tue Sep  8 18:52:49 2026  54.2 {cmd}"

    def rows(self, *cmds):
        listing = "\n".join(self.LINE.format(pid=100 + i, cmd=c) for i, c in enumerate(cmds))
        return pw.parse_procs(listing, "ffxiv_dx11.exe")

    def test_both_launch_shapes_are_the_game(self):
        # With Dalamud the injector spawns the game by its Windows path; without it (patch day,
        # 2026-09-08) XIV on Mac starts it by its Unix path, spaces and all.
        rows = self.rows("C:\\Program Files\\game\\ffxiv_dx11.exe DEV.DataPathType=1",
                         "/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe //**token")
        self.assertEqual([100, 101], [r[0] for r in rows])
        self.assertEqual(datetime.datetime(2026, 9, 8, 18, 52, 49).timestamp(), rows[0][1])
        self.assertEqual(54.2, rows[1][2])

    def test_a_shell_whose_arguments_name_the_game_is_not_the_game(self):
        # the watcher's own maintenance commands looked like a two-second game launch (2026-09-30 23:37)
        rows = self.rows("/bin/zsh -c cd /x && python3 -c print(pw.wine_exe('C:\\game\\ffxiv_dx11.exe DEV.TestSID=1'))",
                         "/bin/zsh -c python3 tool.py C:\\game\\ffxiv_dx11.exe DEV.TestSID=1",
                         "/usr/bin/python3 /x/tool.py /y/game/ffxiv_dx11.exe now")
        self.assertEqual([], rows)

    def test_a_native_program_is_told_by_its_first_word(self):
        self.assertIsNone(pw.wine_exe_path("/bin/sh /x/run.sh /y/ffxiv_dx11.exe now", native=lambda p: p == "/bin/sh"))
        self.assertEqual("/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe",
                         pw.wine_exe_path("/Users/x/Library/Application Support/XIV on Mac/ffxiv/game/ffxiv_dx11.exe //**token", native=lambda p: False))
        self.assertEqual("C:\\Program Files\\game\\ffxiv_dx11.exe", pw.wine_exe_path("C:\\Program Files\\game\\ffxiv_dx11.exe DEV.DataPathType=1"))
        self.assertEqual("/x/out/Browsingway.Renderer.exe", pw.wine_exe_path("/x/out/Browsingway.Renderer.exe --type=gpu-process", native=lambda p: False))
        dashed = "/Volumes/Games/FINAL FANTASY XIV - A Realm Reborn/game/ffxiv_dx11.exe"
        self.assertEqual(dashed, pw.wine_exe_path(dashed + " DEV.TestSID=1", native=lambda p: False))

    def test_processes_that_merely_mention_the_game_are_not_it(self):
        rows = self.rows("C:\\d\\DalamudCrashHandler.exe --game C:\\game\\ffxiv_dx11.exe",
                         "/bin/sh -c 'sample $(pgrep ffxiv_dx11.exe)'",
                         "python3 /x/portwatch.py --watch ffxiv_dx11.exe")
        self.assertEqual([], rows)


class DalamudOffBoots(unittest.TestCase):
    def test_tracked_normally_when_dalamud_is_on(self):
        self.assertEqual(pw.initial_state(True), "pending")

    def test_not_tracked_when_dalamud_is_off(self):
        # 2026-09-05 07:44: two Dalamud-off diagnostic boots were logged as WEDGED / aborted.
        self.assertEqual(pw.initial_state(False), "untracked")
        self.assertEqual(pw.classify_live("untracked", None, 999), ("untracked", None))
        self.assertIsNone(pw.classify_gone("untracked", 999))

    def test_not_tracked_when_iinact_will_not_load(self):
        # 2026-09-05 20:21: the fork was registered but disabled in the profile; the boot was filed as wedged.
        self.assertEqual(pw.initial_state(True, iinact_on=False), "untracked")

    def test_not_tracked_when_dalamud_predates_the_game_patch(self):
        # 2026-09-08 18:49: patch 7.56 took the game to 2026.09.01 while every Dalamud track still
        # supported 2026.08.11, and XIV on Mac started the game bare.
        why = pw.dalamud_mismatch(("15.0.3.2", "2026.08.11.0000.0000"), "2026.09.01.0000.0000")
        self.assertEqual("Dalamud 15.0.3.2 supports game 2026.08.11.0000.0000, the game is 2026.09.01.0000.0000", why)
        self.assertEqual(pw.initial_state(True, iinact_on=True, mismatch=why), "untracked")
        self.assertIsNone(pw.dalamud_mismatch(("15.0.3.2", "2026.09.01.0000.0000"), "2026.09.01.0000.0000"))
        self.assertIsNone(pw.dalamud_mismatch(None, "2026.09.01.0000.0000"))
        self.assertIsNone(pw.dalamud_mismatch(("15.0.3.2", "2026.08.11.0000.0000"), None))

    def test_the_newest_installed_dalamud_is_the_one_compared(self):
        hooks = tempfile.mkdtemp()
        try:
            for name, game, mtime in (("15.0.3.2", "2026.08.11.0000.0000", 800), ("15.0.3.3", "2026.09.01.0000.0000", 900)):
                os.makedirs(os.path.join(hooks, name))
                path = os.path.join(hooks, name, "version.json")
                with open(path, "w") as f:
                    json.dump({"assemblyVersion": name, "supportedGameVer": game}, f)
                os.utime(path, (mtime, mtime))
            self.assertEqual(("15.0.3.3", "2026.09.01.0000.0000"), pw.dalamud_supported_game(hooks))
            self.assertIsNone(pw.dalamud_supported_game(os.path.join(hooks, "missing")))
        finally:
            shutil.rmtree(hooks)

    def cfg(self, enabled_location=True, enabled_profile=True, plugin_id="abc"):
        path = "Z:\\Users\\x\\Projects\\iinact-fork\\IINACT\\bin\\Release\\win-x64\\IINACT.dll"
        return {
            "DevPluginLoadLocations": {"$values": [{"Path": path, "IsEnabled": enabled_location}]},
            "DevPluginSettings": {path: {"WorkingPluginId": plugin_id}},
            "DefaultProfile": {"Plugins": {"$values": [
                {"InternalName": "IINACT", "WorkingPluginId": "old-repo-id", "IsEnabled": True},
                {"InternalName": "IINACT", "WorkingPluginId": plugin_id, "IsEnabled": enabled_profile},
            ]}},
        }

    def test_the_dev_fork_counts_only_when_its_own_profile_entry_is_enabled(self):
        self.assertTrue(pw.iinact_enabled_in(self.cfg(), repo_installed=False))
        self.assertFalse(pw.iinact_enabled_in(self.cfg(enabled_profile=False), repo_installed=False))
        self.assertFalse(pw.iinact_enabled_in(self.cfg(enabled_location=False), repo_installed=False))

    def test_a_repo_install_counts_regardless(self):
        self.assertTrue(pw.iinact_enabled_in(self.cfg(enabled_profile=False), repo_installed=True))


class BootOutcome(unittest.TestCase):
    def test_binding_is_a_clean_boot(self):
        state, msg = pw.classify_live("pending", 10501, 31)
        self.assertEqual(state, "ok")
        self.assertIn("CLEAN", msg)

    def test_no_port_well_past_a_normal_boot_is_wedged(self):
        self.assertEqual(pw.classify_live("pending", None, 151)[0], "wedged")
        self.assertEqual(pw.classify_live("pending", None, 149), ("pending", None))

    def test_a_late_bind_counts_as_recovery_not_a_wedge(self):
        self.assertEqual(pw.classify_live("wedged", 10501, 168)[0], "ok")

    def test_killing_a_hung_window_is_recorded_as_wedged(self):
        self.assertIn("WEDGED", pw.classify_gone("pending", 214))

    def test_closing_during_launch_is_not_called_a_wedge(self):
        self.assertIn("aborted", pw.classify_gone("pending", 12))

    def test_a_healthy_window_closing_is_silent(self):
        self.assertIsNone(pw.classify_gone("ok", 3600))
        self.assertIsNone(pw.classify_gone("prior", 3600))


class OverlaySync(unittest.TestCase):
    def test_nothing_to_do_with_a_single_slot(self):
        self.assertIsNone(pw.choose_sync_source([("/a", 100.0)]))

    def test_nothing_to_do_with_no_slots(self):
        self.assertIsNone(pw.choose_sync_source([]))

    def test_the_most_recently_written_profile_wins(self):
        self.assertEqual(pw.choose_sync_source([("/a", 100.0), ("/b", 200.0)]), "/b")
        self.assertEqual(pw.choose_sync_source([("/a", 300.0), ("/b", 200.0)]), "/a")

    def test_profiles_already_in_step_are_left_alone(self):
        # Copying every time would churn the store and its backup for no reason.
        self.assertIsNone(pw.choose_sync_source([("/a", 100.0), ("/b", 100.4)]))

    def test_three_slots_pick_the_newest(self):
        self.assertEqual(pw.choose_sync_source([("/a", 100.0), ("/b", 500.0), ("/c", 300.0)]), "/b")

    def test_one_window_edited_since_the_last_sync_syncs_normally(self):
        baseline = {"/a": 100.0, "/b": 100.0}
        self.assertEqual(pw.choose_sync_source([("/a", 100.0), ("/b", 200.0)], baseline), "/b")

    def test_both_windows_edited_still_takes_the_newest(self):
        # Matches every other shared config here: the last window to save wins.
        baseline = {"/a": 100.0, "/b": 100.0}
        self.assertEqual(pw.choose_sync_source([("/a", 300.0), ("/b", 200.0)], baseline), "/a")

    def test_both_edited_is_still_detected_so_it_can_be_logged(self):
        baseline = {"/a": 100.0, "/b": 100.0}
        self.assertEqual(len(pw.changed_since_sync([("/a", 300.0), ("/b", 200.0)], baseline)), 2)

    def test_a_missing_baseline_still_syncs_rather_than_stalling(self):
        self.assertEqual(pw.choose_sync_source([("/a", 100.0), ("/b", 200.0)], {}), "/b")

    def test_changed_since_sync_ignores_sub_second_jitter(self):
        baseline = {"/a": 100.0, "/b": 100.0}
        self.assertEqual(pw.changed_since_sync([("/a", 100.5), ("/b", 100.2)], baseline), [])


class SyncTrigger(unittest.TestCase):
    def test_fires_when_the_last_process_goes_away(self):
        self.assertTrue(pw.sync_due(True, False))

    def test_does_not_fire_while_a_process_is_still_shutting_down(self):
        # The bug: the port had closed but the process was still there, so the sync aborted.
        self.assertFalse(pw.sync_due(True, True))

    def test_does_not_fire_on_startup_with_nothing_running(self):
        self.assertFalse(pw.sync_due(None, False))
        self.assertFalse(pw.sync_due(False, False))




class SamplePlan(unittest.TestCase):
    def test_no_game_means_nothing_to_sample(self):
        self.assertEqual(pw.sample_plan([], datetime.datetime(2026, 9, 5, 10, 3, 7)), [])

    def test_one_file_per_window_named_by_time_and_pid(self):
        games = [(45777, 1.0, 0.5, "cmd"), (46949, 2.0, 0.5, "cmd")]
        plan = pw.sample_plan(games, datetime.datetime(2026, 9, 5, 10, 3, 7))
        self.assertEqual([pid for pid, _ in plan], [45777, 46949])
        self.assertTrue(all(out.endswith(f"stall-sample-100307-{pid}.txt") for pid, out in plan))
        self.assertEqual(len({out for _, out in plan}), 2)


class NetLogLines(unittest.TestCase):
    def test_chat_line_yields_its_code(self):
        self.assertEqual(pw.classify_netlog_line("00|2026-09-05T10:05:01.0+08:00|0029||You hit it.|abc"), ("00", 0x29))

    def test_system_chat_code_is_masked_to_the_log_kind(self):
        self.assertEqual(pw.classify_netlog_line("00|2026-09-05T10:05:01.0+08:00|0839||The duty has begun.|abc"), ("00", 0x39))

    def test_parser_lines_carry_no_code(self):
        self.assertEqual(pw.classify_netlog_line("21|2026-09-05T10:05:01.0+08:00|10001234|Name|..."), ("21", None))
        self.assertEqual(pw.classify_netlog_line("261|2026-09-05T10:05:01.0+08:00|Change|..."), ("261", None))

    def test_garbage_is_ignored(self):
        self.assertIsNone(pw.classify_netlog_line("not a log line"))
        self.assertIsNone(pw.classify_netlog_line(""))


class StallVerdict(unittest.TestCase):
    def test_combat_chat_without_parser_lines_is_a_stall(self):
        self.assertTrue(pw.stall_verdict(combat_chat=20, parser_lines=0))

    def test_combat_with_parser_lines_is_healthy(self):
        self.assertFalse(pw.stall_verdict(combat_chat=20, parser_lines=1))

    def test_idle_is_not_a_stall(self):
        self.assertFalse(pw.stall_verdict(combat_chat=0, parser_lines=0))
        self.assertFalse(pw.stall_verdict(combat_chat=pw.STALL_MIN_CHAT - 1, parser_lines=0))


class NetLogTailing(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "Network_30208_20260905.log")
        # The watch writes to the real portwatch.log through log(); keep test chatter out of it.
        self._log, pw.log = pw.log, lambda msg: None

    def tearDown(self):
        pw.log = self._log

    def test_existing_history_is_skipped_and_new_lines_are_returned_once(self):
        with open(self.path, "w") as f:
            f.write("00|old|0029||x|h\n" * 400)
        tail = pw.NetLogTail(self.dir)
        self.assertEqual(tail.read_new(), {})
        with open(self.path, "a") as f:
            f.write("21|t|a|b\n00|t|002B||y|h\npartial")
        self.assertEqual(tail.read_new(), {self.path: ["21|t|a|b", "00|t|002B||y|h"]})
        self.assertEqual(tail.read_new(), {})
        with open(self.path, "a") as f:
            f.write(" line\n")
        self.assertEqual(tail.read_new(), {self.path: ["partial line"]})

    def test_stall_watch_fires_once_and_notes_recovery(self):
        with open(self.path, "w") as f:
            f.write("")
        watch = pw.StallWatch(self.dir)
        fired = []
        watch.on_stall = lambda now, games, chat, path=None: fired.append((now, chat))
        with open(self.path, "a") as f:
            f.write("00|t|0029||hit|h\n" * 10)
        watch.tick(1000.0, games=[])
        watch.tick(1004.0, games=[])
        self.assertEqual(len(fired), 1)
        with open(self.path, "a") as f:
            f.write("21|t|a|b\n")
        watch.tick(1008.0, games=[])
        self.assertFalse(watch.stalled[self.path])

    def test_an_idle_windows_buff_ticks_are_not_combat(self):
        # 2026-11-01: a window parked in Cosmic Exploration wrote only effect-gained/lost chat and HP updates
        with open(self.path, "w") as f:
            f.write("")
        watch = pw.StallWatch(self.dir)
        fired = []
        watch.on_stall = lambda now, games, chat, path=None: fired.append(chat)
        with open(self.path, "a") as f:
            f.write(("00|t|002E||gain|h\n00|t|0030||lose|h\n") * 6)
        watch.tick(1000.0, games=[])
        self.assertEqual(fired, [])
        self.assertFalse(watch.stalled.get(self.path))

    def test_any_packet_line_proves_the_parser_alive(self):
        with open(self.path, "w") as f:
            f.write("")
        watch = pw.StallWatch(self.dir)
        fired = []
        watch.on_stall = lambda now, games, chat, path=None: fired.append(chat)
        with open(self.path, "a") as f:
            f.write("00|t|0029||hit|h\n" * 10 + "39|t|10001234|Name|100|100\n")
        watch.tick(1000.0, games=[])
        self.assertEqual(fired, [])
        with open(self.path, "a") as f:
            f.write("00|t|0029||hit|h\n" * 10 + "261|t|Change|...\n")   # memory-scan lines do not count
        watch.tick(1070.0, games=[])
        self.assertEqual(fired, [10])

    def test_a_zone_change_does_not_end_a_stall(self):
        # 2026-11-02: a dead pipeline still produced 01/02/03/11/12/40/265 lines on a zone change, and the note was cleared
        with open(self.path, "w") as f:
            f.write("")
        watch = pw.StallWatch(self.dir)
        watch.on_stall = lambda now, games, chat, path=None: None
        cleared = self.stub_attention()
        with open(self.path, "a") as f:
            f.write("00|t|0029||hit|h\n" * 10)
        watch.tick(1000.0, games=[])
        with open(self.path, "a") as f:
            f.write("01|t|8E|Zone\n02|t|10001234|Name\n03|t|10001234|Name\n11|t|1|10001234\n12|t|19|100\n40|t|8E|Region|Place\n265|t|0|0|0\n")
        watch.tick(1005.0, games=[])
        self.assertEqual(cleared, [])
        self.assertTrue(watch.stalled[self.path])

    def test_the_note_is_not_raised_again_while_the_parser_stays_silent(self):
        with open(self.path, "w") as f:
            f.write("")
        watch = pw.StallWatch(self.dir)
        fired = []
        watch.on_stall = lambda now, games, chat, path=None: fired.append(now)
        with open(self.path, "a") as f:
            f.write("00|t|0029||hit|h\n" * 10)
        watch.tick(1000.0, games=[])
        watch.tick(1070.0, games=[])   # the chat has left the window: under the threshold, parser still silent
        with open(self.path, "a") as f:
            f.write("00|t|0029||hit|h\n" * 10)
        watch.tick(1075.0, games=[])
        self.assertEqual(fired, [1000.0])
        with open(self.path, "a") as f:
            f.write("21|t|a|b\n")
        watch.tick(1080.0, games=[])
        self.assertFalse(watch.stalled[self.path])

    def test_the_note_waits_for_parser_lines_even_after_combat_chat_went_quiet(self):
        with open(self.path, "w") as f:
            f.write("")
        watch = pw.StallWatch(self.dir)
        watch.on_stall = lambda now, games, chat, path=None: None
        cleared = []
        self._attention, pw.set_attention = pw.set_attention, lambda source, note: cleared.append((source, note))
        try:
            with open(self.path, "a") as f:
                f.write("00|t|0029||hit|h\n" * 10)
            watch.tick(1000.0, games=[])
            self.assertEqual(watch.noted, {self.path})
            # A minute of silence empties the window: the stall stays open and the note must not drop.
            watch.tick(1100.0, games=[])
            self.assertTrue(watch.stalled[self.path])
            self.assertEqual(cleared, [])
            with open(self.path, "a") as f:
                f.write("21|t|a|b\n")
            watch.tick(1104.0, games=[])
            self.assertEqual(cleared, [("IINACT", None)])
            self.assertEqual(watch.noted, set())
        finally:
            pw.set_attention = self._attention

    def stub_attention(self):
        cleared = []
        self._attention, pw.set_attention = pw.set_attention, lambda source, note: cleared.append((source, note))
        self.addCleanup(lambda: setattr(pw, "set_attention", self._attention))
        return cleared

    def test_each_window_log_is_judged_on_its_own(self):
        other = os.path.join(self.dir, "Network_30304_20261030_652.log")
        watch = pw.StallWatch(self.dir)
        fired = []
        watch.on_stall = lambda now, games, chat, path=None: fired.append(chat)
        cleared = self.stub_attention()
        with open(self.path, "w") as f:
            f.write("00|t|0029||hit|h\n" * 10)
        with open(other, "w") as f:
            f.write("21|t|a|b\n" * 3)
        watch.tick(1000.0, games=[])
        self.assertEqual(fired, [10])
        self.assertEqual(watch.noted, {self.path})
        # The healthy window's parser lines say nothing about the stalled one.
        with open(other, "a") as f:
            f.write("21|t|a|b\n")
        watch.tick(1004.0, games=[])
        self.assertEqual(cleared, [])
        with open(self.path, "a") as f:
            f.write("21|t|a|b\n")
        watch.tick(1008.0, games=[])
        self.assertEqual(cleared, [("IINACT", None)])
        self.assertEqual(len(fired), 1)

    def test_a_stalled_window_that_closes_takes_its_note_along(self):
        watch = pw.StallWatch(self.dir)
        watch.on_stall = lambda now, games, chat, path=None: None
        cleared = self.stub_attention()
        with open(self.path, "w") as f:
            f.write("00|t|0029||hit|h\n" * 10)
        watch.tick(1000.0, games=[])
        self.assertEqual(watch.noted, {self.path})
        watch.tick(1000.0 + pw.NETLOG_QUIET, games=[])
        self.assertEqual(cleared, [])
        watch.tick(1001.0 + pw.NETLOG_QUIET, games=[])
        self.assertEqual(cleared, [("IINACT", None)])
        self.assertEqual(watch.noted, set())
        self.assertNotIn(self.path, watch.recent)


class WinePaths(unittest.TestCase):
    def setUp(self):
        self.prefix = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.prefix, "drive_c", "users", "u"))
        os.makedirs(os.path.join(self.prefix, "dosdevices"))
        os.symlink("/", os.path.join(self.prefix, "dosdevices", "z:"))

    def tearDown(self):
        shutil.rmtree(self.prefix)

    def test_c_is_the_prefix_and_z_is_the_mac_root(self):
        want = os.path.join(os.path.realpath(self.prefix), "drive_c", "users", "u", "Documents", "IINACT")
        self.assertEqual(want, pw.wine_to_mac_path("C:\\users\\u\\Documents\\IINACT", self.prefix))
        self.assertEqual(want, pw.wine_to_mac_path("c:/users/u/Documents/IINACT", self.prefix))
        self.assertEqual("/Users/u/Library/x", pw.wine_to_mac_path("Z:\\Users\\u\\Library\\x", self.prefix))

    def test_unknown_drives_and_spellings_resolve_to_nothing(self):
        self.assertIsNone(pw.wine_to_mac_path("Q:\\foo", self.prefix))
        self.assertIsNone(pw.wine_to_mac_path("not a path", self.prefix))
        self.assertIsNone(pw.wine_to_mac_path(None, self.prefix))

    def test_mac_paths_spell_back_through_the_right_drive(self):
        self.assertEqual("C:\\users\\u", pw.mac_to_wine_path(os.path.join(self.prefix, "drive_c", "users", "u"), self.prefix))
        self.assertEqual("Z:\\Users\\u\\Library\\x", pw.mac_to_wine_path("/Users/u/Library/x", self.prefix))


class NetlogLocation(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = os.path.join(self.dir, "IINACT.json")
        self.home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(self.home, "Documents", "IINACT"))
        os.makedirs(os.path.join(self.home, "Library"))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_the_configured_folder_wins_and_the_default_covers_the_rest(self):
        with open(self.cfg, "w") as f:
            json.dump({"LogFilePath": "C:\\users\\u\\AppData\\IINACT", "WriteLogFile": True}, f)
        self.assertEqual("C:\\users\\u\\AppData\\IINACT", pw.netlog_setting(self.cfg))
        with open(self.cfg, "w") as f:
            json.dump({"WriteLogFile": True}, f)
        self.assertEqual(pw.DEFAULT_NETLOG_WIN, pw.netlog_setting(self.cfg))
        with open(self.cfg, "w") as f:
            f.write("{not json")
        self.assertEqual(pw.DEFAULT_NETLOG_WIN, pw.netlog_setting(self.cfg))
        self.assertEqual(pw.DEFAULT_NETLOG_WIN, pw.netlog_setting(os.path.join(self.dir, "missing.json")))

    def test_gated_folders_are_recognised_through_symlinks(self):
        self.assertTrue(pw.in_gated_folder(os.path.join(self.home, "Documents", "IINACT"), self.home))
        self.assertTrue(pw.in_gated_folder(os.path.join(self.home, "Downloads"), self.home))
        self.assertFalse(pw.in_gated_folder(os.path.join(self.home, "Library", "logs"), self.home))
        link = os.path.join(self.dir, "wine-documents")
        os.symlink(os.path.join(self.home, "Documents"), link)
        self.assertTrue(pw.in_gated_folder(os.path.join(link, "IINACT"), self.home))


class NetlogRelocation(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.path.join(self.dir, "home")
        self.docs = os.path.join(self.home, "Documents", "IINACT")
        os.makedirs(self.docs)
        self.cfg = os.path.join(self.dir, "IINACT.json")
        with open(self.cfg, "w") as f:
            json.dump({"LogFilePath": "C:\\users\\u\\Documents\\IINACT", "WriteLogFile": True}, f)
        self.new = os.path.join(self.home, "Library", "Application Support", "XIV on Mac", "iinact-logs")
        self.game = [(1, 0.0, 0.0, "C:\\game\\ffxiv_dx11.exe")]
        self.said = []
        self._log, pw.log = pw.log, self.said.append

    def tearDown(self):
        pw.log = self._log
        os.chmod(self.docs, 0o700)
        shutil.rmtree(self.dir)

    def setting(self):
        with open(self.cfg) as f:
            return json.load(f)["LogFilePath"]

    def test_nothing_moves_while_a_game_runs(self):
        self.assertFalse(pw.relocate_netlog(self.cfg, self.new, self.game))
        self.assertEqual("C:\\users\\u\\Documents\\IINACT", self.setting())
        self.assertFalse(os.path.isdir(self.new))

    def test_the_move_creates_the_folder_and_keeps_the_rest_of_the_config(self):
        self.assertTrue(pw.relocate_netlog(self.cfg, self.new, []))
        with open(self.cfg) as f:
            cfg = json.load(f)
        self.assertEqual(pw.mac_to_wine_path(self.new), cfg["LogFilePath"])
        self.assertTrue(cfg["LogFilePath"].startswith("Z:\\"))
        self.assertTrue(cfg["WriteLogFile"])
        self.assertTrue(os.path.isdir(self.new))

    def test_a_missing_config_is_reported_not_raised(self):
        self.assertFalse(pw.relocate_netlog(os.path.join(self.dir, "none.json"), self.new, []))
        self.assertTrue(any("could not move" in s for s in self.said))

    def test_a_refused_listing_is_told_apart_from_an_empty_folder(self):
        tail = pw.NetLogTail(self.docs)
        self.assertEqual(tail.files(), [])
        self.assertFalse(tail.denied)
        os.chmod(self.docs, 0)
        self.assertEqual(tail.files(), [])
        self.assertTrue(tail.denied)
        os.chmod(self.docs, 0o700)
        tail.files()
        self.assertFalse(tail.denied)

    def test_the_watch_warns_once_then_moves_the_log_when_the_game_is_gone(self):
        os.chmod(self.docs, 0)
        watch = pw.StallWatch(self.docs, config_path=self.cfg, new_home=self.new, home=self.home)
        watch.tick(1000.0, self.game)
        watch.tick(1004.0, self.game)
        self.assertEqual(1, sum("unreadable" in s for s in self.said))
        self.assertIn("Files and Folders", self.said[0])
        self.assertEqual("C:\\users\\u\\Documents\\IINACT", self.setting())
        watch.tick(1008.0, [])
        self.assertEqual(self.new, watch.tail.directory)
        self.assertEqual(pw.mac_to_wine_path(self.new), self.setting())
        self.assertTrue(any("moved to" in s for s in self.said))
        watch.tick(1012.0, [])
        self.assertEqual(1, sum("unreadable" in s for s in self.said))


class FreezeNotes(unittest.TestCase):
    def test_memory_pressure_keeps_a_freeze_out_of_the_in_game_notes(self):
        self.assertTrue(pw.memory_explains_freeze(2))
        self.assertTrue(pw.memory_explains_freeze(4))
        self.assertFalse(pw.memory_explains_freeze(1))
        self.assertFalse(pw.memory_explains_freeze(None))


class PolicyNotes(unittest.TestCase):
    def test_a_matching_report_needs_no_note(self):
        self.assertIsNone(pw.policy_note("RSR config saved ...\nRESULT: matches policy\n"))

    def test_drift_is_counted(self):
        self.assertEqual("3 Rotation Solver Reborn setting(s) differ from the policy",
                         pw.policy_note("  DIFFERS switch X\nRESULT: 3 setting(s) differ; run with --write while the game is closed to apply\n"))

    def test_a_blocked_checker_is_reported_in_its_own_words(self):
        self.assertEqual("BLOCKED — RotationSolver.json does not exist yet", pw.policy_note("RESULT: BLOCKED — RotationSolver.json does not exist yet\n"))
        self.assertEqual("the Rotation Solver Reborn policy checker gave no verdict", pw.policy_note(""))

    def test_drift_from_the_defaults_outside_the_policy_is_a_note_too(self):
        report = "RESULT: matches policy\naudit: 229 ungoverned key(s) compared\nDEFAULTS: 2 ungoverned setting(s) differ from RSR 7.5.7.15\n"
        self.assertEqual("2 Rotation Solver Reborn setting(s) outside the policy differ from RSR 7.5.7.15's defaults", pw.policy_note(report))
        both = "RESULT: 1 setting(s) differ; run with --write while the game is closed to apply\nDEFAULTS: 2 ungoverned setting(s) differ from RSR 7.5.7.15\n"
        self.assertEqual("1 Rotation Solver Reborn setting(s) differ from the policy; 2 Rotation Solver Reborn setting(s) outside the policy differ from RSR 7.5.7.15's defaults",
                         pw.policy_note(both))
        self.assertIsNone(pw.policy_note("RESULT: matches policy\nDEFAULTS: all ungoverned settings at RSR 7.5.7.15 defaults\n"))

    def test_an_audit_that_could_not_run_is_logged_not_noted(self):
        self.assertIsNone(pw.policy_note("RESULT: matches policy\nDEFAULTS: not audited (RSR 7.5.7.15 source not downloadable: offline)\n"))

    LEAD = "Rotation Solver Reborn 7.5.8.3 is installed but the policy was judged on 7.5.8.2"
    GAME = [("pid", 0, 0, 0)]
    DAY = 86400

    def test_the_newest_installed_version_is_found_among_other_folders(self):
        self.assertEqual("7.5.8.2", pw.newest_version(["7.5.7.14", "7.5.8.2", "bak"]))
        self.assertEqual("7.5.10.1", pw.newest_version(["7.5.9.9", "7.5.10.1"]))
        self.assertIsNone(pw.newest_version(["bak"]))
        self.assertTrue(pw.newer("7.5.10.1", "7.5.9.9"))
        self.assertFalse(pw.newer("7.5.8.3", ""))

    def test_the_comparison_verdict_needs_its_line_and_its_exit_code_to_agree(self):
        self.assertEqual(("none", None), pw.compared("release 1 -> 2\nCHANGES: none\n", 0))
        self.assertEqual(("changed", "1 setting added (X)"), pw.compared("release 1 -> 2\n  setting added: X\nCHANGES: 1 setting added (X)\n", 1))
        self.assertEqual(("failed", "no source tag for RSR 2 yet"), pw.compared("CHANGES: not compared (no source tag for RSR 2 yet)\n", 2))
        self.assertEqual(("failed", "the checker gave no verdict"), pw.compared("Traceback (most recent call last):\n", 1))
        self.assertEqual(("failed", "not compared (ValueError: cut"), pw.compared("CHANGES: not compared (ValueError: cut\nshort)\n", 2))
        self.assertEqual("failed", pw.compared("CHANGES: none\n", 1)[0])
        self.assertEqual("failed", pw.compared("CHANGES: 1 setting added (X)\n", 0)[0])

    def test_a_relevant_change_is_a_note_at_once_and_any_other_change_after_the_wait(self):
        self.assertIsNone(pw.update_note("7.5.8.2", "7.5.8.2", "changed", "x", 0, 0, None))
        self.assertIsNone(pw.update_note(None, "7.5.8.2", None, None, 0, 0, None))
        self.assertEqual(self.LEAD + "; to review: 1 setting added (X)", pw.update_note("7.5.8.3", "7.5.8.2", "changed", "1 setting added (X)", 0, 0, None))
        self.assertIsNone(pw.update_note("7.5.8.3", "7.5.8.2", "none", None, pw.REVIEW_AFTER - 1, 0, None))
        self.assertEqual(self.LEAD + "; the review of its changes has waited 7 days", pw.update_note("7.5.8.3", "7.5.8.2", "none", None, pw.REVIEW_AFTER, 0, None))

    def test_a_comparison_that_keeps_failing_becomes_a_note_and_never_hides_what_is_known(self):
        self.assertIsNone(pw.update_note("7.5.8.3", "7.5.8.2", None, None, 0, pw.COMPARE_GRACE - 1, "offline"))
        self.assertEqual(self.LEAD + "; the two could not be compared (offline), so it needs a review",
                         pw.update_note("7.5.8.3", "7.5.8.2", None, None, 0, pw.COMPARE_GRACE, "offline"))
        self.assertEqual(self.LEAD + "; to review: 1 setting added (X)", pw.update_note("7.5.8.3", "7.5.8.2", "changed", "1 setting added (X)", 0, 5, "offline"))
        self.assertEqual(self.LEAD + "; to review: 1 setting added (X); the newest release could not be compared (offline)",
                         pw.update_note("7.5.8.3", "7.5.8.2", "changed", "1 setting added (X)", 0, pw.COMPARE_GRACE, "offline"))
        self.assertEqual(self.LEAD + "; the review of its changes has waited 7 days", pw.update_note("7.5.8.3", "7.5.8.2", "none", None, pw.REVIEW_AFTER, 5, "offline"))

    def update_watch(self, judged, installed, answers):
        """A watch over a temporary policy file, plugin folder and state file; `answers` are what the comparison returns, in
        order, the last one repeating. The comparison runs in place unless a test swaps `spawn`."""
        folder, policy, state = tempfile.mkdtemp(), os.path.join(tempfile.mkdtemp(), "policy.json"), os.path.join(tempfile.mkdtemp(), "state.json")
        for version in installed:
            os.mkdir(os.path.join(folder, version))
        self.judge(policy, judged)
        saved = (pw.RSR_POLICY, pw.RSR_PLUGIN_DIR, pw.set_attention, pw.log)
        self.addCleanup(lambda: [setattr(pw, name, value) for name, value in zip(("RSR_POLICY", "RSR_PLUGIN_DIR", "set_attention", "log"), saved)])
        said = []
        pw.RSR_POLICY, pw.RSR_PLUGIN_DIR, pw.log = policy, folder, said.append
        notes, asked, checks = [], [], []
        pw.set_attention = lambda source, note: (notes if source == "RSRUpdate" else checks).append((source, note))

        def make(state_path=state):
            watch = pw.PolicyWatch(state_path=state_path)
            watch.run = lambda: None
            watch.spawn = lambda work: work()
            watch.compare = lambda judged, newest: (asked.append((judged, newest)), answers[min(len(asked), len(answers)) - 1])[1]
            return watch
        make.checks = checks
        return make, notes, asked, folder, policy, state, said

    @staticmethod
    def judge(policy, version):
        with open(policy, "w") as f:
            json.dump({"judged_on": version}, f)

    def test_the_version_note_follows_the_policy_file_without_a_close(self):
        make, notes, asked, _, policy, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch = make()
        watch.tick(1000.0, games=self.GAME)
        self.assertEqual(1, len(notes))
        self.assertEqual("RSRUpdate", notes[0][0])
        self.assertIn(self.LEAD + "; to review: 1 setting added (X) (noted ", notes[0][1])
        watch.tick(1003.0, games=self.GAME)
        self.assertEqual((1, [("7.5.8.2", "7.5.8.3")]), (len(notes), asked))
        self.judge(policy, "7.5.8.3")
        watch.tick(1006.0, games=self.GAME)
        self.assertEqual(("RSRUpdate", None), notes[-1])
        self.assertFalse(os.path.exists(state))

    def test_a_release_with_nothing_relevant_waits_seven_days_from_the_first_unreviewed_one(self):
        make, notes, asked, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None), ("none", None), ("changed", "1 rotation option added (SMN_Reborn X)")])
        watch = make()
        watch.tick(1000.0, games=[])
        self.assertEqual([("RSRUpdate", None)], notes)
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        watch.tick(1000.0 + 3 * self.DAY, games=[])
        self.assertEqual((1, 2), (len(notes), len(asked)))
        watch.tick(1000.0 + pw.REVIEW_AFTER - 1, games=[])
        self.assertEqual(1, len(notes))
        watch.tick(1000.0 + pw.REVIEW_AFTER, games=[])
        self.assertIn("7.5.8.4 is installed but the policy was judged on 7.5.8.2; the review of its changes has waited 7 days", notes[-1][1])
        os.mkdir(os.path.join(folder, "7.5.8.5"))
        watch.tick(1000.0 + pw.REVIEW_AFTER + 4, games=[])
        self.assertIn("7.5.8.5 is installed but the policy was judged on 7.5.8.2; to review: 1 rotation option added (SMN_Reborn X)", notes[-1][1])
        self.assertEqual(3, len(asked))

    def test_a_review_that_stops_short_of_the_installed_version_keeps_that_versions_own_wait(self):
        make, notes, _, folder, policy, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None)])
        watch = make()
        watch.tick(1000.0, games=[])
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        watch.tick(1000.0 + 3 * self.DAY, games=[])
        self.judge(policy, "7.5.8.3")
        watch.tick(1000.0 + 7 * self.DAY, games=[])
        watch.tick(1000.0 + 10 * self.DAY - 1, games=[])
        self.assertEqual([("RSRUpdate", None)], notes)
        watch.tick(1000.0 + 10 * self.DAY, games=[])
        self.assertIn("7.5.8.4 is installed but the policy was judged on 7.5.8.3; the review of its changes has waited 7 days", notes[-1][1])

    def test_a_failed_comparison_is_retried_and_noted_only_while_it_keeps_failing(self):
        make, notes, asked, _, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("failed", "offline"), ("failed", "offline"), ("failed", "offline"), ("none", None)])
        watch = make()
        watch.tick(1000.0, games=self.GAME)
        watch.tick(1000.0 + pw.COMPARE_RETRY - 1, games=self.GAME)
        self.assertEqual(([("RSRUpdate", None)], 1), (notes, len(asked)))
        watch.tick(1000.0 + pw.COMPARE_RETRY, games=self.GAME)
        self.assertEqual((1, 2), (len(notes), len(asked)))
        watch.tick(1000.0 + pw.COMPARE_GRACE, games=self.GAME)
        self.assertIn("the two could not be compared (offline), so it needs a review", notes[-1][1])
        watch.tick(1000.0 + pw.COMPARE_GRACE + pw.COMPARE_RETRY, games=self.GAME)
        self.assertEqual((("RSRUpdate", None), 4), (notes[-1], len(asked)))

    def test_a_standing_note_stays_while_a_newer_release_cannot_be_compared(self):
        make, notes, _, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)"), ("failed", "offline")])
        watch = make()
        watch.tick(1000.0, games=self.GAME)
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        watch.tick(2000.0, games=self.GAME)
        self.assertIn("7.5.8.4 is installed but the policy was judged on 7.5.8.2; to review: 1 setting added (X) (noted ", notes[-1][1])
        watch.tick(2000.0 + pw.COMPARE_GRACE, games=self.GAME)
        self.assertIn("to review: 1 setting added (X); the newest release could not be compared (offline) (noted ", notes[-1][1])
        self.assertTrue(all(note for _, note in notes))

    def test_a_weekly_note_stays_while_a_newer_release_cannot_be_compared(self):
        make, notes, _, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None), ("failed", "offline")])
        watch = make()
        watch.tick(1000.0, games=[])
        watch.tick(1000.0 + pw.REVIEW_AFTER, games=[])
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        watch.tick(1000.0 + pw.REVIEW_AFTER + 60, games=[])
        self.assertIn("7.5.8.4 is installed but the policy was judged on 7.5.8.2; the review of its changes has waited 7 days", notes[-1][1])
        self.assertEqual(1, sum(1 for _, note in notes if note is None))

    def test_a_plugin_folder_without_a_version_is_waited_out_before_the_note_is_dropped(self):
        make, notes, asked, folder, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch = make()
        watch.tick(1000.0, games=self.GAME)
        os.rmdir(os.path.join(folder, "7.5.8.3"))
        watch.tick(1004.0, games=self.GAME)
        watch.tick(1000.0 + pw.ABSENT_GRACE - 1, games=self.GAME)
        self.assertEqual(1, len(notes))
        os.mkdir(os.path.join(folder, "7.5.8.3"))
        watch.tick(1000.0 + pw.ABSENT_GRACE + 60, games=self.GAME)
        self.assertEqual((1, 1), (len(notes), len(asked)))
        os.rmdir(os.path.join(folder, "7.5.8.3"))
        watch.tick(5000.0, games=self.GAME)
        watch.tick(5000.0 + pw.ABSENT_GRACE, games=self.GAME)
        self.assertEqual(("RSRUpdate", None), notes[-1])
        self.assertFalse(os.path.exists(state))

    def test_a_restart_keeps_the_wait_the_verdict_and_the_time_on_the_note(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None)])
        make().tick(1000.0, games=[])
        with open(state) as f:
            self.assertEqual({"7.5.8.3": 1000.0}, json.load(f)["seen"])
        self.assertEqual(["state.json"], os.listdir(os.path.dirname(state)))
        make().tick(1000.0 + pw.REVIEW_AFTER, games=[])
        first = notes[-1][1]
        self.assertIn("has waited 7 days (noted ", first)
        # the moment is the one the note was first worded at, not the one it is shown at
        import attention
        self.assertTrue(first.endswith(f"(noted {attention.kept(datetime.datetime.fromtimestamp(1000.0 + pw.REVIEW_AFTER))})"), first)
        make().tick(1000.0 + pw.REVIEW_AFTER + 7200, games=[])
        self.assertEqual((first, 1), (notes[-1][1], len(asked)))

    def test_a_state_file_that_cannot_be_written_costs_one_comparison_not_one_per_pass(self):
        make, notes, asked, _, _, state, said = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None)])
        watch = make(state_path=os.path.join(os.path.dirname(state), "missing", "state.json"))
        for step in range(4):
            watch.tick(1000.0 + 4 * step, games=[])
        self.assertEqual(1, len(asked))
        self.assertEqual(1, sum("could not be written" in line for line in said))
        watch.tick(1000.0 + pw.REVIEW_AFTER, games=[])
        self.assertIn("has waited 7 days", notes[-1][1])

    def test_an_unreadable_or_misshapen_state_file_starts_the_wait_now_instead_of_failing(self):
        for damaged in ("{not json", "[]", '{"judged_on": 5}', '{"judged_on": "7.5.8.2", "seen": {"7.5.8.3": "soon"}, "verdict": "none", "failure": {"newest": 3}, "noted": 1}'):
            make, notes, _, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None)])
            with open(state, "w") as f:
                f.write(damaged)
            make().tick(5000.0, games=[])
            with open(state) as f:
                self.assertEqual({"7.5.8.3": 5000.0}, json.load(f)["seen"])
            self.assertEqual([("RSRUpdate", None)], notes)

    def test_times_from_a_clock_that_was_ahead_do_not_hold_the_wait_or_the_retries_up(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("failed", "offline")])
        with open(state, "w") as f:
            json.dump({"judged_on": "7.5.8.2", "seen": {"7.5.8.3": 9e9},
                       "failure": {"newest": "7.5.8.3", "lists": pw.lists_mark({}), "since": 9e9, "at": 9e9, "why": "offline"}}, f)
        watch = make()
        watch.tick(1000.0, games=[])
        self.assertEqual(0, len(asked))
        watch.tick(1000.0 + pw.COMPARE_RETRY, games=[])
        self.assertEqual(1, len(asked))
        watch.tick(1000.0 + pw.COMPARE_GRACE, games=[])
        self.assertIn("could not be compared (offline)", notes[-1][1])

    def test_the_comparison_runs_off_the_loop_and_only_one_at_a_time(self):
        make, notes, asked, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)"), ("none", None)])
        watch, waiting = make(), []
        watch.spawn = waiting.append
        watch.tick(1000.0, games=self.GAME)
        watch.tick(1004.0, games=self.GAME)
        self.assertEqual((1, 0, [("RSRUpdate", None)]), (len(waiting), len(asked), notes))
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        watch.tick(1008.0, games=self.GAME)
        self.assertEqual(1, len(waiting))
        waiting.pop()()
        watch.tick(1012.0, games=self.GAME)
        self.assertEqual((1, 2), (len(waiting), len(notes)))
        watch.tick(1016.0, games=self.GAME)
        self.assertEqual(1, len(waiting))
        waiting.pop()()
        watch.tick(1020.0, games=self.GAME)
        self.assertEqual([("7.5.8.2", "7.5.8.3"), ("7.5.8.2", "7.5.8.4")], asked)
        self.assertEqual((0, ("RSRUpdate", None)), (len(waiting), notes[-1]))

    def test_the_checker_is_run_with_both_versions_and_any_failure_to_run_it_is_a_verdict(self):
        make, _, _, _, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None)])
        watch, calls = pw.PolicyWatch(state_path=os.path.join(tempfile.mkdtemp(), "state.json")), []
        saved = pw.subprocess.run
        self.addCleanup(lambda: setattr(pw.subprocess, "run", saved))

        class Done:
            stdout, returncode = "CHANGES: none\n", 0
        pw.subprocess.run = lambda cmd, **kw: (calls.append(cmd), Done)[1]
        self.assertEqual(("none", None), watch.compare("7.5.8.2", "7.5.8.3"))
        self.assertEqual([pw.RSR_CHECK, "--release-changes", "7.5.8.2", "7.5.8.3"], calls[0][1:])

        def broken(cmd, **kw):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        pw.subprocess.run = broken
        self.assertEqual("failed", watch.compare("7.5.8.2", "7.5.8.3")[0])

    def test_a_fault_in_the_version_check_leaves_the_review_note_alone_and_costs_no_second_comparison(self):
        make, notes, asked, _, _, _, said = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch, tries, sound = make(), [], pw.update_note
        self.addCleanup(lambda: setattr(pw, "update_note", sound))
        watch.tick(1000.0, games=[])
        self.assertEqual((1, [("RSRCheck", None)]), (len(notes), make.checks))

        def broken(*args):
            tries.append(1)
            raise RuntimeError(f"boom {len(tries)}")
        pw.update_note = broken
        for step in range(1, 6):
            watch.tick(1000.0 + 4 * step, games=[])
        self.assertEqual((1, 1, 1), (len(tries), len(notes), sum("the check failed" in line for line in said)))
        watch.tick(1004.0 + pw.COMPARE_RETRY, games=[])
        self.assertEqual((2, 1, 1), (len(tries), len(notes), len(make.checks)))
        watch.tick(1004.0 + pw.COMPARE_GRACE, games=[])
        watch.tick(1004.0 + pw.COMPARE_GRACE + pw.COMPARE_RETRY, games=[])
        self.assertEqual(2, len(make.checks))
        self.assertIn("the check for Rotation Solver Reborn updates keeps failing (RuntimeError('boom ", make.checks[-1][1])
        pw.update_note = sound
        watch.tick(1004.0 + pw.COMPARE_GRACE + 2 * pw.COMPARE_RETRY, games=[])
        self.assertEqual((("RSRCheck", None), 1, 1), (make.checks[-1], len(notes), len(asked)))
        self.assertEqual(1, sum("works again" in line for line in said))

    def test_a_fault_right_after_a_verdict_arrives_does_not_lose_the_verdict(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch, sound = make(), pw.update_note
        self.addCleanup(lambda: setattr(pw, "update_note", sound))

        def broken(*args):
            raise RuntimeError("boom")
        pw.update_note = broken
        watch.tick(1000.0, games=[])
        with open(state) as f:
            self.assertEqual("changed", json.load(f)["verdict"]["outcome"])
        pw.update_note = sound
        watch.tick(1000.0 + pw.COMPARE_RETRY, games=[])
        self.assertEqual(1, len(asked))
        self.assertIn("to review: 1 setting added (X)", notes[-1][1])

    def test_a_clock_set_back_after_a_fault_or_an_empty_folder_does_not_postpone_them(self):
        make, notes, asked, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch, sound = make(), pw.update_note
        self.addCleanup(lambda: setattr(pw, "update_note", sound))

        def broken(*args):
            raise RuntimeError("boom")
        pw.update_note = broken
        watch.tick(90000.0, games=[])
        pw.update_note = sound
        watch.tick(1000.0, games=[])
        watch.tick(1000.0 + pw.COMPARE_RETRY, games=[])
        self.assertIn("to review: 1 setting added (X)", notes[-1][1])
        os.rmdir(os.path.join(folder, "7.5.8.3"))
        watch.tick(90000.0, games=[])
        watch.tick(2000.0, games=[])
        watch.tick(2000.0 + pw.ABSENT_GRACE, games=[])
        self.assertEqual(("RSRUpdate", None), notes[-1])

    def test_a_note_about_failing_comparisons_stays_when_a_newer_release_fails_too(self):
        make, notes, asked, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("failed", "offline")])
        watch = make()
        watch.tick(1000.0, games=[])
        watch.tick(1000.0 + pw.COMPARE_GRACE + 600, games=[])
        self.assertIn("7.5.8.3 is installed but the policy was judged on 7.5.8.2; the two could not be compared (offline)", notes[-1][1])
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        watch.tick(1000.0 + pw.COMPARE_GRACE + 604, games=[])
        self.assertIn("7.5.8.4 is installed but the policy was judged on 7.5.8.2; the two could not be compared (offline)", notes[-1][1])
        self.assertEqual(1, sum(1 for _, note in notes if note is None))
        self.assertEqual(("7.5.8.2", "7.5.8.4"), asked[-1])

    def test_a_verdict_for_the_release_before_is_kept_when_a_newer_one_arrived_meanwhile(self):
        make, notes, asked, folder, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)"), ("failed", "no source tag yet")])
        watch, waiting = make(), []
        watch.spawn = waiting.append
        watch.tick(1000.0, games=self.GAME)
        os.mkdir(os.path.join(folder, "7.5.8.4"))
        waiting.pop()()
        watch.tick(1004.0, games=self.GAME)
        self.assertIn("7.5.8.4 is installed but the policy was judged on 7.5.8.2; to review: 1 setting added (X) (noted ", notes[-1][1])
        self.assertEqual("7.5.8.3", watch.state["verdict"]["newest"])
        waiting.pop()()
        watch.tick(1008.0, games=self.GAME)
        self.assertEqual([("7.5.8.2", "7.5.8.3"), ("7.5.8.2", "7.5.8.4")], asked)
        self.assertEqual(2, len(notes))
        watch.tick(1008.0 + pw.COMPARE_GRACE, games=self.GAME)
        waiting.pop()()
        watch.tick(1012.0 + pw.COMPARE_GRACE, games=self.GAME)
        self.assertIn("to review: 1 setting added (X); the newest release could not be compared (no source tag yet) (noted ", notes[-1][1])

    def test_a_note_that_could_not_be_written_is_tried_again_until_it_is(self):
        make, notes, asked, _, _, _, said = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch, refused = make(), []
        recorder = pw.set_attention

        def unwritable(source, note):
            if source == "RSRUpdate" and len(refused) < 2:
                refused.append(note)
                return False
            return recorder(source, note)
        pw.set_attention = unwritable
        watch.tick(1000.0, games=[])
        watch.tick(1004.0, games=[])
        self.assertEqual((2, 0), (len(refused), len(notes)))
        watch.tick(1008.0, games=[])
        self.assertIn("to review: 1 setting added (X)", notes[-1][1])
        self.assertEqual((1, 1), (len(asked), sum("could not be written" in line for line in said)))

    def test_after_a_night_off_a_failure_counts_again_only_once_a_try_of_this_run_failed(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("failed", "offline")])
        stored = {"judged_on": "7.5.8.2", "seen": {"7.5.8.3": 1000.0},
                  "failure": {"newest": "7.5.8.3", "lists": pw.lists_mark({"judged_on": "7.5.8.2"}), "since": 1000.0, "at": 1000.0, "why": "offline"}}
        with open(state, "w") as f:
            json.dump(stored, f)
        watch, waiting = make(), []
        watch.spawn = waiting.append
        watch.tick(1000.0 + 10 * 3600, games=[])
        self.assertEqual(([("RSRUpdate", None)], 1), (notes, len(waiting)))
        waiting.pop()()
        watch.tick(1004.0 + 10 * 3600, games=[])
        self.assertIn("the two could not be compared (offline), so it needs a review", notes[-1][1])
        with open(state) as f:
            stored = json.load(f)
        self.assertTrue(stored["failure"]["told"])
        again, waiting = make(), []
        again.spawn = waiting.append
        again.tick(1004.0 + 20 * 3600, games=[])
        self.assertIn("the two could not be compared (offline), so it needs a review", notes[-1][1])
        self.assertEqual(1, sum(1 for _, note in notes if note is None))

    def test_a_failure_counts_as_told_only_once_its_note_was_written(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("failed", "offline")])
        watch, recorder, refuse = make(), pw.set_attention, [True]
        pw.set_attention = lambda source, note: False if refuse[0] and source == "RSRUpdate" and note else recorder(source, note)
        watch.tick(1000.0, games=[])
        watch.tick(1000.0 + pw.COMPARE_GRACE, games=[])
        with open(state) as f:
            self.assertFalse(json.load(f)["failure"]["told"])
        refuse[0] = False
        watch.tick(1004.0 + pw.COMPARE_GRACE, games=[])
        self.assertIn("could not be compared (offline)", notes[-1][1])
        with open(state) as f:
            self.assertTrue(json.load(f)["failure"]["told"])

    def test_a_stored_note_about_a_failing_comparison_counts_as_told_and_a_try_stays_recent_for_three_retries(self):
        make, notes, _, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("failed", "offline")])
        stored = {"judged_on": "7.5.8.2", "seen": {"7.5.8.3": 1000.0}, "noted": "x; the two could not be compared (offline), so it needs a review", "noted_at": 5000.0,
                  "failure": {"newest": "7.5.8.3", "lists": pw.lists_mark({"judged_on": "7.5.8.2"}), "since": 1000.0, "at": 5000.0, "why": "offline"}}
        with open(state, "w") as f:
            json.dump(stored, f)
        watch = make()
        watch.spawn = lambda work: None
        watch.tick(5000.0 + 10 * 3600, games=[])
        self.assertIn("could not be compared (offline)", notes[-1][1])
        del stored["noted"], stored["noted_at"]
        for age, expected in ((pw.RECENT_TRY, True), (pw.RECENT_TRY + 1, False)):
            with open(state, "w") as f:
                json.dump(stored, f)
            fresh = make()
            fresh.spawn = lambda work: None
            fresh.tick(5000.0 + age, games=[])
            self.assertEqual(expected, bool(notes[-1][1]), age)

    def test_the_policy_note_is_written_again_until_the_notes_file_takes_it(self):
        make, _, _, _, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.2"], [("none", None)])
        watch, written, refuse = pw.PolicyWatch(state_path=os.path.join(tempfile.mkdtemp(), "state.json")), [], [True]
        saved = pw.subprocess.run
        self.addCleanup(lambda: setattr(pw.subprocess, "run", saved))

        class Done:
            stdout, returncode = "RESULT: 2 setting(s) differ; run with --write while the game is closed to apply\n", 1
        pw.subprocess.run = lambda cmd, **kw: Done
        pw.set_attention = lambda source, note: False if refuse[0] and source == "RSR" else written.append((source, note))
        watch.run()
        watch.tick(1000.0, games=self.GAME)
        self.assertEqual([], [w for w in written if w[0] == "RSR"])
        refuse[0] = False
        watch.tick(1004.0, games=self.GAME)
        watch.tick(1008.0, games=self.GAME)
        drift = [w for w in written if w[0] == "RSR"]
        self.assertEqual(1, len(drift))
        self.assertIn("2 Rotation Solver Reborn setting(s) differ from the policy (noted ", drift[0][1])

    def test_notes_are_swapped_in_whole_and_the_other_sources_keep_theirs(self):
        import attention
        path = os.path.join(tempfile.mkdtemp(), "attention.txt")
        self.assertTrue(attention.set_attention("Boot", "a boot wedged on Dec 3 at 10:02 AM", path))
        self.assertTrue(attention.set_attention("RSRUpdate", "a review waits (noted Dec 3 at 10:03 AM)", path))
        with open(path) as f:
            self.assertEqual("Boot: a boot wedged on Dec 3 at 10:02 AM\nRSRUpdate: a review waits (noted Dec 3 at 10:03 AM)\n", f.read())
        self.assertTrue(attention.set_attention("Boot", None, path))
        self.assertEqual(["attention.txt"], os.listdir(os.path.dirname(path)))
        self.assertTrue(attention.set_attention("RSRUpdate", None, path))
        self.assertEqual([], os.listdir(os.path.dirname(path)))
        with open(path, "w") as f:
            f.write("Boot: kept\n")
        self.assertFalse(attention.set_attention("Boot", "x", os.path.join(path, "under-a-file", "attention.txt")))
        with open(path) as f:
            self.assertEqual("Boot: kept\n", f.read())

    def test_a_policy_file_without_a_usable_version_changes_nothing_and_becomes_a_fault_if_it_stays(self):
        make, notes, asked, _, policy, state, said = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch = make()
        watch.tick(1000.0, games=[])
        with open(state) as f:
            before = f.read()
        for bad in ('{"judged_on": ""}', '{"judged_on": "7.5.8.x"}', "[]", "{half"):
            with open(policy, "w") as f:
                f.write(bad)
            watch.tick(1004.0, games=[])
            watch.tick(1004.0 + pw.POLICY_SETTLE - 1, games=[])
        with open(state) as f:
            self.assertEqual(before, f.read())
        self.assertEqual((1, 1, 0), (len(notes), len(asked), sum("the check failed" in line for line in said)))
        watch.tick(1004.0 + pw.POLICY_SETTLE, games=[])
        watch.tick(1008.0 + pw.POLICY_SETTLE, games=[])
        self.assertEqual(1, sum("the policy file cannot be used" in line for line in said))
        watch.tick(1004.0 + pw.POLICY_SETTLE + pw.COMPARE_GRACE, games=[])
        self.assertIn("keeps failing", make.checks[-1][1])
        self.judge(policy, "7.5.8.2")
        watch.tick(1008.0 + pw.POLICY_SETTLE + pw.COMPARE_GRACE, games=[])
        self.assertEqual((("RSRCheck", None), 1, 1), (make.checks[-1], len(notes), len(asked)))
        self.assertEqual(1, sum("works again" in line for line in said))

    def test_a_verdict_stands_only_for_the_checker_that_gave_it(self):
        first, second = (os.path.join(tempfile.mkdtemp(), "check.py") for _ in range(2))
        for path, body in ((first, "a"), (second, "a longer one")):
            with open(path, "w") as f:
                f.write(body)
        self.assertEqual(pw.lists_mark({}, checker=first), pw.lists_mark({"judged_on": "1"}, checker=first))
        self.assertNotEqual(pw.lists_mark({}, checker=first), pw.lists_mark({}, checker=second))
        self.assertNotEqual(pw.lists_mark({}, checker=first), pw.lists_mark({"enabled_actions": {"WAR": {}}}, checker=first))
        self.assertEqual(12, len(pw.lists_mark({}, checker=os.path.join(tempfile.mkdtemp(), "none.py"))))

    def test_a_log_or_a_notes_file_that_raises_cannot_take_the_loop_down(self):
        make, notes, asked, _, _, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch, sound = make(), pw.update_note
        self.addCleanup(lambda: setattr(pw, "update_note", sound))

        def raising(*args):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        pw.log, pw.set_attention, pw.update_note = raising, raising, raising
        watch.tick(1000.0, games=[])
        watch.tick(1000.0 + pw.COMPARE_GRACE, games=[])
        pw.update_note = sound
        watch.tick(1000.0 + pw.COMPARE_GRACE + pw.COMPARE_RETRY, games=[])
        self.assertEqual(1, len(asked))
        self.assertIs(False, watch.shown)

    def test_a_change_to_the_policys_action_lists_asks_for_the_comparison_again(self):
        make, notes, asked, _, policy, _, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None), ("changed", "1 movement action change (X)")])
        watch = make()
        watch.tick(1000.0, games=[])
        watch.tick(1004.0, games=[])
        self.assertEqual(1, len(asked))
        with open(policy, "w") as f:
            json.dump({"judged_on": "7.5.8.2", "enabled_actions": {"WAR": {"7386": "Onslaught"}}}, f)
        watch.tick(1008.0, games=[])
        self.assertEqual(2, len(asked))
        self.assertIn("to review: 1 movement action change (X)", notes[-1][1])
        watch.tick(1012.0, games=[])
        self.assertEqual(2, len(asked))

    def test_a_thread_that_cannot_start_counts_as_a_failed_comparison_and_is_tried_again(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        watch, sound = make(), None

        def no_thread(work):
            raise RuntimeError("can't start new thread")
        sound, watch.spawn = watch.spawn, no_thread
        watch.tick(1000.0, games=[])
        with open(state) as f:
            self.assertIn("the comparison could not start", json.load(f)["failure"]["why"])
        watch.spawn = sound
        watch.tick(1000.0 + pw.COMPARE_RETRY, games=[])
        self.assertIn("to review: 1 setting added (X)", notes[-1][1])

    def test_numbers_no_clock_can_show_and_verdicts_without_their_text_are_dropped_from_the_state_file(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("changed", "1 setting added (X)")])
        with open(state, "w") as f:
            f.write('{"judged_on": "7.5.8.2", "seen": {"7.5.8.3": NaN, "7.5.8.1": -Infinity, "7.5.8.0": true}, '
                    '"verdict": {"newest": "7.5.8.3", "outcome": "changed", "detail": null}, "noted": "old", "noted_at": 1e400}')
        watch = make()
        watch.tick(5000.0, games=[])
        self.assertEqual({"7.5.8.3": 5000.0}, watch.state["seen"])
        self.assertEqual(1, len(asked))
        self.assertIn("to review: 1 setting added (X) (noted ", notes[-1][1])
        watch.state["noted_at"] = 1e300
        watch.shown = False
        watch.tick(5004.0, games=[])
        self.assertIn("to review: 1 setting added (X) (noted ", notes[-1][1])

    def test_a_comparison_that_raises_still_comes_back_as_a_failed_verdict(self):
        make, notes, asked, _, _, state, _ = self.update_watch("7.5.8.2", ["7.5.8.3"], [("none", None)])
        watch, tries = make(), []

        def broken(judged, newest):
            tries.append(1)
            raise RuntimeError("boom")
        watch.compare = broken
        watch.tick(1000.0, games=[])
        watch.tick(1004.0, games=[])
        watch.tick(1000.0 + pw.COMPARE_RETRY, games=[])
        self.assertEqual(2, len(tries))
        with open(state) as f:
            self.assertIn("the comparison raised RuntimeError('boom')", json.load(f)["failure"]["why"])

    def test_the_watch_checks_once_per_close_after_the_file_settled_and_once_per_launch(self):
        watch = pw.PolicyWatch()
        runs = []
        watch.run = lambda: runs.append(1)
        watch.guarded_update = lambda now: None   # the version note has its own tests; this one must not reach the real files
        watch.tick(1000.0, games=[("pid", 0, 0, 0)])   # already running when the watcher starts: no launch seen
        watch.tick(1010.0, games=[])
        watch.tick(1010.0 + pw.POLICY_AFTER - 1, games=[])
        self.assertEqual(runs, [])
        watch.tick(1010.0 + pw.POLICY_AFTER, games=[])
        watch.tick(1100.0, games=[])
        self.assertEqual(runs, [1])
        watch.tick(1200.0, games=[("pid", 0, 0, 0)])
        watch.tick(1204.0, games=[("pid", 0, 0, 0)])
        self.assertEqual(runs, [1, 1])
        watch.tick(1300.0, games=[])
        watch.tick(1300.0 + pw.POLICY_AFTER, games=[])
        self.assertEqual(runs, [1, 1, 1])


class HangDetection(unittest.TestCase):
    def test_the_diag_name_carries_the_start_time(self):
        self.assertEqual(datetime.datetime(2026, 9, 6, 0, 25, 25).timestamp(), pw.diag_start_time("iinact-20260906-002525-364.log"))
        self.assertEqual(datetime.datetime(2026, 9, 6, 0, 25, 25).timestamp(), pw.diag_start_time("helper-20260906-002525-364.log"))
        self.assertIsNone(pw.diag_start_time("notes-20260906-002525-364.log"))

    def test_a_diag_file_is_matched_to_the_game_that_started_with_it(self):
        starts = {26844: 1000.0, 28015: 1240.0}
        self.assertEqual(26844, pw.match_game(1005.0, starts))
        self.assertEqual(28015, pw.match_game(1230.0, starts))
        self.assertIsNone(pw.match_game(1120.0, starts))

    def test_silence_after_heartbeats_is_a_hang(self):
        self.assertTrue(pw.hang_verdict(file_age=200, has_heartbeat=True, last_line="[00:32:01.952] heartbeat: ..."))

    def test_recent_writes_or_no_heartbeat_yet_are_not(self):
        self.assertFalse(pw.hang_verdict(file_age=40, has_heartbeat=True, last_line="heartbeat"))
        self.assertFalse(pw.hang_verdict(file_age=500, has_heartbeat=False, last_line="[00:25:41] unscrambler: ..."))

    def test_the_threshold_follows_the_plugins_own_beat_spacing(self):
        five = "[14:00:00.001] heartbeat: a\n[14:00:05.002] heartbeat: b\n"
        minute = "[14:00:00.001] heartbeat: a\n[14:01:00.002] heartbeat: b\n"
        self.assertEqual(20, pw.beat_threshold(five))
        self.assertEqual(150, pw.beat_threshold(minute))
        self.assertEqual(150, pw.beat_threshold("[14:00:00.001] heartbeat: only one\n"))
        self.assertEqual(20, pw.beat_threshold("[23:59:58.000] heartbeat: a\n[00:00:03.000] heartbeat: b\n"))

    def test_a_fast_beat_makes_a_short_silence_a_hang(self):
        self.assertTrue(pw.hang_verdict(file_age=25, has_heartbeat=True, last_line="[14:00:05.002] heartbeat: b", threshold=20))
        self.assertFalse(pw.hang_verdict(file_age=12, has_heartbeat=True, last_line="[14:00:05.002] heartbeat: b", threshold=20))

    def test_the_timer_threads_stall_lines_count_even_though_they_keep_the_file_fresh(self):
        self.assertFalse(pw.hang_verdict(file_age=1, has_heartbeat=True, last_line="[14:00:17.0] frame loop stalled 17s; gc 1/1/1", threshold=20))
        self.assertTrue(pw.hang_verdict(file_age=1, has_heartbeat=True, last_line="[14:00:26.0] frame loop stalled 26s; gc 1/1/1", threshold=20))
        self.assertFalse(pw.hang_verdict(file_age=1, has_heartbeat=True, last_line="[14:00:40.0] frame loop resumed", threshold=20))

    def test_stall_reports_that_stop_mean_the_whole_process_is_held(self):
        last = "[10:53:38.601] frame loop stalled 6s; gc 411/117/14, pool busy 6, queued 0"
        self.assertFalse(pw.hang_verdict(file_age=4, has_heartbeat=False, last_line=last, threshold=150))
        self.assertFalse(pw.hang_verdict(file_age=19, has_heartbeat=False, last_line=last, threshold=150))
        self.assertTrue(pw.hang_verdict(file_age=20, has_heartbeat=False, last_line=last, threshold=150))
        self.assertFalse(pw.hang_verdict(file_age=500, has_heartbeat=False, last_line="[10:53:32.635] XIV Helper 0.1.0.0 loaded, pid 492", threshold=150))

    def test_a_launch_frozen_during_plugin_loading_is_reported_with_the_whole_stall(self):
        import tempfile, time
        d = tempfile.mkdtemp()
        started = time.time() - 60
        path = os.path.join(d, "helper-%s-492.log" % datetime.datetime.fromtimestamp(started).strftime("%Y%m%d-%H%M%S"))
        with open(path, "w") as f:
            f.write("[10:53:32.635] XIV Helper 0.1.0.0 loaded, pid 492\n[10:53:34.825] frame loop stalled 2s; gc 267/58/13, pool busy 28, queued 0\n"
                    "[10:53:38.601] frame loop stalled 6s; gc 411/117/14, pool busy 6, queued 0\n")
        now = time.time()
        os.utime(path, (now - 30, now - 30))
        watch = pw.HangWatch(d)
        hangs = []
        watch.on_hang = lambda pid, age, name: hangs.append((pid, round(age)))
        watch.tick(now, [(9930, started, 99.0, "cmd")])
        watch.tick(now + 4, [(9930, started, 99.0, "cmd")])
        self.assertEqual([(9930, 36)], hangs)

    def test_a_stall_that_ends_on_its_own_takes_the_report_back(self):
        import tempfile, time
        d = tempfile.mkdtemp()
        started = time.time() - 600
        path = os.path.join(d, "helper-%s-364.log" % datetime.datetime.fromtimestamp(started).strftime("%Y%m%d-%H%M%S"))
        with open(path, "w") as f:
            f.write("[14:00:00.0] heartbeat: a\n[14:00:05.0] heartbeat: b\n[14:00:31.0] frame loop stalled 26s; gc 1/1/1\n")
        watch = pw.HangWatch(d)
        hangs, recovered = [], []
        watch.on_hang = lambda pid, age, name: hangs.append(pid)
        watch.on_recover = lambda pid, name: recovered.append(pid)
        games = [(26844, started, 99.0, "cmd")]
        watch.tick(time.time(), games)
        with open(path, "a") as f:
            f.write("[14:00:12.0] frame loop resumed\n[14:00:15.0] heartbeat: c\n")
        watch.tick(time.time(), games)
        self.assertEqual(([26844], [26844]), (hangs, recovered))
        self.assertEqual(set(), watch.reported)

    def test_a_plugin_switched_off_on_purpose_is_not_a_hang(self):
        self.assertFalse(pw.hang_verdict(file_age=500, has_heartbeat=True, last_line="[23:41:56.973] unloading"))
        self.assertFalse(pw.hang_verdict(file_age=500, has_heartbeat=True, last_line="[23:41:56.973] plugin unloading"))

    def test_the_watch_reports_a_frozen_window_once_and_leaves_the_healthy_one_alone(self):
        import tempfile, time
        d = tempfile.mkdtemp()
        started = time.time() - 600
        frozen = os.path.join(d, "helper-%s-364.log" % datetime.datetime.fromtimestamp(started).strftime("%Y%m%d-%H%M%S"))
        with open(frozen, "w") as f:
            f.write("[x] XIV Helper 0.1.0.0 loaded, pid 364\n[x] heartbeat: logged in True; territory 130\n")
        os.utime(frozen, (started + 60, started + 60))
        healthy = os.path.join(d, "helper-%s-2632.log" % datetime.datetime.fromtimestamp(started + 100).strftime("%Y%m%d-%H%M%S"))
        with open(healthy, "w") as f:
            f.write("[x] heartbeat: logged in True; territory 130\n")
        watch = pw.HangWatch(d)
        hangs = []
        watch.on_hang = lambda pid, age, name: hangs.append(pid)
        games = [(26844, started, 99.0, "cmd"), (28015, started + 100, 40.0, "cmd")]
        watch.tick(time.time(), games)
        watch.tick(time.time(), games)
        self.assertEqual([26844], hangs)


class WaitingBuild(unittest.TestCase):
    def test_only_plugins_with_a_build_waiting_are_named(self):
        text = '{"IINACT": {"installed_sha": "a"}, "Browsingway": {"pending_install": {"sha": "b"}}, "seeded": true}'
        self.assertEqual(["Browsingway"], pw.pending_builds(text))
        self.assertEqual([], pw.pending_builds("not json"))
        self.assertEqual([], pw.pending_builds("[1, 2]"))

    def test_the_sync_runs_once_the_game_has_been_gone_a_few_seconds(self):
        self.assertFalse(pw.nudge_due(1, 60, ["Browsingway"], None))
        self.assertFalse(pw.nudge_due(0, 3, ["Browsingway"], None))
        self.assertFalse(pw.nudge_due(0, 60, [], None))
        self.assertTrue(pw.nudge_due(0, 8, ["Browsingway"], None))

    def test_a_build_that_still_waits_is_not_retried_every_tick(self):
        self.assertFalse(pw.nudge_due(0, 60, ["Browsingway"], 30))
        self.assertTrue(pw.nudge_due(0, 700, ["Browsingway"], 600))

    def test_the_watch_nudges_once_and_never_while_a_game_runs(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        with open(path, "w") as f:
            f.write('{"Browsingway": {"pending_install": {"sha": "b"}}}')
        nudge = pw.InstallNudge(path)
        ran = []
        nudge.run = lambda pending: ran.append(pending)
        game = [(26630, 0.0, 50.0, "cmd")]
        nudge.tick(1000.0, game)
        nudge.tick(1004.0, [])
        nudge.tick(1008.0, [])
        self.assertEqual([], ran)
        nudge.tick(1012.0, [])
        nudge.tick(1016.0, [])
        self.assertEqual([["Browsingway"]], ran)
        nudge.tick(1020.0, game)
        nudge.tick(1024.0, [])
        nudge.tick(1040.0, [])
        self.assertEqual([["Browsingway"]], ran)


class StaleServer(unittest.TestCase):
    def test_a_running_game_is_never_touched(self):
        self.assertFalse(pw.stale_server_verdict(1, 500, True, [900], 400))

    def test_a_normal_exit_gets_time_to_take_its_own_server_down(self):
        self.assertFalse(pw.stale_server_verdict(0, 25, False, [900], 400))
        self.assertTrue(pw.stale_server_verdict(0, 31, False, [900], 400))

    def test_a_force_quit_is_swept_sooner(self):
        self.assertFalse(pw.stale_server_verdict(0, 3, True, [900], 400))
        self.assertTrue(pw.stale_server_verdict(0, 5, True, [900], 400))

    def test_a_launch_in_progress_is_left_alone(self):
        self.assertFalse(pw.stale_server_verdict(0, 60, True, [900], 5))
        self.assertFalse(pw.stale_server_verdict(0, 60, True, [20], 20))

    def test_nothing_to_sweep_without_a_server(self):
        self.assertFalse(pw.stale_server_verdict(0, 60, True, [], None))

    def test_a_log_cut_off_mid_session_means_the_game_was_killed(self):
        import tempfile
        d = tempfile.mkdtemp()
        path = os.path.join(d, "helper-20260930-140841-492.log")
        with open(path, "w") as f:
            f.write("[14:46:12.0] heartbeat: logged in True; territory 974\n")
        self.assertTrue(pw.last_exit_was_kill(d))
        with open(path, "a") as f:
            f.write("[14:47:00.0] unloading\n")
        self.assertFalse(pw.last_exit_was_kill(d))
        self.assertFalse(pw.last_exit_was_kill(tempfile.mkdtemp()))

    def test_only_the_real_server_counts_not_the_launchers_waiter(self):
        real = "/Applications/XIV on Mac.app/Contents/Resources/wine/lib/wine/../../bin/wineserver"
        self.assertTrue(pw.REAL_SERVER_RE.search(real))
        self.assertFalse(pw.REAL_SERVER_RE.search("/Applications/XIV on Mac.app/Contents/Resources/wine/bin/wineserver -w"))


class OtherPrefixes(unittest.TestCase):
    """A Wine server of another folder, as my tests start one, is no part of a game's session."""
    REAL = "/Applications/XIV on Mac.app/Contents/Resources/wine/lib/wine/../../bin/wineserver"

    def setUp(self):
        import tempfile
        self.prefix = tempfile.mkdtemp()
        st = os.stat(self.prefix)
        self.own = f"/private/tmp/.wine-501/server-{st.st_dev:x}-{st.st_ino:x}"
        self.other = f"/private/tmp/.wine-501/server-{st.st_dev:x}-{st.st_ino + 1:x}"
        self.folders, self.killed, self.alive = {}, [], set()
        pw._server_dirs.clear()
        for name, value in (("PREFIX", self.prefix), ("log", lambda msg: None)):
            saved = getattr(pw, name)
            self.addCleanup(setattr, pw, name, saved)
            setattr(pw, name, value)
        for where, name, value in ((pw.subprocess, "run", self.run_fake), (pw.time, "sleep", lambda s: None)):
            saved = getattr(where, name)
            self.addCleanup(setattr, where, name, saved)
            setattr(where, name, value)

    def run_fake(self, cmd, **kw):
        class Done:
            stdout = ""
        done = Done()
        if cmd[0] == "lsof":
            folder = self.folders.get(int(cmd[3]))
            done.stdout = f"p{cmd[3]}\nfcwd\nn{folder}\n" if folder else ""
        elif cmd[0] == "ps" and "lstart" in cmd[2]:
            done.stdout = "".join(f"{pid} Thu Dec 17 20:00:00 2026     {self.REAL}\n" for pid in sorted(self.alive))
        elif cmd[0] == "ps":
            done.stdout = "".join(f"{pid} {self.REAL}\n" for pid in sorted(self.alive)) + "900 C:\\windows\\system32\\services.exe\n"
        elif cmd[0] == "kill":
            self.killed.append(int(cmd[2]))
            self.alive.discard(int(cmd[2]))
        return done

    def servers(self, **folders):
        self.folders = {int(pid[1:]): folder for pid, folder in folders.items()}
        self.alive = set(self.folders)

    def sweep(self):
        import tempfile
        keeper = pw.ServerSweep(tempfile.mkdtemp())
        keeper.tick(1797512400.0 + 3600, [])
        keeper.tick(1797512400.0 + 3700, [])
        return self.killed

    def test_one_of_another_folder_is_left_alone_with_all_its_processes(self):
        self.servers(p700=self.other)
        self.assertEqual([], self.sweep())

    def test_a_leftover_of_the_game_is_still_cleared(self):
        self.servers(p701=self.own)
        self.assertEqual([701, 900], self.sweep())

    def test_beside_another_folders_only_the_games_goes(self):
        self.servers(p700=self.other, p701=self.own)
        self.assertEqual([701], self.sweep())

    def test_one_whose_folder_cannot_be_read_counts_as_the_games(self):
        self.servers(p702=None)
        self.assertEqual([702, 900], self.sweep())

    def test_only_the_games_are_counted(self):
        self.servers(p700=self.other, p701=self.own)
        self.assertEqual([701], pw.wineserver_pids())
        self.assertEqual(1, pw.wineserver_count())
        self.servers(p700=self.other)
        self.assertFalse(pw.wineserver_alive())

    def test_a_number_used_again_is_looked_up_again(self):
        self.servers(p700=self.other)
        self.assertEqual([], pw.wineserver_pids())
        self.alive.clear()
        self.assertEqual([], pw.wineserver_pids())
        self.servers(p700=self.own)
        self.assertEqual([700], pw.wineserver_pids())


class StuckClosing(unittest.TestCase):
    CLOSING = "[22:44:32.376] unloading; game closing"

    def test_a_game_still_there_two_minutes_after_it_began_to_close_is_stuck(self):
        self.assertTrue(pw.exit_stuck_verdict(self.CLOSING, 120))
        self.assertTrue(pw.exit_stuck_verdict(self.CLOSING, 900))

    def test_a_normal_close_gets_its_time(self):
        self.assertFalse(pw.exit_stuck_verdict(self.CLOSING, 22))
        self.assertFalse(pw.exit_stuck_verdict(self.CLOSING, 119))

    def test_a_plugin_switched_off_while_the_game_runs_is_never_a_stuck_close(self):
        self.assertFalse(pw.exit_stuck_verdict("[23:41:56.973] unloading", 5000))
        self.assertFalse(pw.exit_stuck_verdict("[23:41:56.973] heartbeat: logged in True; territory 131", 5000))
        self.assertFalse(pw.exit_stuck_verdict("", 5000))

    def diag(self, d, started, last_line, age, pid_suffix=492):
        import time
        path = os.path.join(d, "helper-%s-%d.log" % (datetime.datetime.fromtimestamp(started).strftime("%Y%m%d-%H%M%S"), pid_suffix))
        with open(path, "w") as f:
            f.write("[x] heartbeat: logged in True; territory 131\n" + last_line + "\n")
        os.utime(path, (time.time() - age, time.time() - age))
        return path

    def watch(self, d):
        watch = pw.ExitWatch(d)
        stuck, clean = [], []
        watch.on_stuck = lambda pid, age, path: stuck.append(pid)
        watch.on_clean_exit = lambda pid: clean.append(pid)
        return watch, stuck, clean

    def test_the_watch_ends_a_stuck_close_once_and_does_not_call_it_clean(self):
        import tempfile, time
        d = tempfile.mkdtemp()
        started = time.time() - 9000
        self.diag(d, started, self.CLOSING, age=130)
        watch, stuck, clean = self.watch(d)
        games = [(26630, started, 205.0, "cmd")]
        watch.tick(time.time(), games)
        watch.tick(time.time(), games)
        watch.tick(time.time(), [])
        self.assertEqual(([26630], []), (stuck, clean))
        self.assertEqual((set(), set()), (watch.closing, watch.ended))

    def test_a_close_that_finishes_by_itself_is_clean(self):
        import tempfile, time
        d = tempfile.mkdtemp()
        started = time.time() - 9000
        self.diag(d, started, self.CLOSING, age=6)
        watch, stuck, clean = self.watch(d)
        watch.tick(time.time(), [(26630, started, 40.0, "cmd")])
        self.assertEqual(([], []), (stuck, clean))
        watch.tick(time.time(), [])
        watch.tick(time.time(), [])
        self.assertEqual(([], [26630]), (stuck, clean))

    def test_only_the_closing_window_is_touched(self):
        import tempfile, time
        d = tempfile.mkdtemp()
        first, second = time.time() - 9000, time.time() - 5000
        self.diag(d, first, self.CLOSING, age=500)
        self.diag(d, second, "[22:50:00.000] unloading", age=500, pid_suffix=3012)
        watch, stuck, clean = self.watch(d)
        watch.tick(time.time(), [(26630, first, 205.0, "cmd"), (41798, second, 30.0, "cmd")])
        self.assertEqual([26630], stuck)

    def test_the_report_names_where_the_shutdown_stopped(self):
        dalamud = ("2026-09-30 22:44:20.957 +08:00 [INF] Framework::Destroy!\n"
                   "2026-09-30 22:44:39.381 +08:00 [INF] [LocalPlugin] Finished unloading Glamourer\n"
                   "2026-09-30 22:44:39.381 +08:00 [DBG] [Glamourer] Disposed all services.\n"
                   "2026-09-30 22:44:39.381 +08:00 [INF] [LocalPlugin] Unloading vnavmesh\n")
        text = pw.exit_report(26630, 121, "memory pressure normal, swap 2.2 of 3.0 GB used", "[x] heartbeat: a\n" + self.CLOSING + "\n", dalamud)
        self.assertIn("pid 26630 was still running 121 s after the game began to close", text)
        self.assertTrue(text.rstrip().endswith("[LocalPlugin] Unloading vnavmesh"))
        self.assertIn("unloading; game closing", text)
        self.assertNotIn("Disposed all services", text)

    def test_the_report_says_when_dalamud_had_finished_and_names_the_sample(self):
        dalamud = ("2026-10-01 12:58:36.392 +08:00 [INF] [LocalPlugin] Finished unloading WrathCombo\n"
                   "2026-10-01 12:58:38.564 +08:00 [DBG] [ServiceManager] Service<Dalamud>: Unset\n"
                   "2026-10-01 12:58:38.567 +08:00 [INF] Session has ended.\n")
        text = pw.exit_report(10993, 120, "memory pressure normal", self.CLOSING + "\n", dalamud, "/x/exit-sample-130032-10993.txt")
        self.assertIn("Dalamud finished shutting down (2026-10-01 12:58:38.567); the game process did not exit after that.", text)
        self.assertIn("thread sample of the stuck process: exit-sample-130032-10993.txt", text)
        self.assertTrue(text.rstrip().endswith("Session has ended."))
        older = pw.exit_report(26630, 121, "memory pressure normal", self.CLOSING + "\n", "2026-09-30 22:44:39.381 +08:00 [INF] [LocalPlugin] Unloading vnavmesh\n")
        self.assertNotIn("Dalamud finished", older)
        self.assertNotIn("thread sample", older)

    def test_a_stuck_close_is_ended_reported_and_noted(self):
        import subprocess, tempfile, time
        base = tempfile.mkdtemp()
        os.makedirs(os.path.join(base, "wedge-watch"))
        d = os.path.join(base, "diag")
        os.makedirs(d)
        pid = int(subprocess.run(["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True).stdout)
        started = time.time() - 9000
        self.diag(d, started, self.CLOSING, age=125)
        dalamud = os.path.join(base, "dalamud.log")
        with open(dalamud, "w") as f:
            f.write("2026-09-30 22:44:39.381 +08:00 [INF] [LocalPlugin] Unloading vnavmesh\n")
        notes, notices, lines = [], [], []
        saved = (pw.BASE, pw.DALAMUD_LOG, pw.set_attention, pw.notify, pw.boot_note, pw.memory_facts)
        pw.BASE, pw.DALAMUD_LOG = base, dalamud
        pw.set_attention = lambda source, note: notes.append((source, note))
        pw.notify = lambda title, text: notices.append(title)
        pw.boot_note = lines.append
        pw.memory_facts = lambda: (2, "memory pressure warning")
        try:
            pw.ExitWatch(d).tick(time.time(), [(pid, started, 205.0, "cmd")])
        finally:
            pw.BASE, pw.DALAMUD_LOG, pw.set_attention, pw.notify, pw.boot_note, pw.memory_facts = saved
        self.assertFalse(pw.process_alive(pid))
        reports = [n for n in os.listdir(os.path.join(base, "wedge-watch")) if n.startswith("exit-stuck-")]
        self.assertEqual(1, len(reports))
        with open(os.path.join(base, "wedge-watch", reports[0])) as f:
            self.assertIn("Unloading vnavmesh", f.read())
        self.assertEqual([], [n for n in os.listdir(os.path.join(base, "wedge-watch")) if n.startswith("exit-sample-")])
        self.assertEqual(["Game stuck closing"], notices)
        self.assertEqual([("GameExit", None)], notes)
        self.assertIn("STUCK CLOSING", lines[0])
        self.assertIn("ended", lines[0])

    def test_only_a_stuck_window_that_could_not_be_ended_leaves_a_note(self):
        self.assertIsNone(pw.exit_note(125.0, True, "/tmp/exit-stuck-101500-7.txt"))
        self.assertRegex(pw.exit_note(125.0, False, "/tmp/exit-stuck-101500-7.txt"),
                         r"^a game window was stuck closing for 125 s and could not be ended on [A-Z][a-z]{2} \d{1,2} at \d{1,2}:\d\d [AP]M; capture exit-stuck-101500-7\.txt$")

    def test_a_process_is_ended_and_then_no_longer_alive(self):
        import subprocess
        pid = int(subprocess.run(["sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True).stdout)
        self.assertTrue(pw.process_alive(pid))
        self.assertTrue(pw.end_process(pid, wait=2))
        self.assertFalse(pw.process_alive(pid))

    def test_a_process_that_ignores_the_polite_signal_is_killed(self):
        import subprocess
        pid = int(subprocess.run(["sh", "-c", "(trap '' TERM; sleep 30) >/dev/null 2>&1 & echo $!"], capture_output=True, text=True).stdout)
        self.assertTrue(pw.end_process(pid, wait=1))
        self.assertFalse(pw.process_alive(pid))

    def test_an_exited_child_nobody_collected_does_not_count_as_alive(self):
        import subprocess, time
        child = subprocess.Popen(["true"])
        time.sleep(0.3)
        self.assertFalse(pw.process_alive(child.pid))
        child.wait()


class MemoryFacts(unittest.TestCase):
    SWAP = "total = 3072.00M  used = 2263.31M  free = 808.69M  (encrypted)"

    def test_pressure_and_swap_read_as_one_line(self):
        self.assertEqual((1, "memory pressure normal, swap 2.2 of 3.0 GB used"), pw.describe_memory("1\n", self.SWAP))
        self.assertEqual((4, "memory pressure critical, swap 2.2 of 3.0 GB used"), pw.describe_memory("4", self.SWAP))

    def test_missing_values_do_not_break_the_report(self):
        self.assertEqual((None, "memory pressure unknown"), pw.describe_memory("", ""))
        self.assertEqual((2, "memory pressure warning"), pw.describe_memory("2", None))

    def test_no_thread_sample_is_taken_while_the_machine_is_short_of_memory(self):
        self.assertTrue(pw.sample_worthwhile(1))
        self.assertTrue(pw.sample_worthwhile(None))
        self.assertFalse(pw.sample_worthwhile(2))
        self.assertFalse(pw.sample_worthwhile(4))


class MemoryRecord(unittest.TestCase):
    MB = 1048576

    def report(self):
        def part(dirty, swapped=0):
            return {"dirty": dirty * self.MB, "swapped": swapped * self.MB, "clean": 0, "reclaimable": 0, "wired": 0, "regions": 1}
        return {"bytes per unit": 1, "processes": [
            {"pid": 26630, "name": "ffxiv_dx11.exe", "footprint": 11700 * self.MB,
             "categories": {"untagged (VM_ALLOCATE)": part(6100, 2500), "IOAccelerator (graphics)": part(5200, 100), "MALLOC_LARGE": part(400), "__TEXT": part(0)}},
            {"pid": 27559, "name": "Browsingway.Renderer.exe", "footprint": 310 * self.MB, "categories": {}},
            {"pid": 27565, "name": "Browsingway.Renderer.exe", "footprint": 290 * self.MB, "categories": {}},
            {"pid": 26575, "name": "services.exe", "footprint": 12 * self.MB, "categories": {}},
            {"pid": 999, "name": "Finder", "footprint": 400 * self.MB, "categories": {}}]}

    EXES = {26630: "ffxiv_dx11.exe", 27559: "Browsingway.Renderer.exe", 27565: "Browsingway.Renderer.exe", 26575: "services.exe"}

    def test_the_executable_name_is_read_off_a_wine_command_line(self):
        self.assertEqual("ffxiv_dx11.exe", pw.wine_exe("C:\\Program Files (x86)\\SquareEnix\\game\\ffxiv_dx11.exe DEV.TestSID=abc"))
        self.assertEqual("Browsingway.Renderer.exe", pw.wine_exe("/Users/x/Projects/browsingway-fork/out/renderer/Browsingway.Renderer.exe --type=gpu-process"))
        self.assertIsNone(pw.wine_exe("/usr/bin/python3 portwatch.py --watch"))

    def test_a_window_is_split_into_its_largest_parts_and_the_rest_summed_per_executable(self):
        windows, helpers = pw.summarise_footprint(self.report(), self.EXES)
        self.assertEqual(1, len(windows))
        w = windows[0]
        self.assertEqual((26630, 11700, 2600), (w["pid"], w["footprint"], w["swapped"]))
        self.assertEqual(["untagged (VM_ALLOCATE)", "IOAccelerator (graphics)", "MALLOC_LARGE"], list(w["parts"]))
        self.assertEqual(6100, w["parts"]["untagged (VM_ALLOCATE)"])
        self.assertEqual({"Browsingway.Renderer.exe": 600, "services.exe": 12}, helpers)

    def test_the_plugins_own_memory_line_is_read(self):
        tail = ("[21:58:07.001] heartbeat: a\n[21:58:07.002] memory: managed 700 MB, committed 900 MB, resident 9000 MB; players 3; territory 129\n"
                "[21:59:07.004] memory: managed 812 MB, committed 1490 MB, resident 9800 MB; players 23; territory 131; longest frame 412 ms at 21:58:40.3\n")
        self.assertEqual({"managed": 812, "committed": 1490, "resident": 9800, "players": 23, "territory": 131,
                          "line_at": 21 * 3600 + 59 * 60 + 7, "longest_ms": 412, "longest_at": 21 * 3600 + 58 * 60 + 40.3}, pw.doctor_memory(tail))
        older = pw.doctor_memory("[21:58:07.002] memory: managed 700 MB, committed 900 MB, resident 9000 MB; players 3; territory 129\n")
        self.assertEqual((700, 3), (older["managed"], older["players"]))
        self.assertNotIn("longest_ms", older)
        self.assertIsNone(pw.doctor_memory("[21:58:07.001] heartbeat: a\n"))

    def at(self, h, m, s):
        return h * 3600 + m * 60 + s

    def doctor(self, line_at, longest_ms, longest_at):
        return {"line_at": line_at, "longest_ms": longest_ms, "longest_at": longest_at}

    def test_a_long_frame_inside_a_reading_counts_against_it(self):
        reading = (self.at(21, 58, 40), self.at(21, 58, 41.2))
        self.assertTrue(pw.reading_disturbed(reading, self.doctor(self.at(21, 59, 7), 412, self.at(21, 58, 40.6))))
        self.assertTrue(pw.reading_disturbed(reading, self.doctor(self.at(21, 59, 7), 412, self.at(21, 58, 41.4))))

    def test_a_long_frame_elsewhere_in_the_minute_or_a_short_one_does_not(self):
        reading = (self.at(21, 58, 40), self.at(21, 58, 41.2))
        self.assertFalse(pw.reading_disturbed(reading, self.doctor(self.at(21, 59, 7), 3000, self.at(21, 58, 55))))
        self.assertFalse(pw.reading_disturbed(reading, self.doctor(self.at(21, 59, 7), 40, self.at(21, 58, 40.6))))

    def test_a_reading_is_not_judged_before_the_plugin_has_reported_its_minute(self):
        reading = (self.at(21, 58, 40), self.at(21, 58, 41.2))
        self.assertIsNone(pw.reading_disturbed(reading, self.doctor(self.at(21, 58, 7), 900, self.at(21, 57, 50))))
        self.assertIsNone(pw.reading_disturbed(reading, self.doctor(self.at(22, 3, 7), 900, self.at(22, 2, 50))))
        self.assertIsNone(pw.reading_disturbed(reading, None))
        self.assertIsNone(pw.reading_disturbed(reading, {"line_at": self.at(21, 59, 7), "managed": 1}))

    def test_midnight_does_not_confuse_the_clock(self):
        reading = (self.at(23, 59, 50), self.at(23, 59, 51))
        self.assertTrue(pw.reading_disturbed(reading, self.doctor(self.at(0, 0, 20), 800, self.at(23, 59, 50.5))))
        self.assertEqual(30, pw.clock_gap(self.at(0, 0, 20), self.at(23, 59, 50)))

    def judged(self, verdicts):
        """A log fed one reading per verdict, each judged at once."""
        import tempfile
        log = pw.MemoryLog(os.path.join(tempfile.mkdtemp(), "memory.log"))
        said = []
        saved = (pw.log, pw.reading_disturbed)
        pw.log = said.append
        try:
            for i, verdict in enumerate(verdicts):
                pw.reading_disturbed = lambda window, doctor, v=verdict: v
                log.pending.append((1000.0 + i, 1001.0 + i, 5000.0 + 60 * i))
                log.doctor = lambda started: {"line_at": 0}
                log.judge(5000.0 + 60 * i + 30, [(26630, 0.0, 50.0, "cmd")])
        finally:
            pw.log, pw.reading_disturbed = saved
        return log, said

    def test_readings_that_keep_holding_the_longest_frame_are_cut_down_to_totals(self):
        log, said = self.judged([False, True, False, True, True])
        self.assertTrue(log.light)
        self.assertEqual((3, 5), (log.disturbed, log.checked))
        self.assertEqual(["3 of 5 memory readings held the minute's longest frame; reading totals only from here"], said)

    def test_a_few_coincidences_among_many_readings_change_nothing(self):
        log, said = self.judged([False] * 30 + [True, True, True])
        self.assertFalse(log.light)
        self.assertEqual([], said)

    def test_a_reading_nobody_reports_on_is_dropped_after_a_while(self):
        import tempfile
        log = pw.MemoryLog(os.path.join(tempfile.mkdtemp(), "memory.log"))
        log.doctor = lambda started: None
        log.pending.append((1000.0, 1001.0, 5000.0))
        log.judge(5060.0, [(26630, 0.0, 50.0, "cmd")])
        self.assertEqual(1, len(log.pending))
        log.judge(5200.0, [(26630, 0.0, 50.0, "cmd")])
        self.assertEqual(([], 0), (log.pending, log.checked))

    def records(self):
        first = {"t": "2026-10-01 19:00:00", "pressure": 1, "swap_mb": 500, "took": 0.4, "helpers": {"Browsingway.Renderer.exe": 500},
                 "windows": [{"pid": 26630, "footprint": 6000, "swapped": 0, "up_min": 2, "doctor": {"managed": 600, "committed": 800, "resident": 5000, "players": 4, "territory": 129},
                              "parts": {"untagged (VM_ALLOCATE)": 3500, "IOAccelerator (graphics)": 2000, "MALLOC_LARGE": 400}}]}
        last = {"t": "2026-10-01 22:00:00", "pressure": 2, "swap_mb": 2900, "took": 0.6, "helpers": {"Browsingway.Renderer.exe": 640, "services.exe": 12},
                "windows": [{"pid": 26630, "footprint": 11700, "swapped": 2600, "up_min": 182, "doctor": {"managed": 650, "committed": 900, "resident": 9000, "players": 41, "territory": 131},
                             "parts": {"untagged (VM_ALLOCATE)": 4100, "IOAccelerator (graphics)": 7000, "MALLOC_LARGE": 380, "stack": 20}}]}
        return [first, last]

    def test_parts_are_ordered_by_how_much_they_grew(self):
        first, last = (r["windows"][0] for r in self.records())
        self.assertEqual([("IOAccelerator (graphics)", 2000, 7000), ("untagged (VM_ALLOCATE)", 3500, 4100), ("stack", 0, 20), ("MALLOC_LARGE", 400, 380)],
                         pw.growth(first, last))

    def test_the_report_says_what_grew(self):
        text = pw.memory_report(self.records())
        self.assertIn("footprint 5.9 GB -> 11.4 GB (peak 11.4)", text)
        self.assertIn("IOAccelerator (graphics): 2000 MB -> 7000 MB (+5000)", text)
        self.assertLess(text.index("IOAccelerator"), text.index("untagged"))
        self.assertIn("plugins' managed heap 600 MB -> 650 MB; players in view 4 -> 41", text)
        self.assertIn("Browsingway.Renderer.exe 640 MB", text)
        self.assertIn("highest memory pressure seen: warning, swap 2.8 GB used, at 2026-10-01 22:00:00", text)
        self.assertNotIn("readings held against", text)
        judged = self.records()
        judged[-1].update(judged=170, felt=1, light=False)
        self.assertIn("readings held against the game's own frames: 170, of which 1 held the minute's longest frame\n", pw.memory_report(judged))
        self.assertEqual("no game window has been recorded yet\n", pw.memory_report([]))

    def test_a_reading_is_taken_once_a_minute_and_only_while_a_game_runs(self):
        import tempfile
        log = pw.MemoryLog(os.path.join(tempfile.mkdtemp(), "memory.log"))
        taken = []
        log.measure = lambda now, games: taken.append(now) or {"t": "x", "took": 0.2, "windows": [], "helpers": {}}
        games = [(26630, 0.0, 50.0, "cmd")]
        log.tick(1000.0, [])
        log.tick(1000.0, games)
        log.tick(1030.0, games)
        log.tick(1061.0, games)
        self.assertEqual([1000.0, 1061.0], taken)
        self.assertEqual(2, len(pw.read_memory_log(log.path)))

    def test_a_slow_reading_makes_the_next_one_wait_longer(self):
        import tempfile
        log = pw.MemoryLog(os.path.join(tempfile.mkdtemp(), "memory.log"))
        log.measure = lambda now, games: {"t": "x", "took": 4.5, "windows": [], "helpers": {}}
        said = []
        saved, pw.log = pw.log, said.append
        try:
            log.tick(1000.0, [(26630, 0.0, 50.0, "cmd")])
        finally:
            pw.log = saved
        self.assertEqual(120, log.every)
        self.assertIn("next one in 120s", said[0])

    def test_a_failed_reading_is_logged_and_nothing_is_written(self):
        import tempfile
        log = pw.MemoryLog(os.path.join(tempfile.mkdtemp(), "memory.log"))
        def broken(now, games):
            raise OSError("footprint not found")
        log.measure = broken
        said = []
        saved, pw.log = pw.log, said.append
        try:
            log.tick(1000.0, [(26630, 0.0, 50.0, "cmd")])
        finally:
            pw.log = saved
        self.assertEqual(["memory reading failed: footprint not found"], said)
        self.assertEqual([], pw.read_memory_log(log.path))

    def test_a_damaged_line_in_the_log_is_skipped(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "memory.log")
        with open(path, "w") as f:
            f.write(json.dumps(self.records()[0]) + "\n{ cut off\n" + json.dumps(self.records()[1]) + "\n")
        self.assertEqual(2, len(pw.read_memory_log(path)))

    def test_a_real_reading_of_this_process_has_the_expected_shape(self):
        import tempfile
        me = os.getpid()
        log = pw.MemoryLog(os.path.join(tempfile.mkdtemp(), "memory.log"), tempfile.mkdtemp())
        saved = pw.wine_procs
        pw.wine_procs = lambda: [(me, "C:\\game\\ffxiv_dx11.exe")]
        try:
            record = log.measure(1000.0, [(me, 940.0, 1.0, "cmd")])
        finally:
            pw.wine_procs = saved
        self.assertEqual(me, record["windows"][0]["pid"])
        self.assertGreater(record["windows"][0]["footprint"], 0)
        self.assertTrue(record["windows"][0]["parts"])
        self.assertEqual(1, record["windows"][0]["up_min"])
        self.assertFalse(os.path.exists(log.path + ".footprint.json"))
        self.assertFalse(record["light"])
        log.light = True
        pw.wine_procs = lambda: [(me, "C:\\game\\ffxiv_dx11.exe")]
        try:
            totals = log.measure(1000.0, [(me, 940.0, 1.0, "cmd")])
        finally:
            pw.wine_procs = saved
        self.assertTrue(totals["light"])
        self.assertGreater(totals["windows"][0]["footprint"], 0)
        self.assertEqual({}, totals["windows"][0]["parts"])


class TeardownTiming(unittest.TestCase):
    def test_reports_how_long_the_server_outlived_the_last_window(self):
        self.assertEqual("wineserver exited 7s after the last window", pw.teardown_note(1000.0, 1007.4))

    def test_nothing_to_report_without_a_recorded_exit(self):
        self.assertIsNone(pw.teardown_note(None, 1007.4))


if __name__ == "__main__":
    unittest.main(verbosity=1)
