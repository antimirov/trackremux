import math
import os
import tempfile
import unittest
from unittest.mock import patch

from trackremux.core.config import AppConfig
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.queue import QueueManager


class TestPreferAc3OverHd(unittest.TestCase):
    def test_non_default_ac3_and_eac3_drop_hd(self):
        cfg = AppConfig(prefer_ac3_over_hd=True)
        mf = MediaFile(
            path="/tmp/movie.mkv",
            filename="movie.mkv",
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="truehd", codec_type="audio", language="eng", is_default=True),
                Track(index=2, codec_name="ac3", codec_type="audio", language="eng", is_default=False),
                Track(index=3, codec_name="dts", codec_type="audio", language="ukr", profile="DTS-HD MA"),
                Track(index=4, codec_name="eac3", codec_type="audio", language="ukr", is_default=False),
            ],
        )
        states = cfg.get_target_states(mf)
        self.assertFalse(states[1])
        self.assertTrue(states[2])
        self.assertFalse(states[3])
        self.assertTrue(states[4])

    def test_commentary_or_description_ac3_does_not_drop_main_hd(self):
        cfg = AppConfig(
            prefer_ac3_over_hd=True,
            discard_commentaries=False,
            discard_descriptions=False,
        )
        mf = MediaFile(
            path="/tmp/movie.mkv",
            filename="movie.mkv",
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video"),
                Track(index=1, codec_name="truehd", codec_type="audio", language="eng"),
                Track(
                    index=2,
                    codec_name="ac3",
                    codec_type="audio",
                    language="eng",
                    tags={"title": "Director's Commentary"},
                ),
                Track(
                    index=3,
                    codec_name="ac3",
                    codec_type="audio",
                    language="eng",
                    is_description_disposition=True,
                ),
            ],
        )
        states = cfg.get_target_states(mf)
        self.assertTrue(states[1])

    def test_und_ac3_does_not_drop_und_hd(self):
        cfg = AppConfig(prefer_ac3_over_hd=True)
        mf = MediaFile(
            path="/tmp/movie.mkv",
            filename="movie.mkv",
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video"),
                Track(index=1, codec_name="truehd", codec_type="audio", language="und"),
                Track(index=2, codec_name="ac3", codec_type="audio", language="und"),
            ],
        )
        states = cfg.get_target_states(mf)
        self.assertTrue(states[1])
        self.assertTrue(states[2])


class TestModelInvariants(unittest.TestCase):
    def test_track_invariants_reject_invalid_values(self):
        with self.assertRaises(ValueError):
            Track(index=-1, codec_name="aac", codec_type="audio")
        with self.assertRaises(ValueError):
            Track(index=0, codec_name="aac", codec_type="audio", channels=-2)
        with self.assertRaises(ValueError):
            Track(index=0, codec_name="aac", codec_type="audio", offset_seconds=math.nan)
        with self.assertRaises(ValueError):
            Track(index=0, codec_name="aac", codec_type="audio", offset_seconds=math.inf)

    def test_mediafile_invariants_reject_invalid_values(self):
        with self.assertRaises(ValueError):
            MediaFile(path="/tmp/a.mkv", filename="a.mkv", duration=-1.0)
        with self.assertRaises(ValueError):
            MediaFile(path="/tmp/a.mkv", filename="a.mkv", duration=math.nan)
        with self.assertRaises(ValueError):
            MediaFile(path="/tmp/a.mkv", filename="a.mkv", size_bytes=-5)

    def test_dts_hd_codec_detected_as_dts_hd_ma(self):
        t1 = Track(index=1, codec_name="dts-hd", codec_type="audio")
        t2 = Track(index=2, codec_name="dts-hd", codec_type="audio", profile="DTS-HD MA")
        t3 = Track(index=3, codec_name="dts-hd", codec_type="audio", profile="DTS-HD HRA")
        self.assertTrue(t1.is_dts_hd_ma)
        self.assertTrue(t2.is_dts_hd_ma)
        self.assertFalse(t3.is_dts_hd_ma)


class TestQueueHardening(unittest.TestCase):
    def test_has_pending_task_normalizes_symlinks_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_file = os.path.join(tmp, "movie.mkv")
            with open(real_file, "wb") as f:
                f.write(b"data")
            link_file = os.path.join(tmp, "movie_link.mkv")
            os.symlink(real_file, link_file)

            qm = QueueManager(queue_file_path=os.path.join(tmp, "queue.json"))
            mf = MediaFile(path=real_file, filename="movie.mkv")
            qm.add_task(mf, OutputMode.REMOTE, False)

            self.assertTrue(qm.has_pending_task(link_file))
            rel = os.path.join(tmp, ".", "movie.mkv")
            self.assertTrue(qm.has_pending_task(rel))

    def test_owner_liveness_deduplicated_per_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            qm = QueueManager(queue_file_path=os.path.join(tmp, "queue.json"))
            for i in range(5):
                mf = MediaFile(path=os.path.join(tmp, f"m{i}.mkv"), filename=f"m{i}.mkv")
                qm.add_task(mf, OutputMode.REMOTE, False)
            for t in qm._tasks:
                t.owner_pid = 999999
                t.status = "pending"
            qm._save_unlocked()

            with patch.object(qm, "_is_owner_alive", return_value=True) as mock_alive:
                res = qm.get_next_pending()
                self.assertIsNone(res)
                self.assertEqual(mock_alive.call_count, 1)

    def test_is_ffmpeg_pid_checks_executable_basename(self):
        with tempfile.TemporaryDirectory() as tmp:
            qm = QueueManager(queue_file_path=os.path.join(tmp, "queue.json"))
            with (
                patch.object(qm, "_is_pid_running", return_value=True),
                patch.object(qm, "_get_process_command", return_value="grep ffmpeg /var/log/syslog"),
            ):
                self.assertFalse(qm._is_ffmpeg_pid(12345))
            with (
                patch.object(qm, "_is_pid_running", return_value=True),
                patch.object(qm, "_get_process_command", return_value="/usr/local/bin/ffmpeg -i a.mkv b.mkv"),
            ):
                self.assertTrue(qm._is_ffmpeg_pid(12345))


if __name__ == "__main__":
    unittest.main()
