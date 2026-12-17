---
name: playtest
description: "Playtest a Godot game from a recorded, repeatable run: find animation, timing and sound defects."
version: 0.1.0
author: George Jieh
license: MIT
---

# Playtesting a Godot game

Use this when asked to check how a Godot game looks and sounds: an animation that jumps, a frame that is wrong, a sound that starts late or not at all.

## Record a run

1. The game needs the freerun addon (`godot/addons/freerun` from the freerun repository) copied into its `addons/` folder and enabled under Project Settings, Plugins. It adds the `FreerunReplay` autoload.
2. Write a replay script: a JSON file with a `seed`, a `quit_after_s` and timed `inputs` (actions, keys or mouse buttons). The same script gives the same run every time.
3. Record with Godot's Movie Maker at a fixed rate:
   `godot --path <game> --write-movie <out>.avi --fixed-fps 60 <scene> -- --freerun-script <script>.json`
   The AVI holds every frame at 60 fps and the game's audio.
4. To compare a change, record the same script before and after it.

## Read the run

Follow the `freerun:video-review` skill on the AVI. For games:

- Read at 60 fps, 0.5 to 1 s around each input time from the script, since that is where reactions happen.
- An animation defect can last one frame (16.7 ms at 60 fps). Look at consecutive frames, not a sample.
- For sound, compare the audio onset times in the read header with the input times in the script and the frame where the action shows. Report the offset in milliseconds.
- When two recordings are compared, read the same ranges from both and report only differences.
