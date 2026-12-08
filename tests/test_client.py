"""The fresh-client plumbing: path derivation, deployment, and log classification.

Nothing here launches a client. The launch path is a Steam invocation plus a
wait, and the only logic worth a unit test sits either side of it.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from sevendtd_asset_pipeline import client
from sevendtd_asset_pipeline.errors import PipelineError


class LocationTests(unittest.TestCase):
    def test_derives_proton_paths_from_a_steam_library_game_dir(self) -> None:
        game = Path("/games/SteamLibrary/steamapps/common/7 Days To Die")
        self.assertEqual(client.steamapps_dir(game), Path("/games/SteamLibrary/steamapps"))
        self.assertEqual(
            client.compatdata_dir(game), Path("/games/SteamLibrary/steamapps/compatdata/251570")
        )
        user_data = client.proton_user_data_dir(game)
        assert user_data is not None
        self.assertTrue(str(user_data).endswith("AppData/Roaming/7DaysToDie"))
        self.assertEqual(client.client_log_dir(game, env={}), user_data / "logs")
        self.assertEqual(client.user_mods_dir(game, env={}), user_data / "Mods")

    def test_environment_overrides_win(self) -> None:
        env = {
            "SEVEN_DAYS_TO_DIE_LOG_DIR": "/elsewhere/logs",
            "SEVEN_DAYS_TO_DIE_MODS_DIR": "/elsewhere/Mods",
        }
        self.assertEqual(client.client_log_dir(None, env=env), Path("/elsewhere/logs"))
        self.assertEqual(client.user_mods_dir(None, env=env), Path("/elsewhere/Mods"))

    def test_non_steam_game_dir_needs_an_explicit_override(self) -> None:
        with self.assertRaises(PipelineError):
            client.client_log_dir(Path("/opt/7dtd"), env={})
        with self.assertRaises(PipelineError):
            client.user_mods_dir(None, env={})

    def test_launch_goes_through_steam_with_test_args(self) -> None:
        command = client.launch_command("steam", ("-extra",))
        self.assertEqual(command[:3], ["steam", "-applaunch", "251570"])
        self.assertIn("-skipintro", command)
        self.assertIn("-skipnewsscreen=true", command)
        self.assertEqual(command[-1], "-extra")


class DeployTests(unittest.TestCase):
    def test_refuses_csharp_source_tree_without_a_built_dll(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "src/MyMod").mkdir(parents=True)
            (mod / "src/MyMod/Thing.cs").write_text("class Thing {}")
            (mod / "ModInfo.xml").write_text("<xml/>")

            with self.assertRaisesRegex(
                PipelineError, "contains C# mod source but no root-level DLL"
            ):
                client.deploy_mod(mod, root / "Mods", "MyMod")
            self.assertFalse((root / "Mods/MyMod").exists())

    def test_copies_only_the_deployable_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "Config").mkdir(parents=True)
            (mod / "Config/items.xml").write_text("<configs/>")
            (mod / "Config/Localization.csv").write_text("Key,english\n")
            (mod / "Resources").mkdir()
            (mod / "Resources/mymod.unity3d").write_bytes(b"UnityFS")
            (mod / "UIAtlases/ItemIconAtlas").mkdir(parents=True)
            (mod / "UIAtlases/ItemIconAtlas/x.png").write_bytes(b"\x89PNG")
            (mod / "UIAtlases/ItemIconAtlas/x.png.meta").write_text("guid: 1")
            (mod / "ModInfo.xml").write_text("<xml/>")
            (mod / "MyMod.dll").write_bytes(b"MZ")
            (mod / ".shamway.toml").write_text("schema_version = 1")
            (mod / "assets-src").mkdir()
            (mod / "assets-src/prompt.txt").write_text("secret prompt")
            (mod / "tools/shamway").mkdir(parents=True)
            mods_dir = root / "Mods"

            copied = client.deploy_mod(mod, mods_dir, "MyMod")

            deployed = mods_dir / "MyMod"
            self.assertEqual(
                set(copied), {"ModInfo.xml", "Config", "Resources", "UIAtlases", "MyMod.dll"}
            )
            self.assertTrue((deployed / "Config/Localization.csv").is_file())
            self.assertTrue((deployed / "Resources/mymod.unity3d").is_file())
            self.assertTrue((deployed / "UIAtlases/ItemIconAtlas/x.png").is_file())
            self.assertFalse((deployed / "UIAtlases/ItemIconAtlas/x.png.meta").exists())
            self.assertFalse((deployed / ".shamway.toml").exists())
            self.assertFalse((deployed / "assets-src").exists())
            self.assertFalse((deployed / "tools").exists())

    def test_replaces_a_stale_deployment_and_refuses_without_replace(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            mod.mkdir()
            (mod / "ModInfo.xml").write_text("<xml/>")
            mods_dir = root / "Mods"
            stale = mods_dir / "MyMod/Resources"
            stale.mkdir(parents=True)
            (stale / "old.unity3d").write_bytes(b"old")

            with self.assertRaises(PipelineError):
                client.deploy_mod(mod, mods_dir, "MyMod", replace=False)
            client.deploy_mod(mod, mods_dir, "MyMod")
            self.assertFalse((stale / "old.unity3d").exists())

    def test_refuses_a_mod_without_modinfo(self) -> None:
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(PipelineError):
            client.deploy_mod(Path(temp), Path(temp) / "Mods", "X")

    def test_refuses_to_deploy_a_mod_onto_itself(self) -> None:
        """The destination resolving to the mod root must die before the rmtree.

        Deploy writes `Mods/<name>` and deletes whatever is there first; a
        caller who points the deployment at the authoring tree itself would
        otherwise have that tree deleted by its own deploy. The guard sits
        between the existence check and the rmtree, so this pins its place.
        """
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "Config").mkdir(parents=True)
            (mod / "Config/items.xml").write_text("<configs/>")
            (mod / "ModInfo.xml").write_text("<xml/>")
            # Deploying "into" a Mods directory whose MyMod entry *is* the
            # authoring tree: the destination resolves to the mod root.
            with self.assertRaisesRegex(PipelineError, "is the mod root itself"):
                client.deploy_mod(mod, root, "MyMod")
            self.assertTrue((mod / "ModInfo.xml").is_file(), "the authoring tree survived")
            self.assertTrue((mod / "Config/items.xml").is_file())

    def test_refuses_a_mod_name_a_windows_host_cannot_write(self) -> None:
        """A name the deploy target cannot create is refused here, not there.

        Every POSIX host accepts `: * ? " < > |`, a trailing dot or a reserved
        device name; Windows refuses all of them, so a deployment created on
        Linux under one of those names raises a bare OSError inside the mkdir
        on the host that has to read it back.
        """
        refused = [
            "My:Mod",
            "My*Mod",
            "My?Mod",
            'My"Mod',
            "My<Mod",
            "My>Mod",
            "My|Mod",
            "MyMod.",
            "CON",
            "nul.png",
            "COM1",
        ]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "Config").mkdir(parents=True)
            (mod / "Config/items.xml").write_text("<configs/>")
            (mod / "ModInfo.xml").write_text("<xml/>")
            for name in refused:
                with (
                    self.subTest(name=name),
                    self.assertRaisesRegex(PipelineError, "not a single folder name"),
                ):
                    client.deploy_mod(mod, root / "Mods", name)
            self.assertEqual(client._deploy_name("MyMod"), "MyMod")

    def test_a_failed_copy_leaves_the_previous_deployment_intact(self) -> None:
        """The destination is replaced only after every entry has been staged.

        A deploy that dies midway (a full disk, a permission error) must not
        leave a half modlet the client would load as broken state, and must
        not have destroyed the deployment that was already there.
        """
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "Config").mkdir(parents=True)
            (mod / "Config/items.xml").write_text("<configs/>")
            (mod / "ModInfo.xml").write_text("<xml/>")
            mods_dir = root / "Mods"

            client.deploy_mod(mod, mods_dir, "MyMod")
            good = mods_dir / "MyMod"
            self.assertEqual("<xml/>", (good / "ModInfo.xml").read_text())

            def exploding(source: object, target: object, **kwargs: object) -> None:
                raise OSError(28, "No space left on device")

            with (
                mock.patch.object(shutil, "copytree", side_effect=exploding),
                self.assertRaises(PipelineError),
            ):
                client.deploy_mod(mod, mods_dir, "MyMod")
            self.assertEqual({"Config", "ModInfo.xml"}, {p.name for p in good.iterdir()})
            self.assertEqual(
                "<xml/>", (good / "ModInfo.xml").read_text(), "the old deployment survived"
            )
            self.assertEqual(["MyMod"], [path.name for path in mods_dir.iterdir()])

    def test_a_completed_deployment_leaves_no_staging_folder_behind(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            mod.mkdir()
            (mod / "ModInfo.xml").write_text("<xml/>")
            mods_dir = root / "Mods"
            client.deploy_mod(mod, mods_dir, "MyMod")
            self.assertEqual(["MyMod"], [path.name for path in mods_dir.iterdir()])

    def test_refuses_a_name_that_traverses_out_of_the_mods_dir(self) -> None:
        """A mod name is a folder name, never a path.

        The name can come from the deployed mod's own ModInfo.xml or an API
        parameter, so a traversal or absolute name must be rejected before it
        reaches the rmtree/mkdir that prepare the destination.
        """
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            mod.mkdir()
            (mod / "ModInfo.xml").write_text("<xml/>")
            mods_dir = root / "Mods"
            hostage = root / "hostage"
            hostage.mkdir()
            for name in ("../hostage", "../../hostage", str(root / "elsewhere"), "..", ".", ""):
                with self.assertRaises(PipelineError, msg=name):
                    client.deploy_mod(mod, mods_dir, name)
            for name in ("MyMod\nfoo", "MyMod\x7f", "MyMod\u202e"):
                with self.assertRaises(PipelineError, msg=repr(name)):
                    client.deploy_mod(mod, mods_dir, name)
            self.assertTrue(hostage.is_dir())
            self.assertFalse(mods_dir.exists())

    def test_refuses_a_symlink_inside_the_modlet(self) -> None:
        """copytree/copy2 follow links; a Config file pointing at a host path
        would otherwise be published into the shared Mods folder as that file."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "Config").mkdir(parents=True)
            secret = root / "secret"
            secret.write_text("ssh-key")
            (mod / "Config/items.xml").symlink_to(secret)
            (mod / "ModInfo.xml").write_text("<xml/>")
            mods_dir = root / "Mods"
            with self.assertRaisesRegex(PipelineError, "symlink"):
                client.deploy_mod(mod, mods_dir, "MyMod")
            self.assertFalse((mods_dir / "MyMod").exists())

    def test_a_failed_swap_restores_the_previous_deployment(self) -> None:
        """The old modlet survives a failure between the two renames.

        Deleting the destination and then renaming the staged copy in left a
        window where the folder the client loads from did not exist, and a
        failure inside it destroyed the previous deployment outright.
        """
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod = root / "MyMod"
            (mod / "Config").mkdir(parents=True)
            (mod / "ModInfo.xml").write_text("<xml/>")
            (mod / "Config/items.xml").write_text("<configs><new/></configs>")
            mods_dir = root / "Mods"
            previous = mods_dir / "MyMod/Config"
            previous.mkdir(parents=True)
            (previous / "items.xml").write_text("<configs><old/></configs>")

            real_replace = os.replace
            calls: list[str] = []

            def failing_replace(
                source: str | os.PathLike[str], target: str | os.PathLike[str]
            ) -> None:
                if Path(str(target)).name == "MyMod" and ".tmp." in Path(str(source)).name:
                    calls.append(str(source))
                    raise OSError("no space left on device")
                real_replace(source, target)

            with (
                mock.patch.object(os, "replace", failing_replace),
                self.assertRaises(PipelineError),
            ):
                client.deploy_mod(mod, mods_dir, "MyMod")
            self.assertEqual(len(calls), 1, "the swap-in never happened")
            self.assertEqual(
                (previous / "items.xml").read_text(encoding="utf-8"),
                "<configs><old/></configs>",
                "the previous deployment was lost",
            )
            self.assertEqual(
                sorted(entry.name for entry in mods_dir.iterdir()),
                ["MyMod"],
                "a moved-aside deployment was left behind",
            )

    def test_deploy_resolves_the_mod_name_from_modinfo(self) -> None:
        """`deploy` without --name reads ModInfo.xml through read_mod_name.

        The name lookup lives in `references`; this path once imported it from
        `config`, where it does not exist, and the function-level import hid
        the ImportError until a real deploy ran.
        """
        with tempfile.TemporaryDirectory() as temp:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                status = client.main(["deploy", temp])
            self.assertEqual(status, 1)
            self.assertIn("cannot parse", stderr.getvalue())


class LogScanTests(unittest.TestCase):
    CLEAN = """
[MODS] Loading localization from mod: MyMod
Loaded Mod: MyMod (1.0)
UIAtlas ItemIconAtlas: Pack took 1234 us
Awake IsFocused: True
"""

    def test_a_clean_log_with_every_positive_marker_passes(self) -> None:
        report = client.scan_log_text(self.CLEAN, "MyMod")
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(set(report.found), {"mod_loaded", "localization_loaded", "atlas_packed"})

    def test_missing_positive_markers_fail_when_a_mod_is_named(self) -> None:
        report = client.scan_log_text("Loaded Mod: MyMod (1.0)\n", "MyMod")
        self.assertFalse(report.ok)
        self.assertEqual(set(report.missing_positive), {"localization_loaded", "atlas_packed"})

    def test_positive_markers_are_informational_without_a_mod_name(self) -> None:
        report = client.scan_log_text("nothing here\n", None)
        self.assertTrue(report.ok)
        self.assertEqual(report.missing_positive, ())

    def test_another_mods_lines_do_not_count(self) -> None:
        report = client.scan_log_text("Loaded Mod: OtherMod (1.0)\n", "MyMod")
        self.assertIn("mod_loaded", report.missing_positive)

    def test_negative_markers_are_problems(self) -> None:
        text = (
            self.CLEAN
            + """
[MODS] Mod reference for a mod that is not loaded: MyMood
Model has a wrong name: expected myModThing
Loading AssetBundle /x/y.unity3d failed
[Steamworks.NET] SteamAPI_Init() failed. Refer to Valve's documentation
Particle Velocity curves must all be in the same mode
WRN Entity FallingBlock_3 (EntityFallingBlock) fell off the world, pos=1,2,3
"""
        )
        report = client.scan_log_text(text, "MyMod")
        self.assertFalse(report.ok)
        keys = {line.split(":", 1)[0] for line in report.problems}
        self.assertEqual(
            keys,
            {
                "mod_reference_not_loaded",
                "model_wrong_name",
                "bundle_load_failed",
                "steam_api_failed",
                "particle_curve_mode",
                "falling_block",
            },
        )

    def test_as_dict_is_json_shaped(self) -> None:
        data = client.scan_log_text(self.CLEAN, "MyMod").as_dict()
        self.assertEqual(data["ok"], True)
        self.assertIsInstance(data["found"], dict)
        self.assertIsInstance(data["problems"], list)

    def test_a_flood_of_negative_lines_is_capped_not_accumulated(self) -> None:
        """A runaway log reports its first problems and warnings, and stops.

        One broken particle system logs thousands of lines a second; the
        report holds 50 problems and 20 warnings, so the scan keeps only
        those instead of every matching line in the file.
        """
        flood = "\n".join(
            ["Particle Velocity curves must all be in the same mode"] * 500
            + ["NullReferenceException: at Foo.Bar () [0x00000]"] * 100
        )
        text = f"Loaded Mod: MyMod (1.0)\n{self.CLEAN}\n{flood}\n"
        report = client.scan_log_text(text, "MyMod")
        self.assertEqual(len(report.problems), client.PROBLEM_LIMIT)
        self.assertEqual(len(report.warnings), client.WARNING_LIMIT)
        self.assertTrue(
            all(
                k == "particle_curve_mode"
                for k in (line.split(":", 1)[0] for line in report.problems)
            )
        )
        self.assertTrue(all(w.startswith("exception:") for w in report.warnings))
        # The positive markers seen before the flood still count as found.
        self.assertEqual(report.missing_positive, ())


class LatestLogTests(unittest.TestCase):
    def test_requires_a_log_written_after_the_launch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            logs = Path(temp)
            old = logs / "output_log_client__2026-08-22__10-00-00.txt"
            old.write_text("old")
            past = time.time() - 3600
            os.utime(old, (past, past))
            self.assertEqual(client.latest_client_log(logs), old)
            with self.assertRaises(PipelineError):
                client.latest_client_log(logs, written_after=time.time() - 60)
            new = logs / "output_log_client__2026-08-23__10-00-00.txt"
            new.write_text("new")
            self.assertEqual(client.latest_client_log(logs, written_after=time.time() - 60), new)

    def test_a_log_written_in_the_launch_second_counts_as_this_run(self) -> None:
        """Whole-second mtimes must not lose the log the client just wrote.

        exFAT Steam libraries and some NFS mounts store mtime at 1 s. Launch
        samples `time.time()` as a float in that same second, so comparing
        `mtime >= started_at` rejects `floor(started_at)` — the file on disk.
        """
        with tempfile.TemporaryDirectory() as temp:
            logs = Path(temp)
            new = logs / "output_log_client__2026-08-23__10-00-00.txt"
            new.write_text("new")
            started = 1_700_000_000.7
            os.utime(new, (1_700_000_000.0, 1_700_000_000.0))
            self.assertEqual(client.latest_client_log(logs, written_after=started), new)

    def test_no_logs_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(PipelineError):
            client.latest_client_log(Path(temp))

    def test_waiting_polls_until_a_fresh_log_appears(self) -> None:
        """`wait_seconds` exists because launching returns before the log does.

        Time is injected so the poll loop is driven deterministically: a log
        that appears after two polls is found rather than read as "predates
        this launch", and the deadline ends the wait instead of looping.
        """
        with tempfile.TemporaryDirectory() as temp:
            logs = Path(temp)
            old = logs / "output_log_client__2026-08-22__10-00-00.txt"
            old.write_text("old")
            past = time.time() - 3600
            os.utime(old, (past, past))

            now = time.monotonic()
            sleeps: list[float] = []
            fresh = logs / "output_log_client__2026-08-23__10-00-00.txt"

            def fake_sleep(seconds: float) -> None:
                nonlocal now
                sleeps.append(seconds)
                now += seconds
                if len(sleeps) == 2:
                    fresh.write_text("new")
                    recent = time.time()
                    os.utime(fresh, (recent, recent))

            with (
                mock.patch(
                    "sevendtd_asset_pipeline.client.time.monotonic", side_effect=lambda: now
                ),
                mock.patch("sevendtd_asset_pipeline.client.time.sleep", side_effect=fake_sleep),
            ):
                found = client.latest_client_log(
                    logs, written_after=time.time() - 60, wait_seconds=10
                )
            self.assertEqual(fresh, found)
            self.assertEqual([1.0, 1.0], sleeps)

    def test_the_wait_expires_and_names_the_stale_log(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            logs = Path(temp)
            old = logs / "output_log_client__2026-08-22__10-00-00.txt"
            old.write_text("old")
            past = time.time() - 3600
            os.utime(old, (past, past))
            now = time.monotonic()

            def advance(seconds: float) -> None:
                nonlocal now
                now += seconds

            with (
                # The mocked sleep advances the simulated clock, so the wait
                # expires without five real seconds of busy-looping. The clock
                # has to advance somewhere: `latest_client_log` polls until
                # monotonic() reaches its deadline, so a constant clock plus a
                # sleep that does nothing spins that loop forever.
                mock.patch(
                    "sevendtd_asset_pipeline.client.time.monotonic",
                    side_effect=lambda: now,
                ),
                mock.patch("sevendtd_asset_pipeline.client.time.sleep", side_effect=advance),
                self.assertRaisesRegex(PipelineError, "after waiting 5s"),
            ):
                client.latest_client_log(logs, written_after=time.time() - 60, wait_seconds=5)


class ProcessAndAudioTests(unittest.TestCase):
    def test_a_mute_that_fails_halfway_still_reports_what_it_changed(self) -> None:
        """WirePlumber persists a stream mute, so a partial one outlives the run.

        The caller's cleanup is driven by the list this call fills. A raise on
        the second stream used to leave that list empty, and the first stream
        stayed muted for every later session of the game.
        """
        calls: list[tuple[str, str]] = []

        def pactl(*args: str, subject: str = "") -> subprocess.CompletedProcess[bytes]:
            calls.append((args[0], args[1]))
            code = 1 if args[1] == "2" else 0
            return subprocess.CompletedProcess(list(args), code, b"", b"boom")

        applied: list[int] = []
        with (
            mock.patch.object(client, "client_sink_inputs", return_value=[1, 2]),
            mock.patch.object(client, "_run_pactl", side_effect=pactl),
            self.assertRaises(PipelineError),
        ):
            client.set_client_mute(True, applied=applied)
        self.assertEqual(applied, [1])
        self.assertIn(("set-sink-input-mute", "1"), calls)

    def test_matches_client_executables_not_substrings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            proc = Path(temp)
            for pid, argv0 in (
                (100, "Z:\\games\\7DaysToDie.exe"),
                (101, "/opt/7DaysToDie_EAC.exe"),
                (102, "/srv/7DaysToDieServer.x86_64"),
                (103, "/usr/bin/python3 tool 7DaysToDie_Data/x"),
            ):
                (proc / str(pid)).mkdir()
                (proc / str(pid) / "cmdline").write_bytes(argv0.encode() + b"\0--arg\0")
            (proc / "self").mkdir()
            self.assertEqual(client.running_client_pids(proc), [100, 101])

    def test_a_pid_that_stopped_naming_the_client_is_not_signalled(self) -> None:
        """SIGKILL follows identity, not bare PID liveness.

        Between the SIGTERM grace loop and the kill decision the client can
        exit and the kernel can recycle its PID to an unrelated process; the
        stale id must not receive our signals.
        """
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            proc = Path(temp)
            for pid, argv0 in ((300, "/games/7DaysToDie.exe"), (301, "/bin/bash")):
                (proc / str(pid)).mkdir()
                (proc / str(pid) / "cmdline").write_bytes(argv0.encode() + b"\0")
            self.assertTrue(client._is_client_pid(300, proc))
            self.assertFalse(client._is_client_pid(301, proc))
            self.assertFalse(client._is_client_pid(999999, proc))
            signalled: list[tuple[int, int]] = []
            with patch.object(
                os, "kill", side_effect=lambda pid, sig: signalled.append((pid, sig))
            ):
                client.stop_client([300, 301], grace_seconds=0.05, proc=proc)
            self.assertNotIn(301, [pid for pid, _ in signalled])
            self.assertIn(300, [pid for pid, _ in signalled])

    def test_a_host_without_proc_asks_ps_instead_of_reporting_no_client(self) -> None:
        """macOS has no `/proc`, and "nothing found" there is a wrong answer.

        `client launch` would start over a live client and `client capture`
        would refuse a screenshot of one, so the process table is queried
        through `ps` when the `/proc` walk has nothing to walk.
        """
        with tempfile.TemporaryDirectory() as temp:
            absent = Path(temp) / "no-proc-here"
            table = [
                (100, "Z:\\games\\7DaysToDie.exe"),
                (101, "/opt/7DaysToDie_EAC.exe"),
                (102, "/srv/7DaysToDieServer.x86_64"),
            ]
            with mock.patch.object(client, "_ps_process_table", return_value=table):
                self.assertEqual(client.running_client_pids(absent), [100, 101])
                self.assertTrue(client._is_client_pid(100, absent))
                self.assertFalse(client._is_client_pid(102, absent))
                self.assertFalse(client._is_client_pid(999999, absent))

    def test_the_ps_process_table_is_parsed_by_executable_not_by_substring(self) -> None:
        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.assertIn("ps", argv)
            self.assertEqual("utf-8", kwargs.get("encoding"))
            return subprocess.CompletedProcess(
                argv,
                0,
                "  100 /games/7DaysToDie.exe -skipintro\n"
                "  101 /usr/bin/python3 tool 7DaysToDie_Data/x\n"
                "  102 /srv/7DaysToDieServer.x86_64\n"
                "garbage\n",
                "",
            )

        with mock.patch("sevendtd_asset_pipeline.client.subprocess.run", side_effect=fake_run):
            table = client._ps_process_table()
        self.assertEqual(
            table,
            [
                (100, "/games/7DaysToDie.exe"),
                (101, "/usr/bin/python3"),
                (102, "/srv/7DaysToDieServer.x86_64"),
            ],
        )

    def test_a_ps_that_cannot_answer_reads_as_nothing_running(self) -> None:
        def unavailable(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 1, "", "ps: not supported\n")

        for failure in (unavailable, OSError("no ps here")):
            with mock.patch("sevendtd_asset_pipeline.client.subprocess.run", side_effect=failure):
                self.assertEqual(client._ps_process_table(), [])

    def test_a_windows_host_answers_with_tasklist_when_ps_is_absent(self) -> None:
        """A native Windows client has neither `/proc` nor `ps`.

        Both queries absent read as "nothing running", which is what this
        module exists to refuse: `client launch` would start over a live
        client. `tasklist` is the platform's own spelling of the same question.
        """

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv[0] == "ps":
                raise OSError("no ps here")
            self.assertEqual(argv[0], "tasklist")
            self.assertIn("/FO", argv)
            self.assertIn("CSV", argv)
            return subprocess.CompletedProcess(
                argv,
                0,
                '"7DaysToDie.exe","100","Console","1","1,024 K"\n'
                '"7DaysToDieServer.x86_64","102","Services","0","8 K"\n'
                "garbage\n",
                "",
            )

        with tempfile.TemporaryDirectory() as temp:
            absent = Path(temp) / "no-proc-here"
            with (
                mock.patch("sevendtd_asset_pipeline.client.shutil.which", return_value=None),
                mock.patch("sevendtd_asset_pipeline.client.subprocess.run", side_effect=fake_run),
            ):
                self.assertEqual(client.running_client_pids(absent), [100])
                self.assertTrue(client._is_client_pid(100, absent))
                self.assertFalse(client._is_client_pid(102, absent))

    def test_the_tasklist_table_is_parsed_as_csv(self) -> None:
        """Its memory column is localized and thousands-separated, so not by split."""

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv,
                0,
                '"7DaysToDie.exe","100","Console","1","1,024 K"\n',
                "",
            )

        with mock.patch("sevendtd_asset_pipeline.client.subprocess.run", side_effect=fake_run):
            self.assertEqual(client._tasklist_process_table(), [(100, "7DaysToDie.exe")])

    def test_sink_inputs_are_selected_by_application_name_or_binary(self) -> None:
        inputs: list[dict[str, object]] = [
            {"index": 3, "properties": {"application.name": "Firefox"}},
            {"index": 7, "properties": {"application.name": "7DaysToDie.exe"}},
            {"index": 9, "properties": {"application.process.binary": "7daystodie.exe"}},
            {"index": 11, "properties": "garbage"},
        ]
        self.assertEqual(client.client_sink_inputs(inputs), [7, 9])

    def test_saved_wireplumber_mute_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "stream-properties"
            self.assertIsNone(client.saved_mute_state(state))
            state.write_text('Output/Audio:application.name:7DaysToDie.exe={"mute":true}\n')
            self.assertTrue(client.saved_mute_state(state))
            state.write_text('Output/Audio:application.name:7DaysToDie.exe={"mute":false}\n')
            self.assertFalse(client.saved_mute_state(state))

    def test_discord_pref_is_rewritten_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            reg = Path(temp) / "user.reg"
            reg.write_text(
                "[Software\\The Fun Pimps]\n"
                '"DiscordDisabled_h123"=dword:00000000\n'
                '"Other"=dword:1\n'
            )
            self.assertTrue(client.disable_discord_integration(reg))
            self.assertIn('"DiscordDisabled_h123"=dword:00000001', reg.read_text())
            self.assertIn('"Other"=dword:1', reg.read_text())
            reg.write_text("nothing\n")
            self.assertFalse(client.disable_discord_integration(reg))

    def test_the_discord_edit_leaves_every_other_byte_of_the_hive_alone(self) -> None:
        """The hive is Proton's, not this repository's.

        A byte that is not valid UTF-8 and a CRLF line end both survive a
        read-modify-write done on decoded text only as U+FFFD and LF, so a
        pref edit would quietly rewrite the player's whole registry.
        """
        with tempfile.TemporaryDirectory() as temp:
            reg = Path(temp) / "user.reg"
            original = (
                b"[Software\\\\Win]\r\n"
                b'"Legacy"=dword:000000ff\r\n'
                b'"DiscordDisabled_h123"=dword:00000000\r\n'
                b'"Owner"="caf\xe9 \x81\x9f"\r\n'
            )
            reg.write_bytes(original)
            self.assertTrue(client.disable_discord_integration(reg))
            rewritten = reg.read_bytes()
        self.assertEqual(original.replace(b"dword:00000000", b"dword:00000001"), rewritten)


class LockTests(unittest.TestCase):
    """The shared-client lock this repository reads but does not own.

    Regression cover for a client deployed into someone else's run: the
    process check is blind between two runs of an orchestrator that releases
    and re-acquires, and the lock is the only thing that is not.
    """

    def _lock(self, root: Path, **fields: str) -> Path:
        path = root / "playtest_running"
        path.write_text("".join(f"{k}={v}\n" for k, v in fields.items()), encoding="utf-8")
        return path

    def _stamp(self, age_seconds: float) -> str:
        from datetime import UTC, datetime, timedelta

        moment = datetime.now(UTC) - timedelta(seconds=age_seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_a_fresh_holder_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=self._stamp(5),
            )
            self.assertEqual(client.lock_holder(path), "other-20260823-120000-abc")

    def test_a_stale_holder_reads_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=self._stamp(600),
            )
            self.assertIsNone(client.lock_holder(path))

    def test_an_offset_heartbeat_is_compared_at_the_instant(self) -> None:
        """14:00 CEST is 12:00 UTC; dropping the offset would shift staleness by 2h.

        Europe/Warsaw is CEST (+02:00) on 4 July. A parser that kept the wall
        digits and compared them to UTC `now` would call a 30-second-old hold
        two hours stale, and `held_lock` would overwrite a live playtest claim.
        """
        from datetime import UTC, datetime

        heartbeat = "2026-07-04T14:00:00+02:00"
        now = datetime(2026, 7, 4, 12, 0, 30, tzinfo=UTC).timestamp()
        later = datetime(2026, 7, 4, 12, 3, 0, tzinfo=UTC).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260704-120000-abc",
                heartbeat=heartbeat,
            )
            self.assertEqual(client.lock_holder(path, now=now), "other-20260704-120000-abc")
            self.assertIsNone(client.lock_holder(path, now=later))

    def test_a_naive_heartbeat_is_utc_not_the_host_zone(self) -> None:
        """Offset-less stamps are UTC in this protocol, matching 7dtd-playtest.

        Interpreting `2026-07-04T12:00:00` as America/New_York during EDT
        would treat it as 16:00 UTC and report a just-written hold as free.
        """
        from datetime import UTC, datetime

        now = datetime(2026, 7, 4, 12, 0, 30, tzinfo=UTC).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260704-120000-abc",
                heartbeat="2026-07-04T12:00:00",
            )
            self.assertEqual(client.lock_holder(path, now=now), "other-20260704-120000-abc")

    def test_a_unix_epoch_heartbeat_is_read_as_seconds(self) -> None:
        """7dtd-playtest accepts a numeric epoch; refusing it reads a live hold as free."""
        now = 1_700_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "stale").mkdir()
            fresh = self._lock(
                root,
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=str(now - 5),
            )
            stale = self._lock(
                root / "stale",
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=str(now - 600),
            )
            self.assertEqual(client.lock_holder(fresh, now=now), "other-20260823-120000-abc")
            self.assertIsNone(client.lock_holder(stale, now=now))

    def test_an_unreadable_heartbeat_on_a_running_lock_is_still_held(self) -> None:
        """Garbage while `running=yes` must not read free: that overwrites the claim."""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat="not-a-timestamp",
            )
            self.assertEqual(client.lock_holder(path), "other-20260823-120000-abc")

    def test_running_no_and_a_missing_file_both_read_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(client.lock_holder(self._lock(Path(tmp), running="no")))
            self.assertIsNone(client.lock_holder(Path(tmp) / "absent"))

    def test_a_lock_that_cannot_be_read_is_refused_not_read_free(self) -> None:
        """An unreadable record is a live claim this caller cannot see.

        EACCES, a read error, a directory where the lock belongs: every one of
        them returns no fields, so a reader that treats that as free writes
        into another session's run. Missing is free; unreadable is a refusal.
        """
        with tempfile.TemporaryDirectory() as tmp:
            unreadable = Path(tmp) / "not-a-lock"
            unreadable.mkdir()
            with self.assertRaises(PipelineError) as raised:
                client.lock_holder(unreadable)
            self.assertIn(str(unreadable), str(raised.exception))
            with self.assertRaises(PipelineError):
                client.read_lock(unreadable)

    def test_an_unusable_stale_window_is_refused_not_defaulted(self) -> None:
        """A window that silently became the default, or became zero, is the
        overwrite path: every claim reads free and this session takes over a
        live one. An unusable value must be named instead.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=self._stamp(5),
            )
            for value in ("soon", "0", "-30", "nan", "inf"):
                with (
                    self.subTest(value=value),
                    self.assertRaisesRegex(PipelineError, client.LOCK_STALE_ENV),
                ):
                    client.lock_holder(path, env={client.LOCK_STALE_ENV: value})
            self.assertEqual(
                client.lock_holder(path, env={client.LOCK_STALE_ENV: "600"}),
                "other-20260823-120000-abc",
            )

    def test_a_window_shorter_than_the_heartbeat_is_refused(self) -> None:
        """`PLAYTEST_LOCK_STALE_SEC=20` with a 30 s beat expires a live hold.

        Between two beats the holder's own claim ages past the window, so
        `lock_holder` reads the session free while it is still writing to the
        lock, and the next caller acquires over a run in progress. Refused at
        the same place as a non-numeric window: it is a configuration error
        with the same consequence.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=self._stamp(5),
            )
            for value in ("1", "29", str(client.LOCK_HEARTBEAT_SECONDS)):
                with (
                    self.subTest(value=value),
                    self.assertRaisesRegex(PipelineError, client.LOCK_STALE_ENV),
                ):
                    client.lock_holder(path, env={client.LOCK_STALE_ENV: value})
            shortest = client.MIN_STALE_HEARTBEATS * client.LOCK_HEARTBEAT_SECONDS
            self.assertEqual(
                client.lock_holder(path, env={client.LOCK_STALE_ENV: str(shortest)}),
                "other-20260823-120000-abc",
            )

    def test_deploy_and_launch_refuse_while_another_session_holds_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=self._stamp(5),
            )
            env = {client.LOCK_ENV: str(path)}
            with self.assertRaises(PipelineError) as raised:
                client.refuse_while_held("deploy into the shared Mods folder", env=env)
            self.assertIn("other-20260823-120000-abc", str(raised.exception))

    def test_hold_refuses_a_foreign_command_and_never_runs_it(self) -> None:
        """`client hold` is the guard for writers this package does not own.

        A shell script copying the harness mods in, or a person's one-off `cp`,
        bypasses `deploy`'s lock entirely and lands in whatever run holds the
        client. That happened: a session cleared 7dtd-playtest and
        7dtd-fastconnect out of the shared Mods folder while another session's
        client was live. The command must not run at all when the lock is held
        by someone else — refusing after the write would be no guard.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp),
                running="yes",
                session="other-20260823-120000-abc",
                heartbeat=self._stamp(5),
            )
            witness = Path(tmp) / "the-command-ran"
            env = {client.LOCK_ENV: str(path)}
            stderr = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                contextlib.redirect_stderr(stderr),
            ):
                code = client.main(["hold", "--", "touch", str(witness)])
            self.assertNotEqual(0, code, "a refused hold must exit non-zero")
            self.assertIn("other-20260823-120000-abc", stderr.getvalue())
            self.assertFalse(witness.exists(), "the guarded command ran despite the refusal")

    def test_hold_runs_the_command_when_the_lock_is_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playtest_running"
            witness = Path(tmp) / "the-command-ran"
            with mock.patch.dict(os.environ, {client.LOCK_ENV: str(path)}, clear=False):
                code = client.main(["hold", "--", "touch", str(witness)])
            self.assertEqual(0, code)
            self.assertTrue(witness.exists())
            # And the lock it took for the write is given back, or the next
            # session waits on a holder that already finished.
            self.assertNotEqual("yes", client.read_lock(path).get("running"))

    def test_the_holding_session_is_not_refused_against_itself(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(Path(tmp), running="yes", session="mine-1", heartbeat=self._stamp(5))
            env = {client.LOCK_ENV: str(path), client.LOCK_SESSION_ENV: "mine-1"}
            client.refuse_while_held("launch a client", env=env)

    def test_holding_writes_a_record_and_releases_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playtest_running"
            with client.held_lock("mine-1", path):
                self.assertEqual(client.lock_holder(path), "mine-1")
            self.assertIsNone(client.lock_holder(path))
            self.assertIn("running=no", path.read_text(encoding="utf-8"))

    def test_deploy_writes_only_when_the_lock_is_free(self) -> None:
        """The guard sits on the write, so a free lock still deploys."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mod"
            (root / "Config").mkdir(parents=True)
            (root / "ModInfo.xml").write_text(
                '<?xml version="1.0"?><xml><Name value="ExampleMod" /></xml>', encoding="utf-8"
            )
            (root / "Config" / "items.xml").write_text("<configs />", encoding="utf-8")
            free = Path(tmp) / "playtest_running"
            free.write_text("running=no\n", encoding="utf-8")
            os.environ[client.LOCK_ENV] = str(free)
            try:
                status = client.main(["deploy", str(root), "--mods-dir", str(Path(tmp) / "Mods")])
            finally:
                del os.environ[client.LOCK_ENV]
            self.assertEqual(status, 0)
            self.assertTrue((Path(tmp) / "Mods/ExampleMod/Config/items.xml").is_file())
            self.assertIsNone(client.lock_holder(free))

    def test_deploy_holds_the_lock_across_the_copy(self) -> None:
        """Refuse-then-copy was check-then-act: the hold must cover the write.

        Between the old refusal and the copy finishing, another session could
        acquire and launch, and the deployment landed in that run. The copy
        now runs inside the held lock, so the record is ours for the whole
        write and released after it.
        """
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mod"
            root.mkdir()
            (root / "ModInfo.xml").write_text(
                '<?xml version="1.0"?><xml><Name value="ExampleMod" /></xml>', encoding="utf-8"
            )
            path = Path(tmp) / "playtest_running"
            seen: list[str | None] = []

            def spy(*args: object, **kwargs: object) -> list[str]:
                seen.append(client.lock_holder(path))
                return []

            os.environ[client.LOCK_ENV] = str(path)
            try:
                with patch.object(client, "deploy_mod", spy):
                    client.main(["deploy", str(root), "--mods-dir", str(Path(tmp) / "Mods")])
            finally:
                del os.environ[client.LOCK_ENV]
            self.assertEqual(len(seen), 1, "the copy never ran")
            holder = seen[0]
            assert holder is not None, "the copy ran while no session held the lock"
            self.assertTrue(holder.startswith("shamway-"))
            self.assertIsNone(client.lock_holder(path), "the lock leaked after the deploy")

    def test_hold_for_write_refuses_over_a_fresh_holder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(Path(tmp), running="yes", session="other-1", heartbeat=self._stamp(5))
            env = {client.LOCK_ENV: str(path)}
            with (
                self.assertRaises(PipelineError) as raised,
                client.hold_for_write("deploy into the shared Mods folder", env=env),
            ):
                pass
            self.assertIn("other-1", str(raised.exception))
            # The refusal must not have clobbered the holder's record.
            self.assertEqual(client.lock_holder(path), "other-1")

    def test_the_holding_session_can_write_through_hold_for_write(self) -> None:
        """PLAYTEST_SESSION_ID names this run's holder, so the write proceeds.

        Writing under a run's own id must hold and run the body rather than
        refuse against ourselves, and it must leave that run's claim standing:
        the orchestrator exports the id for the whole run, so releasing the
        borrow would publish `running=no` over a hold the orchestrator is
        still heartbeating while its client runs.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(Path(tmp), running="yes", session="mine-1", heartbeat=self._stamp(5))
            env = {client.LOCK_ENV: str(path), client.LOCK_SESSION_ENV: "mine-1"}
            inside: list[str | None] = []
            with client.hold_for_write("deploy into the shared Mods folder", env=env):
                inside.append(client.lock_holder(path))
            self.assertEqual(inside, ["mine-1"], "the body ran while nobody held the lock")
            self.assertEqual(client.lock_holder(path), "mine-1", "the borrow released the run")

    def test_a_held_command_inherits_the_hold_session(self) -> None:
        """`client hold -- shamway client deploy MOD` must not refuse itself.

        The composition `hold` exists for, and the composition that composes
        the two commands this package owns. Without publishing the session,
        the child mints a second id and refuses against the hold that invoked
        it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(Path(tmp), running="no")
            env = {client.LOCK_ENV: str(path)}
            with client.hold_for_write("deploy into the shared Mods folder", env=env):
                session = env.get(client.LOCK_SESSION_ENV)
                self.assertIsNotNone(session, "the hold did not publish its session")
                # The command the hold wraps reads the same environment, so
                # its own hold borrows this one instead of refusing.
                with client.hold_for_write("deploy into the shared Mods folder", env=env):
                    self.assertEqual(client.lock_holder(path), session)
            self.assertIsNone(client.lock_holder(path))

    def test_an_inherited_session_is_restored_after_the_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {client.LOCK_ENV: str(self._lock(Path(tmp), running="no"))}
            with client.hold_for_write("deploy into the shared Mods folder", env=env):
                pass
            self.assertNotIn(client.LOCK_SESSION_ENV, env)

    def test_an_interrupted_held_command_ends_before_the_lock_releases(self) -> None:
        """The lock may only be released once nothing is writing.

        A `KeyboardInterrupt` out of `subprocess.run` unwinds the hold while
        a child that traps SIGINT, or a descendant in its own session, is
        still copying into the shared Mods folder. The held command puts the
        child alone in a session and signals that whole session, so the
        grandchild's heartbeat stops before the record is cleared.
        """
        with tempfile.TemporaryDirectory() as tmp:
            beats = Path(tmp) / "beats"
            # A child that ignores SIGINT and a grandchild in its own
            # session, which never sees the terminal's signal at all.
            script = (
                "import os, subprocess, sys, time\n"
                "beat = open(sys.argv[1], 'a', buffering=1)\n"
                "subprocess.Popen([sys.executable, '-c',\n"
                "  \"import sys,time\\nopen(sys.argv[1],'a',buffering=1).write('x')\\n"
                '  while True: time.sleep(0.1)", sys.argv[1]],\n'
                "  start_new_session=True)\n"
                "import signal\n"
                "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "while True:\n"
                "    beat.write('.')\n"
                "    time.sleep(0.1)\n"
            )

            def _interrupt(_signum: int, _frame: object) -> None:
                raise KeyboardInterrupt

            previous = signal.signal(signal.SIGALRM, _interrupt)
            try:
                signal.setitimer(signal.ITIMER_REAL, 0.5)
                with self.assertRaises(KeyboardInterrupt):
                    client.run_held_command([sys.executable, "-c", script, str(beats)])
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)
            size = beats.stat().st_size
            time.sleep(1.0)
            self.assertEqual(
                size,
                beats.stat().st_size,
                "the held command's session outlived the interruption that released the lock",
            )

    def test_run_held_command_returns_the_child_status(self) -> None:
        completed = client.run_held_command([sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(3, completed.returncode)

    def test_a_borrow_keeps_the_run_acquired_stamp(self) -> None:
        """A borrowed hold refreshes the heartbeat and dates nothing else."""
        with tempfile.TemporaryDirectory() as tmp:
            # One stamp, taken once: _stamp is relative to now, so recomputing it
            # at the assertion compares against a different second whenever the
            # clock ticks during the hold.
            acquired = self._stamp(300)
            path = self._lock(
                Path(tmp),
                running="yes",
                session="mine-1",
                acquired=acquired,
                heartbeat=self._stamp(5),
            )
            with client.held_lock("mine-1", path):
                fields = client.read_lock(path)
            self.assertEqual(fields.get("acquired"), acquired)
            self.assertEqual(fields.get("running"), "yes")

    def test_nested_holds_in_one_process_release_once(self) -> None:
        """The inner hold borrows; the outer one is what releases the record."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playtest_running"
            with client.held_lock("mine-1", path):
                with client.held_lock("mine-1", path):
                    self.assertEqual(client.lock_holder(path), "mine-1")
                self.assertEqual(
                    client.lock_holder(path), "mine-1", "the inner hold released the outer's claim"
                )
            self.assertIsNone(client.lock_holder(path))
            self.assertIn("running=no", path.read_text(encoding="utf-8"))

    def test_a_stale_record_of_our_own_id_is_taken_over_and_released(self) -> None:
        """Abandoned is not live: an aged-out record is ours to reclaim and clear."""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(
                Path(tmp), running="yes", session="mine-1", heartbeat=self._stamp(600)
            )
            with client.held_lock("mine-1", path):
                self.assertEqual(client.lock_holder(path), "mine-1")
            self.assertIsNone(client.lock_holder(path))

    def test_holding_refuses_over_another_fresh_holder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._lock(Path(tmp), running="yes", session="other-1", heartbeat=self._stamp(5))
            with self.assertRaises(PipelineError), client.held_lock("mine-1", path):
                pass

    def test_release_leaves_a_reclaimed_record_alone(self) -> None:
        """Release clears only a record that names us, never a foreign claim.

        While this session sat frozen past the stale window, another session
        may have taken the documented reclaim. Publishing running=no on the
        way out — the old code did whenever the record did not read as ours —
        erases their live hold and lets a third session start over their run.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playtest_running"
            with client.held_lock("mine-1", path):
                self._lock(Path(tmp), running="yes", session="other-2", heartbeat=self._stamp(600))
            fields = dict(client.read_lock(path))
            self.assertEqual(fields.get("running"), "yes")
            self.assertEqual(fields.get("session"), "other-2")

    def test_heartbeat_does_not_restamp_over_a_reclaiming_session(self) -> None:
        """The heartbeat re-validates ownership under the flock before writing."""
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playtest_running"
            with (
                patch.object(client, "LOCK_HEARTBEAT_SECONDS", 0.02),
                client.held_lock("mine-1", path),
            ):
                # The documented reclaim: our record aged out and another
                # session took over while we were suspended.
                self._lock(
                    Path(tmp),
                    running="yes",
                    session="other-2",
                    acquired=self._stamp(600),
                    heartbeat=self._stamp(0),
                )
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if dict(client.read_lock(path)).get("session") != "other-2":
                        self.fail("the heartbeat clobbered the reclaiming session's record")
                    time.sleep(0.01)
                time.sleep(0.1)
            self.assertEqual(dict(client.read_lock(path)).get("session"), "other-2")

    def test_concurrent_writers_publish_whole_records_and_leave_no_temporaries(self) -> None:
        """Two lock writers must never share a temp file.

        A fixed `<lock>.tmp` let the heartbeat thread and an acquirer truncate
        one temp file together: readers saw interleaved bytes, and the loser
        of the rename pair died on FileNotFoundError mid-heartbeat.
        """
        import threading as threading_module

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playtest_running"
            failures: list[BaseException] = []

            def write(tag: str) -> None:
                try:
                    for _ in range(40):
                        client._write_lock(
                            path,
                            {
                                "running": "yes",
                                "session": f"{tag}-{client.new_session_id('w')}",
                                "acquired": "2026-08-24T00:00:00Z",
                                "heartbeat": "2026-08-24T00:00:00Z",
                            },
                        )
                except BaseException as exc:  # noqa: BLE001 - collected below
                    failures.append(exc)

            threads = [
                threading_module.Thread(target=write, args=(tag,)) for tag in ("alpha", "beta")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(failures, [])
            fields = client.read_lock(path)
            self.assertIn(fields.get("session", "").split("-", 1)[0], {"alpha", "beta"})
            self.assertEqual(
                [entry.name for entry in Path(tmp).iterdir() if ".tmp." in entry.name],
                [],
                "a crashed or raced writer left its temporary behind",
            )


class PortabilityTests(unittest.TestCase):
    """The CLI claims to be portable (docs/getting-started/quickstart.md: Linux, macOS, Windows).

    `fcntl` exists only on Unix, so it must never sit at module scope of
    anything the console script imports: on Windows one top-level import turns
    every command, even `--help`, into ModuleNotFoundError.
    """

    def _run_blocked(self, body: str) -> subprocess.CompletedProcess[str]:
        """Run `body` in a fresh interpreter where importing fcntl fails.

        `sys.modules[name] = None` is the documented way to make an import of
        that name raise ModuleNotFoundError, which stands in for a platform
        (Windows) where the module does not exist at all.
        """
        script = "\n".join(
            (
                "import sys",
                "sys.modules['fcntl'] = None",
                body,
            )
        )
        root = Path(__file__).resolve().parent.parent
        env = dict(os.environ)
        source = str(root / "src")
        env["PYTHONPATH"] = (
            f"{source}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else source
        )
        return subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=False
        )

    def test_the_cli_imports_without_fcntl(self) -> None:
        result = self._run_blocked(
            "import sevendtd_asset_pipeline.client\n"
            "import sevendtd_asset_pipeline.cli\n"
            "print('IMPORTED')\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("IMPORTED", result.stdout)

    def test_holding_the_lock_without_fcntl_is_a_named_error(self) -> None:
        result = self._run_blocked(
            "import tempfile\n"
            "from pathlib import Path\n"
            "from sevendtd_asset_pipeline import client\n"
            "with tempfile.TemporaryDirectory() as tmp:\n"
            "    try:\n"
            "        with client.held_lock('mine-1', Path(tmp) / 'lock'):\n"
            "            pass\n"
            "    except client.PipelineError as exc:\n"
            "        print('PIPELINE-ERROR:', exc)\n"
            "    else:\n"
            "        print('NO-ERROR')\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PIPELINE-ERROR:", result.stdout)
        self.assertNotIn("NO-ERROR", result.stdout)

    def test_writes_degrade_to_refuse_only_without_fcntl(self) -> None:
        """A native Windows client keeps its deploy; it just cannot hold.

        With no flock there is no protocol to serialize through, so the write
        guard falls back to the refuse-only check instead of taking the
        deployment away from that host entirely.
        """
        result = self._run_blocked(
            "import tempfile\n"
            "from pathlib import Path\n"
            "from sevendtd_asset_pipeline import client\n"
            "with tempfile.TemporaryDirectory() as tmp:\n"
            "    lock = Path(tmp) / 'lock'\n"
            "    lock.write_text('running=no\\n', encoding='utf-8')\n"
            "    env = {client.LOCK_ENV: str(lock)}\n"
            "    with client.hold_for_write('deploy into the shared Mods folder', env=env):\n"
            "        print('WROTE-FREE:', client.read_lock(lock))\n"
            "    lock.write_text(\n"
            "        'running=yes\\nsession=other-1\\nheartbeat='\n"
            "        + __import__('datetime').datetime.now(\n"
            "            __import__('datetime').UTC\n"
            "        ).strftime('%Y-%m-%dT%H:%M:%SZ') + '\\n',\n"
            "        encoding='utf-8',\n"
            "    )\n"
            "    try:\n"
            "        with client.hold_for_write('deploy into the shared Mods folder', env=env):\n"
            "            print('WROTE-HELD')\n"
            "    except client.PipelineError as exc:\n"
            "        print('REFUSED:', exc)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WROTE-FREE:", result.stdout)
        self.assertIn("REFUSED: another session holds", result.stdout)
        self.assertNotIn("WROTE-HELD", result.stdout)


class CliTests(unittest.TestCase):
    def test_where_without_a_game_dir_prints_nulls(self) -> None:
        import contextlib
        import io
        import json
        from unittest import mock

        out = io.StringIO()
        # `game_dir_from_env` reads the environment, so a host that exports
        # SEVEN_DAYS_TO_DIE_DIR would answer with a real install and this test
        # would fail for a reason of the developer's shell, not of the code.
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(out):
            code = client.main(["where", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        # Every path is derived from the game directory; with none given (and
        # none in the environment) each derivation reports None rather than a
        # wrong guess, and only the launch line stays derivable.
        self.assertIsNone(data["game_dir"])
        for field in ("compatdata", "user_data", "mods_dir", "log_dir"):
            self.assertIsNone(data[field], f"{field} must be null without a game dir")
        launch = data["launch"]
        self.assertIsInstance(launch, list)
        self.assertTrue(launch, "the launch line is derivable with no game dir")


class FreshClientRunTests(unittest.TestCase):
    """A muted timed run must unmute even when the run fails part-way.

    WirePlumber persists the game stream's mute, so a run that dies between
    muting and the scheduled unmute would otherwise silence every later
    session of this game, not just this run.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.lock = self.root / "playtest_running"
        self.steam = self.root / "steam-stub"
        self.steam.write_text("#!/bin/sh\nexit 0\n")
        self.steam.chmod(0o755)
        os.environ[client.LOCK_ENV] = str(self.lock)
        # fresh_client_run derives the log dir from the game dir unless one is
        # given; the tests patch the log functions, but the derivation itself
        # still runs first and needs a usable answer.
        self.logs = self.root / "logs"
        self.logs.mkdir()
        (self.logs / "output_log_client__test.txt").write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        os.environ.pop(client.LOCK_ENV, None)
        self.temporary.cleanup()

    def _run(
        self,
        *,
        sleep_side_effect: BaseException | None = None,
        stop: bool = False,
        pids: Callable[[], list[int]] | None = None,
    ) -> client.AcceptanceRun:
        self.calls: list[str] = []
        # The run window is recorded, never slept: two seconds of real idle per
        # case bought nothing the recorded value does not pin.
        self.slept: list[float] = []
        report = client.LogReport(log="log", mod_name=None)

        def fake_mute(
            muted: bool, wait_seconds: int = 60, applied: list[int] | None = None
        ) -> list[int]:
            self.calls.append("mute" if muted else "unmute")
            if muted and applied is not None:
                applied.append(7)
            return [7] if muted else []

        def fake_stop(pids: list[int]) -> None:
            self.calls.append("stop")
            if stop:
                raise RuntimeError("the stop failed")

        def fake_sleep(seconds: float) -> None:
            # `subprocess.run` with a timeout waits by polling the child on an
            # exponential backoff capped at 50ms. That is the launcher waiting
            # on Steam, not the run window, which is whole seconds.
            if seconds < 1.0:
                return
            self.slept.append(seconds)
            if sleep_side_effect is not None:
                raise sleep_side_effect

        def no_client() -> list[int]:
            return []

        patches = [
            mock.patch.object(client, "set_client_mute", side_effect=fake_mute),
            mock.patch.object(client, "running_client_pids", side_effect=pids or no_client),
            mock.patch.object(client, "stop_client", side_effect=fake_stop),
            mock.patch.object(
                client, "latest_client_log", return_value=self.root / "client-log.txt"
            ),
            mock.patch.object(client, "scan_log", return_value=report),
            mock.patch("time.sleep", side_effect=fake_sleep),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return client.fresh_client_run(
                game_dir=None,
                mod_name="ExampleMod",
                run_seconds=2,
                mute=True,
                steam_bin=str(self.steam),
                log_dir=self.logs,
            )

    def test_the_freshness_check_runs_inside_the_lock_it_guards(self) -> None:
        """A check taken before the lock belongs to a client we never contended for.

        Another session can take the lock and start the game in the gap between
        the refusal and the hold, and then this run launches over that client
        and reports a rebuild proved by a process that was already warm. So
        the process list is read while this run holds the lock.
        """
        holders: list[str | None] = []

        def record_holder() -> list[int]:
            holders.append(client.lock_holder(self.lock))
            return []

        self._run(pids=record_holder)
        self.assertTrue(holders, "the client process list must be read at all")
        self.assertIsNotNone(holders[0], "the check ran before the lock was held")

    def test_a_running_client_is_refused_under_the_held_lock(self) -> None:
        holders: list[str | None] = []

        def running_under_holder() -> list[int]:
            holders.append(client.lock_holder(self.lock))
            return [4242]

        with self.assertRaisesRegex(PipelineError, "already running"):
            self._run(pids=running_under_holder)
        self.assertIsNotNone(holders[0])
        self.assertIsNone(client.lock_holder(self.lock), "a refusal must not leave it held")

    def test_a_bounded_muted_run_unmutes_before_stopping_the_client(self) -> None:
        # The unmute must precede the stop: once the client exits there is no
        # stream to un-mute, and WirePlumber would save the muted state.
        run = self._run()
        self.assertEqual(["mute", "unmute", "stop"], self.calls)
        self.assertEqual([2], self.slept, "the requested run window is what was waited")
        self.assertTrue(run.unmuted_again)
        self.assertTrue(run.muted)

    def test_a_failure_mid_run_still_unmutes(self) -> None:
        # The interrupt lands inside the run window; the finally must undo the
        # mute, and must not leave the client running behind it either.
        with self.assertRaises(KeyboardInterrupt):
            self._run(sleep_side_effect=KeyboardInterrupt())
        self.assertIn("unmute", self.calls)
        self.assertEqual(["mute", "unmute", "stop"], self.calls)

    def test_a_failed_stop_after_the_unmute_does_not_unmute_twice(self) -> None:
        with self.assertRaises(RuntimeError):
            self._run(stop=True)
        # The scheduled unmute already happened; the cleanup path must not
        # report or retry it as if it had been skipped.
        self.assertEqual(["mute", "unmute", "stop"], self.calls)


class SettledScanTests(unittest.TestCase):
    """A log that exists is not a log that has finished loading mods.

    Measured on a Proton host on 2026-08-24: the client log file appeared at
    20:24:09 and `[MODS]     Loaded Mod: ShamwaySelfTest (1.0.0)` was written
    at 20:24:12. `client launch` scanned the instant the file appeared and
    reported `mod_loaded MISSING` for a mod that had loaded perfectly, which is
    worse than reporting nothing: it sends the reader looking for a deployment
    bug that does not exist.
    """

    def test_a_marker_written_after_the_first_scan_is_still_found(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output_log.txt"
            path.write_text("2026-08-24T20:24:09 0.1 INF Awake\n", encoding="utf-8")
            appended = {"done": False}

            def sleep(_seconds: float) -> None:
                if not appended["done"]:
                    with path.open("a", encoding="utf-8") as handle:
                        for marker in client.markers_for("ShamwaySelfTest"):
                            if marker.positive:
                                handle.write(_line_for(marker.pattern))
                    appended["done"] = True

            report = client.scan_log_settled(
                path, "ShamwaySelfTest", timeout=10.0, poll=0.0, sleep=sleep
            )
            self.assertEqual(report.missing_positive, ())

    def test_a_log_that_never_completes_still_gets_a_verdict(self) -> None:
        ticks = iter([0.0, 1.0, 2.0, 99.0])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output_log.txt"
            path.write_text("nothing interesting\n", encoding="utf-8")
            report = client.scan_log_settled(
                path,
                "ShamwaySelfTest",
                timeout=5.0,
                poll=0.0,
                sleep=lambda _s: None,
                now=lambda: next(ticks),
            )
            self.assertIn("mod_loaded", report.missing_positive)


def _line_for(pattern: str) -> str:
    """A log line that satisfies one marker pattern."""
    return pattern.replace("\\[", "[").replace("\\]", "]").replace("[^\\s]+", "x") + "\n"


class LocalizationRequirementTests(unittest.TestCase):
    """A mod that ships no `Localization.csv` cannot log that it loaded one.

    The marker exists to catch a localization file in the **wrong place**, so
    requiring it from a mod that has none turns a correct mod into a FAIL. That
    happened to this repository's own `examples/SelfTestMod` on 2026-08-24, in
    the same verdict as a `mod_loaded` timing race - two false failures at once,
    which is how a gate stops being read.
    """

    def test_a_mod_without_the_file_does_not_require_the_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mods = Path(directory)
            (mods / "Mod").mkdir()
            self.assertFalse(client.ships_localization(mods, "Mod"))
            keys = {m.key for m in client.markers_for("Mod", False) if m.positive}
            self.assertNotIn("localization_loaded", keys)

    def test_a_mod_that_ships_it_still_requires_the_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mods = Path(directory)
            config = mods / "Mod" / "Config"
            config.mkdir(parents=True)
            (config / "Localization.csv").write_text("Key,English\n", encoding="utf-8")
            self.assertTrue(client.ships_localization(mods, "Mod"))
            keys = {m.key for m in client.markers_for("Mod", True) if m.positive}
            self.assertIn("localization_loaded", keys)

    def test_an_unknown_mods_directory_does_not_invent_a_requirement(self) -> None:
        self.assertFalse(client.ships_localization(None, "Mod"))
        self.assertFalse(client.ships_localization(Path("/nonexistent"), None))


class CaptureArgumentTests(unittest.TestCase):
    """`client capture` refuses argument combinations it would silently resolve.

    Each of these records something somebody else already captured, so nothing
    on this path presses a shutter: a `--file` quietly beating a `--clip`, or a
    `--wait` that never waits, both leave the caller believing a capture
    happened the way they asked for.
    """

    def _run(self, *extra: str) -> int:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = client.main(["capture", "thing", "--allow-no-client", *extra])
        self.assertEqual(1, code)
        self.assertIn("ERROR:", stderr.getvalue())
        return code

    def test_a_frame_and_a_clip_cannot_both_be_supplied(self) -> None:
        self._run("--file", "frame.png", "--clip", "clip-dir")

    def test_a_wait_on_an_already_captured_thing_is_refused(self) -> None:
        self._run("--clip", "clip-dir", "--wait", "2")
        self._run("--file", "frame.png", "--wait", "2")


if __name__ == "__main__":
    unittest.main()
