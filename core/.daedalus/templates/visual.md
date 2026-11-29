# Visual checks

How this project is checked by eye, written for agents (and kept short: it goes into every `visual` blueprint's pack). Daedalus never drives the screen, mouse or keyboard: every capture is a command that renders off-screen or headless and saves images.

## Capture

The `capture` verify tier in `project.md` runs these. Each saves its images in `$DAEDALUS_CAPTURE_DIR` (set by Daedalus; `$DAEDALUS_BP` is the blueprint id). Keep it to the 1 to 4 images that show the change: each one costs the reviewer about 1.5k tokens.

```
(the command, and what it captures)
```

Examples to adapt:
- Unreal: `UnrealEditor-Cmd <project> <map> -RenderOffscreen -unattended -ExecCmds="<setup>,HighResShot 1280x720,QUIT_EDITOR"`, then copy the shots from `Saved/Screenshots` into `$DAEDALUS_CAPTURE_DIR`.
- Web app: start the dev server in the background, wait for the port, then `npx playwright screenshot <url> "$DAEDALUS_CAPTURE_DIR/home.png"`; stop the server.
- Images or textures (a material, an atlas): render or export the asset to a PNG, or write a small contact sheet of the textures.

## What to look at

Per area: what "right" looks like, and the usual failures.

-

## Baselines

Reference images to compare against, and where they live.

-

## Learned

One line each, from agents and reviews: what made a capture reliable, what to avoid.

-
