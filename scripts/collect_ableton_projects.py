#!/usr/bin/env python3
"""
Inventory and non-destructively organize Ableton Live projects (.als) into
self-contained "Collect All and Save" folders by parsing <SampleRef>/<FileRef>
paths in each .als XML.

Uses macOS APFS copy-on-write clones (cp -c) when copying audio files so the
organized archive is 100% independent and non-destructive while consuming
minimal extra disk space.

Usage:
  python3 collect_ableton_projects.py --dry-run
  python3 collect_ableton_projects.py --execute --dest ~/Music/Ableton-Organized
"""
import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime


SKIP_AUDIO_PREFIXES = (
    "/Applications/Ableton Live",
)


def extract_sample_refs(als_path: str) -> dict:
    """Stream-parse an .als file for all SampleRef/FileRef audio paths."""
    refs = []
    skip_depth = 0
    SKIP_TAGS = {"Buffer", "AutomationEnvelopes"}
    try:
        with gzip.open(als_path, "rb") as f:
            for event, elem in ET.iterparse(f, events=("start", "end")):
                tag = elem.tag
                if event == "start":
                    if tag in SKIP_TAGS:
                        skip_depth += 1
                else:
                    if skip_depth > 0:
                        if tag in SKIP_TAGS:
                            skip_depth -= 1
                        elem.clear()
                        continue
                    if tag == "FileRef":
                        p_el = elem.find("Path")
                        rp_el = elem.find("RelativePath")
                        abs_p = p_el.attrib.get("Value", "") if p_el is not None else ""
                        rel_p = rp_el.attrib.get("Value", "") if rp_el is not None else ""
                        if abs_p or rel_p:
                            refs.append((abs_p, rel_p))
                        elem.clear()
                    elif tag in ("MidiClip", "AudioTrack", "MidiTrack", "ReturnTrack", "MasterTrack", "MainTrack"):
                        elem.clear()
    except Exception as e:
        return {"path": als_path, "error": str(e), "refs": []}
    return {"path": als_path, "refs": refs}


def resolve_sample(als_path: str, abs_p: str, rel_p: str, name_index: dict) -> str | None:
    if abs_p and os.path.isfile(abs_p):
        return abs_p
    als_dir = os.path.dirname(als_path)
    if rel_p:
        cand = os.path.normpath(os.path.join(als_dir, rel_p))
        if os.path.isfile(cand):
            return cand
        # Also try parent project dir
        cand2 = os.path.normpath(os.path.join(os.path.dirname(als_dir), rel_p))
        if os.path.isfile(cand2):
            return cand2
    # Fallback: filename lookup in local index
    fname = os.path.basename(abs_p or rel_p)
    if fname and fname in name_index:
        return name_index[fname]
    return None


def clone_or_copy(src: str, dst: str):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        return
    # Try APFS copy-on-write clone first (instant, 0 extra space, independent file)
    r = subprocess.run(["cp", "-c", src, dst], capture_output=True)
    if r.returncode != 0:
        shutil.copy2(src, dst)


def rewrite_als_with_collected_refs(als_path: str, out_als_path: str, mapping: dict[tuple[str, str], tuple[str, str]]):
    """
    Copy .als to out_als_path and rewrite resolved FileRef Path/RelativePath
    entries to point to Samples/Collected/<filename>.
    """
    if not mapping:
        clone_or_copy(als_path, out_als_path)
        return
    try:
        with gzip.open(als_path, "rb") as f:
            tree = ET.parse(f)
        root = tree.getroot()
        for fr in root.iter("FileRef"):
            p_el = fr.find("Path")
            rp_el = fr.find("RelativePath")
            abs_p = p_el.attrib.get("Value", "") if p_el is not None else ""
            rel_p = rp_el.attrib.get("Value", "") if rp_el is not None else ""
            key = (abs_p, rel_p)
            if key in mapping:
                new_abs, new_rel = mapping[key]
                if p_el is not None:
                    p_el.set("Value", new_abs)
                if rp_el is not None:
                    rp_el.set("Value", new_rel)
                rpt = fr.find("RelativePathType")
                if rpt is not None:
                    rpt.set("Value", "3")  # 3 = relative to current project
        os.makedirs(os.path.dirname(out_als_path), exist_ok=True)
        with gzip.open(out_als_path, "wb") as f:
            tree.write(f, encoding="utf-8", xml_declaration=True)
    except Exception:
        # Fallback: copy unmodified .als if XML rewrite fails
        clone_or_copy(als_path, out_als_path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Inventory only (default)")
    parser.add_argument("--execute", action="store_true", help="Create non-destructive organized Ableton archive")
    parser.add_argument("--dest", default=os.path.expanduser("~/Music/Ableton-Organized"))
    parser.add_argument("--include-factory", action="store_true", help="Also copy Ableton Factory Pack samples")
    args = parser.parse_args()

    home = os.path.expanduser("~")
    r = subprocess.run(["mdfind", "-onlyin", home, 'kMDItemFSName == "*.als"'], text=True, capture_output=True)
    all_als = [p for p in r.stdout.splitlines() if p and os.path.isfile(p)]
    non_backup = [
        p for p in all_als
        if "/Backup/" not in p
        and "/Library/" not in p
        and "/ableton-midi-backup/" not in p
        and "/Ableton-Organized/" not in p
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

    als_list = sorted(by_hash.values())
    print(f"Unique non-backup .als sets: {len(als_list)}", flush=True)

    # Build quick audio filename index for missing-path recovery
    print("Building audio filename index via Spotlight...", flush=True)
    name_index = {}
    r_aud = subprocess.run(
        ["mdfind", "-onlyin", home,
         'kMDItemFSName == "*.wav" || kMDItemFSName == "*.aif" || kMDItemFSName == "*.aiff" || kMDItemFSName == "*.mp3" || kMDItemFSName == "*.flac"'],
        text=True, capture_output=True,
    )
    for p in r_aud.stdout.splitlines():
        if p and "/Ableton-Organized/" not in p and os.path.isfile(p):
            bn = os.path.basename(p)
            if bn not in name_index or ("/yo-backup/" in name_index[bn] and "/yo-backup/" not in p):
                name_index[bn] = p
    print(f"Indexed {len(name_index)} unique audio filenames.", flush=True)

    results = []
    with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
        futs = [ex.submit(extract_sample_refs, p) for p in als_list]
        for fut in as_completed(futs):
            results.append(fut.result())

    total_refs = 0
    resolved_refs = 0
    missing_refs = 0
    unique_resolved_files = set()
    inventory = []

    for res in sorted(results, key=lambda x: x["path"]):
        als_p = res["path"]
        mtime = datetime.fromtimestamp(os.path.getmtime(als_p))
        year = str(mtime.year)
        set_name = os.path.splitext(os.path.basename(als_p))[0].strip()
        safe_set = re.sub(r"[/\\:*?\"<>|]+", "_", set_name) or "Untitled"

        proj_resolved = {}
        proj_missing = []
        for abs_p, rel_p in res["refs"]:
            if any(abs_p.startswith(pref) for pref in SKIP_AUDIO_PREFIXES):
                continue
            if not args.include_factory and "/Factory Packs/" in abs_p:
                continue
            total_refs += 1
            found = resolve_sample(als_p, abs_p, rel_p, name_index)
            if found:
                resolved_refs += 1
                unique_resolved_files.add(found)
                proj_resolved[(abs_p, rel_p)] = found
            else:
                missing_refs += 1
                proj_missing.append(abs_p or rel_p)

        entry = {
            "als_path": als_p,
            "year": year,
            "set_name": safe_set,
            "mtime": mtime.isoformat(),
            "resolved_samples": len(proj_resolved),
            "missing_samples": len(proj_missing),
            "missing_list": proj_missing[:10],
        }
        inventory.append(entry)

        if args.execute:
            proj_dir = os.path.join(args.dest, year, f"{safe_set} Project")
            # Avoid colliding different sets with identical names in same year
            if os.path.exists(os.path.join(proj_dir, f"{safe_set}.als")):
                h6 = hashlib.sha256(als_p.encode()).hexdigest()[:6]
                proj_dir = os.path.join(args.dest, year, f"{safe_set}_{h6} Project")
            collected_dir = os.path.join(proj_dir, "Samples", "Collected")
            mapping = {}
            used_names = {}
            for key, src_audio in proj_resolved.items():
                bn = os.path.basename(src_audio)
                if bn in used_names and used_names[bn] != src_audio:
                    stem, ext = os.path.splitext(bn)
                    h4 = hashlib.sha256(src_audio.encode()).hexdigest()[:4]
                    bn = f"{stem}_{h4}{ext}"
                used_names[bn] = src_audio
                dst_audio = os.path.join(collected_dir, bn)
                clone_or_copy(src_audio, dst_audio)
                mapping[key] = (dst_audio, f"Samples/Collected/{bn}")

            out_als = os.path.join(proj_dir, f"{safe_set}.als")
            rewrite_als_with_collected_refs(als_p, out_als, mapping)
            entry["organized_project_dir"] = proj_dir

    total_bytes = sum(os.path.getsize(p) for p in unique_resolved_files if os.path.isfile(p))
    summary = {
        "generated_at": datetime.now().isoformat(),
        "mode": "execute" if args.execute else "dry-run",
        "dest": args.dest,
        "unique_als_count": len(inventory),
        "total_sample_refs": total_refs,
        "resolved_sample_refs": resolved_refs,
        "missing_sample_refs": missing_refs,
        "unique_audio_files": len(unique_resolved_files),
        "unique_audio_gb": round(total_bytes / (1024 ** 3), 2),
        "projects": inventory,
    }

    report_path = os.path.join(args.dest if args.execute else os.path.expanduser("~/ableton-midi-backup"), "ABLETON_INVENTORY.json")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w") as f:
        json.dump(summary, f, indent=2)

    print(
        f"\nSUMMARY ({summary['mode']}):\n"
        f"  Unique .als projects : {summary['unique_als_count']}\n"
        f"  Sample refs resolved : {resolved_refs}/{total_refs} ({missing_refs} missing)\n"
        f"  Unique audio files   : {len(unique_resolved_files)} ({summary['unique_audio_gb']} GB logical, APFS clone = ~0 GB extra)\n"
        f"  Report saved to      : {report_path}"
    )


if __name__ == "__main__":
    main()
