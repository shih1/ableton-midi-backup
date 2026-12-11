# Ableton & MIDI Backup

Backup of standalone MIDI exports and MIDI clips extracted from Ableton Live projects (`.als`).

## Structure

- `standalone-midi/` — Deduplicated manually exported `.mid` files collected across local folders and backups.
- `MANIFEST_STANDALONE.json` — SHA-256 hashes, file sizes, modification timestamps, and normalized source paths for all standalone MIDI files.
- `extracted-from-als/` *(added in phase 2)* — MIDI clips extracted directly from Ableton Live `.als` project XMLs, organized by project and track.
