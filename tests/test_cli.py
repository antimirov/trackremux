import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from trackremux import __main__ as entrypoint
from trackremux.cli import run_cli
from trackremux.core.config import AppConfig
from trackremux.core.library import (
    apply_track_edits,
    discover_external_tracks,
    filter_and_sort_media,
    import_donor_tracks,
    normalize_language_code,
)
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.queue import QueueManager


def _make_media(
    path: str,
    size_bytes: int = 1000,
    duration: float = 100.0,
    tracks: list[Track] | None = None,
    probe_error: str | None = None,
) -> MediaFile:
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        size_bytes=size_bytes,
        duration=duration,
        tracks=tracks if tracks is not None else [],
        probe_error=probe_error,
    )


class LibraryHelpersTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_cli_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sort_and_filter_modes(self):
        m_dts = _make_media(
            os.path.join(self.tmpdir, "b_dts.mkv"),
            size_bytes=500,
            duration=100.0,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="dts", codec_type="audio", language="eng", bit_rate=1_536_000),
                Track(index=2, codec_name="ac3", codec_type="audio", language="rus", bit_rate=448_000),
                Track(index=3, codec_name="subrip", codec_type="subtitle", language="eng"),
            ],
        )
        m_thd = _make_media(
            os.path.join(self.tmpdir, "a_truehd.mkv"),
            size_bytes=900,
            duration=200.0,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="truehd", codec_type="audio", language="eng", bit_rate=3_000_000),
            ],
        )
        m_aac = _make_media(
            os.path.join(self.tmpdir, "c_aac.mkv"),
            size_bytes=300,
            duration=50.0,
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video"),
                Track(index=1, codec_name="aac", codec_type="audio", language="eng", bit_rate=128_000),
                Track(index=2, codec_name="aac", codec_type="audio", language="jpn", bit_rate=128_000),
                Track(index=3, codec_name="aac", codec_type="audio", language="rus", bit_rate=128_000),
            ],
        )
        m_err = _make_media(
            os.path.join(self.tmpdir, "d_broken.mkv"),
            size_bytes=100,
            probe_error="ffprobe failed",
        )
        items = [m_dts, m_thd, m_aac, m_err]

        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, sort_by="name")],
            ["a_truehd.mkv", "b_dts.mkv", "c_aac.mkv", "d_broken.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, sort_by="audio_size")],
            ["a_truehd.mkv", "b_dts.mkv", "c_aac.mkv", "d_broken.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, sort_by="audio_size", order="asc")],
            ["d_broken.mkv", "c_aac.mkv", "b_dts.mkv", "a_truehd.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, sort_by="tracks")],
            ["c_aac.mkv", "b_dts.mkv", "a_truehd.mkv", "d_broken.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, sort_by="size", limit=2)],
            ["a_truehd.mkv", "b_dts.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, filter_mode="dts")],
            ["b_dts.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, filter_mode="hd", sort_by="name")],
            ["a_truehd.mkv", "b_dts.mkv"],
        )
        self.assertEqual(
            [m.filename for m in filter_and_sort_media(items, query="aac")],
            ["c_aac.mkv"],
        )

    def test_apply_track_edits_and_colliding_external_index(self):
        media = _make_media(
            os.path.join(self.tmpdir, "movie.mkv"),
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="dts", codec_type="audio", language="eng"),
                Track(index=2, codec_name="ac3", codec_type="audio", language="und"),
                Track(
                    index=0,
                    codec_name="subrip",
                    codec_type="subtitle",
                    language="ukr",
                    source_path=os.path.join(self.tmpdir, "movie.ukr.srt"),
                    enabled=False,
                ),
            ],
        )
        cfg = AppConfig(keep_langs=["eng", "rus", "ukr"])
        apply_track_edits(
            media,
            set_lang=[("2", "russian"), ("pos:3", "ukrainian")],
            set_title=[("2", "Dub RUS")],
            order=["0", "2", "1", "pos:3"],
            config=cfg,
        )
        self.assertEqual([t.tags.get("title") for t in media.tracks if t.index == 2], ["Dub RUS"])
        self.assertEqual([t.language for t in media.tracks], [None, "rus", "eng", "ukr"])
        self.assertEqual([t.enabled for t in media.tracks], [True, True, True, True])

        # --keep auto-keeps video unless --strict-keep is passed
        apply_track_edits(media, keep=["2"])
        self.assertEqual(
            [(t.codec_type, t.index, t.enabled) for t in media.tracks],
            [("video", 0, True), ("audio", 2, True), ("audio", 1, False), ("subtitle", 0, False)],
        )
        apply_track_edits(media, keep=["2"], strict_keep=True)
        self.assertEqual([t.enabled for t in media.tracks], [False, True, False, False])

    def test_normalize_language_code(self):
        self.assertEqual(normalize_language_code("en"), "eng")
        self.assertEqual(normalize_language_code("Dutch"), "nld")
        self.assertEqual(normalize_language_code("xyz"), "xyz")
        with self.assertRaises(ValueError):
            normalize_language_code("12345")

    def test_discover_external_tracks_and_donor_import(self):
        main_path = os.path.join(self.tmpdir, "Film.mkv")
        ext_sub = os.path.join(self.tmpdir, "Film.ukr.srt")
        donor_path = os.path.join(self.tmpdir, "Film_Donor.mkv")
        for p in (main_path, ext_sub, donor_path):
            with open(p, "wb") as fh:
                fh.write(b"dummy")

        main_media = _make_media(
            main_path,
            duration=100.0,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="aac", codec_type="audio", language="eng"),
            ],
        )
        ext_media = _make_media(
            ext_sub,
            tracks=[Track(index=0, codec_name="subrip", codec_type="subtitle", language="und")],
        )
        donor_media = _make_media(
            donor_path,
            duration=100.0,
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video"),
                Track(index=1, codec_name="ac3", codec_type="audio", language="rus"),
            ],
        )

        def fake_probe(path, force=False, cache=None):
            return {ext_sub: ext_media, donor_path: donor_media}[os.path.abspath(path)]

        with mock.patch("trackremux.core.library.MediaProbe.probe_cached", side_effect=fake_probe):
            ext = discover_external_tracks(main_path, main_media)
            self.assertEqual(len(ext), 1)
            self.assertEqual(ext[0].language, "ukr")
            self.assertEqual(ext[0].source_path, ext_sub)

            imported, off, conf = import_donor_tracks(
                main_media, donor_path, donor_tracks=[1], offset_seconds=1.25, language="ru"
            )
        self.assertEqual(len(imported), 1)
        self.assertEqual(off, 1.25)
        self.assertEqual(conf, 1.0)
        self.assertEqual(imported[0].language, "rus")
        self.assertEqual(imported[0].trackremux_id, 2)
        self.assertTrue(imported[0].enabled)


class CLISubcommandsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_cli_cmd_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = run_cli(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_non_interactive_tty_warns_and_shows_help(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(entrypoint, "is_interactive_terminal", return_value=False),
            mock.patch.object(entrypoint, "start_tui") as mock_tui,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            with self.assertRaises(SystemExit) as ctx:
                entrypoint.main([self.tmpdir])

        self.assertEqual(ctx.exception.code, 2)
        mock_tui.assert_not_called()
        self.assertIn("non-interactive terminal", err.getvalue().lower())
        self.assertIn("scan", out.getvalue())

    def test_cli_flag_shows_help_without_tui(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(entrypoint, "is_interactive_terminal", return_value=True),
            mock.patch.object(entrypoint, "start_tui") as mock_tui,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            entrypoint.main(["--cli"])
        mock_tui.assert_not_called()
        self.assertIn("remux", out.getvalue())

    def test_scan_inspect_and_remux_dry_run_json(self):
        movie = os.path.join(self.tmpdir, "Show.S01E01.mkv")
        ep2 = os.path.join(self.tmpdir, "Show.S01E02.mkv")
        for p in (movie, ep2):
            with open(p, "wb") as fh:
                fh.write(b"x")

        def make_ep(p):
            return _make_media(
                p,
                size_bytes=5000,
                duration=120.0,
                tracks=[
                    Track(index=0, codec_name="hevc", codec_type="video"),
                    Track(index=1, codec_name="dts", codec_type="audio", language="eng", bit_rate=1_536_000),
                    Track(index=2, codec_name="ac3", codec_type="audio", language="und", bit_rate=448_000),
                ],
            )

        with (
            mock.patch(
                "trackremux.cli.scan_media_path",
                return_value=[make_ep(movie), make_ep(ep2)],
            ),
            mock.patch(
                "trackremux.cli.MediaProbe.probe_cached",
                side_effect=lambda p, force=False: make_ep(p),
            ),
        ):
            rc, out, _ = self._run(
                ["scan", self.tmpdir, "--sort", "audio_size", "--filter", "dts", "--json"]
            )
            self.assertEqual(rc, 0)
            payload = json.loads(out)
            self.assertEqual(payload["matched"], 2)
            self.assertTrue(payload["files"][0]["has_dts"])

            rc, out, _ = self._run(["inspect", movie, "--json"])
            self.assertEqual(rc, 0)
            insp = json.loads(out)
            self.assertEqual(insp["hd_audio_badge"], "DTS")
            self.assertEqual(len(insp["tracks"]), 3)

            rc, out, _ = self._run(["batches", self.tmpdir, "--json"])
            self.assertEqual(rc, 0)
            batches = json.loads(out)
            self.assertEqual(batches["group_count"], 1)

            rc, out, _ = self._run(
                [
                    "remux",
                    movie,
                    ep2,
                    "--batch",
                    "--keep",
                    "1,2",
                    "--order",
                    "0,2,1",
                    "--set-lang",
                    "2=rus",
                    "--convert-audio",
                    "--dry-run",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            remux_data = json.loads(out)
            self.assertEqual(remux_data["action"], "dry_run")
            self.assertEqual(len(remux_data["results"]), 2)
            cmd = remux_data["results"][0]["command"]
            self.assertIn("language=rus", cmd)
            self.assertIn("ac3", cmd)

    def test_profile_and_queue_and_cleanup_subcommands(self):
        cfg_path = os.path.join(self.tmpdir, "config.toml")
        rc, out, _ = self._run(
            [
                "profile",
                "set",
                "--config",
                cfg_path,
                "--keep-langs",
                "en,russian",
                "--prefer-ac3-over-hd",
                "true",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["keep_langs"], ["eng", "rus"])

        rc, out, _ = self._run(["profile", "show", "--config", cfg_path, "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["prefer_ac3_over_hd"])

        q_path = os.path.join(self.tmpdir, "queue.json")
        qm = QueueManager(queue_file_path=q_path)
        task = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        qm.update_task_status(task.id, "failed", "boom")
        with mock.patch("trackremux.cli.QueueManager", return_value=qm):
            rc, out, _ = self._run(["queue", "list", "--status", "failed", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["count"], 1)

            rc, out, _ = self._run(["queue", "retry", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["requeued"], 1)

            rc, out, _ = self._run(["queue", "list", "--status", "pending", "--json"])
            self.assertEqual(rc, 0)
            q_payload = json.loads(out)
            self.assertEqual(q_payload["count"], 1)
            self.assertIn("before_tracks", q_payload["tasks"][0])
            self.assertIn("after_tracks", q_payload["tasks"][0])
            self.assertIn("audio_action", q_payload["tasks"][0])
            self.assertIn("est_size_bytes", q_payload["tasks"][0])

            t2 = qm.add_task(_make_media(os.path.join(self.tmpdir, "b.mkv")), OutputMode.LOCAL, False)
            rc, out, _ = self._run(["queue", "move", t2.id[:8], "up", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["direction"], "up")
            self.assertEqual(qm.get_tasks()[0].id, t2.id)

            rc, _, err = self._run(["queue", "move", "does-not-exist", "up"])
            self.assertEqual(rc, 1)
            self.assertIn("Cannot move task", err)

        trash = os.path.join(self.tmpdir, ".trackremux_trash")
        os.makedirs(trash)
        with open(os.path.join(trash, "old.bak"), "wb") as fh:
            fh.write(b"12345")
        rc, out, _ = self._run(["cleanup", self.tmpdir, "--json"])
        self.assertEqual(rc, 0)
        cln = json.loads(out)
        self.assertEqual(cln["removed"], 1)
        self.assertEqual(cln["freed_bytes"], 5)
        self.assertFalse(os.path.exists(trash))

    def test_verbose_debug_and_keyboard_interrupt_handling(self):
        movie = os.path.join(self.tmpdir, "Movie.mkv")
        conv = os.path.join(self.tmpdir, "converted_Movie.mkv")
        for p in (movie, conv):
            with open(p, "wb") as fh:
                fh.write(b"x")

        media = _make_media(
            movie,
            size_bytes=1000,
            duration=60.0,
            tracks=[Track(index=0, codec_name="hevc", codec_type="video")],
        )
        with mock.patch("trackremux.core.library.MediaProbe.probe_cached", return_value=media):
            rc, out, err = self._run(["scan", self.tmpdir, "-v", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["files"][0]["converted_path"], conv)
        self.assertIn("Scanning directory:", err)
        self.assertIn("Listed 1 media file(s)", err)

        with mock.patch("trackremux.core.library.MediaProbe.probe_cached", return_value=media):
            rc, out, err = self._run(["scan", self.tmpdir, "--debug", "--json"])
        self.assertEqual(rc, 0)
        json.loads(out)  # stdout remains pure JSON
        self.assertIn("[DEBUG]", err)
        self.assertIn("stat ", err)

        with mock.patch("trackremux.cli.scan_media_path", side_effect=KeyboardInterrupt):
            rc, _, err = self._run(["scan", self.tmpdir])
        self.assertEqual(rc, 130)
        self.assertIn("Cancelled", err)

        with (
            mock.patch("trackremux.cli.scan_media_path", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self._run(["scan", self.tmpdir, "--debug"])

        with mock.patch("trackremux.__main__.run_cli", return_value=0) as mock_run:
            with self.assertRaises(SystemExit) as ctx:
                entrypoint.main(["--debug", "scan", self.tmpdir])
            self.assertEqual(ctx.exception.code, 0)
            mock_run.assert_called_once()
            self.assertTrue(mock_run.call_args.kwargs["debug"])

    def test_single_canonical_skill_file(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        canonical = os.path.join(repo_root, "skills", "trackremux", "SKILL.md")
        duplicate = os.path.join(repo_root, "trackremux", "skill", "SKILL.md")
        self.assertTrue(os.path.isfile(canonical))
        self.assertFalse(os.path.exists(duplicate))

    def test_skill_subcommand_print_json_and_install(self):
        rc, out, _ = self._run(["skill"])
        self.assertEqual(rc, 0)
        self.assertIn("name: trackremux", out)

        rc, json_out, _ = self._run(["skill", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(json_out)
        self.assertEqual(payload["name"], "trackremux")
        self.assertEqual(payload["content"], out)

        fake_home = os.path.join(self.tmpdir, "home")
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            rc, inst_out, _ = self._run(["skill", "--install", "hermes", "--json"])
        self.assertEqual(rc, 0)
        inst = json.loads(inst_out)
        expected_hermes = os.path.join(fake_home, ".hermes", "skills", "trackremux", "SKILL.md")
        self.assertEqual(inst["installed"], expected_hermes)
        self.assertEqual(inst["target"], "hermes")
        with open(expected_hermes, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), out)

        parent_dir = os.path.join(self.tmpdir, "custom_skills")
        rc, dir_out, _ = self._run(["skill", "--dir", parent_dir])
        self.assertEqual(rc, 0)
        expected_custom = os.path.join(parent_dir, "trackremux", "SKILL.md")
        self.assertIn(expected_custom, dir_out)
        self.assertTrue(os.path.isfile(expected_custom))

        named_dir = os.path.join(self.tmpdir, "other", "trackremux")
        rc, named_out, _ = self._run(["skill", "--dir", named_dir, "--json"])
        self.assertEqual(rc, 0)
        expected_named = os.path.join(named_dir, "SKILL.md")
        self.assertEqual(json.loads(named_out)["installed"], expected_named)
        self.assertTrue(os.path.isfile(expected_named))

        rc, _, err = self._run(["skill", "--dir", "   "])
        self.assertEqual(rc, 1)
        self.assertIn("must not be empty", err)

        cwd_target = os.path.join(self.tmpdir, "proj")
        os.makedirs(cwd_target)
        orig_cwd = os.getcwd()
        try:
            os.chdir(cwd_target)
            rc, agents_out, _ = self._run(["skill", "--install", "agents", "--json"])
        finally:
            os.chdir(orig_cwd)
        self.assertEqual(rc, 0)
        expected_agents = os.path.realpath(
            os.path.join(cwd_target, ".agents", "skills", "trackremux", "SKILL.md")
        )
        self.assertEqual(os.path.realpath(json.loads(agents_out)["installed"]), expected_agents)
        self.assertTrue(os.path.isfile(expected_agents))


class CliValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_cli_validation_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = run_cli(argv)
            except SystemExit as exc:  # argparse argument errors
                rc = int(exc.code or 0)
        return rc, out.getvalue(), err.getvalue()

    def test_limit_must_be_positive(self):
        for bad in ("-1", "0"):
            rc, out, _ = self._run(["scan", self.tmpdir, "--limit", bad, "--json"])
            self.assertEqual(rc, 2)
            payload = json.loads(out)
            self.assertEqual(payload["error"]["type"], "argument_error")
            self.assertIn("--limit", payload["error"]["message"])

    def test_donor_offset_must_be_finite(self):
        for bad in ("nan", "inf", "-inf"):
            rc, out, _ = self._run(
                ["remux", "x.mkv", f"--donor-offset={bad}", "--json"]
            )
            self.assertEqual(rc, 2)
            self.assertIn("finite", json.loads(out)["error"]["message"])

    def test_negative_track_indexes_rejected(self):
        cases = [
            ["remux", "x.mkv", "--donor-ref-track", "-1", "--json"],
            ["donor", "x.mkv", "--ref-track", "-2", "--json"],
        ]
        for argv in cases:
            rc, out, _ = self._run(argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn("non-negative", json.loads(out)["error"]["message"])

        movie = os.path.join(self.tmpdir, "movie.mkv")
        with open(movie, "wb") as fh:
            fh.write(b"x")
        for argv in (
            ["remux", movie, "--keep=-1", "--dry-run", "--json"],
            ["remux", movie, "--drop=pos:-1", "--dry-run", "--json"],
            ["remux", movie, "--set-lang=-1=eng", "--dry-run", "--json"],
            ["remux", movie, "--donor-tracks=-1", "--dry-run", "--json"],
        ):
            rc, out, _ = self._run(argv)
            self.assertEqual(rc, 1, argv)
            self.assertIn("error", json.loads(out))

    def test_json_operational_error_is_structured(self):
        rc, out, err = self._run(["inspect", "/nonexistent.mkv", "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("not found", json.loads(out)["error"]["message"])
        self.assertEqual(err, "")

        rc, out, _ = self._run(["inspect", "/nonexistent.mkv", "--format", "json"])
        self.assertEqual(rc, 1)
        self.assertIn("error", json.loads(out))

        rc, out, err = self._run(["inspect", "/nonexistent.mkv"])
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("Error:", err)

    def test_enable_external_implies_include_external(self):
        movie = os.path.join(self.tmpdir, "movie.mkv")
        with open(movie, "wb") as fh:
            fh.write(b"x")
        media = _make_media(
            movie,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="aac", codec_type="audio", language="eng"),
            ],
        )
        ext = Track(
            index=0,
            codec_name="subrip",
            codec_type="subtitle",
            language="eng",
            source_path=os.path.join(self.tmpdir, "movie.en.srt"),
            enabled=False,
        )
        with (
            mock.patch(
                "trackremux.cli.MediaProbe.probe_cached", return_value=media
            ),
            mock.patch(
                "trackremux.cli.discover_external_tracks", return_value=[ext]
            ) as mock_discover,
        ):
            rc, out, _ = self._run(
                ["remux", movie, "--enable-external", "--dry-run", "--json"]
            )
        self.assertEqual(rc, 0)
        mock_discover.assert_called_once()
        self.assertTrue(ext.enabled)
        enabled = json.loads(out)["results"][0]["enabled_tracks"]
        self.assertTrue(any(t["source_path"] for t in enabled))

    def test_dashdash_opens_file_named_like_subcommand(self):
        target = os.path.join(self.tmpdir, "scan")
        with open(target, "wb") as fh:
            fh.write(b"x")
        orig_cwd = os.getcwd()
        try:
            os.chdir(self.tmpdir)
            with (
                mock.patch.object(
                    entrypoint, "is_interactive_terminal", return_value=True
                ),
                mock.patch.object(entrypoint, "start_tui") as mock_tui,
            ):
                entrypoint.main(["--", "scan"])
        finally:
            os.chdir(orig_cwd)
        mock_tui.assert_called_once_with(
            os.path.join(self.tmpdir, "scan"), single_file=True
        )


if __name__ == "__main__":
    unittest.main()
