# Full-body Kurisu model provenance

This is a full-length, cell-shaded Kurisu model, separate from the older cropped Cubism 2 portrait kept in `../kurisu/`.

- Upstream artwork/model: **RealAmadeus, DSUV / ELVELT**, pinned commit [`1451158098eb460d981714d5459d5c7316e4809b`](https://github.com/dsuv-sg/RealAmadeus/tree/1451158098eb460d981714d5459d5c7316e4809b).
- Original model path: `Assets/AmadeusKurisu5.0/reama5.0/Live2D紅莉栖forSDK5.0.*`.
- Downloaded model/atlas: **Real Amadeus Mobile, JulienQ1 and contributors**, pinned commit [`eb95bd52fcac76d90109c2f3c4bd2c915be09d98`](https://github.com/JulienQ1/AmadeusMobile/tree/eb95bd52fcac76d90109c2f3c4bd2c915be09d98/web/public/model/kurisu).
- The mobile port's [`scripts/prepare-assets.py`](https://github.com/JulienQ1/AmadeusMobile/blob/eb95bd52fcac76d90109c2f3c4bd2c915be09d98/scripts/prepare-assets.py) copies the MOC3 and display/physics data from RealAmadeus and downsamples its original 8192 atlas to 4096/2048 with premultiplied-alpha Lanczos filtering. The installed atlas is its 4096 version; UV coordinates are preserved.
- License declared by both projects: **Creative Commons Attribution-NonCommercial 4.0 International**, [license/legal code](https://creativecommons.org/licenses/by-nc/4.0/legalcode). Exact repository license notices are included alongside this file. Noncommercial use, attribution, and change notices are required. Neither original project endorses this integration.
- Character/property: **STEINS;GATE / MAGES. / Nitroplus**. Third-party character and Live2D SDK rights are not replaced by the repository license. The upstream project references [Nitroplus fan-work guidelines](https://www.nitroplus.co.jp/company/license/fan-fiction/).

## Local integration changes

The MOC3 and atlas bytes are copied unchanged. The descriptor only changes the texture path to `textures/texture_00.png`; display and physics JSON are retained as UTF-8 reference data. Source Git blob IDs, source and installed checksums are recorded in `fullbody-manifest.json`. Runtime loading is local-only.

These public packages contain a compiled MOC3, not an editable CMO3/PSD project. The stock parameter list has 27 head/face/body/hair controls, with separate hand/leg/coat drawables, but no independent shoulder/elbow/arm parameters. A full-length atlas alone does not establish articulated arm capability; any additional runtime mesh/bone controls or authored animation clips must be documented separately and must not be described as a re-exported Cubism editor rig.

The old half-body model is preserved for rollback; it is not extended by stretching its cropped image. This package contains no downloaded executable, installer, upstream application, or external model URLs.
