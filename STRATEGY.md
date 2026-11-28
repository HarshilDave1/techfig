# Scintillate Strategy

## Vision

<!-- vision: author-approved 2026-11-28 -->

`Scintillate` exists so that a researcher can turn the idea in their head into a distilled, editable scientific figure.
It serves scientists who know their claim but not how to draw it, and it turns their words, sketches, and references into figures they own as files.
It owns exactly one thing: the path from claim to editable technical graphic, as one product with a code-first engine and a conversational front.
Scintillate is the name everywhere, including the engine package; `techfig` is the legacy name being retired.

### A figure is an argument

Every generated figure starts from a stated claim; without one, the agent asks rather than draws.
When the user is vague, the agent offers candidate phrasings to pick from instead of stalling.
There is one conversational path to a figure; the interface stays simple, with no parallel shortcut that skips the claim.
Every vector shape carries meaning; decorative vector clutter is refused.
Over-dense drafts are flagged and turned into a question about what to cut, never shipped silently.
Raster imagery, including diffusion-generated hero art, may be mixed in as a distinct layer, while the argument stays in editable vector form.

### The engine is the authority, the AI is the agent

The engine is plain Python: structured input in, files out, no AI inside.
AI belongs only in the agent layer, which maps language, sketches, and references onto figures.
Numbers, geometry, units, styles, and layout checks are owned by the engine and its linters.
The builder takes whichever route is faster and more accurate, schema spec or direct SVG, and its output still passes the engine's checks.
Output that fails those checks is repaired or rebuilt, never sent to the user as broken.
When a brief conflicts with a physics rule, the physics stays and the label is reworded.

### Built together, working end to end

The engine and the web front are developed together as one product until it works end to end.
A capability counts as done when it works through both, not when one side has it.
Nothing is treated as shipped before the whole path works locally.

### Outputs are editable files

Outputs are editable files - SVG, journal-styled charts, PowerPoint, TikZ - not baked pixels.
Every node and label stays editable in Scintillate and in standard tools like Inkscape or LaTeX.
Direct manipulation on the canvas is a first-class path, not a fallback for when the model is wrong.
Journal style presets render the same figure for each venue without redrawing.

### Models are chosen for speed and accuracy

Speed and accuracy are the two goals that decide model routes.
Benchmarks inform model choices and keep improving, because benchmark results and real use can disagree.
A model can be adopted from real-use evidence before a benchmark confirms it, and the benchmark then catches up.
Fast is the default lane; smart is opt-in; every route, including any fallback, is visible by model id only.
Automatic provider fallback keeps requests flowing, moving only between approved models.
Models that misbehave are quarantined or route-faulted in data, and dispatch to them fails closed.

### References are inspiration

User-uploaded references are inspiration the model reads to shape the figure.
Uploading a reference is consent for the model to read it; there is no extra confirmation step.
Uploaded files are parsed defensively and bounded in size and time.
Native parsers such as the PDF renderer run in an isolated process with no network, no secrets, and capped memory and CPU; a full sandbox is not a precondition for accepting uploads.
Original files are never sent to a model; the builder sees the planner's brief, not raw references.
Every outbound use is logged with model, stage, and content hash.

### Claims are verified

A feature counts as done when offline tests reproduce it with inference mocked and network attempts blocked.
Bugs found by audit are fixed at the class, with a regression test.

### Scope

Scintillate is not a general image generator and not a slide design suite.
The engine is usable without the web front or any model.
Public hosting, including reference uploads, is in scope.
Secrets stay in gitignored environment files, and no response carries keys or base URLs.

A change aligns when it shortens the path from a stated claim to a correct, minimal, editable figure, improves speed or accuracy, keeps AI in the agent layer, and works end to end.
A change should be resisted when it adds a second path that skips the claim, puts AI inside the engine, sends output that fails the engine's checks, adds vector clutter, or ships one half of a capability.
