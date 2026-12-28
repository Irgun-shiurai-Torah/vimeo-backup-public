"""Prepare private Yemot-size MP3s from canonical Vimeo and published Drive audio."""

import argparse
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import Request, urlopen

FOLDER_MIME = "application/vnd.google-apps.folder"
PROFILE = "mp3-8k-mono-v1"
MAX_DIRECT_BYTES = 7_075_844
MAX_OUTPUT_BYTES = 15_000_000
SIZE_CAP_REASON = "Full-length audio exceeds the Yemot size cap even at 8 kbps"
# Confirmed upload failures that should get a verified low-bitrate telephone copy.
LOW_BITRATE_REPAIRS = {
    "audio:a-9d447e0c12a52f77f36a34fdcd590b4fe5af": "f6ca9d6d23fd178328803b18892aa7b2",
    # These three exact originals passed strict full-source and telephone audio decoding.
    "1073665821": "a0f350d29b90bb9487e9b2ff9477fb24",
    "1211246668": "b040ee65b4445e4a1f15b596f8f7cf29",
    "audio:a-71ca111d3dd1794fd7d7b9f546ec08ede263": "02715a3da5385479fbf7bcd3dbbfde5a",
}
MAX_SOURCE_BYTES = 300_000_000
MAX_MAP_BYTES = 8_000_000
SCAN_LIMIT = 40
AUTOMATIC_LIMIT = 20
AUTOMATIC_SCAN_LIMIT = 120
AUTOMATIC_SECONDS = 20 * 60
RECENT_WINDOW = 12
STATE_NAME = "_hotline-derivative-state.json"
STATE_PROPERTY = {"irgunHotlineDerivativeState": "1"}
STATE_VERSION = 1
MAX_STATE_BYTES = 2_000_000
PUBLIC_CATALOG = "https://api.irgunshiuraitorah.com/video-map"
PUBLIC_AUDIO_CATALOG = "https://api.irgunshiuraitorah.com/audio-map"
STANDALONE_ROOT_NAME = "Audio Shiurim"
MAX_STANDALONE_FOLDERS = 500
MAX_STANDALONE_FILES = 20000
DAY_SECONDS = 86400
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,180}")
VIMEO_ID = re.compile(r"[0-9]{1,20}")
STANDALONE_ID = re.compile(r"audio:[A-Za-z0-9_-]{1,120}")
FILE_FIELDS = (
    "id,name,mimeType,size,parents,trashed,ownedByMe,md5Checksum,sha256Checksum,createdTime,"
    "properties,capabilities(canAddChildren,canDownload)"
)
SOURCE_PROPERTY = "irgunHotlineSourceId"
CHECKSUM_PROPERTY = "irgunHotlineSourceChecksum"
PROFILE_PROPERTY = "irgunHotlineProfile"


class DerivativeError(RuntimeError):
    """An actionable error safe to report in the public workflow log."""


class UnfitAudio(DerivativeError):
    """A source cannot produce a playable telephone copy within the current profile."""


class DestinationError(DerivativeError):
    """The Drive destination changed or failed its privacy checks."""


def source_checksum(file):
    for field, length in (("md5Checksum", 32), ("sha256Checksum", 64)):
        value = str(file.get(field) or "").lower()
        if re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
            return value
    raise DerivativeError("Original Drive audio has no usable checksum")


def derivative_properties(source_id, checksum):
    return {SOURCE_PROPERTY: source_id, CHECKSUM_PROPERTY: checksum, PROFILE_PROPERTY: PROFILE}


def candidates(audio_map, vimeo_id=None, before=None, exported=(), *, limit=SCAN_LIMIT, lecture_dates=None):
    if not isinstance(audio_map, list):
        raise DerivativeError("Canonical audio-map.json is not an array")
    entries = []
    for item in audio_map:
        if not isinstance(item, dict):
            raise DerivativeError("Canonical audio-map.json has an invalid entry")
        vid, drive_id = str(item.get("vimeoId") or ""), str(item.get("audioDriveId") or "")
        if VIMEO_ID.fullmatch(vid) and DRIVE_ID.fullmatch(drive_id) and (lecture_dates is None or vid in lecture_dates):
            if (vimeo_id is None or vid == vimeo_id) and (before is None or int(vid) < int(before)):
                entries.append((vid, drive_id))
    # A shared canonical MP3 keeps its date-verified Vimeo identity when available.
    entries.sort(key=lambda entry: (bool(lecture_dates and lecture_dates[entry[0]]), int(entry[0])), reverse=True)
    unique = {}
    for vid, drive_id in entries:
        unique.setdefault(drive_id, vid)
    if vimeo_id and len(unique) != 1:
        raise DerivativeError("Expected one canonical audio source for the selected Vimeo ID")
    ordered = list(unique.items())
    if not vimeo_id and not before:
        ordered.sort(key=lambda entry: entry[0] in exported)
    return [(vid, drive_id) for drive_id, vid in ordered[:limit]]


def verified_lecture_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def drive_created_date(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def published_recordings(boro_groups=None):
    try:
        request = Request(PUBLIC_CATALOG, headers={
            "Accept": "application/json", "User-Agent": "IrgunHotline/1.0 (irgunshiuraitorah.com)",
        })
        with urlopen(request, timeout=30) as response:
            contents = response.read(MAX_MAP_BYTES + 1)
        if len(contents) > MAX_MAP_BYTES:
            raise DerivativeError("Published Irgun catalog exceeded the size limit")
        catalog = json.loads(contents)
    except (URLError, OSError, ValueError) as error:
        raise DerivativeError("Published Irgun audio catalog could not be read") from error
    if not isinstance(catalog, list):
        raise DerivativeError("Published Irgun catalog has an invalid structure")
    published = {}
    for entry in catalog:
        if not isinstance(entry, dict) or entry.get("hasAudio") is not True:
            continue
        vid = str(entry.get("vimeoId") or entry.get("id") or "")
        if not VIMEO_ID.fullmatch(vid):
            continue
        if boro_groups is not None:
            boro_groups[vid] = boro_groups.get(vid, False) or is_boro_archive_group(
                entry.get("location"), entry.get("locationHe"), entry.get("showcase"),
                entry.get("series"), entry.get("program"))
        lecture_date = verified_lecture_date(entry.get("lectureDate"))
        if lecture_date or vid not in published:
            published[vid] = lecture_date
    if not published:
        raise DerivativeError("Published Irgun catalog returned no audio recordings")
    return published


def normalized_name(value):
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"[\u0591-\u05bd\u05bf-\u05c7\"'׳״’‘]", "", text)
    return " ".join("".join(char if unicodedata.category(char)[0] in "LN" else " "
                            for char in text).split()).lower()


def is_boro_archive_group(*labels):
    """Treat Boro Park and Amud Yomi as one lower-priority archive group."""
    aliases = ("boro park", "borough park", "boropark", "boroughpark",
               "amud yomi", "amudyomi", "amud hayomi", "עמוד יומי", "עמוד היומי",
               "בורו פארק", "בארא פארק", "בארו פארק")
    for label in labels:
        words = " " + normalized_name(label) + " "
        if any(" " + alias + " " in words for alias in aliases):
            return True
    return False


def excluded_audio_name(name):
    if not name or str(name).lstrip().startswith(("_", ".")):
        return True
    label = normalized_name(name)
    return (bool(re.search(r"(?:^| )(?:paid|private|pending|unpublished|drafts?|archived|restricted)(?: |$)", label))
            or label in {"hls", "maps", "video", "video shiurim", "videos", "system", "trash",
                         "recycle bin", "סל אשפה", "בתשלום", "שיעורים בתשלום", "פרטי", "ממתין"})


def kh_oversized_identity(path, entry, size):
    """Recognize verified Kol Halashon imports only in the public Jerusalem year folders."""
    if (len(path) != 2 or path[0] != "Skver Yerushalayim"
            or not re.fullmatch(r"5[6-9][0-9]{2}", path[1])
            or not 20_000_000 <= size <= MAX_SOURCE_BYTES
            or entry.get("mimeType") != "audio/mpeg"):
        return None
    match = re.search(r"\nKol Halashon recording ([0-9]{1,8}) \| ([0-9]{4}-[0-9]{2}-[0-9]{2})\s*$",
                      str(entry.get("description") or ""))
    if (not match or not verified_lecture_date(match[2])
            or not str(entry.get("name") or "").startswith(match[2] + " - ")):
        return None
    return "audio:kh-" + str(int(match[1]))


def published_standalone_recordings():
    """Use the same published standalone audio catalogue as the hotline reader."""
    try:
        request = Request(PUBLIC_AUDIO_CATALOG, headers={
            "Accept": "application/json", "User-Agent": "IrgunHotline/1.0 (irgunshiuraitorah.com)",
        })
        with urlopen(request, timeout=30) as response:
            contents = response.read(MAX_MAP_BYTES + 1)
        if len(contents) > MAX_MAP_BYTES:
            raise DerivativeError("Published standalone audio catalog exceeded the size limit")
        catalog = json.loads(contents)
    except (URLError, OSError, ValueError) as error:
        raise DerivativeError("Published standalone audio catalog could not be read") from error
    if not isinstance(catalog, dict) or not isinstance(catalog.get("items"), list):
        raise DerivativeError("Published standalone audio catalog has an invalid structure")
    by_key = {}
    for item in catalog["items"]:
        if not isinstance(item, dict):
            continue
        identity = "audio:" + str(item.get("id") or "")
        name = item.get("name")
        try:
            size = int(item.get("size") or 0)
        except (ValueError, TypeError):
            continue
        if not STANDALONE_ID.fullmatch(identity) or not isinstance(name, str) or size <= 0:
            continue
        key = (normalized_name(name), size)
        if not key[0]:
            continue
        if key in by_key and by_key[key] != identity:
            by_key[key] = None  # ambiguous public title and size: never guess
        else:
            by_key[key] = identity
    return {key: identity for key, identity in by_key.items() if identity}


def probe(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "format=duration:stream=codec_name,sample_rate,channels", "-of", "json", str(path)],
            capture_output=True, check=True, timeout=40,
        )
        data = json.loads(result.stdout)
        duration = float(data["format"]["duration"])
        stream = data["streams"][0]
    except (subprocess.SubprocessError, OSError, ValueError, IndexError, KeyError) as error:
        raise DerivativeError("Could not read source or derivative audio metadata") from error
    if not math.isfinite(duration) or duration <= 0:
        raise DerivativeError("Audio duration could not be verified")
    return stream, duration


def encode(source, destination, *, prefer_8kbps=False):
    stream, duration = probe(source)
    if stream.get("codec_name") != "mp3":
        raise UnfitAudio("Canonical audio source is not an MP3")
    for bitrate in ((8,) if prefer_8kbps else (16, 8)):
        # Try the higher quality if the estimated payload fits, then use the
        # actual encoded size to account for MP3 frames and metadata.
        if duration * bitrate * 125 > MAX_OUTPUT_BYTES:
            continue
        try:
            subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                 "-map", "0:a:0", "-map_metadata", "-1", "-ac", "1", "-ar", "8000", "-c:a",
                 "libmp3lame", "-b:a", f"{bitrate}k",
                 *(["-write_xing", "1"] if prefer_8kbps else []), str(destination)],
                capture_output=True, check=True, timeout=180,
            )
        except (subprocess.SubprocessError, OSError) as error:
            raise DerivativeError("FFmpeg could not encode the full source MP3") from error
        size = destination.stat().st_size
        if size > MAX_OUTPUT_BYTES:
            continue
        output, output_duration = probe(destination)
        if (size <= 0 or output.get("codec_name") != "mp3" or output.get("sample_rate") != "8000"
                or output.get("channels") != 1 or abs(output_duration - duration) > 1):
            raise DerivativeError("Derivative codec, channels, sample rate, or duration did not validate")
        if prefer_8kbps:
            try:
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(destination),
                                "-map", "0:a:0", "-f", "null", "-"],
                               capture_output=True, check=True, timeout=180)
            except (subprocess.SubprocessError, OSError) as error:
                raise DerivativeError("Low-bitrate telephone copy failed full decode verification") from error
        return bitrate, size
    raise UnfitAudio(SIZE_CAP_REASON)


class DerivativeDrive:
    def __init__(self, api, folder_id, map_id):
        self.api = api
        self.folder_id = folder_id
        self.map_id = map_id
        self.owner_only = False
        self.state_file_id = None
        self.archive_folder_id = None
        self.archive_parents = {}

    @classmethod
    def discover(cls, api):
        files = api.files()
        root = files.get(fileId="root", fields="id").execute(num_retries=3).get("id", "")
        if not DRIVE_ID.fullmatch(root):
            raise DerivativeError("Could not find the backup account's My Drive root")

        def owned_child(parent, name, folder=True):
            result = files.list(
                q=f"'{parent}' in parents and 'me' in owners and name = '{name}' and trashed = false",
                spaces="drive", corpora="user", includeItemsFromAllDrives=False, pageSize=2,
                fields="nextPageToken,files(id,name,mimeType,parents,ownedByMe)",
            ).execute(num_retries=3)
            rows = result.get("files", [])
            if len(rows) != 1 or result.get("nextPageToken"):
                raise DerivativeError(f"Expected exactly one owner-controlled Drive item named {name}")
            row = rows[0]
            mime = row.get("mimeType", "")
            valid_type = mime == FOLDER_MIME if folder else mime and not mime.startswith("application/vnd.google-apps.")
            if (row.get("name") != name or row.get("parents") != [parent] or row.get("ownedByMe") is not True
                    or not valid_type or not DRIVE_ID.fullmatch(row.get("id", ""))):
                raise DerivativeError(f"The Drive item named {name} did not match its required location or type")
            return row["id"]

        backup = owned_child(root, "Vimeo Backup")
        maps = owned_child(backup, "Maps")
        audio_map = owned_child(maps, "audio-map.json", folder=False)
        folder = owned_child(root, "_Yemot Hotline")
        return cls(api, folder, audio_map)

    def metadata(self, file_id):
        return self.api.files().get(fileId=file_id, fields=FILE_FIELDS, supportsAllDrives=True).execute(num_retries=3)

    def read_audio_map(self):
        source_map = self.metadata(self.map_id)
        parents = source_map.get("parents") or []
        if (source_map.get("name") != "audio-map.json" or source_map.get("trashed") or len(parents) != 1
                or not 0 < int(source_map.get("size") or 0) <= MAX_MAP_BYTES):
            raise DerivativeError("Expected the existing Vimeo Backup/Maps/audio-map.json file")
        maps = self.metadata(parents[0])
        if maps.get("name") != "Maps" or maps.get("trashed") or len(maps.get("parents") or []) != 1:
            raise DerivativeError("Canonical audio map is outside the Vimeo Backup Maps folder")
        backup = self.metadata(maps["parents"][0])
        destination = self.metadata(self.folder_id)
        if (backup.get("name") != "Vimeo Backup" or backup.get("trashed")
                or backup.get("mimeType") != FOLDER_MIME or destination.get("mimeType") != FOLDER_MIME
                or destination.get("trashed") or destination.get("id") == backup.get("id")
                or not backup.get("parents") or destination.get("parents") != backup.get("parents")
                or not destination.get("capabilities", {}).get("canAddChildren")):
            raise DerivativeError("Choose a private Drive folder alongside Vimeo Backup")
        if self.owner_only and (not all(entry.get("ownedByMe") is True for entry in (source_map, maps, backup, destination))
                                or destination.get("name") != "_Yemot Hotline"):
            raise DerivativeError("Automatic derivatives require the owner's canonical archive and _Yemot Hotline folder")
        self.archive_folder_id = backup["id"]
        self.check_privacy()
        media = self.api.files().get_media(fileId=self.map_id, supportsAllDrives=True).execute(num_retries=3)
        if len(media) > MAX_MAP_BYTES:
            raise DerivativeError("Canonical audio map exceeded the size limit")
        return json.loads(media)

    def is_archive_source(self, source):
        parents = source.get("parents") or []
        if len(parents) != 1 or not DRIVE_ID.fullmatch(str(parents[0])):
            return False
        parent_id = parents[0]
        if parent_id not in self.archive_parents:
            parent = self.metadata(parent_id)
            self.archive_parents[parent_id] = (
                parent.get("mimeType") == FOLDER_MIME and not parent.get("trashed")
                and parent.get("parents") == [self.archive_folder_id]
            )
        return self.archive_parents[parent_id]

    def standalone_sources(self, published, *, boro_groups=None):
        """Match public catalogue entries inside the one shared Audio Shiurim root."""
        if not published:
            return {}
        files = self.api.files()
        configured = os.environ.get("HOTLINE_STANDALONE_ROOT_ID", "").strip()
        if configured:
            if not DRIVE_ID.fullmatch(configured):
                raise DerivativeError("Invalid standalone Audio Shiurim folder ID")
            root = self.metadata(configured)
        else:
            result = files.list(
                q=f"name = '{STANDALONE_ROOT_NAME}' and mimeType = '{FOLDER_MIME}' and trashed = false",
                spaces="drive", corpora="user", includeItemsFromAllDrives=True,
                supportsAllDrives=True, pageSize=2,
                fields="nextPageToken,incompleteSearch,files(id,name,mimeType,trashed,capabilities(canListChildren))",
            ).execute(num_retries=3)
            roots = result.get("files", [])
            if result.get("incompleteSearch") or result.get("nextPageToken") or len(roots) != 1:
                raise DerivativeError("Expected one accessible Audio Shiurim root; configure its exact ID if ambiguous")
            root = roots[0]
        if (root.get("name") != STANDALONE_ROOT_NAME or root.get("mimeType") != FOLDER_MIME
                or root.get("trashed") or not DRIVE_ID.fullmatch(str(root.get("id") or ""))
                or root.get("capabilities", {}).get("canListChildren") is False):
            raise DerivativeError("Standalone Audio Shiurim folder did not pass validation")
        root_id = root["id"]
        pending, seen, matches = [(root_id, ())], set(), {}
        inspected = 0
        while pending:
            parent, path = pending.pop()
            if parent in seen:
                continue
            seen.add(parent)
            if len(seen) > MAX_STANDALONE_FOLDERS:
                raise DerivativeError("Standalone audio folder traversal exceeded its safety limit")
            page = None
            while True:
                result = files.list(
                    q=f"'{parent}' in parents and trashed = false",
                    fields="nextPageToken,incompleteSearch,files(id,name,description,mimeType,size,parents,trashed,capabilities(canDownload,canListChildren))",
                    pageSize=1000, pageToken=page, supportsAllDrives=True, includeItemsFromAllDrives=True,
                ).execute(num_retries=3)
                if result.get("incompleteSearch") or not isinstance(result.get("files"), list):
                    raise DerivativeError("Standalone audio listing was incomplete")
                for entry in result["files"]:
                    inspected += 1
                    if inspected > MAX_STANDALONE_FILES:
                        raise DerivativeError("Standalone audio listing exceeded its safety limit")
                    source_id, name = entry.get("id"), entry.get("name")
                    if (not DRIVE_ID.fullmatch(str(source_id or "")) or entry.get("parents") != [parent]
                            or entry.get("trashed") or excluded_audio_name(name)):
                        continue
                    if entry.get("mimeType") == FOLDER_MIME:
                        if entry.get("capabilities", {}).get("canListChildren") is not False:
                            pending.append((source_id, path + (name,)))
                        continue
                    if (entry.get("mimeType") != "audio/mpeg" or not str(name).lower().endswith(".mp3")
                            or entry.get("capabilities", {}).get("canDownload") is False):
                        continue
                    try:
                        size = int(entry.get("size") or 0)
                    except (ValueError, TypeError):
                        continue
                    key = (normalized_name(name), size)
                    identity = kh_oversized_identity(path, entry, size) or published.get(key)
                    if identity and 0 < size <= MAX_SOURCE_BYTES:
                        if boro_groups is not None:
                            boro_groups[identity] = (boro_groups.get(identity, False)
                                                     or is_boro_archive_group(*path))
                        record = (source_id, key, parent, root_id)
                        # Multiple originals for the same published identity are ambiguous.
                        if identity in matches and matches[identity] != record:
                            matches[identity] = None
                        else:
                            matches[identity] = record
                page = result.get("nextPageToken")
                if not page:
                    break
        return {identity: record for identity, record in matches.items() if record}

    def is_standalone_source(self, source, match):
        if not match:
            return False
        source_id, key, parent, root_id = match
        if (source.get("id") != source_id or source.get("parents") != [parent]
                or source.get("mimeType") != "audio/mpeg" or excluded_audio_name(source.get("name"))
                or (normalized_name(source.get("name")), int(source.get("size") or 0)) != key):
            return False
        seen = set()
        while parent != root_id:
            if parent in seen or len(seen) >= 25:
                return False
            seen.add(parent)
            folder = self.metadata(parent)
            parents = folder.get("parents") or []
            if (folder.get("mimeType") != FOLDER_MIME or folder.get("trashed")
                    or excluded_audio_name(folder.get("name")) or len(parents) != 1
                    or not DRIVE_ID.fullmatch(str(parents[0]))):
                return False
            parent = parents[0]
        return True

    def check_privacy(self, file_id=None):
        target = file_id or self.folder_id
        page = None
        owner_found = False
        while True:
            response = self.api.permissions().list(
                fileId=target, fields="nextPageToken,permissions(type,role)", pageSize=100,
                pageToken=page, supportsAllDrives=True,
            ).execute(num_retries=3)
            permissions = response.get("permissions", [])
            if any(item.get("type") in {"anyone", "domain"} for item in permissions):
                raise DestinationError("The derivative destination is shared publicly or domain-wide")
            if self.owner_only and any(item.get("role") != "owner" for item in permissions):
                raise DestinationError("Automatic derivatives require an owner-only Drive destination")
            owner_found = owner_found or any(item.get("role") == "owner" for item in permissions)
            page = response.get("nextPageToken")
            if not page:
                if self.owner_only and not owner_found:
                    raise DestinationError("The derivative destination owner could not be verified")
                return

    def quota_remaining(self):
        data = self.api.about().get(fields="storageQuota(limit,usage)").execute(num_retries=3)
        quota = data.get("storageQuota") or {}
        return max(0, int(quota["limit"]) - int(quota.get("usage") or 0)) if quota.get("limit") else None

    def load_archive_state(self):
        files = self.api.files()
        data = files.list(
            q=f"'{self.folder_id}' in parents and name = '{STATE_NAME}' and trashed = false",
            fields="nextPageToken,incompleteSearch,files(id,name,mimeType,size,ownedByMe,parents,properties)",
            pageSize=2, supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute(num_retries=3)
        rows = data.get("files", [])
        if data.get("incompleteSearch") or data.get("nextPageToken") or len(rows) > 1:
            raise DerivativeError("Private derivative progress file was ambiguous")
        if not rows:
            return {"version": STATE_VERSION, "profile": PROFILE, "cursor": None, "results": {}}
        row = rows[0]
        if (row.get("ownedByMe") is not True or row.get("parents") != [self.folder_id]
                or row.get("properties") != STATE_PROPERTY or row.get("mimeType") != "application/json"
                or not DRIVE_ID.fullmatch(row.get("id", ""))
                or not 0 < int(row.get("size") or 0) <= MAX_STATE_BYTES):
            raise DerivativeError("Private derivative progress file has unexpected metadata")
        self.check_privacy(row["id"])
        raw = files.get_media(fileId=row["id"], supportsAllDrives=True).execute(num_retries=3)
        if len(raw) > MAX_STATE_BYTES:
            raise DerivativeError("Private derivative progress file exceeded the size limit")
        try:
            state = json.loads(raw)
        except ValueError as error:
            raise DerivativeError("Private derivative progress file is invalid JSON") from error
        if (not isinstance(state, dict) or state.get("version") != STATE_VERSION
                or state.get("profile") != PROFILE or not isinstance(state.get("results"), dict)):
            raise DerivativeError("Private derivative progress file has an unexpected format or profile")
        cursor = state.get("cursor")
        if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 2
                                  or not (VIMEO_ID.fullmatch(str(cursor[0])) or STANDALONE_ID.fullmatch(str(cursor[0])))
                                  or not DRIVE_ID.fullmatch(str(cursor[1]))):
            raise DerivativeError("Private derivative progress file has an invalid cursor")
        self.state_file_id = row["id"]
        return state

    def save_archive_state(self, state):
        from googleapiclient.http import MediaIoBaseUpload

        raw = json.dumps(state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(raw) > MAX_STATE_BYTES:
            raise DerivativeError("Private derivative progress file exceeded the size limit")
        self.check_privacy()
        if self.state_file_id:
            self.check_privacy(self.state_file_id)
        files = self.api.files()
        media = MediaIoBaseUpload(io.BytesIO(raw), mimetype="application/json", resumable=False)
        args = {"media_body": media, "fields": "id,size,properties", "supportsAllDrives": True}
        if self.state_file_id:
            req = files.update(fileId=self.state_file_id, body={"properties": STATE_PROPERTY}, **args)
            expected = self.state_file_id
        else:
            expected = files.generateIds(count=1).execute(num_retries=3)["ids"][0]
            req = files.create(body={"id": expected, "name": STATE_NAME, "parents": [self.folder_id],
                                     "mimeType": "application/json", "properties": STATE_PROPERTY}, **args)
        result = req.execute(num_retries=3)
        if result.get("id") != expected or result.get("properties") != STATE_PROPERTY or int(result.get("size") or 0) != len(raw):
            raise DerivativeError("Drive did not verify the private derivative progress update")
        self.state_file_id = expected

    def existing(self, name, source_id):
        response = self.api.files().list(
            q=f"'{self.folder_id}' in parents and name = '{name}' and trashed = false",
            fields=f"nextPageToken,files({FILE_FIELDS})", pageSize=2, supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=3)
        rows = response.get("files", [])
        if not rows:
            return None
        entry = rows[0]
        properties = entry.get("properties") or {}
        if (len(rows) != 1 or response.get("nextPageToken") or entry.get("mimeType") != "audio/mpeg"
                or set(properties) != {SOURCE_PROPERTY, CHECKSUM_PROPERTY, PROFILE_PROPERTY}
                or properties.get(SOURCE_PROPERTY) != source_id or properties.get(PROFILE_PROPERTY) != PROFILE):
            raise DerivativeError("Derivative filename is occupied by an unrelated or duplicate Drive item")
        if self.owner_only:
            if entry.get("ownedByMe") is not True or entry.get("parents") != [self.folder_id]:
                raise DerivativeError("Existing telephone copy is outside the private destination or has a different owner")
            self.check_privacy(entry["id"])
        return entry

    def exported_source_ids(self):
        ids, page = set(), None
        while True:
            response = self.api.files().list(
                q=f"'{self.folder_id}' in parents and trashed = false and mimeType = 'audio/mpeg' "
                  f"and properties has {{ key='{PROFILE_PROPERTY}' and value='{PROFILE}' }}",
                fields="nextPageToken,incompleteSearch,files(name,size,properties)",
                pageSize=1000, pageToken=page, supportsAllDrives=True, includeItemsFromAllDrives=True,
            ).execute(num_retries=3)
            if response.get("incompleteSearch"):
                raise DerivativeError("Drive returned an incomplete derivative listing")
            for entry in response.get("files", []):
                properties = entry.get("properties") or {}
                source_id = properties.get(SOURCE_PROPERTY, "")
                if (DRIVE_ID.fullmatch(source_id) and entry.get("name") == f"{source_id}.yemot.mp3"
                        and properties.get(PROFILE_PROPERTY) == PROFILE
                        and 0 < int(entry.get("size") or 0) <= MAX_OUTPUT_BYTES):
                    ids.add(source_id)
            page = response.get("nextPageToken")
            if not page:
                return ids

    def download(self, file_id, path):
        from googleapiclient.http import MediaIoBaseDownload

        media = self.api.files().get_media(fileId=file_id, supportsAllDrives=True)
        with path.open("wb") as handle:
            downloader = MediaIoBaseDownload(handle, media, chunksize=8 * 1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=3)
                if handle.tell() > MAX_SOURCE_BYTES:
                    raise DerivativeError("Downloaded audio exceeded the source size limit")

    def upload(self, path, name, properties, old):
        from googleapiclient.http import MediaFileUpload

        media = MediaFileUpload(str(path), mimetype="audio/mpeg", resumable=True, chunksize=8 * 1024 * 1024)
        args = {"media_body": media, "fields": FILE_FIELDS, "supportsAllDrives": True}
        if old:
            request = self.api.files().update(fileId=old["id"], body={"properties": properties}, **args)
        else:
            generated = self.api.files().generateIds(count=1).execute(num_retries=3)["ids"][0]
            request = self.api.files().create(body={
                "id": generated, "name": name, "parents": [self.folder_id], "properties": properties,
            }, **args)
        entry = None
        while entry is None:
            _, entry = request.next_chunk(num_retries=3)
        if not ready(entry, properties) or entry.get("size") is None or int(entry["size"]) != path.stat().st_size:
            raise DerivativeError("Drive did not confirm the verified derivative metadata and size")


def ready(entry, properties):
    return (entry and entry.get("mimeType") == "audio/mpeg" and entry.get("properties") == properties
            and 0 < int(entry.get("size") or 0) <= MAX_OUTPUT_BYTES)


def process(drive, source_id, source, previous, properties, *, prefer_8kbps=False):
    checksum = properties[CHECKSUM_PROPERTY]
    name = f"{source_id}.yemot.mp3"
    with TemporaryDirectory(prefix="irgun-hotline-") as temp:
        original = Path(temp) / "original.mp3"
        derivative = Path(temp) / name
        drive.download(source_id, original)
        with original.open("rb") as handle:
            digest = hashlib.file_digest(handle, "md5" if len(checksum) == 32 else "sha256").hexdigest()
        if original.stat().st_size != int(source["size"]) or digest != checksum:
            raise DerivativeError("Source bytes changed during the Drive download")
        bitrate, size = (encode(original, derivative, prefer_8kbps=True) if prefer_8kbps
                         else encode(original, derivative))
        if source_checksum(drive.metadata(source_id)) != checksum:
            raise DerivativeError("Source checksum changed before the derivative was ready")
        drive.check_privacy()
        drive.upload(derivative, name, properties, previous)
        return bitrate, size



def verified_vimeo_alias_candidates(drive, selected):
    """Repair only a known archive identity mismatch, without changing source files."""
    aliases = []
    selected_ids = {source_id for _, source_id in selected}
    for vid, source_id in selected:
        # This previously verified low-bitrate repair has two identical originals.
        # Other recordings keep their existing canonical-only selection.
        if vid != "1211246668":
            continue
        source = drive.metadata(source_id)
        parents = source.get("parents") or []
        md5 = source.get("md5Checksum") or ""
        sha256 = source.get("sha256Checksum") or ""
        size = str(source.get("size") or "")
        day = source.get("name", "")[:10]
        if (source.get("id") != source_id or source.get("ownedByMe") is not True
                or source.get("trashed") or source.get("mimeType") != "audio/mpeg"
                or md5 != LOW_BITRATE_REPAIRS[vid]
                or not re.fullmatch(r"[0-9a-f]{64}", sha256)
                or not size.isdigit() or not 0 < int(size) <= MAX_SOURCE_BYTES
                or not verified_lecture_date(day) or len(parents) != 1
                or not DRIVE_ID.fullmatch(parents[0]) or not drive.is_archive_source(source)):
            continue
        response = drive.api.files().list(
            q=f"'{parents[0]}' in parents and trashed = false and 'me' in owners "
              f"and mimeType = 'audio/mpeg' and name contains '{day}'",
            fields=f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
            pageSize=100, supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute(num_retries=3)
        if response.get("nextPageToken") or response.get("incompleteSearch"):
            print("Verified Vimeo alias discovery deferred: incomplete listing.")
            continue
        matches = []
        for row in response.get("files", []):
            file_id = row.get("id") or ""
            if (not DRIVE_ID.fullmatch(file_id) or file_id in selected_ids
                    or row.get("parents") != parents or row.get("ownedByMe") is not True
                    or row.get("trashed") or row.get("mimeType") != "audio/mpeg"
                    or not row.get("name", "").startswith(day)
                    or not row.get("name", "").lower().endswith(".mp3")
                    or str(row.get("size")) != size or row.get("md5Checksum") != md5
                    or row.get("sha256Checksum") != sha256
                    or row.get("capabilities", {}).get("canDownload") is False):
                continue
            matches.append(file_id)
        # Never broaden to an ambiguous set of additional original files.
        if len(matches) == 1:
            aliases.append((vid, matches[0]))
            selected_ids.add(matches[0])
    return aliases


def convert_batch(drive, selected, limit):
    converted = attempted = current = small = failed = 0
    for vid, file_id in selected:
        if attempted >= limit:
            break
        try:
            source = drive.metadata(file_id)
            size = int(source.get("size") or 0)
            if source.get("trashed") or not source.get("name", "").lower().endswith(".mp3"):
                raise DerivativeError("Canonical Drive source is not an available MP3")
            if 0 < size <= MAX_DIRECT_BYTES:
                small += 1
                continue
            if not 0 < size <= MAX_SOURCE_BYTES or source.get("capabilities", {}).get("canDownload") is False:
                raise DerivativeError("Original MP3 cannot be downloaded within this workflow's bounds")
            properties = derivative_properties(file_id, source_checksum(source))
            previous = drive.existing(f"{file_id}.yemot.mp3", file_id)
            if ready(previous, properties):
                current += 1
                continue
            attempted += 1
            bitrate, output_bytes = process(drive, file_id, source, previous, properties)
            converted += 1
            print(f"Vimeo {vid}: {output_bytes} bytes, {bitrate} kbps")
        except DerivativeError as error:
            failed += 1
            print(f"Vimeo {vid}: {error}", file=sys.stderr)
    print(f"Converted {converted}; already current {current}; no derivative needed {small}; reported issues {failed}.")
    return failed


def _automatic_order(selected, state, now):
    def key(item):
        identity = str(item[0])
        return (1, identity, item[1]) if STANDALONE_ID.fullmatch(identity) else (0, int(identity), item[1])

    ordered = sorted(selected, key=key, reverse=True)
    cursor = state.get("cursor")
    pivot = next((index for index, item in enumerate(ordered) if key(item) < key(cursor)), 0) if cursor else 0
    urgent = [item for item in ordered if str(item[0]).startswith("audio:kh-")
              and int((state["results"].get(item[1]) or {}).get("next_check") or 0) <= now]
    # Keep newly published Vimeo recordings ahead of the standalone archive backlog.
    # The combined sort puts standalone IDs first, so the Vimeo window must be separate.
    recent_vimeo = [item for item in ordered if str(item[0]).isdigit()][:RECENT_WINDOW]
    fresh_vimeo = [item for item in recent_vimeo if item[1] not in state["results"]]
    fresh = [item for item in ordered[:RECENT_WINDOW] if item[1] not in state["results"]]
    # A higher cap makes earlier size-only quarantines eligible immediately.
    # Keep the existing retry delay for failures unrelated to file size.
    size_retries = [item for item in ordered
                    if (state["results"].get(item[1]) or {}).get("reason") == SIZE_CAP_REASON
                    and (state["results"].get(item[1]) or {}).get("status") == "quarantined"
                    and int((state["results"].get(item[1]) or {}).get("max_output_bytes") or MAX_DIRECT_BYTES) < MAX_OUTPUT_BYTES]
    repairs = []
    for item in ordered:
        checksum = LOW_BITRATE_REPAIRS.get(str(item[0]))
        result = state["results"].get(item[1]) or {}
        if (checksum and not (result.get("repair8") and result.get("source_checksum") == checksum)
                and not (result.get("source_checksum") == checksum and result.get("repair8_attempted")
                         and int(result.get("next_check") or 0) > now)):
            repairs.append(item)
    recovered = [item for item in ordered
                 if (state.get("kh_source_recovery_v1", {}).get(item[1]) or {}).get("status") == "verified"
                 and item[1] not in state["results"]]
    priority = list(dict.fromkeys(fresh_vimeo + repairs + urgent + fresh + size_retries + recovered))
    recent = set(priority)
    for item in priority:
        yield item, False
    for item in ordered[pivot:] + ordered[:pivot]:
        if item in recent:
            continue
        result = state["results"].get(item[1]) or {}
        if int(result.get("next_check") or 0) <= now:
            yield item, True


def automatic_order(selected, state, now, *, boro_groups=None):
    base = list(_automatic_order(selected, state, now))
    if boro_groups is None:
        yield from base
        return

    # Preserve all existing eligibility and retry rules. First use encoding slots
    # for other cities, then for Boro Park / Amud Yomi. Routine daily rechecks of
    # already-ready copies are lower priority than actual outstanding encodes.
    def priority(job):
        (identity, file_id), _ = job
        result = state["results"].get(file_id) or {}
        repair = LOW_BITRATE_REPAIRS.get(str(identity))
        needs_repair = bool(repair and not (result.get("repair8")
                                             and result.get("source_checksum") == repair))
        maintenance = result.get("status") in {"ready", "direct"} and not needs_repair
        is_boro = boro_groups.get(str(identity), False)
        return (int(maintenance), int(is_boro))

    yield from sorted(base, key=priority)



# One bounded recovery pass for individually reconciled public KH archive sources.
# Never relax duration validation: some original files contain zero-filled ranges.
KH_SOURCE_RECOVERY = {
    "audio:a-b61341d81e376034b09c224a93c1c2818675": ("459884", 3570, 14292186),
    "audio:a-af34296f0c04fe2dbc3ebac1028062fba828": ("459897", 3619, 14487827),
    "audio:a-e742371ccc463a090aa5e69b8d1053efb684": ("459910", 3736, 14957838),
    "audio:a-d5c08326372c3eda94e2eaecdbe07061edda": ("459914", 3291, 13178120),
    "audio:a-6b5daf31431d9e7f62a592dc5398ec77d4c7": ("459916", 1076, 4316333),
    "audio:a-d9c88424b20c5c82752d74448e8ef98c7ddc": ("459918", 3952, 15822966),
    "audio:a-e24c068e107224d5163185cd4e4236afde5a": ("459919", 3573, 14306411),
    "audio:a-9a9377fd25b8c932b8525e7d73db6d615d05": ("459921", 3676, 14718091),
    "audio:a-66e5ae90f554f11b2accb7ac1d76018f3522": ("459922", 3844, 15389828),
    "audio:a-6e3b7ecc4e68e62079812b76c429699d8e69": ("459924", 3499, 14008517),
    "audio:a-2bdce2782779c944ee9fbecd50250540db7a": ("459925", 3441, 13777076),
    "audio:a-00ae2fcc22f93cebabf79dc41cfd651e7dbb": ("459927", 3614, 14470269),
    "audio:a-725af0431dfb31a18d6c5a598fdca6933d81": ("459929", 2031, 8137790),
    "audio:a-ab61d008939ee5fbde36d027a5449bbdb040": ("459930", 3720, 14894271),
    "audio:a-97d88cd97ff5751c6281b7df278095c3fc0c": ("459932", 3857, 15440033),
    "audio:a-2e72b8d9ec5ef7d4272ef1e644fea627b037": ("459934", 3280, 13134960),
    "audio:a-8e372bff5426f02521ffa2cb4fc6e9f5b335": ("459935", 3418, 13686829),
    "audio:a-b694b546b7609f31c988689a80a9b8b4c097": ("459937", 3424, 13710482),
    "audio:a-a4fe91bbe319ba42131f2b800cd088b7ff05": ("459938", 3196, 12797066),
    "audio:a-08ab3e30a6b1dcc5b3c4f8372a34882ade98": ("459940", 3587, 14361751),
    "audio:a-7a757641bf9483f5219abc6c87dd27cb99f8": ("459941", 3625, 14512248),
    "audio:a-6d1f848599535ce48c9ff675e746622089d2": ("459943", 3400, 13615215),
    "audio:a-b35955bc6c5f7bbcfd17e726e9277050c5cb": ("459945", 2870, 11493528),
    "audio:a-10943ca9bd205da2cc314189bb055ca3cdab": ("459946", 1654, 6630585),
    "audio:a-4642b5500c1e4fea3daa479e0f5dcb651465": ("459948", 1589, 6370405),
    "audio:a-b9c1d7176fd3f6e5dd488c9e4f149a2799a1": ("459951", 3699, 14809210),
    "audio:a-dc93fc0ad07dd18c9e21dc903da9acb2fcdf": ("459952", 3929, 15730786),
    "audio:a-1598b5debdf57313ec0ef1ea44fd089f50b3": ("35378439", 15198, 60934528),
}
# Owner-approved permanent corrupt-source exclusions, verified 2026-12-28.
# Exact (public catalog identity, KH source ID, private Drive file ID) SHA-256.
# Do not publish raw Drive IDs or skip unverified replacement sources.
KH_PERMANENT_CORRUPT_HASHES = frozenset({
    "557103e16e8efea27135174a3ff1585ea24de2a65c2d2a903952edbcd9ff8916",  # 459884
    "c62d1f6559d21b04aac02235d47f383b0017815c68fe79f49edbadf598ae38ae",  # 459897
    "64f945f062443184dd1822b8e8afce118bc407042ad06bac7fc2c6c09e613e26",  # 459910
    "67c2952340c2b30c01c507edae3d1be4395e66730d827f381df3a74032bfdb8b",  # 459914
    "37b4908b9711ed12392323c62804854a03c62e07a17da7f65b8b8d07728ef710",  # 459916
    "210c6016a8a14ef01545fe9061c9263dbc6bf3a7587d4b1196ac212d848e6cd2",  # 459918
    "783a6cba75d7f9b980ba279c94883677d64e44336a330d43d5832005c830edb8",  # 459919
    "1f9fb067a7a9ba43a87425f92d2ca5630251b7b60dbc3a4824a58f70cf7a36bd",  # 459921
    "527e80a57aea1fda80792a0f542b0cb541ebcb600f770c88cf11eaca4e94abde",  # 459922
    "6e0b9326a9a15556cd1ac9f3ccf9da6b33fe2eb5a498e758a34f06eb7b64eb9b",  # 459924
    "c3225e2316921035fb706d4ca9eb42697853455bb358959110595fc8d0426b08",  # 459925
    "d983e99aaa4d54c47a5feb876917ff87d186d0b7013ee5ef95e31d1dd961d637",  # 459927
    "ffa1e1a5ef34d1f50989d33d6f9be5bc8aa7d4586038f66fb99dd40c65a0c675",  # 459929
    "da0e5287c3803c5ccbe99768fcc58ae8224c4f712015b4e1ed5e70b424c9c774",  # 459930
    "45aab2de709e6a303837c140d3b680e2f203825e225d860be80c6d8222391cd1",  # 459932
    "dac3216d68bb68ef1d39e13fd385fc113b2c4491f661ba45b830e8784121a67a",  # 459934
    "8cf2c0086b61b4da7c42c1d13e9f0ff8231eb1a4dee56e03621cabdd76048b54",  # 459935
    "6f1d4c46f5f4d6eaccd05f1be56ded1bec48040c2dc2c8385aeeee1b354cde8d",  # 459937
    "44a3478beaa4fba8dac44eb7c033c1cbfb639609700b71a5c147336a5c49e078",  # 459938
    "55c3ef6bbfe1056e99248931f643d7df9fccb6fa4097f97cd5e1068593e77526",  # 459940
    "60e9bf312d1a99b21a2d108d5dfcdefa7d4c77c9cc681d01c3701e596eab9975",  # 459941
    "6433ee7d07322586768703ec846d628a04c549eea1ae2d7d5e66c887342dc8da",  # 459943
    "c2590a8d0cf897e41046d81f2040441348d960d3929bf06bcd5273372b61c9c5",  # 459945
    "f3eab9c1f802ea5ba746bab63f51dbb41352ce2ac2207e13a8ae174e9f52c1a2",  # 459946
    "c99473b0b9dc5d08ed7058b46b0b035ac92eed1a5710123dbe374439672f70ba",  # 459948
    "e39bb05df5a566bc447e11e3cdc46b99ee943c88ff99e47a18c1620ae86496b8",  # 459951
    "4edc19333a5ff3fb6e451df7f1e65521b6a6beba1c49c6475897d389c7cd89a7",  # 459952
    "853755cdf90cb5fe91a4bd5b7b86736e854684ee34f282de99dffeba4c17e6e9",  # 35378439
})


def kh_permanently_excluded(identity, file_id):
    match = KH_SOURCE_RECOVERY.get(identity)
    if not match or not file_id:
        return False
    triple = "|".join((identity, match[0], file_id))
    return hashlib.sha256(triple.encode("utf-8")).hexdigest() in KH_PERMANENT_CORRUPT_HASHES


class KHRecoveryError(RuntimeError):
    pass


def kh_full_audio(path, expected_seconds):
    """A successful decoder alone is insufficient: also check decoded sample duration."""
    try:
        stream, reported = probe(path)
        if stream.get("codec_name") != "mp3" or abs(reported - expected_seconds) > 2:
            return False
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0",
             "-af", "asetpts=N/SR/TB", "-progress", "pipe:1", "-nostats", "-f", "null", "-"],
            capture_output=True, text=True, timeout=180,
        )
        times = re.findall(r"^out_time_us=(\d+)$", r.stdout, re.M)
        return (r.returncode == 0 and not r.stderr.strip() and bool(times)
                and "progress=end" in r.stdout and abs(int(times[-1]) / 1e6 - expected_seconds) <= 2)
    except (DerivativeError, OSError, subprocess.SubprocessError, ValueError):
        return False


def kh_download_verified_size(kh_id, size, path, deadline):
    padded = kh_id.zfill(8)
    url = "https://www.kolhalashon.com/mp3/NewArchive/" + padded[:5] + "/" + padded + ".mp3"
    with path.open("wb") as out:
        for start in range(0, size, 4 * 1024 * 1024):
            if time.monotonic() >= deadline:
                raise KHRecoveryError("Recovery time budget reached")
            end = min(size - 1, start + 4 * 1024 * 1024 - 1)
            request = Request(url, headers={
                "Range": f"bytes={start}-{end}", "Accept": "audio/mpeg",
                "Accept-Encoding": "identity", "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.kolhalashon.com/",
            })
            with urlopen(request, timeout=25) as response:
                if not response.geturl().startswith(("https://www.kolhalashon.com/", "https://kolhalashon.com/")):
                    raise KHRecoveryError("Unexpected archive download destination")
                if response.headers.get_content_type() not in {"audio/mpeg", "audio/mp3", "application/octet-stream"}:
                    raise KHRecoveryError("Archive did not return audio")
                if response.status == 200 and start == 0 and response.headers.get("Content-Length") == str(size):
                    data = response.read(size + 1)
                    if len(data) != size:
                        raise KHRecoveryError("Archive full download length mismatch")
                    out.write(data)
                    break
                if response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                    raise KHRecoveryError("Archive range/size mismatch")
                data = response.read(end - start + 2)
                if len(data) != end - start + 1:
                    raise KHRecoveryError("Archive returned an incomplete range")
                out.write(data)
    if path.stat().st_size != size:
        raise KHRecoveryError("Archive source length mismatch")


def kh_recover_source(drive, identity, file_id, match, deadline):
    kh_id, expected, size = KH_SOURCE_RECOVERY[identity]
    source = drive.metadata(file_id)
    if (not drive.is_standalone_source(source, match) or source.get("ownedByMe") is not True
            or source.get("trashed") or int(source.get("size") or 0) != size
            or not re.fullmatch(r"[a-f0-9]{32}", str(source.get("md5Checksum") or ""))):
        raise KHRecoveryError("Approved original identity, ownership or size did not match")
    old_md5 = source["md5Checksum"]
    with TemporaryDirectory(prefix="irgun-kh-recovery-") as tmp:
        original, recovered = Path(tmp) / "original.mp3", Path(tmp) / "recovered.mp3"
        drive.download(file_id, original)
        old = original.read_bytes()
        if len(old) != size or hashlib.md5(old).hexdigest() != old_md5:
            raise KHRecoveryError("Original changed during inspection")
        if kh_full_audio(original, expected):
            return "already intact"
        gaps = list(re.finditer(rb"\x00{65536,}", old))
        if not gaps:
            raise KHRecoveryError("Audio failed full validation without confirmed zero-filled damage")
        kh_download_verified_size(kh_id, size, recovered, deadline)
        new = recovered.read_bytes()
        if new == old or not kh_full_audio(recovered, expected):
            raise KHRecoveryError("Downloaded archive source did not pass complete audio validation")
        if re.search(rb"\x00{65536,}", new):
            raise KHRecoveryError("Downloaded archive still contains a large zero-filled range")
        cursor = 0
        for gap in gaps:
            if old[cursor:gap.start()] != new[cursor:gap.start()]:
                raise KHRecoveryError("Intact bytes did not match the original archive")
            cursor = gap.end()
        if old[cursor:] != new[cursor:]:
            raise KHRecoveryError("Intact bytes did not match the original archive")
        # Preserve the damaged original as a permanently pinned Drive revision.
        # Never change its file ID, name, parents, sharing or catalog identity.
        files = drive.api.files()
        fields = "id,name,parents,size,md5Checksum,headRevisionId,ownedByMe,trashed,mimeType"
        before = files.get(fileId=file_id, fields=fields, supportsAllDrives=True).execute(num_retries=3)
        if (before.get("md5Checksum") != old_md5 or before.get("name") != source.get("name")
                or before.get("parents") != source.get("parents") or before.get("ownedByMe") is not True
                or before.get("trashed") or not before.get("headRevisionId")):
            raise KHRecoveryError("Original changed before recovery")
        rev = before["headRevisionId"]
        revision = drive.api.revisions().get(fileId=file_id, revisionId=rev,
                                             fields="id,md5Checksum,keepForever").execute(num_retries=3)
        if revision.get("md5Checksum") != old_md5:
            raise KHRecoveryError("Original revision could not be verified")
        if not revision.get("keepForever"):
            revision = drive.api.revisions().update(fileId=file_id, revisionId=rev,
                body={"keepForever": True}, fields="id,md5Checksum,keepForever").execute(num_retries=3)
        if not revision.get("keepForever") or revision.get("md5Checksum") != old_md5:
            raise KHRecoveryError("Original revision was not preserved")
        before_again = files.get(fileId=file_id, fields=fields, supportsAllDrives=True).execute(num_retries=3)
        if before_again != before:
            raise KHRecoveryError("Original metadata changed during backup")
        from googleapiclient.http import MediaFileUpload
        media = MediaFileUpload(str(recovered), mimetype="audio/mpeg", resumable=True,
                                chunksize=4 * 1024 * 1024)
        request = files.update(fileId=file_id, media_body=media, fields=fields, supportsAllDrives=True)
        result = None
        while result is None:
            _, result = request.next_chunk(num_retries=3)
        new_md5 = hashlib.md5(new).hexdigest()
        if (result.get("id") != file_id or result.get("md5Checksum") != new_md5
                or int(result.get("size") or 0) != size or result.get("parents") != source.get("parents")
                or result.get("name") != source.get("name")):
            raise KHRecoveryError("Drive did not verify the recovered original")
        return "restored full original; old revision pinned"


def kh_recover_pending(drive, selected, standalone_sources, state, now, boro_groups, deadline, limit):
    recovery = state.setdefault("kh_source_recovery_v1", {})
    targets = dict(selected)
    attempted = 0
    for identity in KH_SOURCE_RECOVERY:
        file_id = targets.get(identity)
        if not file_id or not boro_groups.get(identity) or identity not in standalone_sources:
            continue
        if kh_permanently_excluded(identity, file_id):
            continue
        prior = recovery.get(file_id) or {}
        if prior.get("status") == "verified" or int(prior.get("next_check") or 0) > now:
            continue
        if attempted >= min(5, limit) or time.monotonic() >= deadline - 180:
            break
        attempted += 1
        try:
            result = kh_recover_source(drive, identity, file_id, standalone_sources[identity], deadline - 180)
            recovery[file_id] = {"status": "verified", "checked_at": now}
            # Only a fully verified original can bypass its old quarantine once.
            state["results"].pop(file_id, None)
            print(f"KH recovery {KH_SOURCE_RECOVERY[identity][0]}: {result}")
        except KHRecoveryError as error:
            recovery[file_id] = {"status": "retry", "checked_at": now, "next_check": now + 3600}
            print(f"KH recovery {KH_SOURCE_RECOVERY[identity][0]}: {error}; unchanged or verification required")
        except Exception as error:
            recovery[file_id] = {"status": "retry", "checked_at": now, "next_check": now + 3600}
            print(f"KH recovery {KH_SOURCE_RECOVERY[identity][0]}: {type(error).__name__}; retry later")
        drive.save_archive_state(state)



def prepare_automatic(drive, selected, limit, *, lecture_dates, standalone_sources=None,
                      now=None, boro_groups=None):
    standalone_sources = standalone_sources or {}
    # Filters only the 28 exact approved corrupt sources before any automatic
    # recovery, metadata inspection, or ordinary conversion attempt.
    permitted = [(identity, file_id) for identity, file_id in selected
                 if not kh_permanently_excluded(identity, file_id)]
    permanently_excluded = len(selected) - len(permitted)
    if permanently_excluded:
        print(f"KH permanent corrupt-source skips: {permanently_excluded}")
    selected = permitted
    now = int(time.time()) if now is None else now
    deadline = time.monotonic() + AUTOMATIC_SECONDS
    remaining = drive.quota_remaining()
    if remaining is not None and remaining < MAX_OUTPUT_BYTES + MAX_STATE_BYTES:
        raise DerivativeError("Drive storage has insufficient free space for the next telephone copy")
    state = drive.load_archive_state()
    results = state["results"]
    if standalone_sources and boro_groups is not None:
        other_pending = any(
            not boro_groups.get(str(identity), False)
            and (results.get(file_id) or {}).get("status") not in {"ready", "direct"}
            for (identity, file_id), _ in automatic_order(selected, state, now, boro_groups=boro_groups)
        )
        if not other_pending:
            kh_recover_pending(drive, selected, standalone_sources, state, now, boro_groups, deadline, limit)
    counts = {"converted": 0, "ready": 0, "direct": 0, "retry": 0, "quarantined": 0}
    inspected = attempted = dirty = 0
    try:
        for (vid, file_id), advance_cursor in automatic_order(selected, state, now, boro_groups=boro_groups):
            if attempted >= limit or inspected >= AUTOMATIC_SCAN_LIMIT or time.monotonic() >= deadline:
                break
            if remaining is not None and remaining < MAX_OUTPUT_BYTES + MAX_STATE_BYTES:
                print("Automatic derivative preparation paused at available Drive storage.")
                break
            inspected += 1
            source = {}
            checksum = ""
            reason = ""
            output_bytes = 0
            repair8 = False
            repaired8 = False
            try:
                source = drive.metadata(file_id)
                size = int(source.get("size") or 0)
                standalone = STANDALONE_ID.fullmatch(str(vid)) is not None
                valid_source = (drive.is_standalone_source(source, standalone_sources.get(vid))
                                if standalone else drive.is_archive_source(source))
                if (source.get("trashed") or not source.get("name", "").lower().endswith(".mp3")
                        or not valid_source):
                    raise UnfitAudio("Standalone source is outside the approved public MP3 folders or unavailable"
                                     if standalone else "Canonical source is outside the MP3 archive or unavailable")
                checksum = source_checksum(source)
                repair8 = LOW_BITRATE_REPAIRS.get(str(vid)) == checksum
                if not 0 < size <= MAX_SOURCE_BYTES or source.get("capabilities", {}).get("canDownload") is False:
                    raise UnfitAudio("Canonical MP3 is outside the downloadable source limits")
                if not standalone and not (lecture_dates[vid] or drive_created_date(source.get("createdTime"))):
                    raise UnfitAudio("No verified website lecture date or usable canonical Drive creation time")
                # Standalone items require a derivative even when small: it supplies the
                # verified frame count used by the Worker to verify full playback length.
                if size <= MAX_DIRECT_BYTES and not standalone:
                    outcome = "direct"
                else:
                    properties = derivative_properties(file_id, checksum)
                    previous = drive.existing(f"{file_id}.yemot.mp3", file_id)
                    prior = results.get(file_id) or {}
                    already_repaired = (prior.get("repair8") and prior.get("source_checksum") == checksum)
                    if ready(previous, properties) and (not repair8 or already_repaired):
                        outcome, output_bytes = "ready", int(previous["size"])
                        repaired8 = bool(repair8 and already_repaired)
                    else:
                        attempted += 1
                        bitrate, output_bytes = (process(drive, file_id, source, previous, properties, prefer_8kbps=True)
                                                 if repair8 else process(drive, file_id, source, previous, properties))
                        repaired8 = repair8 and bitrate == 8
                        counts["converted"] += 1
                        outcome = "ready"
                        if remaining is not None:
                            remaining -= output_bytes
                        print(f"Public recording {vid}: {output_bytes} bytes, {bitrate} kbps")
            except UnfitAudio as error:
                outcome, reason = "quarantined", str(error)
            except DestinationError:
                raise
            except DerivativeError as error:
                outcome, reason = "retry", str(error)
            except Exception as error:
                if getattr(getattr(error, "resp", None), "status", None) != 404:
                    raise
                outcome, reason = "retry", "Canonical audio was not available from Drive"

            previous_result = results.get(file_id) or {}
            failures = int(previous_result.get("attempts") or 0) if previous_result.get("source_checksum", "") == checksum else 0
            if outcome == "retry":
                failures += 1
                if failures >= 3:
                    outcome = "quarantined"
            else:
                failures = 0
            interval = ((30 * 60) * 2 ** (failures - 1) if outcome == "retry" else
                        7 * DAY_SECONDS if outcome == "quarantined" else DAY_SECONDS)
            record = {"status": outcome, "vimeo_id": vid, "source_checksum": checksum, "attempts": failures,
                      "checked_at": now, "next_check": now + interval}
            if repair8:
                record["repair8_attempted"] = True
                if repaired8:
                    record["repair8"] = True
            if output_bytes:
                record["bytes"] = output_bytes
            if reason:
                record["reason"] = reason
                if reason == SIZE_CAP_REASON:
                    record["max_output_bytes"] = MAX_OUTPUT_BYTES
                print(f"Public recording {vid}: {outcome}: {reason}")
            results[file_id] = record
            counts[outcome] += 1
            if advance_cursor:
                state["cursor"] = [vid, file_id]
            state["updated_at"] = now
            dirty += 1
            if dirty >= 5:
                dirty = 0
                drive.save_archive_state(state)
    finally:
        if dirty:
            drive.save_archive_state(state)
    print(f"Automatic archive: {len(selected)} public archive sources, {inspected} inspected, "
          f"{counts['converted']} converted, {counts['ready']} ready, {counts['direct']} small originals, "
          f"{counts['retry']} to retry, {counts['quarantined']} held for review.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--vimeo-id")
    target.add_argument("--before-vimeo-id")
    target.add_argument("--automatic", action="store_true")
    args = parser.parse_args()
    max_limit = AUTOMATIC_LIMIT if args.automatic else 4
    limit = args.limit if args.limit is not None else AUTOMATIC_LIMIT if args.automatic else 1
    if not 1 <= limit <= max_limit:
        parser.error(f"--limit must be between 1 and {max_limit}")
    folder = os.environ.get("HOTLINE_DERIVATIVE_FOLDER_ID", "").strip()
    archive_map = os.environ.get("HOTLINE_ARCHIVE_MAP_FILE_ID", "").strip()
    if (folder or archive_map) and not (DRIVE_ID.fullmatch(folder) and DRIVE_ID.fullmatch(archive_map)):
        raise DerivativeError("Provide both valid Drive IDs or leave both empty for My Drive discovery")
    if any(value and not VIMEO_ID.fullmatch(value) for value in (args.vimeo_id, args.before_vimeo_id)):
        raise DerivativeError("Specify a numeric Vimeo ID")

    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    raw = os.environ.get("GOOGLE_TOKEN_JSON", "").strip()
    if not raw:
        raise DerivativeError("The existing backup Drive OAuth secret is missing")
    info = json.loads(raw)
    scopes = info.get("scopes") or ["https://www.googleapis.com/auth/drive"]
    credentials = Credentials.from_authorized_user_info(info, scopes=scopes)
    api = build("drive", "v3", credentials=credentials, cache_discovery=False)
    drive = DerivativeDrive(api, folder, archive_map) if folder else DerivativeDrive.discover(api)
    drive.owner_only = args.automatic
    audio_map = drive.read_audio_map()
    if args.automatic:
        boro_groups = {}
        lecture_dates = published_recordings(boro_groups)
        selected = candidates(audio_map, lecture_dates=lecture_dates, limit=None)
        if not selected:
            raise DerivativeError("No public audio recordings matched the canonical Drive archive")
        try:
            standalone_sources = drive.standalone_sources(published_standalone_recordings(),
                                                           boro_groups=boro_groups)
        except DerivativeError as error:
            # Do not interrupt an otherwise healthy Vimeo archive batch.
            print(f"Standalone discovery deferred: {error}", file=sys.stderr)
            standalone_sources = {}
        selected += verified_vimeo_alias_candidates(drive, selected)
        canonical_ids = {source_id for _, source_id in selected}
        standalone_sources = {identity: match for identity, match in standalone_sources.items()
                              if match[0] not in canonical_ids}
        selected += [(identity, match[0]) for identity, match in standalone_sources.items()]
        prepare_automatic(drive, selected, limit, lecture_dates=lecture_dates,
                          standalone_sources=standalone_sources, boro_groups=boro_groups)
        return 0
    exported = drive.exported_source_ids() if not (args.vimeo_id or args.before_vimeo_id) else ()
    selected = candidates(audio_map, args.vimeo_id, args.before_vimeo_id, exported)
    failure_count = convert_batch(drive, selected, limit)
    return int(bool(failure_count))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DerivativeError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        # HTTP exceptions can contain private Drive URLs. Report the failure
        # type and status without printing the credential payload or URLs.
        status = getattr(getattr(error, "resp", None), "status", None)
        label = f"HTTP {status}" if isinstance(status, int) else type(error).__name__
        raise SystemExit(f"Hotline derivative workflow failed ({label}).") from None
