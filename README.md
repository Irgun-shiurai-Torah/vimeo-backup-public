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

Run the workflow manually on `main` with `max_items=1` and an exact `vimeo_id` for a one-recording test. Manual runs also accept `max_items` from 1 to 4 and an optional exclusive `before_vimeo_id` cutoff.

For an explicit configuration, set both of these GitHub Actions secrets together:

- `HOTLINE_ARCHIVE_MAP_FILE_ID` identifies the existing `Vimeo Backup/Maps/audio-map.json` file.
- `HOTLINE_DERIVATIVE_FOLDER_ID` identifies a private folder alongside `Vimeo Backup`. Give the existing backup OAuth account write access and the hotline reader read access.

The archive producer runs at minutes 8 and 38 each hour and after a successful Vimeo backup. Use the `archive_batch` dispatch input to check the setting and start one bounded archive batch immediately. Set `HOTLINE_DERIVATIVES_AUTOMATIC=0` to pause automatic batches. The first step logs the trigger and whether preparation is enabled or paused. Runs use the standard GitHub-hosted Ubuntu runner and share a concurrency group. GitHub can replace a pending run when another is queued. The running job completes and saves progress privately in Drive so the next job can continue. Each automatic run inspects up to 120 originals, attempts up to 20 encodes, and stops starting items after 20 minutes. If Drive reports a storage limit, the producer pauses before exhausting it.

Automatic preparation requires the owner-only `_Yemot Hotline` folder. The workflow matches public Vimeo recordings with audio in the current Irgun catalog to their original MP3s in the archive audio map. It uses the catalog's verified lecture date when available. Otherwise, the original MP3's Google Drive creation date qualifies it for telephone preparation. A matched MP3 without either date is held for review. The private `_hotline-derivative-state.json` file tracks a rolling cursor and records ready copies, small originals, retryable errors and sources held for review. Recent additions get priority while the cursor progresses through older recordings. Transient items retry with backoff. Files held for review are checked again weekly, and a manual exact-ID run can recheck an item at any time.

Sources within the tested Yemot request size need no derivative. Larger originals are encoded as full-duration mono 8 kHz MP3 at 16 kbps where it fits or 8 kbps for longer recordings. The workflow reports files that still exceed the limit. Telephone copies are keyed to the original Drive ID and checksum. The canonical Drive media and website playback maps continue to use the existing backup workflow.
