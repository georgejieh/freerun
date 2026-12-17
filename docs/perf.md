# Performance budgets

The paths a user waits on, the time or space each may take, and what was last measured. A change that claims to be faster moves a row here. Budgets are for the reference machine named with each measurement; a row with no measurement is a target.

| Path | Budget | Measured | Benchmark |
| --- | --- | --- | --- |
| Read, 10 s of the hot tier at 10 fps, 768 px, with audio: from tool call to the result handed to Hermes | 40 ms | not yet | |
| Read, 10 s of the cold tier, same request | 400 ms | not yet | |
| Read, 10 s of a 1080p video file, same request | 600 ms | median 343 ms for MPEG-4 at 30 fps, 293 ms for MJPEG AVI at 60 fps, over 24 runs; 50 frames delivered, the per-read cap (Windows 10, Core i7-6700K, with other processes using 15 to 25% of the CPU, so the times carry noise) | `scripts/bench_read.py` |
| Plugin to daemon round trip for a control message | 1 ms | not yet | |
| Capture of a 1440p monitor at 30 fps into the hot tier at 1280 px | 10% of one CPU core | not yet | |
| Change score for one frame | 0.2 ms | not yet | |
| Hot tier memory at 60 s, 30 fps, 1280 px, with stereo audio | 220 MB | not yet | |
| Daemon start to first frame | 300 ms | not yet | |
| Overlay item drawn after the tool call | 16 ms (one frame at 60 Hz) | not yet | |

An MPEG-TS or MPEG-PS frame read also lists, with ffprobe, the packets in the 10 s before the range, and in the 60 s before it when the first 10 s hold no keyframe, to find the keyframe that precedes the range. The listing runs while the frames decode, and the read starts again only when that keyframe is earlier than its first seek. A read with audio also asks ffprobe for the audio stream's first packet when the probe gives the audio the file's start time; that listing starts with the audio process and runs while the read's other processes do. Reads in other containers list no packets. All the processes of one read share one 30 s deadline. Over 24 timed reads, alternating in separate processes on the machine of the table above, with other processes using 15 to 25% of the CPU: a 10 s read of the 1080p MJPEG AVI at 5 fps without audio took 267 ms (median) without listing the range's packets, against 385 ms when it listed them to check for left-out frames; the request of the table took 293 against 401 ms on that file and 343 against 338 ms on the MPEG-4 file. Over 36 reads each, 0.5 s reads at 10 fps of small MPEG-TS and AVI files took 80 against 85 ms and 86 against 86 ms.

A frame read seeks to the range's start, so a range that starts on a keyframe decodes from that keyframe; a seek 1 ms earlier lands on the keyframe before it. Over 24 reads of each request, alternating in separate processes on the same machine with other processes using 8 to 46% of the CPU, 10 s reads at 5 fps, 768 px, with audio, of a 1080p 60 fps H.264 MP4 took these medians with the seek at the range's start and `-noaccurate_seek`, against a seek 1 ms before it with ffmpeg's default accurate seek and an input `-to`: 591 against 977 ms for a range that starts on a keyframe with the one before 10 s earlier; 632 against 663 ms with a keyframe every 2 s; 812 against 832 ms for a range that starts between keyframes 10 s apart. A 1 s read at 5 fps without audio that starts on a keyframe took 186 against 267 ms. Reads of the 1080p MJPEG AVI, where every frame is a keyframe, took 444 against 434 ms with audio and 394 against 380 ms without, within the noise of the machine.

## Size of a read

`scripts/bench_read.py` also prints what a read adds to a request. Bytes are the length of each image's data URL, which is how Hermes counts images against its per-request budget, plus the base64 clip, which Hermes does not count there. Image tokens are estimated two ways. The first is OpenAI's patch formula for GPT-5.2 and later models, which counts the 32 px patches that cover an image and multiplies by 1.2 (the "Images and vision" guide); it assumes the model does not shrink the image first, and billing can differ by a token. The second is the flat 1,500 tokens per image that Hermes assumes before it learns a model's price (`DEFAULT_IMAGE_TOKEN_COST` in Hermes's `agent/image_token_cost.py`).

| Read of the 1080p file, Codex route | Frames | Bytes | Image tokens, OpenAI patches | Image tokens, Hermes flat |
| --- | --- | --- | --- | --- |
| Default read: only `source`, so the last 10 s at 2 fps, 768 px, with audio | 20 | 0.96 MB | 8,080 | 30,000 |
| 10 s at 10 fps, 768 px, with audio; the frame cap lowers it to 5 fps | 50 | 1.78 MB | 20,200 | 75,000 |

One read may return at most 50 frames and 12,000,000 bytes. Hermes starts dropping older images from a request above 100 images or 24,000,000 bytes of image data URLs, when every image is at most 2000 px on a side. Two full reads therefore stay within those limits, as long as other images in the request, such as the user's uploads, leave room for them.
