import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import date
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

    def test_automatic_runs_refuse_a_nonowner_grant(self):
        api = Mock()
        api.permissions.return_value.list.return_value.execute.return_value = {"permissions": [
            {"type": "user", "role": "owner"}, {"type": "user", "role": "reader"},
        ]}
        drive = hotline.DerivativeDrive(api, "folder_fake", "map_fake_file")
        drive.owner_only = True
        with self.assertRaisesRegex(hotline.DestinationError, "owner-only"):
            drive.check_privacy()

    def test_public_catalog_requires_audio_and_preserves_verified_dates(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps([
            {"vimeoId": "1", "hasAudio": True, "lectureDate": "2026-12-13"},
            {"vimeoId": "2", "hasAudio": True, "lectureDate": "2026-02-31"},
            {"vimeoId": "3", "hasAudio": False, "lectureDate": "2026-12-13"},
            {"vimeoId": "4", "hasAudio": True, "created": "2026-12-13"},
            {"vimeoId": "5", "hasAudio": True, "lectureDate": "2026-12-13T00:00:00Z"},
            {"vimeoId": "1", "hasAudio": True},
        ]).encode()
        with patch.object(hotline, "urlopen", return_value=response):
            published = hotline.published_recordings()
        self.assertEqual(published, {"1": date(2026, 12, 13), "2": None, "4": None, "5": None})
        # Keep the verified identity when a newer unpublished or undated Vimeo ID shares its MP3.
        shared = [{"vimeoId": str(index), "audioDriveId": "canonical_0001"} for index in (1, 2, 3, 6)]
        self.assertEqual(hotline.candidates(shared, lecture_dates=published), [("1", "canonical_0001")])
        self.assertEqual(hotline.candidates(shared[1:], lecture_dates=published), [("2", "canonical_0001")])
        archive = [{"vimeoId": str(index), "audioDriveId": f"canonical_{index:04d}"} for index in range(1, 70)]
        self.assertEqual(len(hotline.candidates(archive, lecture_dates={str(n): None for n in range(1, 70)}, limit=None)), 69)

    def test_drive_creation_time_requires_a_valid_rfc3339_timestamp(self):
        self.assertEqual(hotline.drive_created_date("2024-02-29T23:17:14.032Z"), date(2024, 2, 29))
        self.assertEqual(hotline.drive_created_date("2024-02-29T23:17:14-05:00"), date(2024, 2, 29))
        for value in (None, "2026-02-29T16:36:00Z", "2026-09-15", "2026-09-15T22:00:00",
                      "2026-09-15T25:00:00Z", "2026-09-15T11:00:00+01:99"):
            with self.subTest(value=value):
                self.assertIsNone(hotline.drive_created_date(value))

    def test_automatic_order_prioritizes_new_items_and_wraps_the_cursor(self):
        rows = [(str(index), f"canonical_{index:04d}") for index in range(1, 16)]
        now = 200
        results = {item[1]: {"next_check": now + 10} for item in rows}
        for index in (1, 7, 14):
            results.pop(f"canonical_{index:04d}")
        state = {"cursor": ["5", "canonical_0005"], "results": results}
        with patch.object(hotline, "RECENT_WINDOW", 3):
            order = list(hotline.automatic_order(rows, state, now))
        self.assertEqual(order, [(("14", "canonical_0014"), False),
                                 (("1", "canonical_0001"), True), (("7", "canonical_0007"), True)])

    def test_new_vimeo_has_priority_over_large_standalone_backlog(self):
        vimeo = [("1257133667", "new_vimeo_0001"), ("1256855758", "new_vimeo_0002")]
        standalone = [(f"audio:a-{index:040d}", f"standalone_{index:04d}")
                      for index in range(30)]
        urgent = ("audio:kh-41934997", "kh_source_0001")
        state = {"cursor": None, "results": {}}
        rows = standalone + [urgent] + vimeo
        order = list(hotline.automatic_order(rows, state, 1000))
        self.assertEqual(order[:2], [(item, False) for item in vimeo])
        self.assertEqual(order[2], (urgent, False))
        self.assertEqual(len(order), len(rows))
        self.assertEqual(len({item for item, _ in order}), len(rows))

    def test_higher_size_cap_immediately_retries_only_old_size_quarantines(self):
        rows = [("4", "canonical_0004"), ("3", "canonical_0003"),
                ("2", "canonical_0002"), ("1", "canonical_0001")]
        results = {
            "canonical_0004": {"status": "quarantined", "reason": hotline.SIZE_CAP_REASON, "next_check": 5000},
            "canonical_0003": {"status": "quarantined", "reason": hotline.SIZE_CAP_REASON,
                               "max_output_bytes": hotline.MAX_OUTPUT_BYTES, "next_check": 5000},
            "canonical_0002": {"status": "quarantined", "reason": "Other problem", "next_check": 5000},
            "canonical_0001": {"status": "ready", "next_check": 5000},
        }
        state = {"cursor": None, "results": results}
        self.assertEqual(list(hotline.automatic_order(rows, state, 1000)), [(rows[0], False)])

    def test_automatic_batch_quarantines_an_unfit_recording_and_keeps_advancing(self):
        now = 1000
        drive = Mock()
        state = {"version": hotline.STATE_VERSION, "profile": hotline.PROFILE, "cursor": None, "results": {}}
        drive.load_archive_state.return_value = state
        drive.quota_remaining.return_value = None
        drive.is_archive_source.return_value = True
        checksum = "ab" * 16
        source = {"name": "Original.mp3", "size": str(hotline.MAX_OUTPUT_BYTES + 1), "md5Checksum": checksum}
        drive.metadata.side_effect = [source, source, {**source, "size": "800"}]
        drive.existing.return_value = None
        rows = [("3", "canonical_0003"), ("2", "canonical_0002"), ("1", "canonical_0001")]
        with patch.object(hotline, "RECENT_WINDOW", 0), patch.object(hotline, "process", side_effect=[
            hotline.UnfitAudio("Exceeds telephone format limit"), hotline.DerivativeError("Temporary encoder failure"),
        ]):
            hotline.prepare_automatic(drive, rows, 3, lecture_dates=dict.fromkeys("123", date(2026, 12, 13)), now=now)
        self.assertEqual(state["cursor"], ["1", "canonical_0001"])
        results = state["results"]
        self.assertEqual(results["canonical_0003"]["status"], "quarantined")
        self.assertEqual(results["canonical_0002"]["status"], "retry")
        self.assertEqual(results["canonical_0002"]["next_check"], now + 1800)
        self.assertEqual(results["canonical_0001"]["status"], "direct")
        self.assertEqual(list(hotline.automatic_order(rows, state, now + 10)), [])
        self.assertEqual(list(hotline.automatic_order(rows, state, now + 1800)), [(rows[1], True)])
        drive.save_archive_state.assert_called_once_with(state)

    def test_automatic_batch_falls_back_only_for_canonical_mp3s_with_valid_drive_creation_time(self):
        drive = Mock()
        state = {"version": hotline.STATE_VERSION, "profile": hotline.PROFILE, "cursor": None, "results": {}}
        drive.load_archive_state.return_value = state
        drive.quota_remaining.return_value = None
        drive.is_archive_source.side_effect = [True, True, True, True, False]
        checksum = "ab" * 16
        original = {"name": "Original.mp3", "size": str(hotline.MAX_OUTPUT_BYTES + 1), "md5Checksum": checksum}
        dated = {**original, "createdTime": "2026-09-15T17:04:10.345Z"}
        drive.metadata.side_effect = [dated, dated, {**original, "size": "800", "createdTime": "invalid"},
                                     {**original, "size": "800"}, dated]
        drive.existing.side_effect = [None, {"mimeType": "audio/mpeg", "size": "500", "properties":
                                            hotline.derivative_properties("canonical_0004", checksum)}]
        rows = [(str(index), f"canonical_{index:04d}") for index in (5, 4, 3, 2, 1)]
        lecture_dates = {"5": None, "4": None, "3": None, "2": date(2026, 9, 14), "1": None}
        with patch.object(hotline, "process", return_value=(16, 800)) as process:
            hotline.prepare_automatic(drive, rows, 5, lecture_dates=lecture_dates, now=1000)
        process.assert_called_once_with(drive, "canonical_0005", dated, None,
                                        hotline.derivative_properties("canonical_0005", checksum))
        results = state["results"]
        self.assertEqual([results[key]["status"] for _, key in rows],
                         ["ready", "ready", "quarantined", "direct", "quarantined"])
        self.assertEqual(results["canonical_0004"]["bytes"], 500)
        self.assertIn("Drive creation time", results["canonical_0003"]["reason"])
        self.assertIn("outside the MP3 archive", results["canonical_0001"]["reason"])

    def test_automatic_batch_stops_at_drive_capacity_without_mutating(self):
        drive = Mock()
        drive.quota_remaining.return_value = hotline.MAX_OUTPUT_BYTES
        with self.assertRaisesRegex(hotline.DerivativeError, "insufficient free space"):
            hotline.prepare_automatic(drive, [("1", "canonical_0001")], 1, lecture_dates={"1": None}, now=1000)
        drive.metadata.assert_not_called()
        drive.save_archive_state.assert_not_called()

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


class VerifiedVimeoAliasTests(unittest.TestCase):
    def setUp(self):
        self.vid = "1211246668"
        self.source_id = "canonical_source_1"
        self.alias_id = "identical_source_1"
        self.source = {
            "id": self.source_id, "name": "2026-07-20 - Original.mp3",
            "ownedByMe": True, "parents": ["verified_archive_parent"],
            "mimeType": "audio/mpeg", "size": "83996590",
            "md5Checksum": hotline.LOW_BITRATE_REPAIRS[self.vid],
            "sha256Checksum": "a" * 64, "capabilities": {"canDownload": True},
        }
        self.alias = {**self.source, "id": self.alias_id,
                      "name": "2026-07-20 - Identical original.mp3"}
        self.drive = Mock()
        self.drive.metadata.return_value = self.source
        self.drive.is_archive_source.return_value = True
        self.list_result = self.drive.api.files.return_value.list.return_value.execute
        self.list_result.return_value = {"files": [self.source, self.alias]}
        self.selected = [(self.vid, self.source_id)]

    def test_accepts_only_exact_byte_identical_owned_archive_alias(self):
        self.list_result.return_value["files"] += [
            {**self.alias, "id": "different_hash_file", "sha256Checksum": "b" * 64},
            {**self.alias, "id": "different_parent_file", "parents": ["another_archive_parent"]},
            {**self.alias, "id": "unowned_source_file", "ownedByMe": False},
            {**self.alias, "id": "wrong_size_file", "size": "1"},
        ]
        result = hotline.verified_vimeo_alias_candidates(self.drive, self.selected)
        self.assertEqual(result, [(self.vid, self.alias_id)])
        self.drive.api.files.return_value.create.assert_not_called()
        self.drive.api.files.return_value.update.assert_not_called()
        order = list(hotline.automatic_order(
            self.selected + result,
            {"cursor": None, "results": {self.source_id: {
                "status": "ready", "repair8": True,
                "source_checksum": self.source["md5Checksum"], "next_check": 5000,
            }}}, 1000))
        self.assertEqual(order[0][0], (self.vid, self.alias_id))

    def test_refuses_ambiguous_incomplete_or_already_selected_alias(self):
        self.list_result.return_value = {"files": [
            self.source, self.alias, {**self.alias, "id": "second_identical_file"}]}
        self.assertEqual(hotline.verified_vimeo_alias_candidates(self.drive, self.selected), [])
        self.list_result.return_value = {"files": [self.alias], "nextPageToken": "more"}
        self.assertEqual(hotline.verified_vimeo_alias_candidates(self.drive, self.selected), [])
        self.list_result.return_value = {"files": [self.source, self.alias]}
        self.assertEqual(hotline.verified_vimeo_alias_candidates(
            self.drive, self.selected + [("999999", self.alias_id)]), [])

    def test_does_not_broaden_other_repairs_or_unverified_source(self):
        self.assertEqual(hotline.verified_vimeo_alias_candidates(
            self.drive, [("1073665821", self.source_id)]), [])
        self.drive.metadata.assert_not_called()
        self.drive.metadata.return_value = {**self.source, "md5Checksum": "b" * 32}
        self.assertEqual(hotline.verified_vimeo_alias_candidates(self.drive, self.selected), [])
        self.drive.api.files.return_value.list.assert_not_called()


class StandaloneDerivativeTests(unittest.TestCase):
    def test_kh_oversized_uses_only_jerusalem_year_folder_and_import_marker(self):
        entry = {"name": "2026-08-13 - Shiur.mp3", "mimeType": "audio/mpeg",
                 "description": "Shiur\nKol Halashon recording 41934997 | 2026-08-13"}
        path = ("Skver Yerushalayim", "5786")
        self.assertEqual(hotline.kh_oversized_identity(path, entry, 25_000_000), "audio:kh-41934997")
        self.assertIsNone(hotline.kh_oversized_identity(path, entry, 19_999_999))
        self.assertIsNone(hotline.kh_oversized_identity(("Other City", "5786"), entry, 25_000_000))
        self.assertIsNone(hotline.kh_oversized_identity(path, {**entry, "description": ""}, 25_000_000))
        self.assertIsNone(hotline.kh_oversized_identity(path, {**entry, "name": "Other.mp3"}, 25_000_000))
        self.assertIsNone(hotline.kh_oversized_identity(("Skver Yerushalayim", "Private"), entry, 25_000_000))

    def test_kh_oversized_prioritized_without_duplicate_or_early_retry(self):
        urgent = ("audio:kh-41934997", "kh_source_0001")
        held = ("audio:kh-41934998", "kh_source_0002")
        normal = ("audio:zzz", "normal_source_1")
        state = {"cursor": None, "results": {held[1]: {"next_check": 5000}}}
        order = list(hotline.automatic_order([normal, held, urgent], state, 1000))
        self.assertEqual(order[0], (urgent, False))
        self.assertEqual([item for item, _ in order].count(urgent), 1)
        self.assertNotIn(held, [item for item, _ in order])

    def test_standalone_identity_and_name_normalization(self):
        self.assertTrue(hotline.STANDALONE_ID.fullmatch("audio:a-abc123"))
        self.assertEqual(hotline.normalized_name("  Rabbi  Smith’s - Shiur.MP3 "), "rabbi smiths shiur mp3")
        self.assertTrue(hotline.excluded_audio_name("_private"))
        self.assertTrue(hotline.excluded_audio_name("Paid Shiurim"))
        self.assertFalse(hotline.excluded_audio_name("Williamsburg"))

    def test_standalone_small_source_still_requires_phone_copy(self):
        from unittest.mock import MagicMock, patch
        source_id = "standalone_source_1"
        identity = "audio:a-standalone"
        match = (source_id, ("shiur mp3", 1000), "source_parent_1", "source_root_1")
        drive = MagicMock()
        drive.quota_remaining.return_value = None
        drive.load_archive_state.return_value = {"version": hotline.STATE_VERSION, "profile": hotline.PROFILE,
                                                 "cursor": None, "results": {}}
        drive.metadata.return_value = {"id": source_id, "name": "Shiur.mp3", "size": "1000",
                                       "mimeType": "audio/mpeg", "md5Checksum": "a" * 32}
        drive.is_standalone_source.return_value = True
        drive.existing.return_value = None
        with patch.object(hotline, "process", return_value=(16, 900)) as process:
            hotline.prepare_automatic(drive, [(identity, source_id)], 1, lecture_dates={},
                                      standalone_sources={identity: match}, now=1000)
        process.assert_called_once()
        drive.is_standalone_source.assert_called_once()
        drive.is_archive_source.assert_not_called()
        state = drive.save_archive_state.call_args.args[0]
        self.assertEqual(state["results"][source_id]["status"], "ready")
        self.assertEqual(state["results"][source_id]["bytes"], 900)



import hashlib
import io
from contextlib import redirect_stdout
import time
import unittest
from unittest.mock import Mock, patch
import hotline_derivatives as m

class PermanentExclusionTest(unittest.TestCase):
    identity = "audio:a-test-permanent"
    alt_identity = "audio:a-test-transient"
    exact = "TEST_DRIVE_ID_123456"
    transient = "TEST_DRIVE_OTHER_987654"
    source = "123456"
    def setUp(self):
        fixture = {self.identity:(self.source, 100, 1000), self.alt_identity:("654321",100,1000)}
        digest = hashlib.sha256(f"{self.identity}|{self.source}|{self.exact}".encode()).hexdigest()
        self.addCleanup(patch.stopall)
        patch.object(m,"KH_SOURCE_RECOVERY",fixture).start()
        patch.object(m,"KH_PERMANENT_CORRUPT_HASHES",frozenset({digest})).start()
    def test_exact_only(self):
        self.assertTrue(m.kh_permanently_excluded(self.identity,self.exact))
        self.assertFalse(m.kh_permanently_excluded(self.identity,self.transient))
        self.assertFalse(m.kh_permanently_excluded(self.alt_identity,self.exact))
        self.assertFalse(m.kh_permanently_excluded("994157123",self.exact))
        self.assertFalse(m.kh_permanently_excluded(self.identity,None))
        with patch.dict(m.KH_SOURCE_RECOVERY,{self.identity:("999999",100,1000)}):
            self.assertFalse(m.kh_permanently_excluded(self.identity,self.exact))
    def test_recovery_guard_before_download_and_transient_retry(self):
        drive = Mock()
        state = {"results":{},"kh_source_recovery_v1":{self.exact:{"status":"retry","next_check":0}}}
        selected=[(self.identity,self.exact),(self.alt_identity,self.transient)]
        sources={self.identity:(self.exact,{}),self.alt_identity:(self.transient,{})}
        boro={self.identity:True,self.alt_identity:True}
        with patch.object(m,"kh_recover_source",side_effect=m.KHRecoveryError("transient")) as recover:
            m.kh_recover_pending(drive,selected,sources,state,1000,boro,time.monotonic()+1000,5)
            recover.assert_called_once()
            self.assertEqual(recover.call_args[0][1:3],(self.alt_identity,self.transient))
            self.assertEqual(state["kh_source_recovery_v1"][self.transient]["next_check"],4600)
            self.assertEqual(state["kh_source_recovery_v1"][self.exact],{"status":"retry","next_check":0})
            drive.save_archive_state.assert_called_once()
    def test_automatic_order_filters_exact_and_keeps_vimeo(self):
        drive=Mock()
        drive.quota_remaining.return_value=None
        drive.load_archive_state.return_value={"results":{}}
        selected=[(self.identity,self.exact),(self.alt_identity,self.transient),("994157123","OTHER_VIMEO_ID")]
        expected=selected[1:]
        out=io.StringIO()
        with patch.object(m,"automatic_order",return_value=iter(())) as order, patch.object(m,"kh_recover_pending") as recover, redirect_stdout(out):
            m.prepare_automatic(drive,selected,5,lecture_dates={},standalone_sources={self.identity:(self.exact,{}),self.alt_identity:(self.transient,{})},now=1000,boro_groups={self.identity:True,self.alt_identity:True})
            self.assertTrue(all(c.args[0]==expected for c in order.call_args_list))
            self.assertEqual(recover.call_args.args[1], expected)
            self.assertIn("KH permanent corrupt-source skips: 1",out.getvalue())
            drive.metadata.assert_not_called()
    def test_backoff_still_respected(self):
        drive=Mock()
        state={"results":{},"kh_source_recovery_v1":{self.transient:{"status":"retry","next_check":2000}}}
        with patch.object(m,"kh_recover_source") as recover:
            m.kh_recover_pending(drive,[(self.alt_identity,self.transient)],{self.alt_identity:(self.transient,{})},state,1000,{self.alt_identity:True},time.monotonic()+1000,5)
            recover.assert_not_called()
            drive.save_archive_state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
