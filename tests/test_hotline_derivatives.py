import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import hotline_derivatives as hotline


class HotlineDerivativesTest(unittest.TestCase):
    def test_discovers_exact_owned_my_drive_siblings_and_canonical_map(self):
        api = Mock()
        root = "my_drive_root"
        files = api.files.return_value
        files.get.return_value.execute.return_value = {"id": root}

        def child(item_id, name, parent, mime=hotline.FOLDER_MIME):
            request = Mock()
            request.execute.return_value = {"files": [{
                "id": item_id, "name": name, "parents": [parent], "ownedByMe": True, "mimeType": mime,
            }]}
            return request

        files.list.side_effect = [
            child("owned_backup", "Vimeo Backup", root),
            child("backup_maps", "Maps", "owned_backup"),
            child("audio_map_id", "audio-map.json", "backup_maps", "application/json"),
            child("yemot_folder", "_Yemot Hotline", root),
        ]
        drive = hotline.DerivativeDrive.discover(api)
        self.assertEqual((drive.folder_id, drive.map_id), ("yemot_folder", "audio_map_id"))
        files.get.assert_called_once_with(fileId="root", fields="id")
        calls = [call.kwargs for call in files.list.call_args_list]
        self.assertEqual([query["q"].split(" in parents")[0] for query in calls],
                         ["'my_drive_root'", "'owned_backup'", "'backup_maps'", "'my_drive_root'"])
        for query in calls:
            self.assertIn("'me' in owners", query["q"])
            self.assertFalse(query["includeItemsFromAllDrives"])
        files.create.assert_not_called()
        files.update.assert_not_called()

    def test_discovery_refuses_ambiguous_or_non_owned_items(self):
        api = Mock()
        files = api.files.return_value
        files.get.return_value.execute.return_value = {"id": "my_drive_root"}
        backup = {"id": "owned_backup", "name": "Vimeo Backup", "parents": ["my_drive_root"],
                  "ownedByMe": True, "mimeType": hotline.FOLDER_MIME}
        results = [
            {"files": []},
            {"files": [backup, {**backup, "id": "second_backup"}]},
            {"files": [backup], "nextPageToken": "another"},
            {"files": [{**backup, "ownedByMe": False}]},
        ]
        for response in results:
            with self.subTest(response=response):
                files.list.return_value.execute.return_value = response
                with self.assertRaisesRegex(hotline.DerivativeError, "Vimeo Backup"):
                    hotline.DerivativeDrive.discover(api)

    def test_partial_explicit_configuration_does_not_fall_back_to_discovery(self):
        with patch.dict("os.environ", {"HOTLINE_DERIVATIVE_FOLDER_ID": "yemot_folder"}, clear=True):
            with patch("sys.argv", ["hotline_derivatives.py"]):
                with self.assertRaisesRegex(hotline.DerivativeError, "both valid Drive IDs"):
                    hotline.main()

    def test_bounded_candidates_use_canonical_ids(self):
        rows = [{"vimeoId": str(number), "audioDriveId": f"canonical_{number:04d}"} for number in range(1, 50)]
        rows.append({"vimeoId": "50", "audioDriveId": "canonical_0049"})
        self.assertEqual(hotline.candidates(rows)[0], ("50", "canonical_0049"))
        self.assertEqual(len(hotline.candidates(rows)), hotline.SCAN_LIMIT)
        self.assertEqual(hotline.candidates(rows, vimeo_id="12"), [("12", "canonical_0012")])
        self.assertEqual(hotline.candidates(rows, before="12")[0], ("11", "canonical_0011"))
        already_exported = {f"canonical_{number:04d}" for number in range(10, 50)}
        self.assertEqual(hotline.candidates(rows, exported=already_exported)[0], ("9", "canonical_0009"))

    def test_batch_skips_current_derivatives_and_bounds_attempt_count(self):
        ids = [f"canonical_{index:04d}" for index in range(4)]
        checksum = "ab" * 16
        source = {"name": "Audio.mp3", "size": str(hotline.MAX_OUTPUT_BYTES + 1), "md5Checksum": checksum.upper()}
        drive = Mock()
        drive.metadata.return_value = source
        drive.existing.side_effect = [{
            "mimeType": "audio/mpeg", "size": "1024",
            "properties": hotline.derivative_properties(ids[0], checksum),
        }, None, None]
        with patch.object(hotline, "process", side_effect=[hotline.DerivativeError("Unable to encode"), (16, 500)]) as process:
            result = hotline.convert_batch(drive, [(str(index), source_id) for index, source_id in enumerate(ids)], 2)
        self.assertEqual(result, 1)
        self.assertEqual(process.call_count, 2)
        self.assertEqual(drive.metadata.call_count, 3)
        first_attempt = process.call_args_list[0].args
        self.assertEqual(first_attempt[1], ids[1])
        self.assertEqual(first_attempt[4], {
            "irgunHotlineSourceId": ids[1],
            "irgunHotlineSourceChecksum": checksum,
            "irgunHotlineProfile": "mp3-8k-mono-v1",
        })

    def test_refuses_existing_unmanaged_name(self):
        api = Mock()
        api.files.return_value.list.return_value.execute.return_value = {"files": [
            {"name": "canonical_0001.yemot.mp3", "mimeType": "audio/mpeg", "properties": {}},
        ]}
        drive = hotline.DerivativeDrive(api, "folder_fake", "map_fake_file")
        with self.assertRaisesRegex(hotline.DerivativeError, "unrelated or duplicate"):
            drive.existing("canonical_0001.yemot.mp3", "canonical_0001")
        api.files.return_value.update.assert_not_called()

    def test_refuses_public_destination(self):
        api = Mock()
        api.permissions.return_value.list.return_value.execute.return_value = {"permissions": [{"type": "anyone"}]}
        drive = hotline.DerivativeDrive(api, "folder_fake", "map_fake_file")
        with self.assertRaisesRegex(hotline.DerivativeError, "shared publicly"):
            drive.check_privacy()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is unavailable")
    def test_full_duration_mono_8khz_16kbps_and_8kbps(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source.mp3"
            result = Path(temp) / "result.mp3"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-c:a", "libmp3lame", str(source),
            ], check=True)
            self.assertEqual(hotline.encode(source, result)[0], 16)
            stream, duration = hotline.probe(result)
            self.assertEqual((stream["codec_name"], stream["sample_rate"], stream["channels"]), ("mp3", "8000", 1))
            self.assertAlmostEqual(duration, 12, delta=0.3)
            with patch.object(hotline, "MAX_OUTPUT_BYTES", 18_000):
                bitrate, byte_count = hotline.encode(source, result)
            self.assertEqual(bitrate, 8)
            self.assertLessEqual(byte_count, 18_000)
            self.assertAlmostEqual(hotline.probe(result)[1], 12, delta=0.3)
            with patch.object(hotline, "MAX_OUTPUT_BYTES", 4096):
                with self.assertRaisesRegex(hotline.DerivativeError, "Full-length"):
                    hotline.encode(source, result)


if __name__ == "__main__":
    unittest.main()
