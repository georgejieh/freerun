---
name: playtest
description: "Playtest a Godot game from a recorded, repeatable run: find animation, timing and sound defects."
version: 0.1.0
author: George Jieh
license: MIT
---

# Playtesting a Godot game

Use this when asked to check how a Godot game looks and sounds: an animation that jumps, a frame that is wrong, a sound that starts late or not at all.

## Tools before the screen

Reach a result the most direct way: a Hermes tool first (web search, files, terminal, the browser tool), then the program's own channel (here Godot's command line, Movie Maker and the replay script), and the screen (`computer_use`, `freerun_act_and_watch`) only for what needs it, such as a defect that shows only in the running window.

## Record a run

1. The game needs the freerun addon (`godot/addons/freerun` from the freerun repository) copied into its `addons/` folder and enabled under Project Settings, Plugins. It adds the `FreerunReplay` autoload.
2. Write a replay script: a JSON file with a `seed`, a `quit_after_s` and timed `inputs` (actions, keys or mouse buttons). A seed and a fixed frame rate make runs repeatable for a game whose logic depends only on the input, the seed and the frame count. A game that reads the clock, the network or files that change can differ between runs.
3. Record with Godot's Movie Maker at a fixed rate:
   `godot --path <game> --write-movie <out>.avi --fixed-fps 60 <scene> -- --freerun-script <script>.json`
   The AVI holds every frame at 60 fps and the game's audio. `quit_after_s` is required.
   An input with `t_s` is injected on the frame whose recording time is `t_s`: at 60 fps `t_s` 1.0 is frame 60, which is 1.000 s in the video, and its effect shows on that frame or later. Frame k in the video is at k / 60 s.
4. To compare a change, record the same script before and after it.

## Read the run

Follow the `freerun:video-review` skill on the AVI. For games:

- Read at 60 fps over at most 0.8 s (48 frames) per read, starting at each input time from the script, since that is where reactions happen. Read one range at a time. For a longer span use a lower fps, so a read stays within 50 frames.
- An animation defect can last one frame (16.7 ms at 60 fps). Look at consecutive frames, not a sample.
- For sound, compare the audio onset times in the read header with the input times in the script and the frame where the action shows. Report the offset in milliseconds.
- When two recordings are compared, use two reads of at most 50 frames: the same range from each recording. Report only differences.
