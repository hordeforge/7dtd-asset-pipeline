# Configuration

`shamway init` writes `.shamway.toml` at the mod root. Paths are
relative to that file unless absolute. Environment variables are expanded;
`~` is expanded for user convenience.

What `init` writes by default — no Unity editor, no Unity project:

```toml
schema_version = 1
mod_root = "."
mod_name = "ExampleMod"
bundle_name = "examplemod.unity3d"
bundle_source = "synthesized"
source_root = "assets-src/bundle"
build_dir = ".shamway/build"
manifest_dir = "tools/shamway/manifests"
resources_dir = "Resources"
config_dir = "Config"
target = "StandaloneWindows64"
compress_textures = false
compress_audio = false
code_references = []

[unity]
version = "2022.3.62f2"

[game]
directory = ""
```

What `--bundle-source unity` writes instead. The two extra keys are the whole
difference, and `[unity] editor` is the only one that names an editor:

```toml
bundle_source = "unity"
unity_project = "tools/shamway/UnityProject"
source_root = "Assets/ModAssets/Bundle"

[unity]
editor = ""
version = "2022.3.62f2"
```

| Key | Meaning |
|---|---|
| `schema_version` | Configuration contract. Must be `1`. |
| `mod_root` | Deployable 7DTD modlet root containing `ModInfo.xml`. |
| `mod_name` | Exact `ModInfo.xml` `<Name value>` and `@modfolder(...)` id. |
| `bundle_name` | Lowercase staged file name ending in `.unity3d`. Must be empty when `bundle_source = "none"`. |
| `bundle_source` | Where the bundle comes from: `"synthesized"` (this tool writes it directly, no editor), `"none"` (the mod ships no bundle), `"external"` (an editor elsewhere builds it and `shamway stage` gates it here), or `"unity"` (a local editor builds it). **Default `"synthesized"`** — an absent key means no editor, because Unity is opt-in. `shamway init --adopt PROJECT` is the one place an unstated source means `"unity"`, since pointing at a project the mod already has *is* the opt-in. See [no-unity.md](bundles/no-unity.md). |
| `unity_project` | Non-deployed Unity project owned by the mod. `init` creates it for the `"external"` and `"unity"` sources so the editor build has committed source and settings. Only the effective `bundle_source = "unity"` uses it on this machine; an `"external"` host stages an artifact built elsewhere. It is empty for `"synthesized"` and `"none"`. |
| `source_root` | The folder whose files become bundle members. With `bundle_source = "unity"` it is a Unity `AssetDatabase` path *inside the project*; with `"synthesized"` there is no project, so it is read against the mod root (scaffolded as `assets-src/bundle`). |
| `build_dir` | Ignored raw output and Unity log directory. |
| `manifest_dir` | Tracked copy of Unity's per-bundle manifest. |
| `resources_dir` | Modlet destination for the deployed bundle. |
| `config_dir` | Root recursively scanned for XML bundle references. |
| `target` | Unity `BuildTarget`; use `StandaloneWindows64` for normal 7DTD clients. |
| `compress_textures` | Whether the editorless writer block-compresses textures: `DXT1` when an image is fully opaque, `DXT5` when it has alpha, 8x and 4x smaller than RGBA32. Off by default because it is **lossy** — this pipeline does not quietly change what an author signed off on. Both sides of every texture must then be a multiple of four, and the build refuses rather than padding. Ignored by the `unity` and `external` backends, where Unity's own importer decides. |
| `compress_audio` | Whether the editorless writer encodes clips to Vorbis in an FSB5 bank (mode 15) instead of PCM — what Unity's own importer would write, measured 44x smaller on a one-second tone. Off by default because it is **lossy**, and because no live client has yet played a synthesized Vorbis bank (`shamway docs research-provenance`, "FSB5 Vorbis"). Needs FFmpeg to encode and the `fsb5` capability to gate the setup header FMOD rebuilds; rates above 48000 Hz are refused. Ignored by the `unity` and `external` backends. |
| `code_references` | Bundle stems the mod's own C# loads (`DataLoader.LoadAsset`, a particle Lights prefab, a scripted clip). No XML names them, so `validate` sees them only when listed; each is checked for membership, uniqueness, and exact case like an XML reference. Stem only, no extension. |
| `unity.editor` | Optional machine path; `UNITY_EDITOR` overrides it. Unused unless the mod opted into an editor, or `verify-bundle`/`render-icon` is run. |
| `unity.version` | The revision recorded at scaffold time. With a Unity project it is a human-readable record only: `ProjectSettings/ProjectVersion.txt` and the installed game’s bundles are authoritative. With `bundle_source = "synthesized"` there is no project file, so the editorless writer falls back to this value when no game directory is configured, and `doctor` warns that it did. The last inspected client bundles (V3.4.0 b10, 2026-11-05, `shamway inspect` on `shaders_assets_all` and `meshdescriptions_assets_all`) report 2022.3.62f2 and archive format 8. The Steam client remains V3.4.0 b10 and was not re-extracted for V3.5.0 b16, so the revision is the last known value rather than a V3.5.0 measurement. |
| `game.directory` | Optional machine path; `SEVEN_DAYS_TO_DIE_DIR` overrides it. |
| `acceptance.motion_kinds` | Per-asset-stem motion kind (`turntable`, `walk-cycle`, `walk-entity`, `fixed`) read by `shamway acceptance-provider`. Declared here rather than in the tracked manifest because the manifest is rewritten on every `shamway build`. Only a prefab member takes one, and a mesh source is a prefab only on the `vkd3d-compiler` lane, so a host without that compiler reports a declared mesh as a bare `Mesh`. See [authoring/video.md](authoring/video.md). |

Commit the TOML file, everything under `source_root`, the tracked manifest, and
the staged bundle. A mod that opted into an editor also commits the Unity
project's source and settings and every asset's `.meta` file. Ignore raw build
output and machine paths.

Every value is checked when the file is read, not when it is used: a key that
is not one of the above is refused with the nearest real key named (a
misspelled `compress_texture` would otherwise be a setting nobody applied), a
boolean must be TOML's unquoted `true`/`false` (`"false"` is a string, and
`bool("false")` is true), and a string must be a string rather than a number
coerced into one. An unstated `source_root` follows `bundle_source`, so a
hand-written file cannot inherit the Unity project path it has no project for.

## Environment variables

Machine-local paths never go in the TOML. The pipeline reads these, and no
`.local.env` or other dotenv file — export them in the shell or the CI job:

| Variable | Meaning |
|---|---|
| `SEVEN_DAYS_TO_DIE_DIR` | the installed client, containing `Data/Config/items.xml`; read-only evidence |
| `SHAMWAY_BUNDLE_SOURCE` | `synthesized`, `external`, or `unity`: where *this machine* gets the bundle from, overriding `bundle_source`. It cannot give a mod a bundle it does not have, or take one away — that stays the mod's decision, in the file |
| `UNITY_EDITOR` | the game-matched editor executable. Read only by `bundle_source = "unity"`, `verify-bundle` and `render-icon`; unset is not a problem anywhere else |
| `SEVEN_DAYS_TO_DIE_LOG_DIR` | overrides where `shamway client` looks for `output_log_client__*.txt` (derived from the game dir's Steam library on Proton hosts otherwise) |
| `SEVEN_DAYS_TO_DIE_MODS_DIR` | overrides the per-user `Mods/` folder `shamway client deploy` writes to |
| `PLAYTEST_LOCK_FILE` | the shared client lock this pipeline reads and holds. Defaults to 7dtd-playtest's `~/.cache/7dtd-playtest/playtest_running`; set it only to point at a lock this host is known to share |
| `PLAYTEST_SESSION_ID` | the session this run belongs to. An exclusive-client action is refused while *another* session holds the lock; set this to that id when this run is genuinely part of it |
| `PLAYTEST_LOCK_STALE_SEC` | how long without a heartbeat a claim is still honoured, default `120`. Must be a positive number of seconds and at least `60` (two of the 30 s beats a hold writes): a shorter window expires a running session's own claim between its beats, so the lock reads free while it is still held. A value outside that is refused rather than defaulted |
| `XDG_CACHE_HOME` | the base for the pipeline's scratch and cache directories (shader blobs, Blender renders, decoded audio). Defaults to `~/.cache` on Linux, `~/Library/Caches` on macOS, `%LOCALAPPDATA%` on Windows |
| `XDG_STATE_HOME` | the base for state that outlives a run but is not a cache; today the WirePlumber mute state `client capture` reads before it disconnects the sink. Defaults to `~/.local/state` |
| `XDG_SESSION_TYPE` | `wayland` or `x11`: which capture backend `shamway client capture` uses. Anything else is re-derived from `WAYLAND_DISPLAY` and `DISPLAY`; with neither set, a capture is refused rather than attempted without a display |
| `DISPLAY`, `WAYLAND_DISPLAY` | the display probes above, read as presence only |
| `ZMOLV_LIBRARY` | the exact zmol-v shared library to compile Vulkan sub-programs with, when the search order (`ctypes`, this checkout's `.local/lib`, the system library directories) is not what you want |
| `GEMINI_API_KEY`, `GOOGLE_API_KEY` | the credential for `review-audio` / `review-video` with the Gemini provider. Never a CLI argument, never logged or written into evidence; `shamway review-audio --help` names the same variable. See [authoring/audio.md](authoring/audio.md) |
| `SHAMWAY_SCRIPT_ROOT` | the directory a `shamway script` invocation passes to the script it runs. Written by the CLI on every invocation, overwriting any inherited value: it is the script's own location, not a setting |

### The playtest host scripts

`shamway script playtest-acceptance` and `shamway script playtest-synthesized`
have their own configuration, and it is configuration the shell reads rather
than the pipeline. Every variable below is the default of the matching
`--option`, so the option wins over the environment and the environment over the
default. `playtest-acceptance.sh --help` prints the same list, and that is the
copy to read when a run fails: ports, the budget and the two names are
validated there by name, before anything is deployed.

| Variable | Meaning |
|---|---|
| `SEVEN_DAYS_TO_DIE_SERVER_DIR` | the dedicated server install. Required: the orchestrator starts one, and a client that joins a server which never loaded the mod cannot see the mod's own blocks |
| `PLAYTEST_ROOT` | the `hordeforge/7dtd-playtest` checkout, default `~/code/hordeforge/7dtd-playtest` |
| `CONNECT_ROOT` | the `hordeforge/7dtd-fastconnect` checkout, default `~/code/hordeforge/7dtd-fastconnect` |
| `PLAYTEST_PORT` | server port, default `26900`; must be `1`-`65535` and differ from the admin port |
| `PLAYTEST_ADMIN_PORT` | telnet port, default `8081`; same range |
| `PLAYTEST_TIMEOUT` | the orchestrator's budget in seconds, default `900`; must be a whole number above `0` |
| `PLAYTEST_WORLD_NAME` | stock `GameWorld` name, default `Navezgane` |
| `PLAYTEST_GAME_NAME` | save name under `userdata`, default `PlaytestNav` |
| `PLAYTEST_CLIENT_PLATFORM` | `local` or `steam`, default `local`; anything else is refused by name. `local` swaps `platform.cfg` inside the install for the run, which is announced on every run |
| `PLAYTEST_CLIENT_LOG` | the log to watch. Unset derives it from the launcher fastconnect ships, which is not the client's own dated log; pointing this at the wrong file waits out the whole budget on a client that started fine |
| `PLAYTEST_CONCERN_SUITES` | extra suites to append, comma separated. One concern per run, so this is not a place to pile cases together |
| `MODS_DIR` | the client's `Mods/` folder, derived from the Proton prefix when unset |
| `CLIENT_MUTE` | `0` leaves the client audible for a sound sign-off; `--listen` forces it to `0` |
| `SHAMWAY` | the `shamway` entry point to call, default `shamway`. A host script should pass the resolved path from this checkout's `.venv`, never a `python3 -m` wrapper |

## Inspecting the configuration in effect

`shamway status --json` reports the configuration the pipeline actually
resolved, after every environment override, under `config`: which file it came
from, the paths, the bundle source and its Unity revision, the compression
flags, `code_references`, `motion_kinds`, and — for each of `unity.editor`,
`game.directory` and `bundle_source` — whether the value came from the file or
from `UNITY_EDITOR`, `SEVEN_DAYS_TO_DIE_DIR` and `SHAMWAY_BUNDLE_SOURCE`. That
is the answer to "which of these two settings is in force", and it is the first
thing to read when a machine behaves differently from the committed file.

