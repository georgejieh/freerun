# Changelog

## 0.1.0 (2026-12-22)


### Features

* **godot:** record repeatable runs for review ([8e19748](https://github.com/georgejieh/freerun/commit/8e197487e2d2a538d230968cfc828304a50157fe))
* **live:** ask once before freerun watches and listens ([881f233](https://github.com/georgejieh/freerun/commit/881f23398686b8033317f2aca34f9101263b36de))
* **live:** give the recording to the conversation that starts it ([e934a5b](https://github.com/georgejieh/freerun/commit/e934a5bef0b95a013bd77f960203b06bdec03fd2))
* **live:** prefer tools to screen actions ([118c1eb](https://github.com/georgejieh/freerun/commit/118c1eb07fbfca6619187c6c14fe11824c08d4d9))
* **live:** put agent actions and screen changes on the timeline ([4cc0aee](https://github.com/georgejieh/freerun/commit/4cc0aeeeb6e05a72e6b8b50d377e07e73a2bbdc4))
* **live:** show a recording indicator, add hotkeys and app exclusions ([a2c3aa1](https://github.com/georgejieh/freerun/commit/a2c3aa19f04ca962840225202210ad38930e6ce8))
* **live:** start, stop, mark, watch and read the live recording ([2c2f2fd](https://github.com/georgejieh/freerun/commit/2c2f2fd146b26493da5d5f5c679f263a480801b8))
* **native:** add the daemon crate and the wire protocol ([d2aecc2](https://github.com/georgejieh/freerun/commit/d2aecc22d3f2edeed4c49ead3a59e8dcc062f07f))
* **native:** capture the screen and windows on Windows ([1842712](https://github.com/georgejieh/freerun/commit/1842712154bca1dd6d88e6060eae2ba415162c70))
* **native:** draw the mouse pointer in duplicated monitor frames ([0e4b875](https://github.com/georgejieh/freerun/commit/0e4b875310889e7aaf53481ad10c98478d357709))
* **native:** encode captured frames into the hot ring ([cb14c20](https://github.com/georgejieh/freerun/commit/cb14c20c8a11e47acf4a5572a1dc1b174e322537))
* **native:** keep recent frames and audio in a hot ring ([b1c65f2](https://github.com/georgejieh/freerun/commit/b1c65f28089b4b3e2e126e63902007a4f2504a80))
* **native:** record app, system and microphone audio on Windows ([10afaf3](https://github.com/georgejieh/freerun/commit/10afaf39ca85092707068dd3644bb699f13755cb))
* **native:** serve one daemon per user over a private pipe ([ba3e9ff](https://github.com/georgejieh/freerun/commit/ba3e9ff49e8a452a1870f3199fc1191dcee95c0b))
* **native:** start, stop, mark and read live recordings ([522cb9b](https://github.com/georgejieh/freerun/commit/522cb9b141a768d8ce10439ae4f14f71cf0de3c1))
* **read:** add freerun_read and freerun_metadata for video files ([fb3a95e](https://github.com/georgejieh/freerun/commit/fb3a95e6baa627456784e164faec1c9325cd4162))
* **read:** probe video files with ffprobe ([31b528a](https://github.com/georgejieh/freerun/commit/31b528a924195db4d2f305fc51c5ddd86f421330))
* **read:** read frames and audio from video files ([7e24737](https://github.com/georgejieh/freerun/commit/7e24737f9bb433eb85dc4c552a61f11f5e8da7e1))
* **read:** validate reads and keep them inside provider limits ([1895a2a](https://github.com/georgejieh/freerun/commit/1895a2a9a878779e996798c5d2f3b1c1e45b7157))


### Bug Fixes

* **godot:** time replay inputs exactly; document video reading ([fbc89a2](https://github.com/georgejieh/freerun/commit/fbc89a21c954b0f7d87659f302a78a3b36195aed))
* **live:** close connections at once and retire stale owner records ([a7b8e40](https://github.com/georgejieh/freerun/commit/a7b8e401ed27e9f1882401f19959d0a859dc8455))
* **live:** close gaps in recording lifetime and settings ([ae94f88](https://github.com/georgejieh/freerun/commit/ae94f88fbc6143c054ab4c0eec354343c55224ba))
* **live:** grant one approval per conversation and person ([d24e69b](https://github.com/georgejieh/freerun/commit/d24e69b08d43fbbb658d962f54240529c505b236))
* **live:** keep approvals per person and refuse unattended starts ([8cdaa17](https://github.com/georgejieh/freerun/commit/8cdaa17f2635a018b4a8752c400cd18203e3c744))
* **live:** keep one owner record and report an unusable freerund ([e867db4](https://github.com/georgejieh/freerun/commit/e867db463959c9811d35bb48d19d3ed40cbf0ec8))
* **live:** keep the foreground wait and close send and commit gaps ([a4dad7a](https://github.com/georgejieh/freerun/commit/a4dad7a54607db40530fb2574d60e4f42200ba9e))
* **live:** refuse unlabelled and hermes-started turns, gate reads ([5ce559a](https://github.com/georgejieh/freerun/commit/5ce559af701fd26af46caefc5525a074c3b52245))
* **live:** start recordings only from local sessions a person opened ([0f20e2f](https://github.com/georgejieh/freerun/commit/0f20e2fc2e3b510fc89b3db244141883b8d2c6b0))
* **live:** stop the recording when a start or stop goes unanswered ([42ed34c](https://github.com/georgejieh/freerun/commit/42ed34c343459c7d751957f4387c6738ecd011bd))
* **live:** tie recordings to their connection and tighten install ([edcd102](https://github.com/georgejieh/freerun/commit/edcd102914d391c4a192210eb0fd0df29a8dcf10))
* **native:** close capture gaps in blackout, stop and reads ([122716b](https://github.com/georgejieh/freerun/commit/122716b6d9d2d5ad7572c04770fafbfd4ec201d0))
* **pause:** keep the foreground wait within its cap ([d5f024b](https://github.com/georgejieh/freerun/commit/d5f024b341138711e5fb65fc6fdc70df6b58bd99))
* **plugin:** run on python 3.11, the oldest version hermes supports ([0c3f30e](https://github.com/georgejieh/freerun/commit/0c3f30ee947e0bf9e0b90f0c2827e9b205057066))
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
