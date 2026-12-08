# Development Rules

## Scope

The repository is a uv workspace, and the root `pyproject.toml` is only the workspace: the shared
tool configuration (Ruff, mypy, the dev dependency group), the uv sources, and the member list. Nothing is published
from the root.

- `packages/` holds every distribution of the workspace, and all of them share the PEP 420 `zettcode` namespace: no
  distribution ships `zettcode/__init__.py`, so `import zettcode` is the union of what is installed and there is no
  facade to keep. `docs/internal/namespace-split.md` has the owner of every module.
  - `zettcode` is the program: `cli.py`, `plugin_cli.py`, both console scripts, and the one distribution a reader
    installs. `.github/scripts/release_order.py` puts it and the parts below in dependency order (read from their
    `pyproject.toml` files; `make order` writes the list to the ignored `packages/order.txt`), and `release.yml`
    builds and publishes them in that order — one version, one `v<version>` tag, read from
    `packages/zettcode-engine/src/zettcode/version.py`.
  - `zettcode-tools` is the root of the graph: the coding tools (`read`, `read_file`, `glob`, `grep`, `write_file`,
    `edit`, `bash`) with what they are built from and the sandbox contract the shell asks the permission level for. It
    depends on `zett-agent` and `pydantic` only.
  - `zettcode-engine` sits above the tools: the runtime over `zett-agent` (`core.py`, and the `dialogue/`,
    `extensions/`, `permission/`, `storage/`, `export/` it is built from) and the leaves it is written on
    (`config`, `config_edit`, `paths`, `prompt`, `relay`, `wire`, ...). It imports no terminal, SDK, server, broker or
    built-in plugin set — `sdk/builtins.py` is passed in by whoever builds the runtime — and
    `packages/zettcode/tests/test_structure.py` holds that closure. `docs/internal/engine.md` has the design.
  - `zettcode-tui` is the widget framework and imports nothing of ours; `zettcode-broker` is the session broker (one
    small Starlette application served by uvicorn on loopback; sessions are WebSockets, sending is `POST /messages`,
    any process with the token may use it; there is no RPC layer of our own in it, and none should be added);
    `zettcode-sdk` is the documented surface with the daemon inside it (they call each other, so they are one
    distribution); `zettcode-server` and `zettcode-gateway` are the faces of the SDK; `zettcode-app` is the terminal
    application (`agent/` for the conversation model and the event projection, `ui/` for the shell and the views;
    `docs/internal/tui.md` has the map and `packages/zettcode/tests/test_structure.py` the import order).
  - `zettcode-harness` is the standard-library-only contract for external agent conversations. Vendor adapters such
    as `zettcode-harness-claude` implement it without importing the daemon, broker or UI. The SDK owns daemon
    supervision and the local external conversation history; the vendor owns its own resume state.
  - `zettcode-plugin-api` is the plugin contract, and the bottom of the graph a plugin lives in: the base classes and
    hooks, the command a handler returns, the row model and the presenter base class, the pet format, the link to the
    shell and the few widgets a panel is drawn with are *defined* there, and it depends on the engine and the widget
    framework only (the SDK is an extra, for type-checking a plugin). A plugin depends on that one package. The implementations are written against it and
    sit above it: `zettcode-presenters` draws the built-in rows, `zettcode-app` is the shell and the loader. Moving a
    part of the program into a distribution of its own follows the same cut — the contract goes in `plugin-api`, the
    implementation in its own package. There is no kind of plugin that is more privileged than another: the ones the
    program cannot run without are named by whoever loads (`REQUIRED_AGENT_NAMES`, `REQUIRED_PLUGINS`), and only those
    are unreachable by `[plugins] disable`. The plugins that draw publish in `zettcode.tui`, which only a terminal reads.
- The plugins are the distributions in `packages/` that say `[tool.zettcode] plugin = true` (`zettcode-code-agents`, `zettcode-models`, `zettcode-monitor`, `zettcode-recap`), each with its own version and tag. They are workspace members like the rest — one environment,
  `uv.lock`, the suite `make check` runs — and `.github/workflows/release-packages.yml` releases whichever of them has
  a version PyPI does not have. A terminal plugin depends on `zettcode-plugin-api` and imports nothing else of ours; a gateway plugin (`zettcode-code-agents`) may depend on `zettcode-gateway` and `zettcode-broker` instead:
  `packages/zettcode/tests/test_structure.py` holds both halves, and its range has to admit the version in this checkout.
  A plugin ships inside the namespace like everything else (`packages/zettcode-monitor/src/zettcode/monitor/`), so
  no distribution has an import root of its own. Adding one is
  a directory with a `pyproject.toml` (hatchling, `src/<module>`, a `dev` group holding what its tests import), an
  entry in the root `dev` group, `[tool.uv.sources]`, and the Ruff/mypy paths in the root `pyproject.toml`; nothing in
  a workflow.
- The agent runtime is an external dependency: depend on released `zett-agent`
  versions and never vendor or re-implement the model loop, compaction, or
  message types. Two things are the deliberate exceptions. Session persistence —
  `engine/storage` owns the storage format *and* the lifecycle adapter that drives
  it, built only on the released hook contract and context/event types, so
  storage policy moves with this repository. And the coding tools (`read`,
  `read_file`, `glob`, `grep`, `write_file`, `edit`, `bash`), which are
  `zettcode-tools`: ours, fully type-hinted, registered through the framework's
  `@tool` and `AgentTool` contract but run by nothing from the framework. Do not
  import a tool from `zett_agent.tools.coding` or a file-system extension.
- A new interface between our own parts is an abstract base class, not a
  `typing.Protocol`: a subclass that forgets a method fails when it is built, and
  the implementation says what it implements.
- The TUI owns the terminal. Raw mode, input decoding, layout, and differential
  cell rendering live in `packages/zettcode-tui/src/zettcode/tui`; do not add prompt-toolkit
  or another TUI framework.
- `zettcode-server` is the HTTP face of the same agent, in `src/zettcode/server/`, and holds no agent of its own:
  every endpoint drives
  `zettcode.sdk`, which drives the released `zett-agent` runtime. It ships in the same distribution as the terminal —
  `pip install zettcode` writes both console scripts — so `fastapi` is a core dependency, not an extra, and the two
  share one version. It is one process per workspace, because the SDK
  keeps the process's working directory. Do not re-implement tools, sessions, model calls, or the SDK's event
  translation there; add a method to the SDK first when the server needs something it does not have.
- `clients/typescript/` is the TypeScript client for the server, and only a client: it speaks the HTTP API, has no
  runtime dependency, and parses the event stream itself. A capability the client needs is an endpoint on the server
  first, never a shortcut through the SDK.
- `clients/vscode/` is the VS Code face of that server, and only a client: a webview chat that bundles the TypeScript
  client's source and speaks HTTP, never the SDK or the agent. The token, the server's process and every editor action
  live in the extension host; the webview posts messages and receives state. It also must not re-implement the event
  translation, sessions, or models — a missing capability is a server endpoint, then a TypeScript client method.
  `docs/internal/vscode.md` has the map and the rules its tests pin.
- `clients/desktop/` is the gateway's page in an Electron shell, and only a client: it builds `clients/gateway` in
  its app mode and adds a server list and a token kept in the platform's key store (Electron `safeStorage` where it is
  a real key store; a desktop platform with no key store gets a `0600` file). It carries the token as a bearer and the
  socket's token as a subprotocol; the gateway side is only the `app://-` origin (`Settings.allowed_origins`,
  `--client-origin`, only with a token), CORS and the WebSocket token.
- `clients/mobile/` is a thin Capacitor WebView shell, and only a client: `web/index.html` is a server list, and
  opening one loads the gateway's own page at the gateway's origin, so its sign-in cookie and same-origin fetches and
  socket need no native token store, no CORS and no WebSocket token. It keeps `{url, name}` only, never a token, and
  its only native code is `MainActivity`'s Back-to-the-list. `docs/internal/clients-app.md` has both maps and rules.
- Keep Zett application vocabulary (artifacts, tags, cards, channels, scheduled
  tasks) out of this repository. ZettCode is a coding agent, not a host app.

## Tooling

- Python 3.10+ and `uv` for dependency management; Ruff for formatting and
  linting with `line-length = 120`, and mypy for the shipped code under each `packages/*/src`,
  `packages/zettcode/perf`, and the release helper in `.github/scripts`. Both tools
  target 3.10 and CI runs 3.10 through 3.15, so
  keep the source free of newer syntax and standard-library APIs; the version shims live in
  `packages/zettcode-engine/src/zettcode/_compat.py`.
- Run `make check` while working: it compares the tree with where the branch left `main` (`BASE=…` picks another
  ref) and runs only what the change touches — Ruff, mypy and the Python suites for `packages/`, the
  TypeScript client for `clients/typescript/`, the extension for either JavaScript client, the two shells for their
  own directories (a page-only change is caught by `gateway-ui`'s app build), and nothing for a guide-only edit.
  `make test` runs every distribution's suite at once, each in its own process with that package's pytest
  configuration; the largest suites also split their tests across xdist workers, and `TEST_JOBS=1` restores the
  one-at-a-time run. A bare `pytest`
  at the root is refused (its conftest says why). Each package also has its own `Makefile` (`test`, `lint`,
  `typecheck`) for the days one distribution is all that changed: `make -C packages/zettcode-tui test`.
  Run `make check-all` before handing work over; CI runs only the suites a pull request's diff needs — `packages/`,
  `support/`, `conftest.py`, `uv.lock` and the root `pyproject.toml` for the Python gate, `clients/<name>/` for a
  client, and
  everything for the `Makefile` or a workflow — so a full run
  does not have to happen on every edit. Run `make smoke` when packaging changes so both console scripts are exercised
  from the built wheel. `make vscode`
  runs the extension's type-check, jsdom tests and build on its own, and `make vscode-package` writes a `.vsix`.
  `make desktop` and `make mobile` do the same for the two apps; `make desktop-package` writes the installers,
  `make mobile-apk` builds the debug APK (needs the Android SDK), and `make package` does both.
- Node 20+ builds every JavaScript client. `clients/typescript` is dependency-free at runtime; `clients/vscode`
  has dev dependencies only (esbuild, TypeScript, jsdom) and bundles everything it runs into `dist/`;
  `clients/desktop` adds Electron and electron-builder, and `clients/mobile` Capacitor and the Android project. The
  Android APK is not built in CI: it needs an SDK, and `make mobile` only checks the Capacitor config and copies
  `web/` into the native project.
- Run `make hooks` once per checkout: the installed pre-commit hook runs mypy
  and refuses a commit that does not type-check. Keep `make check-all` green rather
  than bypassing the hook.
- Tests must never write into the checkout or into `~/.zettcode`. Use temporary
  directories and pass them explicitly.
- `docs/internal/invariants.md` lists the rules the code depends on but types do
  not enforce, each marked done with the test that pins it or todo with what is
  missing. Adding a load-bearing rule means adding a row and a test; breaking
  one means the cited test fails, so keep the marks honest.
- `docs/` is the published user guide (VitePress, English at `/` and Chinese at
  `/zh/`); `docs/internal/` is ours and is excluded from the site. Keep
  implementation detail in `docs/internal/`, and write the guide for someone
  using the program.
- The terminal layer runs on POSIX and on Windows. The platform split lives in
  `tui/console.py`: `PosixConsole` uses `termios`/`tty`, `WindowsConsole` clears
  the console's cooked input flags and turns on virtual-terminal input, so the
  decoder and renderer stay platform-free. Keep the `termios`/`tty` imports
  inside the POSIX methods, keep the module importable on a machine with no
  console, and remember that a Windows console handle cannot be watched with
  `add_reader` — `AsyncInput` falls back to a reader thread there.

## Merging pull requests

- A one-commit pull request lands with
  `gh pr merge <n> --squash --delete-branch`: GitHub appends ` (#<n>)` to the
  generated subject, which is the `… (#28)` style the history is written in.
- A multi-commit pull request lands with `--rebase`. Rebase merge never adds the
  number, so before merging append ` (#<n>)` to the tip commit's subject (amend
  it and force-push the branch with `--force-with-lease`) to keep the pull
  request named in `git log`.

## Releases

- The version lives in `packages/zettcode-engine/src/zettcode/version.py`; every distribution's `pyproject.toml` asks
  hatchling to read it from there, and a release is a commit that sets it plus a `v<version>` tag. The release
  workflow reads the same file, refuses to publish when the tag and it disagree, and publishes every distribution in
  the order `.github/scripts/release_order.py` generates.
- **One version for everything this repository publishes**, the plugins included. A plugin keeps a literal
  `__version__` in its `__init__.py` (a wheel has to build from its sdist, where the engine's file is not there) and
  every requirement on one of our own distributions carries `>=<version>,<next minor>`, so the number lives in more
  than one place and is held together by `.github/scripts/versions.py`: `--check` reports every disagreement — the
  test `packages/zettcode/tests/test_versions.py` and a step of `release.yml` both run it — and
  `make version VERSION=x.y.z` writes the version into all of them and re-locks. A release starts with that command;
  never bump `version.py` alone.
- A plugin in `packages/` still has a tag of its own — `<name>-v<version>`, the plugin's entry-point name or its
  directory, or a manual run of `release-packages.yml` — but its version is the program's, and it is published after
  the program's tag rather than before (it requires the `zettcode-plugin-api` that tag publishes). The workflow
  publishes only versions PyPI does not already have, so a re-run is a no-op; adding a package needs a
  `pyproject.toml` and nothing in the workflow.
- Publishing requires the `PYPI_API_TOKEN` repository secret; see `RELEASING.md`.
- When `zett-agent` is released, raise the `zett-agent` floor in the same change — the dependency is a range
  (`>=<release>,<next minor>`, the ceiling taken from the release's own minor: 0.3.1 takes `<0.4`) in every
  `packages/*/pyproject.toml` that declares it, never an exact pin, because zettcode shares that dependency with other
  tools. Nothing here compares those floors — `test_versions.py` and `.github/scripts/versions.py` read our own
  distributions only — and the newer release still satisfies the old range, so a file left behind does not fail in this
  checkout: it ships a wheel whose floor admits the old release, and the reader's environment resolves it. Check that
  `grep -rn '"zett-agent' packages/*/pyproject.toml` prints one line per declaring file and the same floor — then
  re-lock, and run `make check` before the pull request.
