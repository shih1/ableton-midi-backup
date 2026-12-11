# Ableton & MIDI Backup + Cleanup Studio

Backup of standalone MIDI exports, raw MIDI extracted from Ableton Live projects (`.als`), and a local browser-based **MIDI Visualizer, Playback Engine & Cleanup Studio** to refine raw MIDI into a clean working library.

## Structure

- `standalone-midi/` — 35 deduplicated manually exported `.mid` files.
- `extracted-from-als/` — 499 multi-track `.mid` files extracted directly from 447 unique Ableton Live `.als` sets (arrangement & session views, tempo + track names preserved).
- `refined-midi/` — Your cleaned, trimmed, quantized, and curated MIDI files exported from the Studio.
- `studio/` — Zero-dependency local MIDI Visualizer, Web Audio Polyphonic Playback Engine & Cleanup Studio.
- `scripts/` — Automation scripts (`extract_als_midi.py` and `collect_ableton_projects.py`).
- `MANIFEST_STANDALONE.json` / `MANIFEST_ALS_MIDI.json` / `MANIFEST_REFINED.json` — Full manifests with SHA-256 hashes, BPM, track lists, and note counts.

## Launch the MIDI Visualizer & Cleanup Studio

```bash
python3 studio/server.py
```

Then open [http://127.0.0.1:4321](http://127.0.0.1:4321) in your browser:
- `Space` — Play / Pause
- `↑` / `↓` — Jump to previous / next MIDI file
- Toggle individual tracks, solo, adjust BPM/voice, auto-trim silence, quantize, transpose, filter glitch notes, and click **Save Refined MIDI** to write clean `.mid` files into `refined-midi/`.
