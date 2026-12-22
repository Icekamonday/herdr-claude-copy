# herdr-claude-copy

A Herdr plugin that copies the blocks of Claude Code's answers as Claude wrote them, or puts their commands in Claude's prompt box or in a shell of the tab.

![The picker copies the code blocks of an answer, then puts them in Claude's prompt box](docs/demo-copy.gif)

In this demo, `c` marks the three code blocks of the answer. `Enter` copies them, and a paste into the shell beside Claude shows them with no indent. Then `!` puts them in Claude's prompt box, behind one `!`.

A mouse copy takes the screen grid. Claude Code draws a code block two columns in and wraps it at the width of the pane, so the copy keeps that indent and a break in each long line. The picker reads the answers from the session's transcript instead.

## Requirements

- Herdr 0.9.0 or later, on Linux. The wake of a run needs Linux 5.3 or later. The `*` and `v` keys ask Herdr which process runs in each shell, and were checked on Herdr 0.9.3 only. So was the reply of Herdr to a toast, which tells the picker whether the toast showed.
- Python 3.10 or later at `/usr/bin/python3`, with no other package. If Pygments is installed for that Python, the picker colours the code.
- `script` of util-linux, for the `*` key.

## Install

```sh
herdr plugin install Icekamonday/herdr-claude-copy
```

On Herdr 0.9.4 or later, `herdr plugin update herdr-claude-copy` updates the plugin. On an older Herdr, run the install command again.

A plugin manifest can't declare a key, so add the binding to `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+y"
type = "shell"
command = "herdr plugin action invoke pick --plugin herdr-claude-copy"
description = "copy a block of Claude's last answers"
```

Then reload the configuration with `herdr server reload-config`.

The picker says what it did in a Herdr toast, which shows only with `delivery = "herdr"` under `[ui.toast]` in the same file. If Herdr shows no toast, the popup keeps the line on screen for a second, or until you press a key after a refusal. `~/.local/state/herdr-claude-copy/picker.log` says why the toast didn't show.

## Use

Press `prefix+y` in a tab that runs Claude Code. The picker opens on the last answer, with the cursor on its first code block. As with `/copy`, an answer is the last message that Claude writes in a turn, without the words that it writes between two tools. Press `w` to see every message of the turn, with a dashed rule between two messages, and `w` again to see the last one alone. The rule is never copied: `A` copies the messages as Claude wrote them.

When Claude puts a plan under review, Claude Code can show it in a side pane, and the answer then says only that the plan is there. The picker gives the plan a page of its own, right after the answer of the turn that last wrote it. So the picker opens on the plan until Claude answers in a later turn, and `p` goes back to the plan after that. The top line reads `plan` in place of `answer`, and `A` copies the whole plan. The picker reads the plan in `plans/<session id>-drafts/plan-for-review.md`, beside the `projects` directory. If the picker doesn't find that file, it takes the plan from the transcript, and the top line says so. A plan of plan mode gets the same page, with the text that Claude submitted: the picker doesn't read its file.

| Key | Action |
|---|---|
| `j` `k` or `↓` `↑`, `Tab` `Shift+Tab` | next or previous block, or block of code |
| `g` `G` | first or last block |
| `Space`, `a`, `c` | mark the block at the cursor, every block, or every block of code |
| `Enter` | copy the marked blocks, else the block at the cursor |
| `!` | copy their shell code behind one `!`, and put it in Claude's prompt box |
| `$` | copy their code for a shell, with no `!` |
| `*` | put their shell code in a free shell of the tab, as a run of one step per block |
| `v` | put their code in a free shell of the tab, as `$` copies it |
| `A` | copy the whole answer, or the whole plan, as written, and quit |
| `p` `n` or `←` `→` | previous or next page: an answer, or the plan of the session |
| `w` | every message of the turn, or its last one alone |
| `Ctrl+D` `Ctrl+U` | scroll half a page |
| `?`, `q` `Esc` | every key, quit |

The picker works with the keyboard alone, and a click does nothing.

The copy goes out as an OSC 52 sequence, which Herdr turns into a clipboard write. The picker finds the session by the title of its pane, which Claude Code sets to the session name, then by the session id that Herdr holds. If the title names no session, the session id decides alone: with `CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1`, for example, the pane keeps the title that the shell set. Claude Code names a session only after a prompt that you type, so a session that another session prompts keeps the title "Claude Code". If Herdr holds no session id for it, the picker takes the only transcript of the project that has no name and changed in the last day. If nothing works, name the session with `/rename`.

The plugin doesn't need the Claude Code integration of Herdr. Without it, the picker finds a session by the title of its pane alone, and can miss a session that `/cd` moved to another project.

## Run the blocks in a shell of the tab

![Two blocks run in the shell beside Claude, and Claude hears of the run](docs/demo-run.gif)

The `*` key puts the shell blocks of the selection in a free shell of the tab, as a run of one step per block, and sends no Enter. A free shell is a pane of the tab with no agent, whose shell is at its prompt with nothing typed: the one you stand in, else the first.

The `v` key puts the code that `$` copies in the free shell as it is, and sends no Enter either. It starts no run: no step, no log, and no wake of Claude. It skips a busy shell or a typed line as `*` does, and takes only bash, zsh or fish. Their line editors hold a bracketed paste until your Enter. Another shell, such as dash, takes each newline of the paste as an Enter and runs the lines as they arrive. Bash does the same if you turned bracketed paste off: use `$` there instead.

The shell shows the blocks as they will run, behind the script of the run:

```sh
sh ~/.local/state/herdr-claude-copy/runs/2026-10-28-3/run <<'END_OF_STEPS'
# ---- step 1
make test
# ---- step 2
git status
END_OF_STEPS
```

Read the blocks, edit them if you want, and press Enter to start the run. Each block runs under `script`, in the shell of the pane and not in `$SHELL`, with the directory of its step in `STEP_DIR`:

```
runs/2026-10-28-3/
  run          the script of the run
  job          the agent, the shell, the steps, and when each step starts and ends
  1.sh         the first block
  1/tty.log    what the first block wrote to the terminal
  1/tty.txt    the same output as plain text, once the run is over
  summary      how each step ended, and the last lines of its output
  wake.log     how the wake of Claude went
```

A tool that writes its own log can write it into `$STEP_DIR`. A step has a terminal, so the run sets `PAGER`, `GIT_PAGER`, `MANPAGER` and `SYSTEMD_PAGER` to `cat`: no pager waits for your keys. A step that fails doesn't stop the run, since its status is often the answer. `Ctrl+C` stops the step and the rest of the run. At the end of a run, the shell lists each step with `✔` or `✘`, in color unless `NO_COLOR` is set. A run starts once: if you type the same text again from the history, press `*` again instead. `bin/running.py` states the format of `job`.

The run is a heredoc, and it goes out as a bracketed paste, as for the `!` key. So the key takes only bash or zsh. Fish reads no heredoc. Dash and the other shells read no bracketed paste: they take its markers as text, and the run wouldn't start. The key refuses a shell named `sh` too, since that name doesn't tell dash from bash. Bash 5.1 and zsh turn bracketed paste on by default. If your shell has it off, nothing runs before your Enter either, but you can't edit the lines, and a tab in a block triggers completion.

Herdr doesn't report where the cursor is, so the picker reads the last line on the screen of the shell. If that line doesn't end with `$`, `#`, `%`, `>` or `❯`, you may be typing a command there, and the key tries the next free shell. It never skips the shell you stand in: there, or when no other shell is free, it does nothing and names the pane to clear. If your prompt ends with another character, or shows text on its right, the key never takes that shell.

When the run is over, Claude hears of it: a waiter types into Claude's prompt box how each step ended and where its files are, and sends it. The run is over after its last step, after a `Ctrl+C`, or when its shell closes. The run starts the waiter before its first step, in a session of its own, so the waiter outlives both a `Ctrl+C` and the shell.

Before the wake, the waiter writes `tty.txt` for each step: its `tty.log` without the header and the footer of `script`, the color codes and the other control characters. Then it writes `summary`: one line per step with its status, then the last lines of its output, all in about 2 KB. The steps that failed, or whose shell closed, take their share of the 2 KB first. The wake asks Claude to read `summary` first, and the other files only if `summary` doesn't answer.

The waiter types only into a box that can take a line. Claude must not be working or waiting on a dialog, and the box must be on screen, empty and not in shell mode. A prompt suggestion of Claude Code counts as empty. The waiter reads the pane of Claude even when its tab isn't displayed, so you can switch to another space during the run. If the box can't take the line, the waiter looks again every 2 seconds. It gives up 24 hours after the end of the run, or when the pane of Claude closes or no longer runs Claude. To cancel a wake, create the file `no-wake` in the directory of the run: the run shows the command when it ends. `wake.log` says how the wake went.

If two runs of one Claude end together, the second wake waits for the turn that the first one starts. For that, each waiter takes a lock on the pane of Claude: an empty file `wake-<pane id>.lock` in `~/.local/state/herdr-claude-copy/`, next to `runs/`. These files are harmless, and you can delete them when no run is waiting.

## Rebind the keys

To give an action another key, write one `action = key` line per binding in `~/.config/herdr-claude-copy/keys`, or in `$XDG_CONFIG_HOME/herdr-claude-copy/keys` if you set that variable:

```
# the paste on ù, the help on h
paste = ù
help = h
```

A key is one printable character, such as `ù` in a UTF-8 terminal, and its case counts. It replaces the letter of the action: after `paste = ù`, `v` does nothing. The named keys keep their action: the arrows, `Tab`, `Shift+Tab`, `Home`, `End`, the Page keys, `Enter`, `Esc`, `Space`, `Ctrl+D` and `Ctrl+U`. An action with no letter can take one beside its named keys. A line that starts with `#` is a comment, and `run = #` binds `#`.

| Actions | Letters by default |
|---|---|
| `down` `up` | `j` `k` |
| `code-next` `code-previous` | none, `Tab` `Shift+Tab` only |
| `first` `last` | `g` `G` |
| `previous` `next` | `p` `n` |
| `mark` `all` `code` | none, `Space` only; `a`; `c` |
| `copy` `answer` | none, `Enter` only; `A` |
| `claude` `shell` `run` `paste` | `!` `$` `*` `v` |
| `every` | `w` |
| `page-down` `page-up` | none, `Ctrl+D` `Ctrl+U` only |
| `help` `quit` | `?` `q` |

The picker reads the file when it opens, and the help and the footer show the keys as you bound them. To swap two keys, bind both: `down = k` and `up = j`.

If a line is wrong, the picker refuses the whole file and uses the default keys. A line is wrong if it names no action of the table, binds an action twice, or gives a key that isn't one printable character. A key that another action holds is wrong too. The picker names the line and the fault at the bottom of the screen until the first key, and at the top of the help.

## A session in a container

The picker reads the transcripts under `~/.claude/projects`, or `$CLAUDE_CONFIG_DIR/projects`. A Claude Code that runs in a container writes them in another directory. Add that directory to `~/.config/herdr-claude-copy/sources`, one per line:

```
# projects directory                 payload directory (optional)
~/containers/app/.claude/projects
```

Each line adds to the host directory, and never replaces it. The picker reads the plans of such a session in the `plans` directory beside its projects directory. The optional second word names a directory where a status line hook saves the payload of each session, as `<session id>.raw.json`.

## Security

- The `!` key puts the code in Claude's prompt box and sends no Enter. It refuses a box that holds a typed line or is in shell mode, and replaces a prompt suggestion of Claude Code, the grey text that typing dismisses. When you press Enter, Claude Code runs the text in a shell with your rights, so read it first. The picker removes control characters from the text, so an answer can't end the paste early and send a line.
- The `*` key puts the code in a shell and sends no Enter. When you press Enter, the shell runs the blocks with your rights, so read them first. The picker removes control characters from the blocks, as for the `!` key.
- The `v` key puts the code in bash, zsh or fish and sends no Enter, without the control characters. When you press Enter, the shell runs the code with your rights, so read it first. If bracketed paste is off in that shell, each line runs as it arrives.
- The wake that the waiter types into Claude's prompt box holds the name of the run, the status of each step and the directory of the run. It never holds what a step wrote, since Claude reads the prompt box as your words. Claude reads what a step wrote in `summary` and the other files of the run, as the output of a tool.
- `script` follows a link planted at the path of its log. If your agent can write the runs directory, it can plant one and make the shell write over another of your files. The waiter writes `tty.txt`, `summary` and `wake.log` only as new files, and never through a link. If your agent can write the directory above, it can also hold the lock of a wake and keep Claude from hearing of its runs. Check that the sandbox of your agent can't write `~/.local/state/herdr-claude-copy`.
- Herdr doesn't review or sandbox plugins. This one reads your Claude Code transcripts and plans, and drives panes through the Herdr socket: read `bin/` before you install it.

## Development

`python3 tests/test_copy.py` runs the tests, with no Herdr server. `docs/drift.md` names the code that this plugin shares with a private Herdr setup, and `docs/demo.md` is the script of the demo.

## License

MIT, see `LICENSE`.
