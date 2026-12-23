# AGENTS.md

Read `OPTIMIZATIONS.md` only when changing playback, caching or sync. It is a history log; where it disagrees with the code, the code wins.

## Working rules
- Measure before fixing stutter. Reproduce on a real phone, in both Chrome and Gecko (Iceraven).
- Check the source file with `ffprobe` before changing player code.
- After 2 failed fixes, stop and report the evidence and what was tried.
- Run `pytest` after changes. Never weaken a test to make it pass.

## Playback (Gecko/Android)
- Keep one active video decoder. Never `play()` hidden or preload videos.
- Don't parse the next clip during playback; only fetch its bytes.
- Start video first; add the audio SourceBuffer after the `playing` event.
- Reveal media only after a painted frame.
- No CSS blur/brightness filters over video.
- Don't treat height > 1920 alone as heavy decode (1080x1938 is normal).
- Pause playback in hidden tabs.
- Trust `getVideoPlaybackQuality().droppedVideoFrames`, not rVFC frame gaps.

## Cache and server
- Media cache is bounded, keyed by URL hash, written to a temp file then renamed.
- No database transaction stays open across a network call.
- Retry transient failures only.

## Reddit sync
- For user and multireddit listings use `/new.json`, not `?sort=new`.
