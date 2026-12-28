# Clash Mini

Extracted assets from `com.supercell.clashmini`, version `1.2592.6`.

This is the useful part of a larger extraction: decoded files only, and each file once. It leaves out the original game containers (SC, KTX2, FMOD banks), the raw animation timelines and the inventories.

## Start here

- [`gameplay-mechanics.md`](gameplay-mechanics.md): how the game works, with the evidence for each number. [`gameplay-mechanics.html`](gameplay-mechanics.html) is the same report with search.
- [`gameplay/`](gameplay/): characters, heroes, skins, buffs and projectiles as JSON, plus every table normalized.
- [`data/`](data/): the decoded CSV tables, as the game groups them.

## Assets

- `models/`: GLB files. Rigs (`*_rig.glb`) hold the mesh and texture, and most animations are in files of their own.
- `textures/`: PNG
- `sprites/sheets/`: 2D sprite sheets, and `sprites/projects/`: single shapes cut from them
- `audio/`: OGG samples
- `video/`: the intro
- `fx/`, `animations/`, `prefabs/`, `ui/`: the game's own JSON
- `shaders/`, `fonts/`, `images/`

## Notes

- To get an animation with its character in one file, use `merge_animation_with_rig` in `scripts/merge_supercell_animation_glbs.py`. The merged files aren't stored here, because each one repeats the whole character.
- `reports/duplicates.tsv` lists the names left out because another file has the same content.
- Some reports and scripts mention paths from the full extraction that aren't in this repository.
