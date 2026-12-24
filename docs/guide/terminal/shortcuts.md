# Shortcuts & Interactions

Keyboard and mouse reference for the terminal interface, plus power-user interactions.

The composer uses Readline bindings. Focus determines key ownership: inside a panel, `Enter` confirms and `Esc` closes the panel.

## Keyboard reference

### Sending and completion

| Key | Action |
| --- | --- |
| <kbd>Enter</kbd> | Send draft or run slash command. |
| <kbd>Alt</kbd>+<kbd>Enter</kbd>, <kbd>Shift</kbd>+<kbd>Enter</kbd> | Insert a newline (`Alt+Enter` works everywhere; `Shift+Enter` requires terminal support). |
| <kbd>Tab</kbd> / <kbd>Shift</kbd>+<kbd>Tab</kbd> | Complete slash command or accept highlighted panel/menu row. |

### Editing

| Key | Action |
| --- | --- |
| <kbd>Ctrl</kbd>+<kbd>A</kbd> / <kbd>Ctrl</kbd>+<kbd>E</kbd>, <kbd>Home</kbd> / <kbd>End</kbd> | Start / end of line. |
| <kbd>Ctrl</kbd>+<kbd>B</kbd> / <kbd>Ctrl</kbd>+<kbd>F</kbd>, <kbd>←</kbd> / <kbd>→</kbd> | Move one character. |
| <kbd>Alt</kbd>+<kbd>B</kbd> / <kbd>Alt</kbd>+<kbd>F</kbd>, <kbd>Ctrl</kbd>+<kbd>←</kbd> / <kbd>Ctrl</kbd>+<kbd>→</kbd> | Move one word. |
| <kbd>Ctrl</kbd>+<kbd>Home</kbd> / <kbd>Ctrl</kbd>+<kbd>End</kbd>, <kbd>Alt</kbd>+<kbd>&lt;</kbd> / <kbd>Alt</kbd>+<kbd>&gt;</kbd> | Start / end of draft. |
| <kbd>Ctrl</kbd>+<kbd>U</kbd> / <kbd>Ctrl</kbd>+<kbd>K</kbd> | Delete to start / end of line. |
| <kbd>Ctrl</kbd>+<kbd>W</kbd> / <kbd>Alt</kbd>+<kbd>Backspace</kbd>, <kbd>Alt</kbd>+<kbd>D</kbd> | Delete previous / next word. |
| <kbd>Ctrl</kbd>+<kbd>Z</kbd> / <kbd>Ctrl</kbd>+<kbd>_</kbd> | Undo last edit. |
| <kbd>↑</kbd> / <kbd>↓</kbd> | Move across draft lines, then through input history. |
| <kbd>Ctrl</kbd>+<kbd>P</kbd> / <kbd>Ctrl</kbd>+<kbd>N</kbd> | Walk input history directly. |
| <kbd>Ctrl</kbd>+<kbd>R</kbd> | Reverse-search input history. |

### Navigation and shell control

| Key | Action |
| --- | --- |
| <kbd>Ctrl</kbd>+<kbd>C</kbd> | Copy and clear selection; if none, stop running request; if idle, clear draft. |
| <kbd>Ctrl</kbd>+<kbd>D</kbd> | Exit ZettCode from wherever focus sits: the sidebar, the conversation, or the right panel; a text field in an open page keeps it for delete-forward. It asks first when background sessions are working. Rebind it with `/keybinds`. |
| <kbd>Ctrl</kbd>+<kbd>L</kbd> | Redraw screen. |
| <kbd>Ctrl</kbd>+<kbd>T</kbd> | Expand or collapse the newest thinking block. |
| <kbd>Ctrl</kbd>+<kbd>O</kbd> | Fold or expand tool call output across the conversation. |
| <kbd>Ctrl</kbd>+<kbd>V</kbd> | Attach clipboard image (`[image #N]`). Use terminal paste for text. |
| <kbd>Page Up</kbd> / <kbd>Page Down</kbd> | Scroll transcript while keeping composer focused. |
| <kbd>Alt</kbd>+<kbd>↑</kbd> / <kbd>Alt</kbd>+<kbd>↓</kbd> (or <kbd>Ctrl</kbd>+<kbd>↑</kbd> / <kbd>Ctrl</kbd>+<kbd>↓</kbd>) | Jump to previous/next message addressed to this session (yours, or one another session or external sender sent); when follow-ups are queued, walk that list instead. |
| <kbd>Esc</kbd> | Return to bottom, close panel/menu, release highlighted follow-up, or stop running request. |

### While a request runs

`Option` (`⌥`) on macOS corresponds to `Alt` on Linux/Windows.

| Key | Action |
| --- | --- |
| <kbd>Enter</kbd> | Prompt for Follow up vs Steer (or confirm highlighted choice). |
| <kbd>F</kbd> / <kbd>S</kbd> | Choose **Follow up** or **Steer** directly (`Esc` keeps draft). |
| <kbd>Option</kbd>+<kbd>↑</kbd> / <kbd>Option</kbd>+<kbd>↓</kbd> | Enter follow-up queue, or reorder the highlighted follow-up up/down. |
| <kbd>↑</kbd> / <kbd>↓</kbd> | Move highlight within follow-ups (`↓` past last item returns to composer). |
| <kbd>Enter</kbd> (on follow-up) | Pull follow-up back into composer to edit; resending restores its position. |
| <kbd>Delete</kbd> / <kbd>Backspace</kbd> (on follow-up) | Remove highlighted follow-up. |
| <kbd>Esc</kbd> | Release follow-up highlight; otherwise stop request (queued follow-ups are held). |

### Answering model questions

| Key | Action |
| --- | --- |
| <kbd>↑</kbd> / <kbd>↓</kbd> | Move through offered choices. |
| <kbd>Enter</kbd> | Select, toggle, finish multi-choice, or send typed answer. |
| Typing | Switches to custom answer input (choices fold away; `↑`/`↓` restores them). |
| <kbd>Esc</kbd>, <kbd>Ctrl</kbd>+<kbd>C</kbd> | Decline and notify the model. |

### Mouse

| Action | Effect |
| --- | --- |
| Wheel | Scroll transcript (`transcript.mouse_scroll_speed` adjusts speed). |
| Left-click foldable header or content row | Toggle fold on release (requires no movement and no modifiers). |
| Drag in transcript, panel, header, or status line | Select and copy on release (dragging past the edge extends selection). |
| Double-click | Select and copy the full row without re-toggling a fold. |
| <kbd>Shift</kbd>+click | Extend current selection. |

Hold your terminal's native modifier (usually <kbd>Shift</kbd> or <kbd>Option</kbd>/<kbd>Alt</kbd>) to bypass ZettCode and use terminal-native selection.

## Typing while a request runs {#typing-while-running}

Submitting a message while the model is working prompts you to choose how to deliver it:

```text
You sent a message while ZettCode is working. What should it do?

› then open a pull request

▸ 1. Follow up  send it after this request finishes (f)
  2. Steer      hand it to the agent now; it replaces the rest of the current task (s)

enter choose · f follow up · s steer · esc keep editing the draft
```

When only one option is valid (for example, `/compact` cannot steer), ZettCode queues it without prompting.

- **Steer (`↳ steer`)**: Queues up to 8 steering instructions. The agent reads them at its next safe point and abandons the remainder of the current task without undoing prior edits. Once read by the agent, a steer cannot be modified.
- **Follow up (`• follow-up`)**: Queues up to 8 messages sent sequentially after the current turn completes cleanly. You can reorder, edit, or delete queued follow-ups using the keys above.

Stopping a request with `Esc` holds queued follow-ups (`held until your next reply completes`) instead of discarding or firing them. Switching sessions with `/new`, `/resume`, or `/fork` returns queued follow-ups and unread steers to the composer as draft text.

## Side questions (`/btw`)

`/btw <question>` answers a one-off question in a scrollable panel below the composer. It starts immediately, even during a main turn, and sees the conversation history saved so far. Its tools can only read and search files.

- Only one side question can run at a time. The next question replaces the finished answer.
- Neither the question nor the answer is saved or added to the transcript. The request can still incur provider charges, but does not change the main conversation's context or usage totals.
- Press `Esc` to close the panel and cancel any side answer still streaming, without stopping the main turn.
- `Ctrl+C` stops the main turn first if one is running, or stops the side answer otherwise. Clearing, switching sessions, or quitting removes the panel and stops any side question still running.

## Images and large pastes

- **Images**: Press `Ctrl+V` to read an image from the clipboard (PNG, JPEG, WebP, GIF) and insert an `[image #N]` chip inline with your text. Over `ssh`, the remote process cannot read your local clipboard — copy the file to the server and reference it with `@path`. Restored sessions display the chip placeholder rather than the image. Models with `multimodal = false` reject image attachments (see [Models](/guide/config/models)).
- **Large pastes**: Pasting more than 512 characters (or text taller than the composer) collapses into a `[pasted text N chars]` chip. Press `Backspace` to delete the whole chip; the full text is expanded on send.

## Copying over `ssh` {#copying-over-ssh}

On remote servers, selections copy to your local machine via OSC 52; the confirmation pill displays `sent` because ZettCode cannot verify terminal acceptance.

- If X11/display forwarding makes the server clipboard the right target, set `ZETTCODE_CLIPBOARD=system`.
- If your terminal ignores OSC 52, hold its native modifier (<kbd>Shift</kbd> or <kbd>Option</kbd>) and drag to copy.
