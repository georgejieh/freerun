# Performance budgets

The paths a user waits on, the time or space each may take, and what was last measured. A change that claims to be faster moves a row here. Budgets are for the reference machine named with each measurement; a row with no measurement is a target.

| Path | Budget | Measured | Benchmark |
| --- | --- | --- | --- |
| Read, 10 s of the hot tier at 10 fps, 768 px, with audio: from tool call to the result handed to Hermes | 40 ms | not yet | |
| Read, 10 s of the cold tier, same request | 400 ms | not yet | |
| Read, 10 s of a 1080p video file, same request | 600 ms | median 335 ms for MPEG-4 at 30 fps, 399 ms for MJPEG AVI at 60 fps, over 10 runs; 50 frames delivered, the per-read cap (Windows 10, Core i7-6700K, with other processes using about 25% of the CPU, so the times carry noise) | `scripts/bench_read.py` |
| Plugin to daemon round trip for a control message | 1 ms | not yet | |
| Capture of a 1440p monitor at 30 fps into the hot tier at 1280 px | 10% of one CPU core | not yet | |
| Change score for one frame | 0.2 ms | not yet | |
| Hot tier memory at 60 s, 30 fps, 1280 px, with stereo audio | 220 MB | not yet | |
| Daemon start to first frame | 300 ms | not yet | |
| Overlay item drawn after the tool call | 16 ms (one frame at 60 Hz) | not yet | |

Two kinds of read also list the packets around the range with ffprobe. An AVI read that skips packets before decoding (intra-only video on ffmpeg 7.0 or later) checks whether the file left out skipped frames, and an MPEG-TS or MPEG-PS read finds the keyframe before the range. The listing runs while the frames decode, and the read starts again only when the listing changes how it must decode. The listing alone takes 35 to 75 ms. Over 12 timed reads each, it added no measurable time to a 10 s read of the 1080p MJPEG AVI at 5 fps without audio (median 343 ms, against 348 ms without it) and 5 to 14 ms to short reads of small AVI and MPEG-TS files.

## Size of a read

`scripts/bench_read.py` also prints what a read adds to a request. Bytes are the length of each image's data URL, which is how Hermes counts images against its per-request budget, plus the base64 clip, which Hermes does not count there. Image tokens are estimated two ways. The first is OpenAI's patch formula for GPT-5.2 and later models, which counts the 32 px patches that cover an image and multiplies by 1.2 (the "Images and vision" guide); it assumes the model does not shrink the image first, and billing can differ by a token. The second is the flat 1,500 tokens per image that Hermes assumes before it learns a model's price (`DEFAULT_IMAGE_TOKEN_COST` in Hermes's `agent/image_token_cost.py`).

| Read of the 1080p file, Codex route | Frames | Bytes | Image tokens, OpenAI patches | Image tokens, Hermes flat |
| --- | --- | --- | --- | --- |
| Default read: only `source`, so the last 10 s at 2 fps, 768 px, with audio | 20 | 0.96 MB | 8,080 | 30,000 |
| 10 s at 10 fps, 768 px, with audio; the frame cap lowers it to 5 fps | 50 | 1.78 MB | 20,200 | 75,000 |

One read may return at most 50 frames and 12,000,000 bytes. Hermes starts dropping older images from a request above 100 images or 24,000,000 bytes of image data URLs, when every image is at most 2000 px on a side. Two full reads therefore stay within those limits, as long as other images in the request, such as the user's uploads, leave room for them.
