#!/usr/bin/env python3
"""
Local server for the MIDI Visualizer, Playback & Cleanup Studio.
Serves the web UI and provides JSON APIs to list, parse, and export refined MIDI files.
"""
import hashlib
import json
import os
import re
import struct
import sys
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STUDIO_DIR = os.path.dirname(os.path.abspath(__file__))
REFINED_DIR = os.path.join(REPO_ROOT, "refined-midi")
REFINED_MANIFEST = os.path.join(REPO_ROOT, "MANIFEST_REFINED.json")
TRIAGE_FILE = os.path.join(REPO_ROOT, "studio", "triage.json")


def read_vlq(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return val, pos


def encode_vlq(val: int) -> bytes:
    val = max(0, int(val))
    buf = [val & 0x7F]
    val >>= 7
    while val:
        buf.append((val & 0x7F) | 0x80)
        val >>= 7
    return bytes(reversed(buf))


def parse_smf(path: str) -> dict:
    """Parse a Standard MIDI File into JSON-friendly tracks, notes (in beats), and tempo."""
    with open(path, "rb") as f:
        data = f.read()

    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("Invalid MIDI file header")

    hdr_len, fmt, ntrks, division = struct.unpack(">IHHH", data[4:14])
    tpq = division if (division & 0x8000) == 0 else 480
    pos = 8 + hdr_len

    bpm = 120.0
    tracks_out = []

    for t_idx in range(ntrks):
        if pos + 8 > len(data) or data[pos:pos + 4] != b"MTrk":
            break
        trk_len = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        pos += 8
        end = min(len(data), pos + trk_len)

        tick = 0
        running_status = 0
        track_name = f"Track {t_idx + 1}"
        active = {}  # (ch, pitch) -> list of (start_tick, vel)
        notes = []

        while pos < end:
            delta, pos = read_vlq(data, pos)
            tick += delta
            if pos >= end:
                break
            b = data[pos]
            if b == 0xFF:  # Meta event
                pos += 1
                if pos >= end:
                    break
                meta_type = data[pos]
                pos += 1
                mlen, pos = read_vlq(data, pos)
                mdata = data[pos:pos + mlen]
                pos += mlen
                if meta_type == 0x03 and mdata:
                    track_name = mdata.decode("utf-8", errors="replace").strip() or track_name
                elif meta_type == 0x51 and len(mdata) == 3:
                    us = int.from_bytes(mdata, "big")
                    if us > 0:
                        bpm = round(60_000_000 / us, 2)
                elif meta_type == 0x2F:
                    break
            elif b in (0xF0, 0xF7):  # SysEx
                pos += 1
                slen, pos = read_vlq(data, pos)
                pos += slen
            else:
                if b & 0x80:
                    status = b
                    running_status = status
                    pos += 1
                else:
                    status = running_status

                ev_type = status & 0xF0
                ch = status & 0x0F

                if ev_type in (0xC0, 0xD0):
                    pos += 1
                elif ev_type in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
                    if pos + 2 > end:
                        break
                    d1, d2 = data[pos], data[pos + 1]
                    pos += 2
                    if ev_type == 0x90 and d2 > 0:
                        active.setdefault((ch, d1), []).append((tick, d2))
                    elif ev_type == 0x80 or (ev_type == 0x90 and d2 == 0):
                        stack = active.get((ch, d1))
                        if stack:
                            st, vel = stack.pop(0)
                            dur_ticks = max(1, tick - st)
                            notes.append({
                                "start": round(st / tpq, 5),
                                "duration": round(dur_ticks / tpq, 5),
                                "pitch": d1,
                                "velocity": vel,
                                "channel": ch,
                            })
                else:
                    pos += 1

        # Close any hanging notes
        for (ch, pitch), stack in active.items():
            for st, vel in stack:
                notes.append({
                    "start": round(st / tpq, 5),
                    "duration": 0.25,
                    "pitch": pitch,
                    "velocity": vel,
                    "channel": ch,
                })

        if notes:
            notes.sort(key=lambda n: (n["start"], n["pitch"]))
            tracks_out.append({
                "index": len(tracks_out),
                "name": track_name,
                "noteCount": len(notes),
                "notes": notes,
            })

        pos = end

    max_beat = 0.0
    total_notes = 0
    for tr in tracks_out:
        total_notes += tr["noteCount"]
        for n in tr["notes"]:
            e = n["start"] + n["duration"]
            if e > max_beat:
                max_beat = e

    return {
        "bpm": bpm,
        "tpq": tpq,
        "totalNotes": total_notes,
        "durationBeats": round(max_beat, 3),
        "durationSec": round(max_beat * 60.0 / max(bpm, 1.0), 2),
        "tracks": tracks_out,
    }


def write_smf(out_path: str, bpm: float, tracks: list[dict]):
    tpq = 480
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    bpm = max(20.0, min(300.0, float(bpm or 120.0)))
    us_per_beat = int(round(60_000_000 / bpm))

    t0 = bytearray()
    t0 += encode_vlq(0) + b"\xFF\x51\x03" + us_per_beat.to_bytes(3, "big")
    t0 += encode_vlq(0) + b"\xFF\x58\x04\x04\x02\x18\x08"
    t0 += encode_vlq(0) + b"\xFF\x2F\x00"
    chunks = [b"MTrk" + struct.pack(">I", len(t0)) + bytes(t0)]

    for idx, tr in enumerate(tracks):
        notes = tr.get("notes", [])
        if not notes:
            continue
        ch = idx % 16
        tname = str(tr.get("name", f"Track {idx + 1}"))
        events = []
        for n in notes:
            pitch = int(n["pitch"])
            vel = max(1, min(127, int(round(n.get("velocity", 100)))))
            if pitch < 0 or pitch > 127 or n["duration"] <= 0:
                continue
            t_on = max(0, int(round(float(n["start"]) * tpq)))
            t_off = max(t_on + 1, int(round((float(n["start"]) + float(n["duration"])) * tpq)))
            events.append((t_on, 1, bytes([0x90 | ch, pitch, vel])))
            events.append((t_off, 0, bytes([0x80 | ch, pitch, 0])))
        events.sort(key=lambda e: (e[0], e[1]))

        tb = bytearray()
        name_bytes = tname.encode("utf-8", errors="replace")[:120]
        tb += encode_vlq(0) + b"\xFF\x03" + encode_vlq(len(name_bytes)) + name_bytes
        last_tick = 0
        for tick, _, msg in events:
            tb += encode_vlq(max(0, tick - last_tick)) + msg
            last_tick = tick
        tb += encode_vlq(0) + b"\xFF\x2F\x00"
        chunks.append(b"MTrk" + struct.pack(">I", len(tb)) + bytes(tb))

    header = b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), tpq)
    with open(out_path, "wb") as f:
        f.write(header)
        for c in chunks:
            f.write(c)


def load_triage() -> dict:
    if os.path.isfile(TRIAGE_FILE):
        try:
            with open(TRIAGE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_triage(data: dict):
    os.makedirs(os.path.dirname(TRIAGE_FILE), exist_ok=True)
    with open(TRIAGE_FILE, "w") as f:
        json.dump(data, f, indent=2)


def build_catalog() -> list[dict]:
    items = []
    triage = load_triage()
    als_meta = {}
    als_manifest_path = os.path.join(REPO_ROOT, "MANIFEST_ALS_MIDI.json")
    if os.path.isfile(als_manifest_path):
        try:
            with open(als_manifest_path) as f:
                for e in json.load(f).get("files", []):
                    als_meta[e["repo_path"]] = e
        except Exception:
            pass

    for category, folder in [
        ("standalone", "standalone-midi"),
        ("extracted", "extracted-from-als"),
        ("refined", "refined-midi"),
    ]:
        root = os.path.join(REPO_ROOT, folder)
        if not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for fn in sorted(filenames):
                if not fn.lower().endswith((".mid", ".midi")):
                    continue
                abs_p = os.path.join(dirpath, fn)
                rel_p = os.path.relpath(abs_p, REPO_ROOT)
                meta = als_meta.get(rel_p, {})
                st = triage.get(rel_p, {})
                items.append({
                    "id": rel_p,
                    "name": fn,
                    "folder": os.path.dirname(rel_p),
                    "category": category,
                    "size": os.path.getsize(abs_p),
                    "bpm": meta.get("bpm"),
                    "noteCount": meta.get("note_count"),
                    "trackCount": meta.get("track_count"),
                    "durationSec": meta.get("duration_sec"),
                    "view": meta.get("view"),
                    "status": st.get("status", "refined" if category == "refined" else "raw"),
                    "rating": st.get("rating", 0),
                    "key": st.get("key", ""),
                    "roles": st.get("roles", []),
                    "moods": st.get("moods", []),
                    "notes": st.get("notes", ""),
                    "tags": st.get("tags", []),
                })

    items.sort(key=lambda x: (x["category"], x["id"].lower()))
    return items


class StudioHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Keep terminal clean

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            with open(os.path.join(STUDIO_DIR, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path.startswith("/samples/"):
            rel_s = parsed.path[len("/samples/"):]
            abs_s = os.path.abspath(os.path.join(STUDIO_DIR, "samples", rel_s))
            samples_root = os.path.abspath(os.path.join(STUDIO_DIR, "samples"))
            if not abs_s.startswith(samples_root + os.sep) or not os.path.isfile(abs_s):
                self.send_json({"error": "Sample not found"}, 404)
                return
            with open(abs_s, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/catalog":
            self.send_json({"items": build_catalog()})
            return

        if parsed.path == "/api/midi":
            qs = urllib.parse.parse_qs(parsed.query)
            rel_id = qs.get("id", [""])[0]
            abs_p = os.path.abspath(os.path.join(REPO_ROOT, rel_id))
            if not abs_p.startswith(REPO_ROOT + os.sep) or not os.path.isfile(abs_p):
                self.send_json({"error": "Not found"}, 404)
                return
            try:
                data = parse_smf(abs_p)
                data["id"] = rel_id
                data["name"] = os.path.basename(abs_p)
                self.send_json(data)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
            return

        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        if parsed.path == "/api/triage":
            rel_id = body.get("id", "")
            triage = load_triage()
            cur = triage.get(rel_id, {})
            for field in ("status", "rating", "key", "roles", "moods", "notes", "tags"):
                if field in body:
                    cur[field] = body[field]
            cur["updated_at"] = datetime.now().isoformat()
            triage[rel_id] = cur
            save_triage(triage)
            self.send_json({"ok": True, "entry": cur})
            return

        if parsed.path == "/api/git-push":
            import subprocess
            try:
                subprocess.run(
                    ["git", "add", "refined-midi", "MANIFEST_REFINED.json", "studio/triage.json"],
                    cwd=REPO_ROOT, capture_output=True, text=True,
                )
                c = subprocess.run(
                    ["git", "commit", "-m", "Update MIDI labels and refined MIDI exports"],
                    cwd=REPO_ROOT, capture_output=True, text=True,
                )
                p = subprocess.run(
                    ["git", "push"],
                    cwd=REPO_ROOT, capture_output=True, text=True,
                )
                self.send_json({"ok": p.returncode == 0, "commit": c.stdout.strip() or c.stderr.strip(), "push": p.stdout.strip() or p.stderr.strip()})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, 500)
            return

        if parsed.path == "/api/save-refined":
            raw_name = body.get("outputName", "refined.mid").strip()
            subfolder = body.get("subfolder", "").strip().strip("/")
            # Sanitize filename
            safe_name = re.sub(r"[^a-zA-Z0-9_\- .()]+", "_", raw_name)
            if not safe_name.lower().endswith(".mid"):
                safe_name += ".mid"
            safe_sub = re.sub(r"[^a-zA-Z0-9_\- /]+", "_", subfolder) if subfolder else ""
            out_abs = os.path.abspath(os.path.join(REFINED_DIR, safe_sub, safe_name))
            if not out_abs.startswith(REFINED_DIR + os.sep):
                self.send_json({"error": "Invalid output path"}, 400)
                return

            bpm = float(body.get("bpm", 120.0))
            tracks = body.get("tracks", [])
            write_smf(out_abs, bpm, tracks)

            source_id = body.get("sourceId", "")
            tags = body.get("tags", [])
            if source_id:
                triage = load_triage()
                triage[source_id] = {"status": "refined", "tags": tags, "refined_path": os.path.relpath(out_abs, REPO_ROOT), "updated_at": datetime.now().isoformat()}
                save_triage(triage)

            # Update MANIFEST_REFINED.json
            manifest = {"files": []}
            if os.path.isfile(REFINED_MANIFEST):
                try:
                    with open(REFINED_MANIFEST) as f:
                        manifest = json.load(f)
                except Exception:
                    pass
            rel_out = os.path.relpath(out_abs, REPO_ROOT)
            with open(out_abs, "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
            manifest["files"] = [e for e in manifest.get("files", []) if e.get("repo_path") != rel_out]
            manifest["files"].append({
                "repo_path": rel_out,
                "source_id": source_id,
                "bpm": bpm,
                "tags": tags,
                "track_count": len(tracks),
                "note_count": sum(len(t.get("notes", [])) for t in tracks),
                "sha256": sha,
                "saved_at": datetime.now().isoformat(),
            })
            manifest["updated_at"] = datetime.now().isoformat()
            with open(REFINED_MANIFEST, "w") as f:
                json.dump(manifest, f, indent=2)

            self.send_json({"ok": True, "repo_path": rel_out})
            return

        self.send_json({"error": "Not found"}, 404)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4321
    os.makedirs(REFINED_DIR, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", port), StudioHandler)
    print(f"MIDI Visualizer & Cleanup Studio running at http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
