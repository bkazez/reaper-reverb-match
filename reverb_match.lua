-- Reverb Match -- find the reverb preset that best matches a target reverb.
--
-- Given a recording with natural/existing reverb, this script cycles through
-- every preset of a reverb plugin (Altiverb, Seventh Heaven, etc.) and scores
-- how closely each one matches the original reverb character. Results are
-- printed to the console sorted best-first.
--
-- How it works:
--   The reverb_match_correlation JSFX compares two channels via Bark-band
--   spectral analysis. For each preset, it plays the time selection, measures
--   the log spectral distance between the original reverb (ch1) and the
--   candidate plugin output (ch2), and reports a 0-1 score (1 = perfect match).
--
-- Project setup:
--   1. Route your source audio to two paths:
--      - Ch1 (L): the recording with natural reverb (the target to match)
--      - Ch2 (R): the reverb plugin output (dry signal through the candidate)
--   2. Put reverb_match_correlation.jsfx on the master bus
--   3. Put your reverb plugin (Altiverb, Seventh Heaven, etc.) on a bus track
--   4. Set a time selection covering a passage with clear transients + sustain
--
-- Running:
--   1. Select the reverb bus track
--   2. Actions > Run: reverb_match.lua
--   3. If multiple FX on the track, pick which one to scan
--   4. Optionally filter presets by name (e.g. "Hall" to only scan hall presets)
--   5. Results print to the console, sorted best match first
--
-- Tips:
--   - Pick a passage with a clear attack followed by audible reverb tail
--   - Ctrl+C / close the console to abort mid-scan
--   - Use the preset filter to narrow the search (e.g. "Plate", "Room")

-- ---------------------------------------------------------------------------
-- Constants
-- ---------------------------------------------------------------------------

local JSFX_NAME = "reverb_match_correlation"
local SLIDER_CORRELATION = 0   -- slider1 = avg score
local SLIDER_FRAME_COUNT = 1   -- slider2 = frame count
local IR_LOAD_SETTLE_SEC = 1.5
local POST_PLAY_SETTLE_SEC = 0.3

-- ---------------------------------------------------------------------------
-- Utility
-- ---------------------------------------------------------------------------

local function msg(s)
  reaper.ShowConsoleMsg(s .. "\n")
end

local function find_track_by_name(name)
  local name_lower = name:lower()
  for i = 0, reaper.CountTracks(0) - 1 do
    local track = reaper.GetTrack(0, i)
    local _, track_name = reaper.GetTrackName(track)
    if track_name:lower() == name_lower then
      return track
    end
  end
  return nil
end

local function find_fx_by_name(track, name_fragment)
  local fragment_lower = name_fragment:lower()
  local count = reaper.TrackFX_GetCount(track)
  for i = 0, count - 1 do
    local _, fx_name = reaper.TrackFX_GetFXName(track, i)
    if fx_name:lower():find(fragment_lower, 1, true) then
      return i, fx_name
    end
  end
  return nil, nil
end

local function find_master_fx_by_name(name_fragment)
  local master = reaper.GetMasterTrack(0)
  local fragment_lower = name_fragment:lower()
  local count = reaper.TrackFX_GetCount(master)
  for i = 0, count - 1 do
    local _, fx_name = reaper.TrackFX_GetFXName(master, i)
    if fx_name:lower():find(fragment_lower, 1, true) then
      return master, i, fx_name
    end
  end
  return nil, nil, nil
end

-- ---------------------------------------------------------------------------
-- Preset enumeration
-- ---------------------------------------------------------------------------

local function enumerate_presets(track, fx_index)
  local _, total = reaper.TrackFX_GetPresetIndex(track, fx_index)
  local presets = {}
  for i = 0, total - 1 do
    reaper.TrackFX_SetPresetByIndex(track, fx_index, i)
    local _, name = reaper.TrackFX_GetPreset(track, fx_index, "")
    if name == "" then name = "Preset " .. i end
    presets[#presets + 1] = { index = i, name = name }
  end
  return presets
end

local function filter_presets(presets, name_filter)
  if not name_filter or name_filter == "" then
    return presets
  end
  local filter_lower = name_filter:lower()
  local result = {}
  for _, p in ipairs(presets) do
    if p.name:lower():find(filter_lower, 1, true) then
      result[#result + 1] = p
    end
  end
  return result
end

-- ---------------------------------------------------------------------------
-- Scoring (deferred coroutine)
-- ---------------------------------------------------------------------------

local scan_state = nil

local function format_results(results)
  if #results == 0 then return "No results." end

  -- Sort descending by score
  table.sort(results, function(a, b) return a.score > b.score end)

  -- Column widths
  local rank_w = #tostring(#results)
  local max_name = 6
  for _, r in ipairs(results) do
    if #r.name > max_name then max_name = #r.name end
  end

  local lines = {}
  local sep = string.rep("-", rank_w + 2 + 6 + 2 + 5 + 2 + max_name)
  lines[#lines + 1] = sep
  lines[#lines + 1] = string.format(
    "%" .. rank_w .. "s  %6s  %5s  %-" .. max_name .. "s",
    "#", "Score", "Idx", "Preset"
  )
  lines[#lines + 1] = sep

  for rank, r in ipairs(results) do
    lines[#lines + 1] = string.format(
      "%" .. rank_w .. "d  %6.4f  %5d  %-" .. max_name .. "s",
      rank, r.score, r.index, r.name
    )
  end
  lines[#lines + 1] = sep
  lines[#lines + 1] = string.format("%d presets scored", #results)

  return table.concat(lines, "\n")
end

local function start_scan(track, fx_index, jsfx_track, jsfx_index, presets)
  local ts_start, ts_end = reaper.GetSet_LoopTimeRange(false, false, 0, 0, false)
  if ts_start >= ts_end then
    msg("Error: no time selection set. Select a region with transients + sustain.")
    return
  end

  local duration = ts_end - ts_start

  scan_state = {
    track = track,
    fx_index = fx_index,
    jsfx_track = jsfx_track,
    jsfx_index = jsfx_index,
    presets = presets,
    current = 1,
    results = {},
    phase = "load",        -- load -> play -> wait -> read -> next
    wait_until = 0,
    duration = duration,
    ts_start = ts_start,
  }

  msg(string.format("Scoring %d presets (%.1fs each, ~%.0f min total)...\n",
    #presets, duration + IR_LOAD_SETTLE_SEC + 2 * POST_PLAY_SETTLE_SEC,
    #presets * (duration + IR_LOAD_SETTLE_SEC + 2 * POST_PLAY_SETTLE_SEC) / 60))
end

local function scan_tick()
  if not scan_state then return end

  local s = scan_state
  local now = reaper.time_precise()

  if s.current > #s.presets then
    -- Done
    msg("\n" .. format_results(s.results))
    scan_state = nil
    return
  end

  local preset = s.presets[s.current]

  if s.phase == "load" then
    -- Load preset
    reaper.TrackFX_SetPresetByIndex(s.track, s.fx_index, preset.index)
    s.wait_until = now + IR_LOAD_SETTLE_SEC
    s.phase = "settle_load"

  elseif s.phase == "settle_load" then
    if now < s.wait_until then
      reaper.defer(scan_tick)
      return
    end
    -- Start playback from time selection start
    reaper.SetEditCurPos(s.ts_start, false, false)
    reaper.OnPlayButton()
    s.wait_until = now + s.duration + POST_PLAY_SETTLE_SEC
    s.phase = "playing"

  elseif s.phase == "playing" then
    if now < s.wait_until then
      reaper.defer(scan_tick)
      return
    end
    -- Stop playback
    reaper.OnStopButton()
    s.wait_until = now + POST_PLAY_SETTLE_SEC
    s.phase = "settle_stop"

  elseif s.phase == "settle_stop" then
    if now < s.wait_until then
      reaper.defer(scan_tick)
      return
    end
    -- Read score
    local score = reaper.TrackFX_GetParam(s.jsfx_track, s.jsfx_index, SLIDER_CORRELATION)
    local frames = reaper.TrackFX_GetParam(s.jsfx_track, s.jsfx_index, SLIDER_FRAME_COUNT)

    s.results[#s.results + 1] = {
      score = score,
      index = preset.index,
      name = preset.name,
      frames = math.floor(frames),
    }

    msg(string.format("  [%d/%d] %.4f  %s  (%d frames)",
      s.current, #s.presets, score, preset.name, math.floor(frames)))

    s.current = s.current + 1
    s.phase = "load"
  end

  reaper.defer(scan_tick)
end

-- ---------------------------------------------------------------------------
-- Main
-- ---------------------------------------------------------------------------

local function main()
  -- Use the selected track
  local track = reaper.GetSelectedTrack(0, 0)
  if not track then
    msg("Error: no track selected. Select the reverb bus track and run again.")
    return
  end
  local _, track_name = reaper.GetTrackName(track)

  -- List FX on selected track
  local fx_count = reaper.TrackFX_GetCount(track)
  if fx_count == 0 then
    msg("Error: no FX on selected track '" .. track_name .. "'")
    return
  end

  -- If only one FX, use it directly. If multiple, prompt to pick one.
  local fx_index, fx_full_name, preset_filter

  if fx_count == 1 then
    fx_index = 0
    _, fx_full_name = reaper.TrackFX_GetFXName(track, 0)

    local retval, input = reaper.GetUserInputs(
      "Reverb Match", 1,
      "Only presets containing (blank=all):,extrawidth=300",
      ""
    )
    if not retval then return end
    preset_filter = input
  else
    local fx_names_short = {}
    for i = 0, fx_count - 1 do
      local _, name = reaper.TrackFX_GetFXName(track, i)
      fx_names_short[#fx_names_short + 1] = name:match("^.-:%s*(.-)%s*%(") or name
    end

    local retval, inputs = reaper.GetUserInputs(
      "Reverb Match", 2,
      "FX to scan (" .. table.concat(fx_names_short, ", ") .. "):,"
      .. "Only presets containing (blank=all):,"
      .. "extrawidth=400",
      fx_names_short[1] .. ","
    )
    if not retval then return end

    local fx_name
    fx_name, preset_filter = inputs:match("^(.-),(.*)$")
    if not fx_name or fx_name == "" then
      msg("Error: no FX name provided")
      return
    end

    fx_index, fx_full_name = find_fx_by_name(track, fx_name)
    if not fx_index then
      msg("Error: no FX matching '" .. fx_name .. "' on track '" .. track_name .. "'")
      return
    end
  end

  msg("Track: " .. track_name)
  msg("FX: " .. fx_full_name .. " (index " .. fx_index .. ")")

  -- Find JSFX on master
  local jsfx_track, jsfx_index, jsfx_name = find_master_fx_by_name(JSFX_NAME)
  if not jsfx_track then
    msg("Error: JSFX '" .. JSFX_NAME .. "' not found on master bus.")
    return
  end
  msg("JSFX: " .. jsfx_name .. " (index " .. jsfx_index .. ")")

  -- Enumerate presets
  msg("Enumerating presets...")
  local all_presets = enumerate_presets(track, fx_index)
  msg("Total presets: " .. #all_presets)

  local presets = filter_presets(all_presets, preset_filter)
  if preset_filter and preset_filter ~= "" then
    msg("After filter '" .. preset_filter .. "': " .. #presets)
  end

  if #presets == 0 then
    msg("No presets match the filter.")
    return
  end

  -- Confirm
  local _, track_display = reaper.GetTrackName(track)
  local confirm = reaper.ShowMessageBox(
    "Scan " .. #presets .. " presets?\n\n" ..
    "Track: " .. track_display .. "\n" ..
    "FX: " .. fx_full_name .. "\n" ..
    ((preset_filter and preset_filter ~= "") and ("Filter: " .. preset_filter .. "\n") or ""),
    "Reverb Match", 1  -- OK/Cancel
  )
  if confirm ~= 1 then return end

  -- Start scanning
  start_scan(track, fx_index, jsfx_track, jsfx_index, presets)
  reaper.defer(scan_tick)
end

main()
