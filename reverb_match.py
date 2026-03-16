#!/usr/bin/env python3
"""
Reverb Match -- find the reverb preset that best matches a target reverb signal.

Works with any reverb plugin in REAPER by cycling through its presets using
REAPER's generic FX preset API. Optionally uses Altiverb's IR database for
category/RT60 filtering.

Requires:
  - REAPER running with python_reapy enabled
  - A project with ch1 = recording (with natural reverb), ch2 = reverb output
  - The reverb_match_correlation JSFX on the master bus
  - A reverb plugin on a named track
  - A time selection set

Usage:
  # Generic mode -- scan all presets of any reverb plugin:
  python reverb_match.py --track "AB hall" --fx "seventh heaven"

  # Filter by preset name:
  python reverb_match.py --fx "seventh heaven" --preset-filter "Hall"

  # Scan a specific preset index range:
  python reverb_match.py --fx "altiverb" --preset-range 0,50

  # Altiverb DB mode -- use Altiverb's IR database for filtering:
  python reverb_match.py --altiverb-db --categories concert_hall,religious --rt60 1.0,5.0

  # Dry run -- list presets without scoring:
  python reverb_match.py --fx "seventh heaven" --dry-run
"""

import argparse
import copy
import os
import plistlib
import sqlite3
import sys
import time

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ALTIVERB_DB_PATH = os.path.expanduser(
    "~/Library/Caches/Altiverb 8/all_irs.db"
)
ALTIVERB_PRESETS_DIR = os.path.expanduser(
    "~/Library/Audio/Presets/Audio Ease/Altiverb 8"
)
JSFX_NAME = "reverb_match_correlation"

# JSFX slider indices (0-based for reapy)
SLIDER_CORRELATION = 0
SLIDER_FRAME_COUNT = 1

# Timing
IR_LOAD_SETTLE_SEC = 1.5
POST_PLAY_SETTLE_SEC = 0.3

# Category name -> categoryID mapping (loaded from DB, these are defaults)
DEFAULT_CATEGORIES = ["concert_hall", "religious", "studio", "opera_theatre"]

# Friendly name -> DB displaytitle2 mapping for the common defaults
CATEGORY_ALIASES = {
    "concert_hall": "concert hall",
    "opera_theatre": "opera & theatre",
    "religious": "religious",
    "studio": "studio",
}


# ---------------------------------------------------------------------------
# Database queries (Altiverb-specific)
# ---------------------------------------------------------------------------

def load_category_map(db_path):
    """Return dict: displaytitle2 -> categoryID from the Altiverb DB."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT categoryID, displaytitle2 FROM categories"
        ).fetchall()
    finally:
        conn.close()
    return {display: cat_id for cat_id, display in rows}


def resolve_category_names(requested, category_map):
    """Resolve user-provided category names to categoryIDs.

    Accepts either a displaytitle2 value or a key from CATEGORY_ALIASES.
    Returns list of (display_name, categoryID) tuples.
    """
    resolved = []
    for name in requested:
        display = CATEGORY_ALIASES.get(name, name)
        cat_id = category_map.get(display)
        if cat_id is None:
            for db_display, db_cat_id in category_map.items():
                if db_display.lower() == display.lower():
                    cat_id = db_cat_id
                    display = db_display
                    break
        if cat_id is None:
            print(f"Warning: unknown category '{name}', skipping", file=sys.stderr)
            continue
        resolved.append((display, cat_id))
    return resolved


def query_candidate_irs(db_path, category_ids, rt60_range=None):
    """Query stereo-to-stereo IRs from the Altiverb DB.

    Returns list of dicts with keys: irid, name, venue, location, rt60, category.
    """
    conn = sqlite3.connect(db_path)
    try:
        placeholders = ",".join("?" for _ in category_ids)
        sql = f"""
            SELECT i.irID, i.name, i.rt60,
                   t.title, t.subtitle1,
                   c.displaytitle2
            FROM irs i
            JOIN tagfiles t ON i.tagfileID = t.tagfileID
            JOIN categories c ON i.categoryID = c.categoryID
            WHERE i.inconfig = 'stereo'
              AND i.outconfig = 'stereo'
              AND i.categoryID IN ({placeholders})
        """
        params = list(category_ids)

        if rt60_range is not None:
            sql += " AND i.rt60 BETWEEN ? AND ?"
            params.extend(rt60_range)

        sql += " ORDER BY c.displaytitle2, t.title, i.name"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    return [
        {
            "irid": r[0],
            "mic_position": r[1],
            "rt60": r[2],
            "venue": r[3] or "",
            "location": r[4] or "",
            "category": r[5] or "",
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Preset manipulation (Altiverb-specific)
# ---------------------------------------------------------------------------

def load_aupreset_template(presets_dir):
    """Find and load an existing .aupreset to use as template."""
    for root, _dirs, files in os.walk(presets_dir):
        for f in files:
            if f.endswith(".aupreset"):
                path = os.path.join(root, f)
                with open(path, "rb") as fh:
                    return plistlib.load(fh), path
    return None, None


def find_irhs_param(parms_list):
    """Find the IRHs parameter dict in a Parms list."""
    for parm in parms_list:
        if parm.get("ID") == "IRHs":
            return parm
    return None


def build_preset_for_ir(template, irid, channel_config="stereo_stereo"):
    """Create a modified preset plist that loads a specific IR."""
    preset = copy.deepcopy(template)
    parms = preset.get("Parameters", {}).get("Parms", [])
    irhs = find_irhs_param(parms)
    if irhs is None:
        raise RuntimeError("Template preset has no IRHs parameter")

    irhs["irid"] = irid
    irhs["ChannelConfig"] = channel_config

    parts = irid.split("/")
    irhs["irfolderid"] = parts[0] if parts else "ir_ae"

    return preset


def install_temp_preset(preset_dict, presets_dir):
    """Write preset to Altiverb's presets dir so SetPreset can find it."""
    preset_name = "_reverb_match_temp"
    filename = f"{preset_name}.aupreset"
    path = os.path.join(presets_dir, filename)
    with open(path, "wb") as fh:
        plistlib.dump(preset_dict, fh, fmt=plistlib.FMT_XML)
    return preset_name, path


def cleanup_temp_preset(presets_dir):
    """Remove the temporary preset file from the presets dir."""
    path = os.path.join(presets_dir, "_reverb_match_temp.aupreset")
    if os.path.exists(path):
        os.remove(path)


# ---------------------------------------------------------------------------
# REAPER control
# ---------------------------------------------------------------------------

def find_track_by_name(project, name):
    """Find a track by name (case-insensitive). Returns track or None."""
    for track in project.tracks:
        if track.name.lower() == name.lower():
            return track
    return None


def find_fx_by_name(track, name_fragment):
    """Find an FX on a track whose name contains the given fragment."""
    for i, fx in enumerate(track.fxs):
        if name_fragment.lower() in fx.name.lower():
            return fx, i
    return None, None


def read_jsfx_correlation(fx):
    """Read the correlation score from the JSFX."""
    return fx.params[SLIDER_CORRELATION]


def read_jsfx_frame_count(fx):
    """Read the frame count from the JSFX."""
    return int(fx.params[SLIDER_FRAME_COUNT])


def play_time_selection_and_wait(project):
    """Play the time selection once and wait for playback to finish."""
    import reapy

    ts = project.time_selection
    if ts.start >= ts.end:
        raise RuntimeError(
            "No time selection set in REAPER. "
            "Please select a region that includes transients + sustain."
        )

    duration = ts.end - ts.start
    project.cursor_position = ts.start
    reapy.perform_action(1007)  # Transport: Play
    time.sleep(duration + POST_PLAY_SETTLE_SEC)
    reapy.perform_action(1016)  # Transport: Stop
    time.sleep(POST_PLAY_SETTLE_SEC)


# ---------------------------------------------------------------------------
# Generic preset enumeration
# ---------------------------------------------------------------------------

def enumerate_presets(track, fx_index):
    """Enumerate all presets for an FX using REAPER's generic API.

    Returns list of dicts: [{"index": i, "name": "..."}, ...]
    """
    import reapy

    track_id = track.id
    _cur, total = reapy.reascript_api.RPR_TrackFX_GetPresetIndex(
        track_id, fx_index
    )

    presets = []
    for i in range(total):
        reapy.reascript_api.RPR_TrackFX_SetPresetByIndex(
            track_id, fx_index, i
        )
        _retval, _track, _fx, _buf, _buf_sz = (
            reapy.reascript_api.RPR_TrackFX_GetPreset(
                track_id, fx_index, "", 256
            )
        )
        name = _buf if _buf else f"Preset {i}"
        presets.append({"index": i, "name": name})

    return presets


def filter_presets(presets, name_filter=None, index_range=None):
    """Filter preset list by name substring and/or index range."""
    result = presets

    if index_range is not None:
        start, end = index_range
        result = [p for p in result if start <= p["index"] <= end]

    if name_filter is not None:
        lower_filter = name_filter.lower()
        result = [p for p in result if lower_filter in p["name"].lower()]

    return result


def set_preset_by_index(track, fx_index, preset_index):
    """Set an FX preset by index and wait for it to settle."""
    import reapy

    track_id = track.id
    reapy.reascript_api.RPR_TrackFX_SetPresetByIndex(
        track_id, fx_index, preset_index
    )
    time.sleep(IR_LOAD_SETTLE_SEC)


# ---------------------------------------------------------------------------
# Altiverb DB mode: load IR via temp preset
# ---------------------------------------------------------------------------

def load_ir_into_altiverb(altiverb_fx, altiverb_fx_index, altiverb_track,
                          preset_dict, irid, presets_dir):
    """Load an IR into Altiverb by writing a temp preset and loading it."""
    import reapy

    modified = build_preset_for_ir(preset_dict, irid)
    preset_name, preset_path = install_temp_preset(modified, presets_dir)

    track_id = altiverb_track.id

    success = reapy.reascript_api.RPR_TrackFX_SetPreset(
        track_id, altiverb_fx_index, preset_name
    )

    if not success:
        success = reapy.reascript_api.RPR_TrackFX_SetPreset(
            track_id, altiverb_fx_index, preset_path
        )

    if not success:
        print(f"  Warning: SetPreset failed for {irid}", file=sys.stderr)

    time.sleep(IR_LOAD_SETTLE_SEC)
    return preset_path


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------

def format_results_table(results, top_n=0):
    """Format sorted results as a table.

    Results are list of (score, info) tuples where info is either:
    - Altiverb dict: {venue, mic_position, category, rt60, ...}
    - Generic dict: {index, name}
    top_n=0 means show all.
    """
    display = results if top_n <= 0 else results[:top_n]
    if not display:
        return ""

    # Detect mode by checking for "venue" key
    is_altiverb = "venue" in display[0][1]

    rank_w = len(str(len(display)))
    score_w = 6

    if is_altiverb:
        venue_w = max((len(r[1]["venue"]) for r in display), default=5)
        venue_w = max(venue_w, 5)
        loc_w = max((len(r[1]["location"]) for r in display), default=8)
        loc_w = max(loc_w, 8)
        mic_w = max((len(r[1]["mic_position"]) for r in display), default=3)
        mic_w = max(mic_w, 3)
        cat_w = max((len(r[1]["category"]) for r in display), default=8)
        cat_w = max(cat_w, 8)
        rt60_w = 5

        header = (
            f"{'#':>{rank_w}}  "
            f"{'Score':>{score_w}}  "
            f"{'Venue':<{venue_w}}  "
            f"{'Location':<{loc_w}}  "
            f"{'Mic':<{mic_w}}  "
            f"{'Category':<{cat_w}}  "
            f"{'RT60':>{rt60_w}}"
        )
        separator = "-" * len(header)

        lines = [separator, header, separator]
        for rank, (score, info) in enumerate(display, 1):
            line = (
                f"{rank:>{rank_w}}  "
                f"{score:>{score_w}.4f}  "
                f"{info['venue']:<{venue_w}}  "
                f"{info['location']:<{loc_w}}  "
                f"{info['mic_position']:<{mic_w}}  "
                f"{info['category']:<{cat_w}}  "
                f"{info['rt60']:>{rt60_w}.2f}"
            )
            lines.append(line)
        lines.append(separator)
    else:
        idx_w = max((len(str(r[1]["index"])) for r in display), default=3)
        idx_w = max(idx_w, 3)
        name_w = max((len(r[1]["name"]) for r in display), default=6)
        name_w = max(name_w, 6)

        header = (
            f"{'#':>{rank_w}}  "
            f"{'Score':>{score_w}}  "
            f"{'Idx':>{idx_w}}  "
            f"{'Preset':<{name_w}}"
        )
        separator = "-" * len(header)

        lines = [separator, header, separator]
        for rank, (score, info) in enumerate(display, 1):
            line = (
                f"{rank:>{rank_w}}  "
                f"{score:>{score_w}.4f}  "
                f"{info['index']:>{idx_w}}  "
                f"{info['name']:<{name_w}}"
            )
            lines.append(line)
        lines.append(separator)

    return "\n".join(lines)


def print_category_summary(category_map, candidates_by_category):
    """Print a summary of available categories and IR counts."""
    print("\nAvailable categories:")
    print(f"  {'Category':<30} {'CategoryID':<50} {'Count':>5}")
    print(f"  {'-'*30} {'-'*50} {'-'*5}")
    for display, cat_id in sorted(category_map.items()):
        count = candidates_by_category.get(cat_id, 0)
        marker = " *" if count > 0 else ""
        print(f"  {display:<30} {cat_id:<50} {count:>5}{marker}")


# ---------------------------------------------------------------------------
# Scoring loop
# ---------------------------------------------------------------------------

def score_candidates_generic(project, track, fx_index, jsfx, presets):
    """Score presets using generic REAPER preset API.

    Returns sorted list of (score, preset_info) tuples.
    """
    results = []
    total = len(presets)

    print(f"\n--- Scoring {total} presets ---")

    try:
        for i, preset in enumerate(presets):
            progress = f"[{i + 1}/{total}]"

            set_preset_by_index(track, fx_index, preset["index"])
            play_time_selection_and_wait(project)

            score = read_jsfx_correlation(jsfx)
            frames = read_jsfx_frame_count(jsfx)

            results.append((score, preset))
            print(f"  {progress} {score:.4f}  {preset['name']}  ({frames} frames)")

    except KeyboardInterrupt:
        print(f"\nInterrupted after {len(results)} presets.")

    return results


def score_candidates_altiverb(project, track, fx, fx_index, jsfx,
                               candidates, template, presets_dir):
    """Score candidates using Altiverb DB mode (temp preset writing).

    Returns list of (score, ir_info) tuples.
    """
    results = []
    total = len(candidates)

    print(f"\n--- Scoring {total} IRs ---")

    try:
        for i, ir_info in enumerate(candidates):
            progress = f"[{i + 1}/{total}]"
            venue_mic = f"{ir_info['venue']} / {ir_info['mic_position']}"

            load_ir_into_altiverb(
                fx, fx_index, track,
                template, ir_info["irid"], presets_dir,
            )

            play_time_selection_and_wait(project)

            score = read_jsfx_correlation(jsfx)
            frames = read_jsfx_frame_count(jsfx)

            results.append((score, ir_info))
            print(f"  {progress} {score:.4f}  {venue_mic}  ({frames} frames)")

    except KeyboardInterrupt:
        print(f"\nInterrupted after {len(results)} IRs.")

    finally:
        cleanup_temp_preset(presets_dir)

    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Find the reverb preset that best matches a target reverb."
    )
    parser.add_argument(
        "--track", default="AB hall",
        help="REAPER track name containing the reverb plugin (default: 'AB hall')"
    )
    parser.add_argument(
        "--fx", default=None,
        help="FX name fragment to target (e.g. 'altiverb', 'seventh heaven'). "
             "If omitted, uses the first FX on the track."
    )
    parser.add_argument(
        "--preset-filter", default=None,
        help="Only scan presets whose name contains this substring"
    )
    parser.add_argument(
        "--preset-range", default=None,
        help="Only scan preset indices in this range (e.g. 0,50)"
    )
    parser.add_argument(
        "--top", type=int, default=0,
        help="Number of top results to display (default: all)"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="List presets/candidates without playing or scoring"
    )

    # Altiverb DB mode
    altiverb_group = parser.add_argument_group("Altiverb DB mode")
    altiverb_group.add_argument(
        "--altiverb-db", action="store_true",
        help="Use Altiverb's IR database for candidate selection"
    )
    altiverb_group.add_argument(
        "--categories", default=",".join(DEFAULT_CATEGORIES),
        help="Comma-separated category names (default: concert_hall,religious,studio,opera_theatre)"
    )
    altiverb_group.add_argument(
        "--rt60", default=None,
        help="RT60 range filter as min,max in seconds (e.g. 1.0,5.0)"
    )

    return parser.parse_args()


def parse_rt60_range(rt60_str):
    """Parse 'min,max' string into (float, float) tuple."""
    if rt60_str is None:
        return None
    parts = rt60_str.split(",")
    if len(parts) != 2:
        print("Error: --rt60 must be min,max (e.g. 1.0,5.0)", file=sys.stderr)
        sys.exit(1)
    try:
        return (float(parts[0]), float(parts[1]))
    except ValueError:
        print("Error: --rt60 values must be numbers", file=sys.stderr)
        sys.exit(1)


def parse_preset_range(range_str):
    """Parse 'start,end' string into (int, int) tuple."""
    if range_str is None:
        return None
    parts = range_str.split(",")
    if len(parts) != 2:
        print("Error: --preset-range must be start,end (e.g. 0,50)", file=sys.stderr)
        sys.exit(1)
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError:
        print("Error: --preset-range values must be integers", file=sys.stderr)
        sys.exit(1)


def setup_reaper(args, dry_run=False):
    """Connect to REAPER and find track, FX, and JSFX.

    In dry_run mode, skips time selection and JSFX checks.
    Returns (project, track, fx, fx_index, jsfx).
    jsfx may be None in dry_run mode.
    """
    import reapy

    project = reapy.Project()
    print(f"REAPER project: {project.name}")

    if not dry_run:
        ts = project.time_selection
        if ts.start >= ts.end:
            print("Error: no time selection set in REAPER", file=sys.stderr)
            sys.exit(1)
        print(f"Time selection: {ts.start:.2f}s - {ts.end:.2f}s ({ts.end - ts.start:.2f}s)")

    track = find_track_by_name(project, args.track)
    if track is None:
        print(f"Error: track '{args.track}' not found", file=sys.stderr)
        sys.exit(1)
    print(f"Track: {track.name}")

    fx_name = args.fx
    if fx_name:
        fx, fx_index = find_fx_by_name(track, fx_name)
        if fx is None:
            print(f"Error: FX matching '{fx_name}' not found on track '{args.track}'",
                  file=sys.stderr)
            sys.exit(1)
    else:
        if not track.fxs:
            print(f"Error: no FX on track '{args.track}'", file=sys.stderr)
            sys.exit(1)
        fx = track.fxs[0]
        fx_index = 0
    print(f"FX: {fx.name} (index {fx_index})")

    jsfx = None
    if not dry_run:
        master = project.master_track
        jsfx, jsfx_index = find_fx_by_name(master, JSFX_NAME)
        if jsfx is None:
            print(
                f"Error: JSFX '{JSFX_NAME}' not found on master bus.\n"
                f"Install it to ~/Library/Application Support/REAPER/Effects/ "
                f"and add it to the master bus.",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"JSFX: {jsfx.name} (index {jsfx_index})")

    return project, track, fx, fx_index, jsfx


def run_generic_mode(args):
    """Run in generic preset enumeration mode."""
    project, track, fx, fx_index, jsfx = setup_reaper(args, dry_run=args.dry_run)

    preset_range = parse_preset_range(args.preset_range)

    print("Enumerating presets...")
    all_presets = enumerate_presets(track, fx_index)
    print(f"Total presets: {len(all_presets)}")

    presets = filter_presets(all_presets, args.preset_filter, preset_range)
    print(f"After filtering: {len(presets)}")

    if args.dry_run:
        print(f"\n{'Idx':>5}  {'Preset'}")
        print(f"{'-'*5}  {'-'*40}")
        for p in presets:
            print(f"{p['index']:>5}  {p['name']}")
        print(f"\n{len(presets)} presets total")
        return

    if not presets:
        print("No presets match the given filters.", file=sys.stderr)
        sys.exit(1)

    duration = project.time_selection.end - project.time_selection.start
    per_preset_sec = duration + IR_LOAD_SETTLE_SEC + 2 * POST_PLAY_SETTLE_SEC
    est_min = len(presets) * per_preset_sec / 60
    print(f"Estimated time: ~{est_min:.0f} min")

    results = score_candidates_generic(project, track, fx_index, jsfx, presets)

    if not results:
        print("No results collected.")
        return

    results.sort(key=lambda r: r[0], reverse=True)
    show_n = len(results) if args.top <= 0 else min(args.top, len(results))
    print(f"\n--- {show_n} matches (best first) ---")
    print(format_results_table(results, args.top))


def run_altiverb_db_mode(args):
    """Run in Altiverb DB mode with category/RT60 filtering."""
    rt60_range = parse_rt60_range(args.rt60)
    requested_categories = [c.strip() for c in args.categories.split(",")]

    if not os.path.exists(ALTIVERB_DB_PATH):
        print(f"Error: Altiverb DB not found at {ALTIVERB_DB_PATH}", file=sys.stderr)
        sys.exit(1)

    category_map = load_category_map(ALTIVERB_DB_PATH)
    resolved = resolve_category_names(requested_categories, category_map)
    if not resolved:
        print("Error: no valid categories resolved", file=sys.stderr)
        sys.exit(1)

    category_ids = [cat_id for _, cat_id in resolved]
    candidates = query_candidate_irs(ALTIVERB_DB_PATH, category_ids, rt60_range)

    if args.dry_run:
        conn = sqlite3.connect(ALTIVERB_DB_PATH)
        try:
            rows = conn.execute(
                "SELECT categoryID, COUNT(*) FROM irs "
                "WHERE inconfig='stereo' AND outconfig='stereo' "
                "GROUP BY categoryID"
            ).fetchall()
        finally:
            conn.close()
        counts = dict(rows)

        print_category_summary(category_map, counts)
        print(f"\nSelected categories: {', '.join(d for d, _ in resolved)}")
        print(f"Candidate IRs: {len(candidates)}")

        if candidates:
            print(f"\n{'Venue':<30} {'Mic':<15} {'Category':<20} {'RT60':>5}")
            print(f"{'-'*30} {'-'*15} {'-'*20} {'-'*5}")
            for ir in candidates:
                print(
                    f"{ir['venue']:<30} "
                    f"{ir['mic_position']:<15} "
                    f"{ir['category']:<20} "
                    f"{ir['rt60']:>5.2f}"
                )

        est_min = len(candidates) * 5 / 60
        print(f"\nEstimated scan time: ~{est_min:.0f} min")
        return

    if not candidates:
        print("No candidate IRs match the given filters.", file=sys.stderr)
        sys.exit(1)

    project, track, fx, fx_index, jsfx = setup_reaper(args)

    template, template_path = load_aupreset_template(ALTIVERB_PRESETS_DIR)
    if template is None:
        print(
            f"Error: no .aupreset template found in {ALTIVERB_PRESETS_DIR}",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"Preset template: {os.path.basename(template_path)}")

    print(f"Candidates: {len(candidates)} IRs across {len(resolved)} categories")
    est_min = len(candidates) * 5 / 60
    print(f"Estimated time: ~{est_min:.0f} min")

    results = score_candidates_altiverb(
        project, track, fx, fx_index, jsfx,
        candidates, template, ALTIVERB_PRESETS_DIR,
    )

    if not results:
        print("No results collected.")
        return

    results.sort(key=lambda r: r[0], reverse=True)
    show_n = len(results) if args.top <= 0 else min(args.top, len(results))
    print(f"\n--- {show_n} matches (best first) ---")
    print(format_results_table(results, args.top))


def main():
    args = parse_args()

    if args.altiverb_db:
        run_altiverb_db_mode(args)
    else:
        run_generic_mode(args)


if __name__ == "__main__":
    main()
