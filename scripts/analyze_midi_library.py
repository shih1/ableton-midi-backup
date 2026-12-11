#!/usr/bin/env python3
"""
Batch-analyze all MIDI files in standalone-midi/, extracted-from-als/, and
refined-midi/ to precompute BPM, musical key (Krumhansl-Schmuckler),
duration, pitch range, chord progression preview, and suggested musical role.
Writes MANIFEST_ANALYSIS.json for instant filtering in MIDI Studio and catalog.html.
"""
import json
import os
import sys
from collections import Counter
from datetime import datetime

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "studio"))
import server as studio_server  # noqa: E402

PITCH_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
MAJ_PROFILE = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
MIN_PROFILE = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]

CHORD_TEMPLATES = [
    ("", {0, 4, 7}),
    ("m", {0, 3, 7}),
    ("maj7", {0, 4, 7, 11}),
    ("m7", {0, 3, 7, 10}),
    ("7", {0, 4, 7, 10}),
    ("sus2", {0, 2, 7}),
    ("sus4", {0, 5, 7}),
    ("dim", {0, 3, 6}),
]


def estimate_key(notes: list[dict]) -> str:
    if len(notes) < 6:
        return ""
    hist = [0.0] * 12
    for n in notes:
        hist[n["pitch"] % 12] += min(4.0, max(0.1, n["duration"]))
    best_score = -1e9
    best_key = ""
    for root in range(12):
        s_maj = sum(hist[(root + i) % 12] * MAJ_PROFILE[i] for i in range(12))
        s_min = sum(hist[(root + i) % 12] * MIN_PROFILE[i] for i in range(12))
        if s_maj > best_score:
            best_score = s_maj
            best_key = f"{PITCH_NAMES[root]} major"
        if s_min > best_score:
            best_score = s_min
            best_key = f"{PITCH_NAMES[root]} minor"
    return best_key


def detect_chord_name(pitches: list[int]) -> str:
    pcs = sorted(set(p % 12 for p in pitches))
    if len(pcs) < 3:
        return ""
    pc_set = set(pcs)
    bass_pc = min(pitches) % 12
    best = (0, "")
    for root in pcs:
        rel = {(p - root) % 12 for p in pc_set}
        for suffix, tmpl in CHORD_TEMPLATES:
            overlap = len(rel & tmpl)
            if overlap >= 3:
                score = overlap * 3 - len(rel - tmpl) + (1.5 if root == bass_pc else 0)
                if score > best[0]:
                    best = (score, f"{PITCH_NAMES[root]}{suffix}")
    return best[1]


def extract_top_chords(notes: list[dict], max_bars: int = 16) -> list[str]:
    if not notes:
        return []
    chords = []
    # Sample every 2 beats
    max_b = min(max_bars * 4, max(n["start"] + n["duration"] for n in notes))
    b = 0.0
    while b < max_b:
        sounding = [n["pitch"] for n in notes if n["start"] <= b + 0.25 and (n["start"] + n["duration"]) > b + 0.05]
        cname = detect_chord_name(sounding)
        if cname and (not chords or chords[-1] != cname):
            chords.append(cname)
        b += 2.0
        if len(chords) >= 8:
            break
    return chords


def suggest_role(parsed: dict, notes: list[dict]) -> str:
    if not notes:
        return "Sketch"
    track_names = " ".join(t["name"].lower() for t in parsed["tracks"])
    if any(k in track_names for k in ("drum", "kick", "snare", "hat", "perc", "808")) and len(parsed["tracks"]) == 1:
        return "Drums"
    pitches = [n["pitch"] for n in notes]
    avg_p = sum(pitches) / len(pitches)
    # Estimate average polyphony at note onsets
    by_onset = Counter(round(n["start"] * 8) for n in notes)
    avg_poly = sum(by_onset.values()) / max(1, len(by_onset))
    if len(parsed["tracks"]) >= 4 and parsed["durationBeats"] >= 32:
        return "Full Song"
    if avg_p < 48 and avg_poly < 1.4:
        return "Bass"
    if any(k in track_names for k in ("piano", "rh", "lh", "keys", "upright")):
        return "Piano"
    if avg_poly >= 2.2:
        return "Chords"
    if avg_poly < 1.3 and parsed["durationBeats"] >= 8:
        return "Melody"
    return "Sketch"


def main():
    analysis = {}
    scanned = 0
    errors = 0
    for folder in ("standalone-midi", "extracted-from-als", "refined-midi"):
        root = os.path.join(REPO_ROOT, folder)
        if not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for fn in sorted(filenames):
                if not fn.lower().endswith((".mid", ".midi")):
                    continue
                abs_p = os.path.join(dirpath, fn)
                rel_p = os.path.relpath(abs_p, REPO_ROOT)
                scanned += 1
                try:
                    parsed = studio_server.parse_smf(abs_p)
                    all_notes = [n for tr in parsed["tracks"] for n in tr["notes"]]
                    pitches = [n["pitch"] for n in all_notes]
                    analysis[rel_p] = {
                        "bpm": round(parsed["bpm"], 1),
                        "noteCount": parsed["totalNotes"],
                        "trackCount": len(parsed["tracks"]),
                        "durationBeats": round(parsed["durationBeats"], 1),
                        "durationSec": round(parsed["durationSec"], 1),
                        "detectedKey": estimate_key(all_notes),
                        "suggestedRole": suggest_role(parsed, all_notes),
                        "chords": extract_top_chords(all_notes),
                        "minPitch": min(pitches) if pitches else 0,
                        "maxPitch": max(pitches) if pitches else 0,
                    }
                except Exception:
                    errors += 1

    out_path = os.path.join(REPO_ROOT, "MANIFEST_ANALYSIS.json")
    with open(out_path, "w") as f:
        json.dump({
            "generated_at": datetime.now().isoformat(),
            "count": len(analysis),
            "errors": errors,
            "files": analysis,
        }, f, indent=2)
    print(f"Analyzed {len(analysis)}/{scanned} MIDI files ({errors} errors) -> {out_path}")


if __name__ == "__main__":
    main()
