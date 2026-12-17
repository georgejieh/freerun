# Performance budgets

The paths a user waits on, the time or space each may take, and what was last measured. A change that claims to be faster moves a row here. Budgets are for the reference machine named with each measurement; a row with no measurement is a target.

| Path | Budget | Measured | Benchmark |
| --- | --- | --- | --- |
| Read, 10 s of the hot tier at 10 fps, 768 px, with audio: from tool call to the result handed to Hermes | 40 ms | not yet | |
| Read, 10 s of the cold tier, same request | 400 ms | not yet | |
| Read, 10 s of a 1080p video file, same request | 600 ms | median 406 ms for MPEG-4 at 30 fps, 549 ms for MJPEG at 60 fps; 60 frames delivered, the per-read cap (Windows 10, Core i7-6700K) | `scripts/bench_read.py` |
| Plugin to daemon round trip for a control message | 1 ms | not yet | |
| Capture of a 1440p monitor at 30 fps into the hot tier at 1280 px | 10% of one CPU core | not yet | |
| Change score for one frame | 0.2 ms | not yet | |
| Hot tier memory at 60 s, 30 fps, 1280 px, with stereo audio | 220 MB | not yet | |
| Daemon start to first frame | 300 ms | not yet | |
| Overlay item drawn after the tool call | 16 ms (one frame at 60 Hz) | not yet | |
