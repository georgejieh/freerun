# Performance budgets

The paths a user waits on, the time or space each may take, and what was last measured. A change that claims to be faster moves a row here. Budgets are for the reference machine named with each measurement; a row with no measurement is a target.

| Path | Budget | Measured | Benchmark |
| --- | --- | --- | --- |
| Read, 10 s of the hot tier at 10 fps, 768 px, with audio: from tool call to the result handed to Hermes | 40 ms | not yet | |
| Read, 10 s of the cold tier, same request | 400 ms | not yet | |
| Read, 10 s of a 1080p video file, same request | 600 ms | median 340 ms for MPEG-4 at 30 fps, 295 ms for MJPEG AVI at 60 fps, over 24 runs; 50 frames delivered, the per-read cap (Windows 10, Core i7-6700K, with other processes using 19 to 40% of the CPU, so the times carry noise) | `scripts/bench_read.py` |
| Plugin to daemon round trip for a control message | 1 ms | not yet | |
| Capture of a 1440p monitor at 30 fps into the hot tier at 1280 px | 10% of one CPU core | not yet | |
| Change score for one frame | 0.2 ms | not yet | |
| Hot tier memory at 60 s, 30 fps, 1280 px, with stereo audio | 220 MB | not yet | |
| Daemon start to first frame | 300 ms | not yet | |
| Overlay item drawn after the tool call | 16 ms (one frame at 60 Hz) | not yet | |

An MPEG-TS or MPEG-PS frame read also lists, with ffprobe, the packets in the 10 s before the range, and in the 60 s before it when the first 10 s hold no keyframe, to find the keyframe that precedes the range. The listing runs while the frames decode, and the read starts again only when that keyframe is earlier than its first seek, or from the file's start when no keyframe is found or the listing fails. In every container, a frame read also starts again, with its seek further before the range, when the first frame it decodes lies after the range's start. The audio of a read decodes alongside its frames, from a seek 3 s before the range; it decodes from the file's start instead when that seek would lie within 50 ms of the file's start or before the video's first frame. When the probe gives the audio the file's start time, ffprobe lists the audio stream's first packet; when it also gives the video the file's start time and the audio seeks, it lists the video stream's first packet. Those listings run while the frames decode. The probe, the ffmpeg version check and every process of one read share one 30 s deadline that starts at the tool call.

A frame read seeks to the range's start, or 3 s before it in MPEG-TS and MPEG-PS. With ffmpeg 9.0.1 and H.264 with B-frames, a range that starts when a keyframe is shown decodes from that keyframe in MP4, MOV and FLV files. In Matroska and AVI files with B-frames, ffmpeg asks for a seek about 130 ms earlier, and the read decodes from the keyframe before; ASF seeks can land a keyframe or more early. In MP4 files without an edit list, MP4 files with open GOPs and NUT files, a seek shortly before a keyframe is shown can land on that keyframe, and the read starts again from at least 1 s before the range.

The measurements of the 1080p row come from the request of `scripts/bench_read.py`, run 24 times in separate processes alternating with commit d243a2e, which took 347 and 298 ms (medians) on the same files. A read that seeks again takes longer: a 0.5 s read at 30 fps of the 160x90 `fragmented.mp4` test fixture, timed through `read_video_file` in the same way, took 139 ms (median) and returned 15 frames, against 79 ms and 13 frames at d243a2e.

## Size of a read

`scripts/bench_read.py` also prints what a read adds to a request. Bytes are the length of each image's data URL, which is how Hermes counts images against its per-request budget, plus the base64 clip, which Hermes does not count there. Image tokens are estimated two ways. The first is OpenAI's patch formula for GPT-5.2 and later models, which counts the 32 px patches that cover an image and multiplies by 1.2 (the "Images and vision" guide); it assumes the model does not shrink the image first, and billing can differ by a token. The second is the flat 1,500 tokens per image that Hermes assumes before it learns a model's price (`DEFAULT_IMAGE_TOKEN_COST` in Hermes's `agent/image_token_cost.py`).

| Read of the 1080p file, Codex route | Frames | Bytes | Image tokens, OpenAI patches | Image tokens, Hermes flat |
| --- | --- | --- | --- | --- |
| Default read: only `source`, so the last 10 s at 2 fps, 768 px, with audio | 20 | 0.96 MB | 8,080 | 30,000 |
| 10 s at 10 fps, 768 px, with audio; the frame cap lowers it to 5 fps | 50 | 1.78 MB | 20,200 | 75,000 |

One read may return at most 50 frames and 12,000,000 bytes. Hermes starts dropping older images from a request above 100 images or 24,000,000 bytes of image data URLs, when every image is at most 2000 px on a side. Two full reads therefore stay within those limits, as long as other images in the request, such as the user's uploads, leave room for them.
