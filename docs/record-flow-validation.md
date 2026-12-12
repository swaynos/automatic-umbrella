# Record Flow validation

**Date:** 2026-12-11  
**Status:** Automated checks and live meter/synchronization checks pass; live
Pause/Resume behavior remains unverified.

## Automated checks

| Check | Result | Evidence |
| --- | --- | --- |
| Existing Python tests | PASS | `.venv/bin/python -B -m unittest discover -s tests -v` — 59 tests passed. |
| Native macOS panel build | PASS | `scripts/build-record-flow.sh` built and signed `.build/RecordFlow.app`. |
| Local prerequisites | PASS | `src/record_flow.py doctor` reports macOS, Chrome, FFmpeg, FFprobe, ignored recording output, and native app ready. |
| Python error/import lint | PASS | Pylint on `src/record_flow.py`, `src/recording`, and `tests/test_record_flow.py` — 10.00/10. |
| Patch formatting | PASS | `git diff --check`. |

The automated browser fixture verified two distinct recording directories on
one browser session; ordered dialog, checkbox, select, and navigation actions;
pause exclusion for page actions and edited text; URL query/fragment removal;
absence of supplied test credentials and typed text from structured output;
H.264 viewport video decode; and artifact hashes and permissions. Separate
failure tests cover authentication loss, browser closure, controller loss, and
partial-file recovery.

The controlled synchronization-boundary test accepts an 80 ms segment-start
offset and rejects 101 ms. It checks the acceptance logic with controlled
timestamps; it is **not** a live microphone synchronization result.

## Live microphone acceptance — pending

The dedicated authenticated browser and native control panel were opened with
the flow name **Microphone synchronization test**. The user tried the panel
once. Browser video and a local raw microphone segment were written, but the
recording was left **incomplete** because audio assembly resolved the segment
filename from the wrong directory. The raw files remain in the ignored local
recordings directory; they were not deleted or overwritten. The user also
reported that the microphone level was not visible in the panel.

A second live attempt saved H.264 video and PCM WAV audio, but the measured
segment-start offset was **318.4 ms**, so validation correctly rejected it.
The user reported that the percentage readout appeared but the graphical bar
did not illuminate; phrase audibility was not confirmed.

The audio-path failure and timestamp handling were fixed. The panel now uses
an explicitly green custom meter. The second attempt's negative offset showed
that audio had started about 318 ms before the first video frame; startup now
waits for that first frame before opening the microphone, including after
Resume. This reverses the earlier ordering and should bring the measured
offset within target, but still requires a live check. The second attempt is
not accepted as a completed synchronization test.

A third user-controlled run, **Microphone synchronization alignment test**,
was saved with H.264 video and PCM WAV audio. Validation rejected its
**2,123.4 ms** offset: microphone audio started after the first video frame.

A fourth run, **Microphone sensitivity and sync check**, passed validation:
3.2 seconds of H.264 video, microphone audio, 2 actions, 1 structure snapshot,
no capture gaps, and **81.46 ms** segment-start offset (within the 100 ms
target). The user reported that the dB-scale meter was more responsive but
too sensitive. Audio contents were not inspected.

The current native build moves the meter's lower threshold from -65 to
-58 dBFS, reducing room-noise response while keeping conversational speech
visible; recorded audio is unchanged. The user approved this middle setting.

A fifth run, **Microphone meter midpoint check**, passed validation: 3.47
seconds of H.264 video, microphone audio, 3 actions, 2 structure snapshots, and
a **78.91 ms** segment-start offset (within the 100 ms target). It reports one
`frame-dom-not-inspected` capture gap. The final run contains no pause interval,
so live Pause/Resume behavior was not verified. Audio contents were not
inspected, and audibility was not independently confirmed.

The browser-capture, microphone-file, privacy, and synchronization checks pass.
Do not mark full live acceptance complete until Pause/Resume and microphone
release behavior have been observed.
