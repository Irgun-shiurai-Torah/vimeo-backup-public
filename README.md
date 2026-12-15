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

The **Prepare private Yemot audio** workflow runs after a successful Vimeo Backup when both GitHub Actions secrets are configured:

- `HOTLINE_ARCHIVE_MAP_FILE_ID` identifies the existing `Vimeo Backup/Maps/audio-map.json` file.
- `HOTLINE_DERIVATIVE_FOLDER_ID` identifies a private folder alongside `Vimeo Backup`. Give the existing backup OAuth account write access and the hotline reader read access.

Each run inspects up to 40 canonical audio entries and defaults to two encode attempts. Automatic runs prioritize recordings without a telephone copy, newest first. Run it manually with an exact Vimeo ID or an older Vimeo ID cutoff to recheck a recording or backfill a specific period. Sources within the tested Yemot request size need no derivative. The workflow preserves the entire recording, uses mono 8 kHz MP3 at 16 kbps where it fits, and tries 8 kbps for longer recordings. It reports files that still exceed the limit. The standard audio files and website playback maps continue to use the existing backup workflow.
