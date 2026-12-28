# BaselithCore films

The 90-second README overview has 19 scenes. The separate 1:56 technical walkthrough has 23. Each has its own timeline and soundtrack. Agent Intelligence is a standalone 58-second release simulation with eight scenes. Chrome renders the 3D scenes locally with Three.js and WebGL 2. A Canvas 2D overlay draws the diagrams, the project wordmark from `../logo-black.svg`, and the Geist and Geist Mono text. FFmpeg encodes the pictures. The docs build copies the exported MP4s, posters, captions and chapters.

## Render a new picture with the approved audio

Run from this directory with Node.js 22+, Google Chrome with hardware acceleration and FFmpeg with libx264. The studio selects Metal on macOS. Keep a copy of the input MP4 so FFmpeg can use its AAC stream directly. Choose `short`, `long` or `release`, matching the picture and soundtrack.

```sh
npm install
mkdir -p build
export CUT=short
base=../../mkdocs-site/docs/public/video/baselithcore-overview
case "$CUT" in
  long) base="$base-long" ;;
  release) base=../../mkdocs-site/docs/public/video/baselithcore-agent-intelligence ;;
esac
cp "$base.mp4" "build/$CUT-original.mp4"
node render.mjs "build/$CUT.mkv"
node export.mjs "build/$CUT.mkv" "build/$CUT-original.mp4" "build/$CUT.mp4"
cp "build/$CUT.mp4" "$base.mp4"
node poster.mjs
```

The master is silent at 1920 × 1080 and 60 fps. The web export uses CRF 24 with a 5.8 Mbit/s VBV limit and an 11.6 Mbit buffer to control bursts in particle shots. Set `CRF=20` for a high-quality export with the slow preset and no bitrate cap. Use `--draft` for 30 fps or `--from 57 --to 66` for a section. For stills, run `CUT=long node sheet.mjs build/sheet.png 4.3 11 19 41 51 68`. The overview posters use the exploded view of the architecture from the film. The README version adds a play symbol and the duration.

## Art direction and timing

- `film.mjs` defines scene lengths, order, sound cues and chapter titles for all three videos.
- `scenes/overview.mjs` draws the ten scenes specific to the README film. [overview_demo.py](../../mkdocs-site/docs/public/examples/overview_demo.py) reproduces the skill reviews, bids, delivery simulations, stalled check, model routing, message and quality alert. The rollback is an illustration of the host update procedure. `audio/short.json` fixes the start times and chapter names for this cut.
- `scenes/release.mjs` visualizes [release_demo.py](../../mkdocs-site/docs/public/examples/release_demo.py). Each light represents one simulated user. Run the example with `PILOT_PERCENT` set to 5 and then 20 to check the two outcomes. The film uses the default script's auction scores and checklist results. The release poster uses the same board of 1,000 lights.
- `stage/main.mjs` assembles the scenes and handles transitions. `stage/ink.mjs` supplies the type system, brand artwork and drawing primitives. `studio.mjs` serves the sources to Chrome on localhost.
- `stage/space.mjs` sets up the camera, lighting, focus and bloom. `stage/optics.mjs` draws signal paths and labels. These overlays stay sharp after compositing.
- `stage/hardware.mjs` builds the processor and the three gates. `stage/network.mjs` draws agents, connections, memory, the budget dial, the approval key and the particles forming the logo.
- `scenes/identity.mjs` draws the opening, architecture, end card and posters. Both the failed order and its recovery use the same camera rig and gates. The second pass reads the first two results from checkpoints.
- `scenes/platform.mjs` covers plugins, protocols, workflows, reasoning and crews. `scenes/state.mjs` covers memory, search and storage.
- `scenes/run.mjs` covers recovery and controls. `scenes/evidence.mjs` covers audit, deadlines, tracing, regression and the test count.

The 3D scenes use world coordinates. `project()` maps objects onto the overlay in output pixels. Text positions refer to baselines. Times in scene functions are seconds from the chapter start. Keep essential text above the subtitle area. Mint marks a selected or completed action. Coral marks a failure or a rejected action. Values come from the [order](../../mkdocs-site/docs/public/examples/order_demo.py), [platform](../../mkdocs-site/docs/public/examples/platform_demo.py) and [service](../../mkdocs-site/docs/public/examples/service_demo.py) demos. The 23,019 points refer to tests collected in December 2026.

## When the narration or timing changes

The original score and synthetic voice can also be regenerated. Use Python 3.12+ with `numpy`, `scipy`, `soundfile`, `pyloudnorm` and `kokoro-onnx`. Place `kokoro.onnx` and `voices.bin` in the same model folder. After choosing the cut and setting `base` as above, run these steps for each version.

```sh
node cues.mjs
if [ "$CUT" = release ]; then
  python audio/voice.py path/to/models build/voice exposure auction simulate verify branch skill rerun tryRelease
else
  python audio/voice.py path/to/models build/voice
fi
python audio/score.py "$CUT" build/voice "build/$CUT.wav"
node export.mjs "build/$CUT.mkv" "build/$CUT.wav" "build/$CUT.mp4"
python audio/captions.py "$CUT" build/voice "$base"
```

The transcript, chapter times and download sizes are in [the overview page](../../mkdocs-site/docs/getting-started/overview-video.md).
