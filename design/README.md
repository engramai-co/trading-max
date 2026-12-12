# Shared colors

Edit `colors.tokens.json` and run `python tools/design_tokens.py`. Commit both
the source and generated outputs. CI checks them with `--check`.

The two groups use the [Design Tokens color format](https://www.designtokens.org/tr/2025.10/color/)
with opaque sRGB values and same-mode aliases. The project extension lists the
Tailwind utilities. Web variables preserve aliases. iOS resolves them into
universal and dark colors in the dedicated TradingMaxColors asset catalog.
Keep selection light enough for link, gain and loss text to remain legible.
Transparent overlays, shadows, motion and contrast overrides remain web-specific.
