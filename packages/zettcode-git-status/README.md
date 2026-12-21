# zettcode-git-status

A ZettCode plugin: shows the current git branch and the uncommitted added and removed line counts in the header or
status line, for example:

     feat/git-status-plugin  +128 -17

The branch is shown in muted text; `+N` uses the theme's addition colour and `-N` its deletion colour. Changed lines
are counted inside the session workspace: tracked files against `HEAD`, staged and unstaged alike, plus untracked
non-ignored text files as additions; binaries are skipped, and the untracked scan stops after 2000 files or 4 MiB read
(`MAX_UNTRACKED_FILES`, `MAX_UNTRACKED_BYTES`). Outside a git repository the segment takes no room. On a detached
`HEAD` the short commit hash stands in for the branch.

## Settings

Configure the placement under `[plugins.git-status]` in `config.toml`. Every key is optional:

```toml
[plugins.git-status]
position = "header"        # "header" or "status" (also accepts "statusline")
side = "left"              # "left" or "right"
branch_width = 20          # most columns the branch name takes before an ellipsis
icon = ""                 # Nerd Font git-branch mark; "⑂" works without a Nerd Font, "" hides it
refresh_seconds = 2.0      # how long one git reading is reused while the screen is redrawn
timeout_seconds = 1.5      # one shared deadline for the reading, also bounding a paint's stall
show_diff = true           # false shows the branch alone
```

A turn ending or the terminal window regaining focus refreshes the reading immediately, so edits made by the agent
show on the next paint. The reading runs synchronously on paint under its single `timeout_seconds` deadline, so a slow
repository can delay a frame by at most that long; lower it if needed. The segment is drawn on the shared header or
status row, not a `/statusline` switch; use `[plugins] disable = ["git-status"]` to turn it off.

## Install

ZettCode carries this plugin as an extra, so one command installs both into the same environment:

    pip install "zettcode[git-status]"

or, with `uv tool`:

    uv tool install "zettcode[git-status]"

`pip install zettcode-git-status` beside an installed ZettCode is the same thing. Restart afterwards. From a checkout
of this repository:

    uv tool install --force --with ./packages/zettcode-git-status zettcode

## Releasing

The version is `__version__` in `src/zettcode/git_status/__init__.py`. Set it, commit, then tag and push (the tag
names the version you just set):

    git tag git-status-v0.6.1
    git push origin git-status-v0.6.1

`.github/workflows/release-packages.yml` releases every plugin in this repository, this one included: it reads the
version from the package and asks PyPI, so a version PyPI already has is skipped rather than failing. The tag is
`<name>-v<version>`, where the name is `git-status` (the plugin's entry-point name) or `zettcode-git-status` (its
directory).

## Test

The plugin is a member of this repository's uv workspace, so it is developed and tested in the one environment the
workspace syncs. From the repository root:

    make test                                            # the program and every plugin
    uv run pytest packages/zettcode-git-status/tests     # this plugin alone
