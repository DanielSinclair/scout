# Scout brand

## The mark: the next blaze

Hikers follow blazes: painted marks on trees that show where the trail goes. Scout's mark is two of them.

- The **near blaze** is large, low and snow white. It is where you are.
- The **far blaze** is small, high, orange and leaning forward. It is the next marker up the road, the part Scout has already looked at for you: cameras, chain controls, closures, alerts.

It's an abstract mark, so it doesn't need explaining. To give it meaning, use the signal orange in the product only for "ahead / flagged": a chain control, closure or alert further up the route.

## Files

| File | Use |
|---|---|
| `logo.svg` | Main mark. Asphalt tile with both blazes, fixed colours. Use it as the avatar, social image and large app tile. |
| `logo-mono.svg` | Blazes only, in `currentColor`. Use it inline in UI, in print and on photos. |
| `wordmark-dark.svg` | Lockup for dark backgrounds (the default). |
| `wordmark-light.svg` | Lockup for light backgrounds. |
| `wordmark-mono.svg` | Lockup in `currentColor`. |
| `favicon.svg` | Small-size cut drawn on a 32-unit pixel grid. |
| `favicon.ico` | 16 (hand-snapped 16 grid), 32 and 48. |
| `apple-touch-icon.png` | 180 px, full bleed. iOS rounds the corners itself. |
| `icon-192.png`, `icon-512.png` | Maskable. The artwork sits inside the 80% safe circle, so declare them `"purpose": "any maskable"`. |

The small-size cuts (favicon, ico) draw the far blaze upright, not leaning, so its edges land on whole pixels. Every other file leans it 6°.

The source generator lives outside the repo. To change the geometry, edit the SVGs directly. The numbers below are the spec.

## Geometry (64-unit grid)

- Tile: 64 × 64, corner radius 14.
- Near blaze: x 14.5, y 27.5, 16 × 28, r 3.5.
- Far blaze: x 40.5, y 8.5, 9 × 15, r 2.25, skewX(−6°) about its centre.
- The far blaze is about 0.55 times the size of the near one, and the two never overlap vertically. Keep both rules. If they're equal in size or top-aligned, the mark reads as a kanban board or a pause icon.
- Lettering: hand-drawn monoline. Stroke 7 with round caps and joins, cap height 40, x-height 30. No font is needed.
- Lockup: the blazes are scaled so the top of the far blaze meets cap height and the bottom of the near blaze sits on the baseline. The gap before the S is 14 units, about 0.35 of cap height.

## Colours

| Name | Hex | Where |
|---|---|---|
| Asphalt | `#16191D` | Tile and dark surfaces. Text on light backgrounds. |
| Snow | `#F4F2ED` | Near blaze and text on dark backgrounds. 15.8:1 on Asphalt. |
| Signal | `#F08A24` | Far blaze on dark backgrounds and inside the tile. 7.0:1 on Asphalt. |
| Signal on light | `#C9650E` | Far blaze on light backgrounds only (3.6:1 on `#F7F6F3`). Never use it inside the tile. |

There is one brand orange. `#C9650E` is only its contrast-safe stand-in on light backgrounds.

## Clear space and minimum size

- **Clear space:** keep at least the width of the near blaze clear on every side: 16 units at the 64 scale, which is 25% of the tile. For the lockup, keep half its height clear.
- **Minimum size:** the tile works from 16 px, but use the `favicon` cut below 48 px. Mono blazes work from 12 px. The lockup needs at least 28 px of height. Below that, the small orange blaze starts to read as an apostrophe ("'Scout"), so use the mark alone or the word alone.

## Do

- Use `wordmark-dark.svg` in the dark header. Use `logo-mono.svg` with `color: var(--accent)` or with the text colour.
- Put the mark on flat surfaces. Asphalt, near-black or off-white all work.
- Keep the orange for things that are ahead or flagged.

## Don't

- Don't put the single-colour blazes inside a tile. The tile always uses the fixed colours.
- Don't align the blazes, make them the same size, add a third blaze, or swap which one is orange.
- Don't recolour the blazes red, green or blue, add gradients, glows or outlines, or set the mark on busy photos.
- Don't redraw the lettering in a system font. Use the SVG.
- Don't pair the mark with US route or Interstate shields, map pins or third-party logos in a way that makes it look like one of them.

## Note

"Scout" is also the name of an automotive brand (Scout Motors). Run a trademark search on the name in vehicle and road services before any formal registration. The mark itself does not resemble theirs.
