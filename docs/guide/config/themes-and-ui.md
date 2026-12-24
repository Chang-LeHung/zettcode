# Themes and UI

Customize ZettCode's colour palette, header and status line visibility, and terminal pet.

## Themes and palettes {#themes}

Without an explicit theme, ZettCode detects your terminal's background and selects its built-in dark or light palette while leaving the page background to the terminal.

### Built-in palettes {#builtin-palettes}

Sixteen named palettes ship with ZettCode:

| Dark | Light |
| --- | --- |
| `catppuccin-mocha`, `tokyo-night`, `nord`, `gruvbox-dark`, `rose-pine`, `kanagawa`, `dracula`, `one-dark`, `solarized-dark`, `github-dimmed`, `ayu-mirage` | `catppuccin-latte`, `rose-pine-dawn`, `gruvbox-light`, `solarized-light`, `github-light` |

- Run `/theme <name>` (for example, `/theme nord`) to switch immediately.
- Type `/theme ` (with a trailing space) to open the menu and live-preview palettes with `↑` / `↓`. Press `Enter` to keep a palette or `Esc` to revert.
- Named palettes (including explicit `dark` and `light`) paint their own page background.
- Confirming a palette writes `theme = "<name>"` under `[ui]` in `~/.zettcode/config.toml` so future sessions start in that palette without flashing:

```toml
[ui]
theme = "nord"
```

### Sidebar and Bot panel icons {#icons}

The workspace sidebar and Bot panels use Nerd Font icons (VS Code Codicons, Font Awesome and Octicons, matching the `git-status` plugin) by default. If your terminal font does not include Nerd Font glyphs, switch to the 1-cell Unicode fallback under `[ui]` in `~/.zettcode/config.toml`:

```toml
[ui]
icons = "unicode"   # "nerd" (default) or "unicode"
```

### Custom palettes {#custom-palettes}

Create `~/.zettcode/themes/<name>.toml` (using letters, digits, `.`, `_`, or `-`) to add a palette to `/theme` without restarting. Include an optional `description` shown in the menu:

```toml
description = "warm and low-contrast"
base = "dark"            # fallback for omitted keys

[ui]
surface_alt = "#3a322b"          # omit `background` to keep the terminal background
accent = "#e0a458"
```

A file matching a shipped palette's name overrides that palette (except `dark` and `light`, which cannot be replaced).

### Persistent override (`theme.toml`) {#theme-toml}

To layer custom colours over whichever palette is active, create `~/.zettcode/theme.toml`. This is a separate file—do not put these sections in `config.toml`:

```toml
base = "dark"                  # dark or light; defaults to dark

[ui]
accent = "#a7c080"
accent_bright = "#83c092"
surface_side = "#393a44"       # background for /btw messages
surface_peer = "#313244"       # background for messages between sessions
# background = "#232a2e"      # leave commented to use the terminal background

[tools]
read = "#89b4fa"
shell = "#fab387"
web-search = "#89b4fa"     # provider-hosted web search role
ask-user = "#89b4fa"       # interactive user question row

[code]
keyword = "#e58fa8"
string = "#9bddad"
comment = "#6d7a70"
number = "#d8b46a"
function = "#7fb7d8"
builtin = "#b8a6e0"
inline = "#9bddad"            # Markdown `inline code`
```

Only specified keys change; omitted keys inherit from `base` or `[ui] theme`. `theme.toml` overrides automatic light/dark detection, while `/theme` can still switch palettes during a run.

### Colour keys reference

| Section | Keys |
| --- | --- |
| `ui` | `background`, `surface`, `surface_alt`, `surface_side`, `surface_peer`, `text`, `muted`, `subtle`, `accent`, `accent_bright`, `warning`, `error`, `diff_added`, `diff_removed`, `diff_added_fill`, `diff_removed_fill`, `diff_added_emphasis_fill`, `diff_removed_emphasis_fill`, `border`, `focus`, `selection` |
| `tools` | `read`, `search`, `image`, `write`, `delete`, `shell`, `plan`, `subagent`, `message`, `web-search`, `ask-user` |
| `code` | `inline`, `text`, `keyword`, `string`, `comment`, `number`, `function`, `builtin`, `operator`, `punctuator` |

- Use quoted six-digit hex strings (`"#83c092"`). Do not use colour names, three-digit hex, or `"None"`—omit `background` to preserve transparency.
- Omitted `diff_added` / `diff_removed` follow `accent` / `error`. Omitted `diff_*_fill` and `diff_*_emphasis_fill` blend automatically from those line colours for line and word-level diff highlights.

## Status line {#status-line}

The status line shows activity and session metrics on the left and rotating keyboard hints on the right:

| Piece | Meaning |
| --- | --- |
| `●` / blinking `✦` | Idle vs. request in progress. |
| `ready`, `running` | Current state or transient notice. |
| `· deny`, `· safe`, `· full` | Active shell permission level (hidden when `ask`). |
| `↑18.4k ↓900` | Cumulative input and output tokens for this session. |
| `71.2% cached` | Share of input served from provider cache. |
| `74 tok/s` | Generated tokens per second. |
| `ctx 12.3%` | Latest request occupancy of the model's context window. |

### Customizing visible parts (`/statusline`)

Run `/statusline` to toggle individual parts of the header, status line, and turn summary:

![The /statusline panel: the header and the status line as the choices stand, then a switch for each named part](/screens/statusline.svg)

Use `↑` / `↓` to select a part, `←` / `→` to toggle it, and `Enter` to save (`Esc` cancels). You can also toggle from the command line (`/statusline hide ctx speed`, `/statusline show all`) or edit `[statusline]` in `~/.zettcode/config.toml`:

```toml
[statusline]
ctx = false
```

All parts are shown by default except `pet`, `turn-calls`, and `turn-tools` (default `false`). On narrow terminals, ZettCode drops `speed`, then `cache`, then `tokens`, keeping `ctx` visible. See [Configuration reference](/guide/config/reference) for the complete list of part names.

## The pet {#the-pet}

Enable the terminal companion by setting `pet = true` under `[statusline]` in `config.toml` or toggling `pet` in `/statusline`. Run `/pet` to choose among the thirteen pets, or `/pet <name>` (for example, `/pet whale`) to switch directly:

![The /pet panel: the thirteen pets on the left with the one out marked, and that pet on a stage at the right](/screens/pets.svg)

- Press `Enter` to confirm or `Esc` to restore the previous pet.
- Drag the pet with the mouse to reposition it; its coordinates save to `ui.pet_position` in `config.toml`.
- The pet is hidden automatically on terminals narrower than 80 columns.
