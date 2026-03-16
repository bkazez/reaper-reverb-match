# Reverb Match

Find the reverb preset that best matches a recording's natural reverb.

Works with any reverb plugin in REAPER -- Altiverb, Seventh Heaven, or anything
with presets. Cycles through every preset, plays a passage, and scores each one
using Bark-band spectral analysis.

## Setup

```
Source audio -----> Ch1 (L) ----\
    |                            +----> Master bus (reverb_match_correlation.jsfx)
    +---> Reverb bus (plugin) -> Ch2 (R) ---/
```

1. Route your source so ch1 carries the original recording (with its natural
   reverb) and ch2 carries the candidate reverb plugin output
2. Add `effects/reverb_match_correlation.jsfx` to the master bus
3. Put your reverb plugin on a bus track
4. Set a time selection over a passage with clear transients + reverb tail

## Running

```
1. Select the reverb bus track in REAPER
2. Actions > Run: reverb_match.lua
3. Pick which FX to scan (if multiple on the track)
4. Optionally type a filter (e.g. "Hall") to narrow the search
5. Results appear in the console, sorted best match first
```

Example output:
```
-----------------------------------
  #  Score    Idx  Preset
-----------------------------------
  1  0.8234     7  Large Hall
  2  0.7891    12  Concert Hall
  3  0.7654     3  Cathedral
  ...
-----------------------------------
218 presets scored
```

## Files

- `reverb_match.lua` -- main script, runs inside REAPER
- `effects/reverb_match_correlation.jsfx` -- spectral analysis plugin for master bus
- `reverb_match.py` -- Python version (requires reapy, Altiverb DB mode only)

## How the scoring works

The JSFX groups FFT bins into 24 Bark critical bands (perceptually weighted),
computes the log power ratio between ch1 and ch2 per band (canceling the source
spectrum), then measures how flat that ratio is. A flat ratio means the candidate
reverb has the same frequency coloration as the target. The score is
`1 - (log_spectral_distance / 15dB)`, averaged over all non-silent frames in the
time selection, and reset automatically on each play start.
