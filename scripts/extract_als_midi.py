#!/usr/bin/env python3
"""
Stream-extract MIDI tracks/clips from all unique non-backup Ableton Live (.als)
sets into Standard MIDI Files (Format 1) with tempo, track names, and loop-aware
arrangement timeline placement.
"""
import gzip
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime

TPQ = 480  # Ticks per quarter note (beat)


def encode_vlq(val: int) -> bytes:
    val = max(0, int(val))
    buf = [val & 0x7F]
    val >>= 7
    while val:
        buf.append((val & 0x7F) | 0x80)
        val >>= 7
    return bytes(reversed(buf))


def write_smf_format1(out_path: str, bpm: float, tracks: list[tuple[str, list[tuple[float, float, int, int]]]]):
    """
    tracks: list of (track_name, [(start_beat, duration_beat, pitch, velocity), ...])
    """
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    bpm = max(20.0, min(300.0, float(bpm or 120.0)))
    us_per_beat = int(round(60_000_000 / bpm))

    # Track 0: Tempo + Time Signature (4/4)
    t0 = bytearray()
    # Tempo meta event: FF 51 03 tt tt tt
    t0 += encode_vlq(0) + b"\xFF\x51\x03" + us_per_beat.to_bytes(3, "big")
    # Time sig 4/4: FF 58 04 04 02 18 08
    t0 += encode_vlq(0) + b"\xFF\x58\x04\x04\x02\x18\x08"
    # End of track
    t0 += encode_vlq(0) + b"\xFF\x2F\x00"

    chunks = [b"MTrk" + struct.pack(">I", len(t0)) + bytes(t0)]

    for idx, (tname, notes) in enumerate(tracks):
        if not notes:
            continue
        ch = idx % 16
        if ch == 9:  # Avoid GM drum channel unless named drum
            if not any(k in tname.lower() for k in ("drum", "kick", "snare", "hat", "perc", "kit", "808")):
                ch = (idx + 1) % 16
                if ch == 9:
                    ch = 0

        events = []
        for start_b, dur_b, pitch, vel in notes:
            if pitch < 0 or pitch > 127 or dur_b <= 0:
                continue
            vel = max(1, min(127, int(round(vel))))
            t_on = max(0, int(round(start_b * TPQ)))
            t_off = max(t_on + 1, int(round((start_b + dur_b) * TPQ)))
            # Sort note-offs (0) before note-ons (1) at same tick
            events.append((t_on, 1, bytes([0x90 | ch, pitch, vel])))
            events.append((t_off, 0, bytes([0x80 | ch, pitch, 0])))

        events.sort(key=lambda e: (e[0], e[1]))

        tb = bytearray()
        name_bytes = tname.encode("utf-8", errors="replace")[:120]
        tb += encode_vlq(0) + b"\xFF\x03" + encode_vlq(len(name_bytes)) + name_bytes

        last_tick = 0
        for tick, _, msg in events:
            delta = max(0, tick - last_tick)
            tb += encode_vlq(delta) + msg
            last_tick = tick

        tb += encode_vlq(0) + b"\xFF\x2F\x00"
        chunks.append(b"MTrk" + struct.pack(">I", len(tb)) + bytes(tb))

    header = b"MThd" + struct.pack(">IHHI", 6, 1, len(chunks), TPQ)
    # Wait: MThd length is 4 bytes (I), format 2 (H), ntrks 2 (H), division 2 (H)
    header = b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), TPQ)

    with open(out_path, "wb") as f:
        f.write(header)
        for c in chunks:
            f.write(c)


def expand_clip_notes(clip_el: ET.Element, is_arrangement: bool) -> list[tuple[float, float, int, int]]:
    """Extract notes from a MidiClip element into (beat_start, beat_dur, pitch, velocity)."""
    raw_notes = []
    for kt in clip_el.findall("./Notes/KeyTracks/KeyTrack"):
        mk_el = kt.find("MidiKey")
        if mk_el is None:
            continue
        try:
            pitch = int(mk_el.attrib.get("Value", -1))
        except ValueError:
            continue
        for ne in kt.findall("./Notes/MidiNoteEvent"):
            if ne.attrib.get("IsEnabled", "true").lower() == "false":
                continue
            try:
                t = float(ne.attrib.get("Time", 0))
                d = float(ne.attrib.get("Duration", 0))
                v = float(ne.attrib.get("Velocity", 100))
            except ValueError:
                continue
            if d > 0:
                raw_notes.append((t, d, pitch, v))

    if not raw_notes:
        return []

    cs_el = clip_el.find("CurrentStart")
    ce_el = clip_el.find("CurrentEnd")
    ls_el = clip_el.find("Loop/LoopStart")
    le_el = clip_el.find("Loop/LoopEnd")
    lo_el = clip_el.find("Loop/LoopOn")
    sr_el = clip_el.find("Loop/StartRelative")

    c_start = float(cs_el.attrib.get("Value", 0)) if cs_el is not None else 0.0
    c_end = float(ce_el.attrib.get("Value", 0)) if ce_el is not None else 0.0
    l_start = float(ls_el.attrib.get("Value", 0)) if ls_el is not None else 0.0
    l_end = float(le_el.attrib.get("Value", 0)) if le_el is not None else 0.0
    l_on = (lo_el.attrib.get("Value", "false").lower() == "true") if lo_el is not None else False
    s_rel = float(sr_el.attrib.get("Value", 0)) if sr_el is not None else 0.0

    if not is_arrangement:
        # Session clip: normalize to start at 0
        min_t = min(n[0] for n in raw_notes)
        offset = l_start if l_start <= min_t else min_t
        return [(max(0.0, t - offset), d, p, v) for (t, d, p, v) in raw_notes]

    # Arrangement clip
    if c_end <= c_start:
        return [(max(0.0, c_start + t), d, p, v) for (t, d, p, v) in raw_notes]

    clip_len = c_end - c_start
    out = []

    if l_on and l_end > l_start:
        loop_len = l_end - l_start
        # First pass starts at l_start + s_rel (which maps to c_start)
        # Note position within loop: pos = (t - l_start)
        first_offset = s_rel
        # Iterate loop repetitions covering [0, clip_len)
        k = 0
        while True:
            rep_base = k * loop_len - first_offset
            if rep_base >= clip_len:
                break
            for t, d, p, v in raw_notes:
                if t < l_start - 1e-6 or t >= l_end - 1e-6:
                    continue
                rel_t = (t - l_start) + rep_base
                if rel_t < -1e-6 or rel_t >= clip_len - 1e-6:
                    continue
                abs_t = c_start + max(0.0, rel_t)
                clipped_d = min(d, c_end - abs_t)
                if clipped_d > 1e-4:
                    out.append((abs_t, clipped_d, p, v))
            k += 1
            if k > 1000:
                break
    else:
        origin = l_start + s_rel
        for t, d, p, v in raw_notes:
            rel_t = t - origin
            if rel_t < -1e-6 or rel_t >= clip_len - 1e-6:
                continue
            abs_t = c_start + max(0.0, rel_t)
            clipped_d = min(d, c_end - abs_t)
            if clipped_d > 1e-4:
                out.append((abs_t, clipped_d, p, v))

    return out


def parse_als_streaming(als_path: str) -> dict:
    """
    Fast streaming parser for .als gzipped XML.
    Clears heavy <Buffer> / <Devices> / <AudioTrack> elements on the fly so
    even 35MB+ sets with huge VST state blobs parse in ~1 second.
    """
    bpm = 120.0
    arr_tracks = []
    sess_tracks = []

    in_master = False
    in_midi_track = False
    in_arranger = False
    in_clip_slot_list = False
    current_track_name = "MIDI Track"
    current_arr_notes = []
    current_sess_notes = []
    skip_depth = 0

    SKIP_TAGS = {"Buffer", "Devices", "AudioTrack", "ReturnTrack", "AutomationEnvelopes", "Mixer"}

    try:
        with gzip.open(als_path, "rb") as f:
            for event, elem in ET.iterparse(f, events=("start", "end")):
                tag = elem.tag

                if event == "start":
                    if tag in ("MasterTrack", "MainTrack"):
                        in_master = True
                    elif tag == "MidiTrack" and skip_depth == 0:
                        in_midi_track = True
                        current_track_name = "MIDI Track"
                        current_arr_notes = []
                        current_sess_notes = []
                    elif in_midi_track:
                        if tag == "ArrangerAutomation":
                            in_arranger = True
                        elif tag == "ClipSlotList":
                            in_clip_slot_list = True
                        elif tag in SKIP_TAGS:
                            skip_depth += 1
                    elif not in_master and tag in SKIP_TAGS:
                        skip_depth += 1
                else:  # end
                    if tag == "Buffer":
                        elem.clear()

                    if skip_depth > 0:
                        if tag in SKIP_TAGS:
                            skip_depth -= 1
                        elem.clear()
                        continue

                    if in_master:
                        if tag == "Tempo":
                            m = elem.find("Manual")
                            if m is not None:
                                try:
                                    bpm = float(m.attrib.get("Value", 120.0))
                                except ValueError:
                                    pass
                        elif tag in ("MasterTrack", "MainTrack"):
                            in_master = False
                            elem.clear()

                    elif in_midi_track:
                        if tag == "EffectiveName" and current_track_name == "MIDI Track":
                            val = elem.attrib.get("Value", "").strip()
                            if val:
                                current_track_name = val
                        elif tag == "UserName":
                            val = elem.attrib.get("Value", "").strip()
                            if val:
                                current_track_name = val
                        elif tag == "MidiClip":
                            if in_arranger:
                                current_arr_notes.extend(expand_clip_notes(elem, is_arrangement=True))
                            elif in_clip_slot_list:
                                notes = expand_clip_notes(elem, is_arrangement=False)
                                if notes:
                                    # Append session clips sequentially with 4-beat gap if multiple
                                    offset = 0.0
                                    if current_sess_notes:
                                        max_end = max(t + d for t, d, _, _ in current_sess_notes)
                                        offset = ((int(max_end) // 4) + 2) * 4.0
                                    current_sess_notes.extend([(t + offset, d, p, v) for t, d, p, v in notes])
                            elem.clear()
                        elif tag == "ArrangerAutomation":
                            in_arranger = False
                            elem.clear()
                        elif tag == "ClipSlotList":
                            in_clip_slot_list = False
                            elem.clear()
                        elif tag == "MidiTrack":
                            if current_arr_notes:
                                arr_tracks.append((current_track_name, current_arr_notes))
                            if current_sess_notes:
                                sess_tracks.append((current_track_name, current_sess_notes))
                            in_midi_track = False
                            elem.clear()
                    else:
                        if tag in ("Tracks", "Scenes", "Transport", "SendsPre"):
                            elem.clear()
    except Exception as e:
        return {"error": str(e), "path": als_path}

    return {
        "path": als_path,
        "bpm": bpm,
        "arr_tracks": arr_tracks,
        "sess_tracks": sess_tracks,
    }


def sanitize_rel_path(src: str, home: str) -> str:
    rel = os.path.relpath(src, home)
    for prefix in [
        "Desktop/creative backup march 2026/storage/Jan 2025 Mac Backup/",
        "Desktop/creative backup march 2026/",
        "yo-backup/03_video_and_creative/creative_backup_march_2026/storage/Jan 2025 Mac Backup/",
        "yo-backup/03_video_and_creative/creative_backup_march_2026/",
        "yo-backup/02_music_and_audio/Documents_audio/",
        "yo-backup/02_music_and_audio/Music/",
        "yo-backup/02_music_and_audio/",
    ]:
        if rel.startswith(prefix):
            rel = rel[len(prefix):]
            break
    parts = [re.sub(r"\s+", " ", p.strip()) for p in rel.split(os.sep)]
    return os.path.join(*parts)


def process_one(args):
    als_path, sha, home, out_root = args
    res = parse_als_streaming(als_path)
    if "error" in res:
        return {"status": "error", "path": als_path, "error": res["error"]}

    arr = res["arr_tracks"]
    sess = res["sess_tracks"]
    if not arr and not sess:
        return {"status": "empty", "path": als_path}

    bpm = res["bpm"]
    rel = sanitize_rel_path(als_path, home)
    base_no_ext = os.path.splitext(rel)[0]
    created = []

    if arr:
        out_rel = os.path.join("extracted-from-als", base_no_ext + ".mid")
        out_abs = os.path.join(out_root, out_rel)
        write_smf_format1(out_abs, bpm, arr)
        note_count = sum(len(n) for _, n in arr)
        max_beat = max((t + d for _, ns in arr for t, d, _, _ in ns), default=0.0)
        created.append({
            "repo_path": out_rel,
            "view": "arrangement",
            "source_als": als_path.replace(home + "/", "~/"),
            "als_sha256": sha,
            "bpm": round(bpm, 2),
            "track_count": len(arr),
            "tracks": [t for t, _ in arr],
            "note_count": note_count,
            "duration_beats": round(max_beat, 2),
            "duration_sec": round(max_beat * 60.0 / max(bpm, 1.0), 2),
            "mtime": datetime.fromtimestamp(os.path.getmtime(als_path)).isoformat(),
        })

    if sess:
        out_rel = os.path.join("extracted-from-als", base_no_ext + "__session.mid")
        out_abs = os.path.join(out_root, out_rel)
        write_smf_format1(out_abs, bpm, sess)
        note_count = sum(len(n) for _, n in sess)
        max_beat = max((t + d for _, ns in sess for t, d, _, _ in ns), default=0.0)
        created.append({
            "repo_path": out_rel,
            "view": "session",
            "source_als": als_path.replace(home + "/", "~/"),
            "als_sha256": sha,
            "bpm": round(bpm, 2),
            "track_count": len(sess),
            "tracks": [t for t, _ in sess],
            "note_count": note_count,
            "duration_beats": round(max_beat, 2),
            "duration_sec": round(max_beat * 60.0 / max(bpm, 1.0), 2),
            "mtime": datetime.fromtimestamp(os.path.getmtime(als_path)).isoformat(),
        })

    return {"status": "ok", "created": created}


def main():
    home = os.path.expanduser("~")
    out_root = os.path.join(home, "ableton-midi-backup")

    r = subprocess.run(["mdfind", "-onlyin", home, 'kMDItemFSName == "*.als"'], text=True, capture_output=True)
    all_als = [p for p in r.stdout.splitlines() if p and os.path.isfile(p)]
    non_backup = [
        p for p in all_als
        if "/Backup/" not in p and "/Library/" not in p and "/ableton-midi-backup/" not in p
    ]

    def priority(p):
        if "/yo-backup/" in p:
            return (2, len(p), p)
        if "/creative backup march 2026/" in p:
            return (1, len(p), p)
        return (0, len(p), p)

    by_hash = {}
    for p in sorted(non_backup, key=priority):
        try:
            with open(p, "rb") as f:
                h = hashlib.sha256(f.read()).hexdigest()
            if h not in by_hash:
                by_hash[h] = p
        except OSError:
            pass

    print(f"Unique non-backup .als to scan: {len(by_hash)}", flush=True)
    jobs = [(p, h, home, out_root) for h, p in by_hash.items()]

    entries = []
    errors = []
    empty_count = 0

    with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
        futs = [ex.submit(process_one, j) for j in jobs]
        done = 0
        for fut in as_completed(futs):
            done += 1
            res = fut.result()
            if res["status"] == "ok":
                entries.extend(res["created"])
            elif res["status"] == "empty":
                empty_count += 1
            else:
                errors.append(res)
            if done % 50 == 0 or done == len(jobs):
                print(f"  Progress: {done}/{len(jobs)} sets | extracted={len(entries)} | empty={empty_count} | errors={len(errors)}", flush=True)

    entries.sort(key=lambda e: e["repo_path"])
    manifest_path = os.path.join(out_root, "MANIFEST_ALS_MIDI.json")
    with open(manifest_path, "w") as f:
        json.dump({
            "generated_at": datetime.now().isoformat(),
            "unique_als_scanned": len(by_hash),
            "extracted_midi_count": len(entries),
            "empty_als_count": empty_count,
            "error_count": len(errors),
            "files": entries,
        }, f, indent=2)

    print(f"\nDONE! Extracted {len(entries)} MIDI files from {len(by_hash)} unique .als sets ({empty_count} had no MIDI notes, {len(errors)} errors).")
    if errors:
        for e in errors[:5]:
            print("  ERR:", e)


if __name__ == "__main__":
    main()
