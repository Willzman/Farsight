# Phase 9: 3D character viewer

Done 2026-12-13. Each Armory profile shows the character in 3D in its actual gear (transmog
included): drag to turn, scroll to zoom. Nothing from the client is committed: the models and
textures are converted on the PC that has the client and uploaded to the server.

## How it works

1. **Recipe** (`backend/farsight/appearance.py`, `GET /api/{realm}/character/{name}/model`). From
   the character row (race, gender, `playerBytes` skin/face/hair style/hair colour, `playerBytes2`
   facial hair) and its equipped items (slots 0–18, `item_instance_transmog` wins), it reads the
   server's DBCs (ChrRaces, CharSections, CharHairGeosets, CharacterFacialHairStyles,
   CharComponentTextureSections, ItemDisplayInfo, HelmetGeosetVisData) and builds:
   - the body model (`Character\<Race>\<Gender>\<Race><Gender>.m2`);
   - the body texture as layers: skin, underwear, face, facial hair, scalp, then every item's
     texture regions (arm, hand, torso, leg, foot) in the client's order, placed by the race's
     texture layout (512×512, Pandaren 1024×512);
   - the geosets: hair, facial hair, ears, and what gloves, boots, chest, legs, belt, cape and tabard
     switch on, with the ones a helm hides for that race taken out;
   - the item models: helm (per race and gender), both shoulders, main hand, off hand or shield,
     ranged when nothing is in the off hand, each with its attachment point and texture.
   Every file is given as a URL under `/api/models/file/`; files not converted yet are listed in
   `missing`, and files known to be absent from the 5.4.8 client (a gender variant that doesn't
   exist, later-expansion art) fall back to the next candidate.
2. **Conversion** (`data/extract_models.py`, `data/m2.py`). The script asks the server
   (`farsight models-needed`) for the files that are needed, reads them from the client's MPQs
   (StormLib), and converts them:
   - M2 (v272) plus its first `.skin`: posed in the Stand animation's first frame (bones applied on
     the CPU, the `.anim` file read when the sequence is external), written as JSON (batches,
     textures, attachment matrices, bounds) plus a binary of positions, normals, UVs and indices;
   - BLP to PNG. Palettized BLPs are decoded by our own code, because Pillow drops their alpha (the
     armour layers came out fully transparent).
   It uploads the result into `~/farsight/var/models` and repeats a few rounds, since a converted
   model can name more textures. Files the client doesn't have go into `absent-*.txt` so the server
   stops asking for them. Written from the public M2/BLP format notes (wowdev.wiki), no other
   tool's code.
3. **Viewer** (`web/model3d.js`): WebGL 1, no library. It composites the body texture on a canvas,
   draws the body batches whose geoset is on, then each item model with its attachment matrix;
   opaque and alpha-tested batches first, blended ones after. Plain light from the front.

## Running the extraction

On the PC with the client and the repo's `.venv` (Pillow, `StormLib.dll`):

```
.venv/Scripts/python -I data/extract_models.py --client "C:/WoW-5.4.8-18414-enUS" --server william@192.168.1.205
```

Run it again when characters get new gear; it only converts what's missing. The first run for the
45 characters on our realms converted 769 files (34 MB) in about 11 s. Without `--server`, `--needed
FILE` takes a saved `farsight models-needed` answer and `--out` keeps the result locally.

## Limits

- No animation: characters stand in the first frame of Stand.
- No particle effects, ribbons or glowing enchants; no item visual kits.
- Belt buckles and other small item models that attach to the waist aren't drawn yet.
- The lighting is simple; the client's own shaders (env maps, specular) aren't copied.
