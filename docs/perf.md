# Performance budgets

The paths a user waits on, the time or space each may take, and what was last measured. A change that claims to be faster moves a row here. Budgets are for the reference machine named with each measurement; a row with no measurement is a target.

| Path | Budget | Measured | Benchmark |
| --- | --- | --- | --- |
| Read, 10 s of the hot tier at 10 fps, 768 px, with audio: from tool call to the result handed to Hermes | 40 ms | not yet | |
| Read, 10 s of the cold tier, same request | 400 ms | not yet | |
| Read, 10 s of a 1080p video file, same request | 600 ms | median 373 ms for MPEG-4 at 30 fps and 308 ms for MJPEG AVI at 60 fps, over 24 runs; 302 ms for the AVI when the range starts between two frames, at 10.01 s; 50 frames delivered, the per-read cap (Windows 10, Core i7-6700K, so the times carry noise from other processes) | `scripts/bench_read.py` |
| Plugin to daemon round trip for a control message | 1 ms | not yet | |
| Capture of a 1440p monitor at 30 fps into the hot tier at 1280 px | 10% of one CPU core | not yet | |
| Change score for one frame | 0.2 ms | not yet | |
| Hot tier memory at 60 s, 30 fps, 1280 px, with stereo audio | 220 MB | not yet | |
| Daemon start to first frame | 300 ms | not yet | |
| Overlay item drawn after the tool call | 16 ms (one frame at 60 Hz) | not yet | |

An MPEG-TS or MPEG-PS frame read also asks ffprobe for the packets from a seek 10 s before the range, and from one 60 s before it when the first listing holds no keyframe, to find the keyframe that precedes the range. The listing runs while the frames decode, and the read starts again only when that keyframe is earlier than its first seek, or from the file's start when no keyframe is found or the listing fails. A frame read also starts again when the first frame it decodes lies after the range's start and a frame before it can lie in the range. Each new seek lies 1 s before the range, or twice as far before it as the last seek, and the read decodes from the file's start once a seek would reach it. Outside MPEG-TS and MPEG-PS a seek is taken to land on a keyframe decoded by its target and shown at most 16 frame intervals later, the most frames H.264 can reorder. The read therefore does not start again once its seek lies 16 frame intervals before the range, nor, outside AVI, when the first frame it decodes lies more than 16 frame intervals after its seek. This is a rule of thumb: in a file whose frame rate varies, a frame interval can be longer than the probed rate gives. The audio of a read decodes alongside its frames, from a seek 3 s before the range; it decodes from the file's start instead when that seek would lie within 50 ms of the file's start or before the video's first frame. When the probe gives the audio stream the file's start time, ffprobe lists that stream's first packet. When the audio seeks and the probe gives the video stream the file's start time, ffprobe lists the video stream's first packet. Those listings run while the frames decode. The probe, the ffmpeg version check and every process of one read share one 30 s deadline that starts at the tool call.

A frame read seeks, with `-noaccurate_seek` and `-copyts`, to the range's start, or 3 s before it in MPEG-TS and MPEG-PS. With ffmpeg 9.0.1, in the test files with H.264 B-frames, a range that starts when a keyframe is shown decodes from that keyframe in MP4 and MOV files. In Matroska, AVI and FLV files with B-frames, ffmpeg seeks 3/23 s (about 130 ms) earlier, as for every format whose demuxer does not seek by presentation time, so the read can decode from the keyframe before; ASF seeks can land a keyframe or more early. In MP4 files without an edit list, MP4 files with open GOPs and NUT files, a seek shortly before a keyframe is shown can land on that keyframe, and the read starts again from an earlier seek.

The measurements of the 1080p row come from the request of `scripts/bench_read.py`, run 24 times in separate processes alternating with commits d243a2e and a2ff356. Those took 368 and 375 ms (medians) for the MPEG-4 file, 304 and 319 ms for the AVI, and 307 and 598 ms for the AVI from 10.01 s, where a2ff356 decoded the range twice. A read that seeks again takes longer: a 0.5 s read at 30 fps of the 160x90 `fragmented.mp4` test fixture, timed in the same way, took 133 ms (median) and returned 15 frames, against 87 ms and 13 frames at d243a2e.

## Size of a read

`scripts/bench_read.py` also prints what a read adds to a request. Bytes are the length of each image's data URL, which is how Hermes counts images against its per-request budget, plus the base64 clip, which Hermes does not count there. Image tokens are estimated two ways. The first is OpenAI's patch formula for GPT-5.2 and later models, which counts the 32 px patches that cover an image and multiplies by 1.2 (the "Images and vision" guide); it assumes the model does not shrink the image first, and billing can differ by a token. The second is the flat 1,500 tokens per image that Hermes assumes before it learns a model's price (`DEFAULT_IMAGE_TOKEN_COST` in Hermes's `agent/image_token_cost.py`).

| Read of the 1080p file, Codex route | Frames | Bytes | Image tokens, OpenAI patches | Image tokens, Hermes flat |
| --- | --- | --- | --- | --- |
| Default read: only `source`, so the last 10 s at 2 fps, 768 px, with audio | 20 | 0.96 MB | 8,080 | 30,000 |
| 10 s at 10 fps, 768 px, with audio; the frame cap lowers it to 5 fps | 50 | 1.78 MB | 20,200 | 75,000 |

One read may return at most 50 frames and 12,000,000 bytes. Hermes starts dropping older images from a request above 100 images or 24,000,000 bytes of image data URLs, when every image is at most 2000 px on a side. Two full reads therefore stay within those limits, as long as other images in the request, such as the user's uploads, leave room for them.
