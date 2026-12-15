# Vimeo Backup

Public runner code for the Irgun Shiurai Torah Vimeo backup pipeline.

Automatic schedule:
- Regular Vimeo backup: every 3 hours at minute 17.
- HLS backup: every 3 hours at minute 47, up to 15 pending Vimeo lectures per run.
- After each scheduled HLS backup, process one new or changed MP4 in the
  `Video Shiurim` Drive folder. Its city and year come from its parent folders;
  the job creates HLS, an MP3, and a poster image. Manual HLS runs continue to
  target Vimeo lectures only.

The actual backup media and authoritative maps remain in Google Drive.

### Optional Yemot audio derivatives

The **Prepare private Yemot audio** workflow uses the existing `GOOGLE_TOKEN_JSON` secret. By default, it finds the owner-controlled `Vimeo Backup/Maps/audio-map.json` file and private `_Yemot Hotline` folder in the backup account's My Drive. The two folders `Vimeo Backup` and `_Yemot Hotline` must be direct children of that account's My Drive. The workflow stops if a name is missing or ambiguous, or if the destination is shared publicly or domain-wide.

Run the workflow manually on `main` with `max_items=1` and an exact `vimeo_id` for the first test. To run after successful Vimeo backups, set the repository Actions variable `HOTLINE_DERIVATIVES_AUTOMATIC` to `1`. Leave it unset during manual testing.

For an explicit configuration, set both of these GitHub Actions secrets together:

- `HOTLINE_ARCHIVE_MAP_FILE_ID` identifies the existing `Vimeo Backup/Maps/audio-map.json` file.
- `HOTLINE_DERIVATIVE_FOLDER_ID` identifies a private folder alongside `Vimeo Backup`. Give the existing backup OAuth account write access and the hotline reader read access.

Each run inspects up to 40 canonical audio entries and defaults to one encode attempt. Automatic runs prioritize recordings without a telephone copy, newest first. Use an exact Vimeo ID or an older Vimeo ID cutoff to recheck a recording or backfill a specific period. Sources within the tested Yemot request size need no derivative. The workflow preserves the entire recording, uses mono 8 kHz MP3 at 16 kbps where it fits, and tries 8 kbps for longer recordings. It reports files that still exceed the limit. The standard audio files and website playback maps continue to use the existing backup workflow.
