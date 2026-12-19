# Changelog

## 0.1.0 (2026-12-19)


### Features

* **godot:** record repeatable runs for review ([8e19748](https://github.com/georgejieh/freerun/commit/8e197487e2d2a538d230968cfc828304a50157fe))
* **read:** add freerun_read and freerun_metadata for video files ([fb3a95e](https://github.com/georgejieh/freerun/commit/fb3a95e6baa627456784e164faec1c9325cd4162))
* **read:** probe video files with ffprobe ([31b528a](https://github.com/georgejieh/freerun/commit/31b528a924195db4d2f305fc51c5ddd86f421330))
* **read:** read frames and audio from video files ([7e24737](https://github.com/georgejieh/freerun/commit/7e24737f9bb433eb85dc4c552a61f11f5e8da7e1))
* **read:** validate reads and keep them inside provider limits ([1895a2a](https://github.com/georgejieh/freerun/commit/1895a2a9a878779e996798c5d2f3b1c1e45b7157))


### Bug Fixes

* **godot:** time replay inputs exactly; document video reading ([fbc89a2](https://github.com/georgejieh/freerun/commit/fbc89a21c954b0f7d87659f302a78a3b36195aed))
* **read:** bound process cleanup and read long-GOP, VFR and late media ([13cb835](https://github.com/georgejieh/freerun/commit/13cb835388ad9e04bc76e5ee8e081d4c1e59d3b0))
* **read:** check crops per side and report filters that cannot be set up ([11da624](https://github.com/georgejieh/freerun/commit/11da624e8144ec6b9eb7dd4a94f9a580d52028f2))
* **read:** decide reseeks from what the decode returned ([e98bb57](https://github.com/georgejieh/freerun/commit/e98bb57072978c252c2631bec033394323e22d74))
* **read:** keep reads on the file's timeline and within Hermes limits ([aee6f91](https://github.com/georgejieh/freerun/commit/aee6f9105d1f580c5bf91510eea8d137889fc2c7))
* **read:** name undecodable frames and pin old ffmpeg log shapes ([2400cdd](https://github.com/georgejieh/freerun/commit/2400cdd26ced5f3f637cc4e4e3c3a8704ddd01b0))
* **read:** read frame times after ffmpeg progress lines ([7f4c375](https://github.com/georgejieh/freerun/commit/7f4c375c98b98c141a4fc052bfe8b3216757f840))
* **read:** read frames and audio that seeks skipped ([a2ff356](https://github.com/georgejieh/freerun/commit/a2ff356b24e27a6dbb7fde3697044c6ab8598076))
* **read:** refuse uncontained processes and read seek-hostile files ([d243a2e](https://github.com/georgejieh/freerun/commit/d243a2e7bd1ff7bb18ab6bc073f63d00f0595443))
* **read:** seek again from the packet a late seek lands on ([41827d3](https://github.com/georgejieh/freerun/commit/41827d3bc76ab3dc56b8fe92737e0666b4f871f0))
* **read:** seek again only when frames can be missing ([a5ac32d](https://github.com/georgejieh/freerun/commit/a5ac32d5858c53f757c9bda71f7ff88b70cb4d09))
* **read:** seek back in doubling steps before the file start ([7a1b790](https://github.com/georgejieh/freerun/commit/7a1b7903604731f8454730ab1c56d7e2c96fefdc))
* **read:** size small crops as ffmpeg does and read rotated empty ranges ([ce80d88](https://github.com/georgejieh/freerun/commit/ce80d88d49a36db4a635c0d719d0efe2cd59aaf1))
* **read:** stop late decodes at their first frame and count packets ([f443edb](https://github.com/georgejieh/freerun/commit/f443edbf92e3adb29d3743141edfe6a5dbe8c196))
* **read:** stop orphaned children, retry failed seeks, keep edge frames ([6a11ee0](https://github.com/georgejieh/freerun/commit/6a11ee065bd78e3af1639480ad42a15aa4fa8c33))


### Performance Improvements

* **read:** skip decoding unpicked frames of intra-only video ([474b56b](https://github.com/georgejieh/freerun/commit/474b56b530daec718356d66980e13d45790e5737))
