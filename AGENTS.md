# AGENTS.md

Guidance for anyone changing Bellyfin, people and coding agents alike.

Bellyfin is a Home Assistant app (a Docker container, often on a Raspberry Pi)
that renames, remuxes and rewrites files in a user's own media library. Users
can't easily get those files back, so **protecting their files comes before
everything else** (see "Rules that protect the library").

## Commands

```sh
pyenv install 3.12                    # version in .python-version (Docker and CI use 3.12 too)
pip install -r requirements-dev.txt   # ffsubsync, ruff, pyright, pyyaml, all pinned
make check                            # lint, types, unit tests, settings check (fast)
make test                             # the above plus the end-to-end tests: what CI runs
make format                           # fix import order and formatting
make                                  # list every target
```

The end-to-end tests need ffmpeg and espeak-ng, and the real-MKV tests need
MKVToolNix (they're skipped without it): `brew install ffmpeg espeak-ng mkvtoolnix`.
CI (`.github/workflows/test.yaml`) runs the same `make` targets, so a passing
`make test` means a passing CI run.

## Where things are

`bellyfin/bellyfin.py` only coordinates: schedule, startup checks, and `Run`,
which walks the library and hands each folder to every enabled feature in
`FEATURES`. Look in the feature's module for anything feature-specific.

| Module | What's in it |
|---|---|
| `bellyfin.py` | `Feature` interface, `FEATURES`, `Run`, startup checks, schedule, `main` |
| `renaming.py` | File renaming, undo script |
| `image_subtitles.py` | Image subtitle removal: which MKVs, and the extract/remux/verify engine |
| `subtitle_sync.py` | Subtitle sync: running ffsubsync and reading its log, backups |
| `library.py` | Finding folders with videos, pairing subtitles with videos |
| `naming.py` | Name rules (no file access): clean video names, subtitle names, languages |
| `options.py` | Settings, defaults, how they map to the settings page sections |
| `state.py` | The state file: what earlier runs did, keyed by path |
| `summary.py` | The summary block in the log and `run-history.log` |
| `tools.py` | Running external programs at low priority; stopping them promptly |

Tests are in `tests/`; `tests/fixtures.py` has the shared test base
(`LibraryCase`) and the tiny-MKV builders.

## Adding or changing a feature

- A feature is a class with the shape of `Feature` in `bellyfin.py`: `name`,
  `option`, `failure_key`, `summary_rows`, `required_tools()`, `process()` and
  `history_parts()`. Add it to `FEATURES`. Order matters: renaming runs first so
  the others see the new names.
- A feature owns its counters and summary labels (`summary_rows`) and its part
  of the history line; `summary.py` only formats them.
- `process(run, folder)` returns the folder as it is afterwards. Use `run.dry`,
  `run.excluded()`, `run.out_of_time()` (check it inside loops), `run.counts`,
  `run.state` with `state.save_state()`, and `library.rel()` for log paths.
- **A new setting goes in four places**: `options.py` (`DEFAULTS` and
  `OPTION_SECTIONS`), `bellyfin/config.yaml` (`options` and `schema`),
  `bellyfin/translations/en.yaml`, and `bellyfin/DOCS.md`. `make settings`
  checks the first three agree.
- User-visible changes go under `## Unreleased` at the top of
  `bellyfin/CHANGELOG.md`; the release workflow turns that into the release notes.

## Rules that protect the library

- **Dry run changes nothing.** With `dry_run` on (the default), a feature only
  logs what it would do: no file changes and no state writes.
- **Never overwrite a file Bellyfin didn't create.** Create new files so they
  fail if the name exists (`os.link`, `open(..., "x")`). A rename group whose
  target name is taken is skipped as a whole.
- **Replace files atomically:** write a hidden temp file (`.name` plus a
  `.bellyfin-tmp` suffix) in the same folder, fsync it, then `os.replace`. On any
  failure, remove the temp file and leave the original as it was. Clean up
  leftovers from a killed run (`library.remove_leftovers`).
- **Run external programs only through `tools.run`.** It sets the lowest
  priority, puts the tool in its own process group, and kills the tool and
  everything it started on a timeout or a stop. Home Assistant kills the app
  10 seconds after asking it to stop, so long work must be killable. Never call
  `subprocess` directly in the app.
- **One bad file must not stop the run.** Handle the errors you expect (log,
  count, leave the file alone); `Run.guard` catches the unexpected ones per file
  or folder. `tools.Stopped` is a `BaseException` on purpose: never catch it,
  except to roll back and re-raise.
- **Record results in the state file** with the file's fingerprint
  (`state.fingerprint`), so finished files are skipped until they change.

## Code conventions

- Python 3.12. The version check at the top of `bellyfin.py` must stay before
  the other imports.
- ruff 0.17 defaults plus `I`, `UP`, `B`, line length 88 (`ruff.toml`); pyright
  must report 0 errors. `.github/scripts` is a separate pyright project because
  pyright skips folders whose names start with a dot.
- App modules are flat and imported by name (`import library`); tests put
  `bellyfin/` on `sys.path`, and `pyrightconfig.json` mirrors that.
- **No thin wrappers.** Don't add a function that only calls another function
  and picks fields from its result (or lightly reshapes it). Call the original
  where it's needed. A helper is worth adding when it has real logic: a rule
  combining fields, a non-trivial mapping, or shared error handling.
- Settings, state and counters are plain dicts with string keys; type
  annotations use `dict[str, Any]`.
- Log through `logging.getLogger("bellyfin")`. Users read the log in Home
  Assistant, so write messages in plain language and give paths relative to
  the media folder. Docs and messages use British spelling.

## Tests

- Unit tests use `unittest`. Base test classes on `fixtures.LibraryCase` (a
  temporary library, state file and config folder, and `run_once()`).
- Patch module settings with `mock.patch.object` through `self.enterContext`,
  and environment variables with `mock.patch.dict`, so they're restored after
  each test. Don't assign module globals in tests.
- `test_bellyfin.py` uses a fake ffsubsync script; the real-MKV tests in
  `test_image_subtitles.py` build tiny MKVs and need MKVToolNix and ffmpeg.
- Add a test with every behaviour change, and run `make check` before handing
  work over.
- `tests/e2e.py` builds a spoken test video and runs the real ffsubsync. Two
  things in it are deliberate:
  - The 8 s lead-in is a faint noise floor, not digital silence, because
    ffmpeg 9.1's AAC encoder never finishes 16 kHz audio that starts with
    silence.
  - It passes `--no-fix-framerate`, because on a clip this short ffsubsync can
    pick a ×0.999 framerate correction for an in-sync subtitle.

## CI and releases

- Releases: Actions → Release → pick patch, minor or major. Pushing a new
  `version` in `bellyfin/config.yaml` to `main` also releases, so only change
  it on purpose.
- GitHub Actions are pinned to commit SHAs, with the version in a comment
  (`@<sha> # v7.0.1`). When upgrading, update both, and check the action's
  runtime and inputs in its `action.yml` at that SHA.
- The apt cache key in `test.yaml` includes the runner image version; bump the
  leading number in `version:` to force a fresh cache.
