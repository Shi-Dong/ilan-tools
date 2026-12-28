# Ilan CLI reference

This is the complete behavioural reference for `ilan`: every command, flag, configuration key, and display rule. For an overview and a quick start, read the [README](../README.md) first.

Use `ilan -h` or `ilan --help` to list commands. Each task shortcut's summary explains what it does before naming its canonical `ilan task` command.

## Remote usage

To manage tasks on a centralized host from another machine, set `ILAN_SERVER_URL` on the client machine:

```bash
export ILAN_SERVER_URL=http://my-server:4526
ilan task ls          # queries the remote server
ilan task add -n fix-bug -d "Fix the crash"   # task runs on the remote host
```

When the env var is unset, `ilan` starts and talks to a local server as usual.

When connecting to a remote server, the CLI automatically checks whether the local and server ilan code are built from the same git commit. If they differ, a warning is printed with both commit hashes so you can decide whether to update.

## Pinning the server to one account

If several user accounts share one workdir (e.g. on a volume mounted with `noowners`), whichever account happens to run `ilan` first auto-starts the server — and the agents it spawns belong to that account, so the other accounts can't signal them (kills and replies fail with EPERM). To pin server startup to a single account, put that account's username in a `server.owner` file in the workdir:

```bash
echo alice > /path/to/workdir/server.owner
```

Any other account then refuses to start (or auto-start) a server against that workdir with a clear error, but can still talk to a running server normally. Remove the file to unpin.

## Task aliases

Every non-terminal task is automatically assigned a two-letter alias (e.g. `aa`, `sd`, `kl`) drawn from the characters `asdfghjkl`. Aliases are displayed in bold magenta in `ilan ls` and can be used in place of the full task name in any command:

```bash
ilan tail sd          # instead of: ilan tail fix-bug
ilan re sd "try v2"   # instead of: ilan re fix-bug "try v2"
ilan done sd
```

Aliases are assigned when a task is created. A `DONE` task releases its alias back to the pool; moving it back out with `undone` mints a fresh alias. A `DISCARDED` task instead *keeps* its alias — a discard is a recycle-bin entry you can restore, so it stays reachable by its short alias (e.g. `ilan undiscard sd`), and `undiscard` brings it back under that same handle. To pick a specific alias for an active task, use `ilan task alias NAME NEW_ALIAS` (or the `ilan alias` shorthand); the new alias must be two letters from `asdfghjkl` and not already taken by another task.

Task names must be at least 3 characters long (to avoid ambiguity with aliases), may only contain letters, digits, hyphens (`-`), and underscores (`_`), and may not be all digits (those are [task numbers](#task-numbers)). Aliases are not included in shell tab-completion. Tab-completion for `ilan reply` (and `ilan re`) only offers tasks that are not DONE or DISCARDED.

## Task numbers

Closing a task gives it a permanent number, shown before the alias in `ilan ls -a` and `ilan search`, and at the head of every `ilan latest` line:

```
1 fix-bug DONE
2 (sd) old-idea DISCARDED
(hf) write-docs WORKING
```

That number is the handle for bringing the task back, which matters most for `DONE` tasks: they release their alias, so the full name is otherwise the only way to name them.

```bash
ilan undone 1       # instead of: ilan undone fix-bug
ilan undiscard 2    # instead of: ilan undiscard old-idea
```

Numbers count up from 1 and are minted the first time a task reaches `DONE` or `DISCARDED`. A task then keeps its number for life, so one that is revived and closed again comes back under the same number, and no other task is given that number while the original still exists. Deleting a task with `ilan rm` gives up its number, which a later task may then be given.

`undone`, `undiscard`, and `reply` (including `re`) accept a number; other commands want a name or alias. Replying by number works after a task is reopened, but still fails while it is `DONE` or `DISCARDED`. Numbers are hidden while a task is active, since there is nothing to revive.

## Burnable tasks (`xxx-`)

Most tasks are worth keeping once they are closed. A quick question to an agent is not — and a closed task you will never revive is just noise in `ilan ls -a`. So a task whose name starts with `xxx-` is **burnable**: `ilan done` and `ilan discard` *delete* it and its data, exactly as `ilan rm` would, instead of parking it in the closed list.

Leave `-n` off `ilan add` and you get one, under a generated name:

```bash
$ ilan add -d "Check whether the flaky test still flakes"
Task xxx-cat-likes-fin added.
Burnable (xxx-…): ilan done / ilan discard will delete it. Rename it to keep it.

$ ilan done xxx-cat-likes-fin
Burnable task xxx-cat-likes-fin removed (name starts with xxx-).
```

To compose the initial instruction in your configured `editor`, use `ilan add -n task-name -e` (or `--editor`). `ilan add -e` creates a burnable task from the edited instruction. The buffer starts with a `%%` reminder naming the task (or describing a new burnable task). Lines starting with `%%` are removed before leading and trailing whitespace is stripped. This flag takes no argument and cannot combine with `-d`, `-f`, or a bare instruction. Empty or whitespace-only content is a successful no-op: no task is created. A failed or abandoned editor also creates no task, with a nonzero exit status. Surrounding whitespace is stripped; inner line breaks are preserved. Backend and `--max` flags work with `-e`.

Quicker still, give the instruction on its own. The bare form is `ilan add -d "…"` with no other flag allowed, so it always makes a burnable task on the default backend and its default model:

```bash
$ ilan add "Check whether the flaky test still flakes"
Task xxx-cat-likes-fin added.
Burnable (xxx-…): ilan done / ilan discard will delete it. Rename it to keep it.
```

`-n`, `-f`, `--claude` / `--codex` / `--gemini` and `--max` are all refused next to a bare instruction, in either order, with a pointer at the `-d` spelling where they combine. So `ilan add "…" --max` does not make a maxed burnable task; `ilan add -d "…" --max` does.

`ilan branch` works the same way — leave `-n` off and the child is burnable, which is what you usually want from a branch taken just to try something:

```bash
$ ilan branch fix-bug -d "Try the OAuth2 flow instead, as a spike"
Branched xxx-owl-naps-dune from fix-bug.
Burnable (xxx-…): ilan done / ilan discard will delete it. Rename it to keep it.
```

The quick form also works for branches: `ilan branch fix-bug "Try the OAuth2 flow instead, as a spike"` sends the same assignment as `-d` and creates a burnable child. A parent alias works too, for example `ilan branch sd "Explain the last failure"`. Like `ilan add "…"`, the bare instruction takes no flags: use `-d` or `-f` when naming the child with `-n`, and do not mix assignment sources. An empty or whitespace-only assignment is refused. The child inherits the parent's context and backend through the normal branch path; the parent continues independently.

The child's name is the only thing that decides: an unnamed branch off a keeper parent is burnable, and a `-n`-named child of a burnable parent is not.

Generated names read as a tiny sentence (`xxx-cat-likes-fin`, `xxx-owl-naps-dune`) so a nameless task is still something you can say out loud and pick out of a list.

Burnability lives in the name and nowhere else, so **renaming is how you change your mind** — in either direction:

```bash
ilan rename xxx-cat-likes-fin fix-flaky-test   # now a normal task: done closes it
ilan rename fix-flaky-test xxx-fix-flaky-test  # burnable again: done deletes it
```

Notes:

- The prefix is matched exactly. `xxx-foo` burns; `XXX-foo`, `xxxfoo`, and `my-xxx-foo` are ordinary tasks.
- You can name a task `xxx-…` yourself with `-n` (on `add` or `branch`); nothing about a generated name is special.
- Burning is a delete, so — like `ilan rm` — it takes the task's conversation log with it, mints no [number](#task-numbers), and re-parents any [branched](#branch-tree) children onto their grandparent. There is no undo: `undone` / `undiscard` have nothing left to bring back.
- A burnable task's agent is killed first if it is still `WORKING` or `SLEEPING`, along with its tmux sessions.

## Quick side questions

Use `ilan btw TASK "question"` to ask about an existing task without taking over its earlier requests or running jobs. `TASK` can be a name or alias:

```bash
ilan btw sd "Why did you choose this learning rate?"
# If sd is the alias of train-model, the child is xxx-train-model-btw.
```

The child inherits the parent's context through the normal branch path. Supply the parent name or alias and an inline instruction, or use `ilan btw TASK -e` (`--editor`) to write the instruction in your configured editor. `-e` cannot be combined with an inline instruction. The editor opens with an empty buffer after checking that the editor is usable and the parent exists. Leading and trailing whitespace is stripped; multiline formatting is preserved. Empty or whitespace-only editor content creates no task and exits successfully, as on `ilan add -e`; an editor launch failure or non-zero exit creates no task and exits 1. Other flags, including `-n`, `-d`, `-f`, and `--help`, are rejected. `ilan task btw` is the canonical spelling. Empty inline assignments are refused before the suffix is added. Parent tail references (`@N`) expand before the suffix, including instructions written in the editor, just as on `branch`. Use `--` before the positional arguments if the inline instruction starts with a dash.

A side question does **not** keep the parent's [reasoning level](#commands) the way an ordinary branch does: it always starts at `low`, whatever the parent runs at, so a quick question about a `max` task does not run at `max` too. Its very first answer is already at `low`. Raise it with `ilan level CHILD max` if the question turns out to be hard; the parent's own level is untouched either way. `btw` reports the level it started at: `Branched xxx-train-model-btw from train-model. Reasoning level: low.`

The child's name is `xxx-<full-parent-name>-btw`. The full current parent name is used, including when you pass an alias: both `ilan btw train-model "Why?"` and `ilan btw sd "Why?"` create `xxx-train-model-btw` when `sd` names `train-model`. If that name is taken, the server tries `xxx-train-model-btw-2`, then `xxx-train-model-btw-3`, and so on, choosing the first free name. Simultaneous questions also get distinct names. Existing tasks stay intact; names freed by burning or renaming a child can be reused. Ordinary `ilan branch` still generates a random burnable name when `-n` is omitted.

`btw` also appends this fixed suffix to the child's assignment after a blank line and `---`:

> This is a quick side question in a separate branch. Focus only on the user's instruction above; use the inherited conversation as background. Earlier requests and ongoing jobs remain the parent task's responsibility. Do not resume that work or continue monitoring, managing, or waiting for those jobs unless the instruction above explicitly asks you to. Answer the current request directly, then stop.

The parent continues independently. The suffix guides the child agent's scope; it does not change job ownership or permissions. Read the answer with `ilan tail CHILD`, then use `ilan done CHILD` to burn it, or rename it to keep it.

## Commands

### Tasks

| Command | Description |
|---|---|
| `ilan task add [-n NAME] -d "prompt"` | Add a task (or use `-f file` / `-e`; name must be ≥ 3 chars, letters/digits/`-`/`_` only, and not all digits). Omit `-n` and the task is given a generated [burnable](#burnable-tasks-xxx-) name such as `xxx-cat-likes-fin`, which makes `done`/`discard` delete it. Pass `--claude`, `--codex` or `--gemini` to pick the backend for this task (default: the `default-backend` config value) — see [Agent backends](#agent-backends). Pass `--max` to create the task already on its backend's [max model](#max-models-ilan-max--ilan-unmax). Or give the prompt bare with nothing else, `ilan task add "prompt"`: a burnable task on the default backend and model, refusing every other flag (combine them with `-d` instead). **`-h`** (as well as `--help`) prints a guide to the command — the four ways to give the prompt and the bare form's no-flag rule, naming and burnable names, backend and max model, and what to run next — followed by worked examples |
| `ilan task ls [-a] [-c] [NAME]` | List active tasks (`-a` includes `DONE`/`DISCARDED`, each shown with its [number](#task-numbers); `-c` prints only the pin marker, number, alias, name, and status, one task per line); if `NAME` is given, show its tail instead |
| `ilan search PATTERN` | Print the `ilan ls -a -c` lines that contain `PATTERN`, keeping their colors. `PATTERN` is matched case-insensitively as a plain substring (not a regex) against the whole line, so it also matches on a number, an alias, or a status; `DONE` / `DISCARDED` tasks are always searched |
| `ilan latest [-n N]` | List the tasks most recently marked `DONE`, newest first, **one line per task** in the shape `ilan ls -c` prints: the task's [number](#task-numbers), its name, and then the note you wrote with `ilan notes`, as `284 some-task [Notes: on shi-cpu-2]`. No header, no rules, nothing that needs a wide window; a task with no note simply ends at its name. `-n` says how many lines to show (default 10, minimum 1); asking for more than there are simply shows them all. The order is *when each task was closed*, which is neither number order nor the [activation order](#listing-order) of the listings — a task revived and closed again comes back to the top under its old number. `DISCARDED` tasks are left out, so every number on screen is one `ilan undone` accepts, and a [burnable](#burnable-tasks-xxx-) `xxx-` task never appears at all, since `done` deletes it rather than closing it. A note is the one thing here that can run long: newlines inside it are collapsed to spaces, and a note too wide for the window is cut with an `…` *inside* the brackets — `[Notes: the beginning…]` — so the pair always closes and a task is always exactly one line. A window with no room left for a note drops the `[Notes: …]` altogether rather than printing an empty one, and `ilan info NAME` prints the note whole. Redirected to a file or piped into `grep` there is no window to cut to, so nothing is cut |
| `ilan task info NAME` | Everything known about one task on a single screen: its current name, alias and rename history, its status, the agent's one-line summary, your note, when it was created and last changed, and the branch tree it sits in — see [Task info](#task-info) |
| `ilan task show NAME` | Print the full prompt of a task |
| `ilan task path NAME` | Print the Claude Code session log path for a task |
| `ilan task check-model NAME` | Print the model name (e.g. `claude-opus-5-5`) that generated the last assistant message in the task's Claude Code session log |
| `ilan task tail NAME [-n N]` | Show the last assistant message together with the user prompt that elicited it and any user replies after it; with `-n N`, show history containing the final N assistant messages (user messages do not consume the limit); ends with lines naming the model (plus reasoning effort, paying account and, for API-key spends, cost) and that message's input/output/cached-input token counts. `-m`/`--md` renders the assistant messages as Markdown and `--no-md` prints them as plain text, each overriding the `markdown` config key for this invocation |
| `ilan task reply NAME ["msg"]` | Send a reply (minimum 3 characters after trimming whitespace), or omit the message to show the tail. See [Replying to a task](#replying-to-a-task) for editor, model, reasoning, and repeat options |
| `ilan task tap NAME` | Ask for a status update with the server's [tap message](#config) (interrupts `WORKING` / `SLEEPING` agents; re-prompts `AGENT_FINISHED`/`NEEDS_ATTENTION`/`ERROR` tasks) |
| `ilan task cancel NAME` | Retract the message you last sent to a task — replies telling the agent that message was a mistake, that it should be ignored, and that any work already started on it should stop immediately. Accepts the same statuses as `tap` (`WORKING`/`SLEEPING`/`AGENT_FINISHED`/`NEEDS_ATTENTION`/`ERROR`) |
| `ilan task sleep NAME DURATION [-d INSTRUCTIONS]` | Re-prompt a `NEEDS_ATTENTION` / `AGENT_FINISHED` task to sleep for DURATION and report back. DURATION is an integer or decimal with an optional unit suffix — no whitespace — e.g. `300`, `300s`, `5m`, `2h`, `1.5h`. Units: `s`/`sec`/`second`/`seconds`, `m`/`min`/`mins`/`minute`/`minutes`, `h`/`hr`/`hrs`/`hour`/`hours`; bare numbers are seconds. Use `-d` / `--description` to specify instructions to follow only after waking up, before reporting back: `ilan sleep task-alias 12h -d "some instructions"`. Without this option, the task simply sleeps and reports back. The task enters `SLEEPING`. In the full `ilan ls` / `ilan dashboard` Status column, a dark-blue label and ten-cell bar show elapsed time against the total (for example, `SLEEPING █████░░░░░ 2m30s / 5m`); elapsed time is clamped at the requested duration. The web app shows the same progress beside the status. |
| `ilan task log [-p] NAME` | Open the full conversation log in your editor (`-p` prints the log file path instead) |
| `ilan task open NAME` | Open the task's GitHub Gist history page in your default browser, deep-linked to the most recent comment, and clear its unread marker when a page is available. Warns without opening the browser or clearing the marker if the task has no Gist yet (see [Gist conversation mirroring](#gist-conversation-mirroring)) |
| `ilan task bookmark NAME` | Bookmark the task's latest reply: save the permalink to that reply's comment on the GitHub Gist that mirrors the conversation, together with the task's current one-line summary and the time of saving. It needs [Gist mirroring](#gist-conversation-mirroring): with no `github-token` the bookmark is refused with an error. When the task has no one-line summary yet, the bookmark is saved with an empty one. The reply is the last assistant message in the task's log, so while the agent is still working on an answer it is the reply before that one. A branched task that has not replied since it was branched is refused with an error: the replies in its log so far were copied from its parent, so it has none of its own to bookmark. A reply that is not on the Gist yet is refused rather than saved half-done — mirroring runs in the background and is normally seconds behind, so try again — and nothing is saved unless GitHub returns the comment. Any task can be bookmarked, closed ones included. Every bookmark gets a **hash**, 8 random hex characters unique among all bookmarks, that names it for `ilan bookmark-open` and `ilan bookmark-rm`. A task keeps at most **16** bookmarks: saving a 17th removes the oldest, and the command says which. Bookmarking a reply that is already bookmarked updates that bookmark's time and summary instead of adding another, and keeps its hash; that is how a summary that arrived late gets filled in. Bookmarks belong to the task: they follow it through `rename`, are deleted with it (`ilan remove`, `ilan clean`, or `done` / `discard` on a [burnable](#burnable-tasks-xxx-) task), and a branched child starts with none of its parent's |
| `ilan task bookmarks [NAME \| -n N]` | List bookmarks, newest first. Each takes two lines: first the time it was saved, as `YYYY-MM-DD hh:mm` in the client-side `time-zone`, the link, and the bookmark's hash; then the one-line summary on a line of its own, where a long summary has the window's whole width to wrap in. The hash's **unique prefix**, the shortest start of it that no other bookmark's hash shares (counting every task's bookmarks, and never under 2 characters), is underlined and magenta, and the rest of the hash is grey. Prefixes are worked out afresh from the bookmarks that exist, so one can grow by a character when a new hash starts the same way, and shrink again when that bookmark goes. A blank line separates one bookmark from the next, and a bookmark saved without a summary is its first line alone. The three parts are in three colours: green, bright blue, and the yellow italic the listings give the summary. The link is shown the way Markdown renders `[Link](url)`: the word `Link`, carrying the Gist URL as a terminal hyperlink, so the long URL never spreads across the line. Piped or redirected there is nothing to click, so the link is printed as the Markdown itself, `[Link](https://gist.github.com/…)`, and no line is wrapped. With `NAME` (a name or alias) it lists every bookmark of that task, including a `DONE` or `DISCARDED` one. Without `NAME` it lists the most recent bookmarks across all tasks, with each task's name, in its backend's colour, after the time: 10 by default, or `N` with `-n N` (minimum 1). `-n` cannot be combined with `NAME` |
| `ilan bookmark-open BOOKMARK_HASH` | Open a bookmark in your default browser. `BOOKMARK_HASH` is the bookmark's full hash or any start of it, at least 2 characters long and in either case, that no other bookmark's hash shares, such as the underlined prefix `ilan bookmarks` prints. A start that several hashes share is refused with each of them listed, never settled by picking one, and anything other than 2 or more of `0-9` / `a-f` is refused before the server is asked. If no browser can be opened, the link is printed instead and the command exits 1. There is no `ilan task` form: a bookmark is named by its hash, whichever task holds it |
| `ilan bookmark-rm [-y] BOOKMARK_HASH` | Remove a bookmark permanently. The bookmark is printed, with its task's name, and you are asked `Remove this bookmark permanently? [y/N]`: only `y` removes it, and `-y` (`--yes`) skips the question. `BOOKMARK_HASH` is read as for `bookmark-open`. The removal itself names the bookmark by its full hash, so a prefix that came to be shared in the meantime cannot remove a different one. A closed task's bookmarks can be removed too |
| `ilan task rename OLD NEW [-d "msg"]` | Rename a task; with `-d`, immediately send `"msg"` as a reply to the renamed task |
| `ilan task alias NAME NEW_ALIAS` | Change the two-letter alias of an active task (`NEW_ALIAS` must be two letters from `asdfghjkl` and not already in use) |
| `ilan task notes NAME [["note"] \| -a TEXT \| -c \| -e]` | Write the free-form reminder shown in light-green italics beneath the task's alias and name in `ilan ls` / `ilan dashboard` — what the task is about, so a listing full of names still means something a week later. `ilan task note` is the same command. The note **replaces** whatever the task carried before (correcting one is just writing it again), and an empty or all-whitespace note clears it. Three flags cover the other things you want to do: **`-a TEXT`** (`--append`) adds `TEXT` to the end of the note already there, separated by exactly one space — appending to a task with no note simply sets it, with no leading space; **`-c`** (`--clear`) removes the note; and **`-e`** (`--editor`) opens the note in the [`editor`](#configuration-keys) from your config, prefilled with the note the task already has, and saves whatever you leave in the buffer. **A bare `ilan notes NAME`, with no note and no flag, is the same as `-e`**: with nothing to set, add or clear, editing the note the task already has is the only thing left for the command to mean, so it opens the editor rather than reporting a usage error. An explicitly empty note (`""`) is still a note you gave, so it clears rather than opening the editor. `-c` and `-e` take no text of their own; passing some anyway, or combining any two of `-a` / `-c` / `-e`, or giving both a note and one of them, is rejected before the request is sent, since each of the four says what the note should become and any two of them contradict. Every string you supply is stripped of leading and trailing whitespace and newlines, on both sides of an append, so however you pad an argument the separator is one space; whitespace *inside* a note is left as you wrote it. Appending is done by the server under its store lock, so two appends both land rather than the second overwriting the first from a stale read. With `-e` the buffer holds nothing but the note — no instruction header, so there is no comment syntax to strip and a note may legitimately start with `#`. Closing the editor without changing anything writes nothing and reports the note as unchanged; emptying the buffer clears the note; and an editor that exits non-zero (`:cq` in vim, or a crash) leaves the note alone and exits 1, so an abandoned edit is never mistaken for an emptied one. `-e` needs an editor it can actually open: the `editor` config value is checked before the task is even fetched, and a blank one, or one that is not installed or not on your `PATH`, is an error naming it and pointing at `ilan config set editor <name>`. The default is `emacs`, which is only a guess on a machine that may not have it, so this is a real check rather than a formality. A note is capped at **256 characters**, measured after stripping and counted in characters rather than bytes. A longer one is **not** an error: it is cut down to its first 256 and saved, and the command says so (`Note was longer than 256 characters; kept the front and dropped the rest.`) so the trim is never silent. That is a ceiling rather than a target — a note using all of it fills about six lines of the `Notes` column on a wide window and ten on a narrow one. The front is what survives, since that is where a reminder says what it is about, and a cut that lands on a space leaves no trailing whitespace behind. On an `-a` append the cap applies to the **combined** note, so appending to a note that is already full leaves it as it was. The cap is applied by the server, so every client gets the same answer, and it is what keeps a note glanceable under the name instead of pushing the rest of the listing down the screen. A note **outlives the task's working life**: `done` drops a task's alias and `discard` drops its unread marker, but neither touches the note, and it survives `undone` / `undiscard` too — `ilan ls -a` is where a closed task's note is read. The one exception is a [burnable](#burnable-tasks-xxx-) `xxx-` task, which `done`/`discard` delete outright, note and all. A closed task can also still be annotated, unlike its alias, which is frozen. Unlike the `Status` cell's one-line summary the note is never regenerated, so nothing overwrites what you wrote. A branched child does not inherit its parent's note |
| `ilan task branch OLD [INSTRUCTION] [-n NEW] [-d "msg" \| -f FILE \| -e] [--level LEVEL]` | Branch a new task from a name or alias, inheriting its full context (both tasks stay repliable and diverge from there). A bare `INSTRUCTION` creates a burnable child and takes no flags. Otherwise, exactly one of `-d` / `-f` / `-e` supplies the child's first assignment; omit `-n` for a generated [burnable](#burnable-tasks-xxx-) name. `-e` opens the configured editor. The child is told that the inherited conversation is background context only. It keeps the parent's reasoning level unless `--level low\|medium\|max` overrides it from the first answer; the confirmation names the child's level |
| `ilan task btw OLD [INSTRUCTION \| -e]` | Create a burnable branch named `xxx-<full-parent-name>-btw`, resolving aliases to the full parent name and adding `-2`, `-3`, etc. if taken. Supply an inline instruction or use `-e` / `--editor` to write it in the configured editor. A fixed suffix asks the child to focus on the current instruction and leave earlier work and running jobs to the parent. See [Quick side questions](#quick-side-questions) |
| `ilan task kill NAME` | Kill a `WORKING` or `SLEEPING` agent, move task to `ERROR` |
| `ilan task attach NAME` | Attach to a task's agent session interactively (`claude --resume` or `codex resume`, per the task's backend) |
| `ilan task done NAME [NAME...]` | Unpin task(s), then mark them as `DONE`. A [burnable](#burnable-tasks-xxx-) task (name starting with `xxx-`) is deleted instead |
| `ilan task discard NAME [NAME...]` | Mark task(s) as `DISCARDED`. A [burnable](#burnable-tasks-xxx-) task (name starting with `xxx-`) is deleted instead |
| `ilan task undone NAME` | Move a `DONE` task back to `NEEDS_ATTENTION`, which re-activates it and so moves it to the bottom of `ilan ls` / `ilan dashboard` — see [Listing order](#listing-order). `NAME` may be the task's [number](#task-numbers) (`ilan undone 1`) |
| `ilan task undiscard NAME` | Move a `DISCARDED` task back to `NEEDS_ATTENTION`, which re-activates it and so moves it to the bottom of `ilan ls` / `ilan dashboard` — see [Listing order](#listing-order). `NAME` may be the task's [number](#task-numbers) (`ilan undiscard 2`) |
| `ilan task unread NAME [NAME...]` | Restore the unread marker on task(s) |
| `ilan task todo NAME` | Toggle the one-line summary between red and default yellow in listings, dashboard, and info. Shorthand: `ilan todo NAME`. Accepts name, alias, or number. The success message is always green. Color persists across restarts and regenerated summaries; status, order, and text stay unchanged. |
| `ilan task pin NAME` | Pin a task to the top of `ilan ls` / `ilan dashboard`; the row is marked with a `→` before its `(Alias) Name`. A pinned `DONE` / `DISCARDED` task stays visible without `-a` |
| `ilan task unpin NAME` | Remove the pin, returning the task to its place in [activation order](#listing-order) (and hiding it again if it is `DONE` / `DISCARDED`) |
| `ilan task max NAME` | Run this task on its backend's max model instead of the default — the newest Fable on `claude`, Astra on `codex`, or Carbon on `gemini`, looked up at every spawn so the task moves to each new release on its own (see [Max models](#max-models-ilan-max--ilan-unmax)). In `ilan ls` / `ilan dashboard` a maxed task is told apart by its alias, which is written `[GK]` — capitals inside square brackets, in the red the `FABLE` / `ASTRA` tag used to be drawn in — where an ordinary task shows `(gk)` in pink; no tag is printed there. The web app still shows a red tag naming the model (`FABLE`, `ASTRA`) beside the status on its task list, and beside the status on the task's own page. Takes effect on the task's next agent spawn. A maxed task stays maxed across backend switches, running and tagged as the destination's max model. |
| `ilan task unmax NAME` | Reset the task's model back to the regular model for its backend |
| `ilan task level NAME LEVEL` | Set the task's reasoning level to `low`, `medium` or `max` (case-insensitive; any other value is rejected). The level is stored on the task and translated at every spawn for the backend the task is on then: `low` and `medium` pass through unchanged, and `max` becomes `--effort max` on `claude` and `-c model_reasoning_effort="xhigh"` on `codex`. Gemini selects the `xhigh` Neon or `high` Carbon variant. `ilan attach` resumes the session at the same effort. New tasks start at `low` (so do tasks stored before levels existed); a branch keeps its parent's level, except that an [`ilan btw`](#quick-side-questions) side question always starts at `low`; a backend switch keeps it. Takes effect on the task's next agent spawn. Shown in the `Reasoning` column of `ilan ls` / `ilan dashboard` |
| `ilan task switch-backend NAME [TARGET]` | Pick a backend with ↑/↓ and Enter. Esc cancels. For scripts, pass `claude`, `codex` or `gemini` as TARGET. Maxed tasks stay maxed. Lazy: takes effect on the task's next spawn, and the new backend catches up on its next turn. Not allowed on a `WORKING` or `SLEEPING` task (warns and does nothing) — wait for the agent to finish or kill it first. See [Agent backends](#agent-backends) |
| `ilan task rm NAME [NAME...]` | Delete task(s) and all their data; surviving descendants remain and are re-parented |

### Replying to a task

`ilan reply`, `ilan re`, and `ilan task reply` are equivalent. A message
resumes an idle task or interrupts and resumes a running one. Replies,
including looping-prompt updates, need at least 3 characters after trimming
surrounding whitespace and newlines.

- **Read:** omit the message to show the tail. `-n N`, `-m` / `--md`,
  `--no-md`, and `--line-number` / `--no-line-number` control that view.
  Markdown and line-number flags are refused when sending a reply.
- **Compose:** `-e` opens the configured editor with a `%%` task reminder.
  Reminder lines and surrounding whitespace are removed; internal formatting
  is preserved. Empty edits and editor failures send nothing and exit 1.
  Task, editor, duration, and model-flag checks run before the editor opens.
- **Model and reasoning:** `--max` / `--unmax` switch models before sending.
  `--level low|medium|max` sets reasoning for this reply and later turns,
  only once the reply is accepted. These flags require a message or `-e`;
  `--level` cannot combine with `-u`.
- **Repeat:** `-t DURATION MESSAGE` sends now and repeats at that interval
  (minimum 20 minutes; e.g. `30m`, `1.5h`, or seconds).
  Listings highlight the cycle and display `AGENT_IN_LOOP` while waiting.
  The next human reply asks for confirmation before ending or replacing the
  cycle; killing, completing, or discarding the task also ends it.
- **Change cadence:** `-t DURATION` without a message requires an existing
  cycle. It re-sends the saved message immediately and starts the new cadence.
- **Send now:** `-g` / `--go` re-sends the saved looping message and resets
  the next send to one interval from now. It requires a cycle and takes no
  message or other reply flags.
- **Edit a loop:** `-u` opens the saved looping message in the editor.
  Changes apply from the next scheduled send; nothing is sent immediately.
  It requires a cycle and takes no message or other reply flags. Unchanged
  text writes nothing; empty edits and editor failures keep the old message
  and exit 1.

With line-number mode enabled, `@N` quotes line N of the last tail.
Use `ilan reply -h` for examples.

### Shorthands

Frequently used task commands have top-level aliases to save typing:

| Shorthand | Equivalent |
|---|---|
| `ilan add ["prompt" \| -n NAME -d "prompt"]` | `ilan task add ["prompt" \| -n NAME -d "prompt"]` |
| `ilan ls [-a] [-c] [NAME]` | `ilan task ls [-a] [-c] [NAME]` |
| `ilan info NAME` | `ilan task info NAME` |
| `ilan tail NAME` | `ilan task tail NAME` |
| `ilan reply NAME ["msg"]` | `ilan task reply NAME ["msg"]` |
| `ilan re NAME ["msg"]` | `ilan task reply NAME ["msg"]` |
| `ilan rename OLD NEW [-d "msg"]` | `ilan task rename OLD NEW [-d "msg"]` |
| `ilan alias NAME NEW_ALIAS` | `ilan task alias NAME NEW_ALIAS` |
| `ilan notes NAME [["note"] \| -a TEXT \| -c \| -e]` | `ilan task notes NAME [["note"] \| -a TEXT \| -c \| -e]` |
| `ilan note NAME [["note"] \| -a TEXT \| -c \| -e]` | `ilan task notes NAME [["note"] \| -a TEXT \| -c \| -e]` |
| `ilan branch OLD [-n NEW] -d "msg"` | `ilan task branch OLD [-n NEW] -d "msg"` |
| `ilan branch OLD "instruction"` | `ilan task branch OLD "instruction"` — quick burnable branch, no flags |
| `ilan btw OLD ["instruction" \| -e]` | `ilan task btw OLD ["instruction" \| -e]` — quick burnable side question |
| `ilan tap NAME` | `ilan task tap NAME` |
| `ilan cancel NAME` | `ilan task cancel NAME` |
| `ilan sleep NAME DURATION [-d INSTRUCTIONS]` | `ilan task sleep NAME DURATION [-d INSTRUCTIONS]` |
| `ilan attach NAME` | `ilan task attach NAME` |
| `ilan log [-p] NAME` | `ilan task log [-p] NAME` |
| `ilan open NAME` | `ilan task open NAME` |
| `ilan bookmark NAME` | `ilan task bookmark NAME` |
| `ilan bookmarks [NAME \| -n N]` | `ilan task bookmarks [NAME \| -n N]` |
| `ilan check-model NAME` | `ilan task check-model NAME` |
| `ilan done NAME [NAME...]` | `ilan task done NAME [NAME...]` |
| `ilan discard NAME [NAME...]` | `ilan task discard NAME [NAME...]` |
| `ilan undone NAME` | `ilan task undone NAME` |
| `ilan undiscard NAME` | `ilan task undiscard NAME` |
| `ilan remove NAME [NAME...]` | `ilan task rm NAME [NAME...]` |
| `ilan unread NAME [NAME...]` | `ilan task unread NAME [NAME...]` |
| `ilan pin NAME` | `ilan task pin NAME` |
| `ilan unpin NAME` | `ilan task unpin NAME` |
| `ilan max NAME` | `ilan task max NAME` |
| `ilan unmax NAME` | `ilan task unmax NAME` |
| `ilan level NAME LEVEL` | `ilan task level NAME LEVEL` |
| `ilan switch-backend NAME [TARGET]` | `ilan task switch-backend NAME [TARGET]` |
| `ilan backend NAME [TARGET]` | `ilan task switch-backend NAME [TARGET]` |

### Dashboard

```bash
ilan dashboard
```

Full-screen, real-time task table (like `htop`). Polls the server at the configured `dashboard-interval` (default: every 1 second). Keybindings: **q** quit, **r** force-refresh. The "refreshed at" timestamp uses the configured `time-zone`.

Each row's `Status` cell carries a `gpt-6-luna`-generated one-line summary of the agent's most recent reply (≤ 20 words). The summary is refreshed only on `WORKING → NEEDS_ATTENTION` / `AGENT_FINISHED` transitions, and it lands a few seconds after the transition: producing it is a model call, which the server makes on a background thread rather than while it holds its lock, so a finish never stalls the listing, tail or reply you are typing. Until it lands a freshly finished task shows its status alone, and a task you reply to or close in that window gets no summary for that turn. A finished task still without a summary when the server starts — its summary was in flight when the previous server stopped — gets one then. The server produces it via OpenAI's API when `api-key-codex` is set (preferring IPv4 over IPv6 on dual-stack hosts so IPv4-only API allowlists work, while still falling back to IPv6 when IPv4 is unavailable), otherwise it falls back to the server's local `codex` CLI (`codex login` session, requires `codex` installed and logged in). Toggle whether the client renders it with `ilan config set one-line-summary true|false` (default `true`); if the toggle is on but the server has no `api-key-codex`, the client prints a note about the CLI fallback above the table. A thin separator is drawn between every task row in both `ilan ls` and `ilan dashboard`. When a `github-token` is configured, each task's name is underlined and links to its secret-Gist conversation mirror — see [Gist conversation mirroring](#gist-conversation-mirroring).

A sleeping task has its own `SLEEPING` state, rendered in a darker blue than `WORKING`. Its `Name` cell keeps the requested duration beside the task as `(sleeping for 5m)`, in the same dark blue. Its `Status` cell adds a ten-cell progress bar and exact elapsed/total clock, such as `█████░░░░░ 2m30s / 5m`. The clock advances on each dashboard refresh and can exceed the requested total, so an overdue sleep reads `██████████ 10m / 5m`; only the bar stops at 100%.

Neither listing shows a `Created` column, at any terminal width. Creation time is a fact about a task you look up once, not one you scan a table for, and at 20 characters it was the widest thing on either listing that nobody reads twice — `ilan info NAME` reports it, to the second, along with everything else about that task. The 20 characters it held go to `Name` and `Status`, ten each, so the two prose columns between them reclaim all of it rather than leaving it blank to the right of the table.

The column order is `Name` / `Status` / `Reasoning`. `Reasoning` shows the whole ladder, `low ⋅ medium ⋅ max`, with the task's [reasoning level](#commands) (set with `ilan level`) in its colour — `low` green, `medium` yellow, `max` red — and the other two in grey, so the expensive tasks stand out. `ilan ls --concise` prints only the active level, in curly brackets and the same colour, at the end of each line. A task's note has no column of its own: it is rendered in light-green italics on its own line **beneath the alias and name**, in the `Name` cell — it belongs with the name because it says what the task is *for*, where the `Status` cell beside it says what the agent just did. The alias carries one more fact: an ordinary task's is written `(gk)`, and **once the task is maxed it is written `[GK]`** — capitals inside square brackets, in red (see [Max models](#max-models-ilan-max--ilan-unmax)); no `FABLE` / `ASTRA` word is printed in the listing any more.

`Reasoning` is pinned to 18 characters, exactly the width of the ladder, and `Name` and `Status` share the rest **equally**. Both are prose columns, the note under the name and the summary under the status label, so neither has a claim on more room; because the split is proportional, writing or lengthening a note never moves a column, which matters on a view that redraws once a second. In `ilan ls` both prose columns are sized to their contents and share one cap of **52** characters, so a long note or summary folds within its cell instead of pushing the table off the right edge, the two come out equal whenever both are full, and a listing of short names and short statuses stays compact. The cap is 52 rather than the 42 it was while `Created` was still a column because it absorbed half of that column each: the dashboard's prose columns are proportional and widened on their own the moment the pinned column left the table, but a content-sized column stops at its cap, and one that had not moved would have left the freed characters as blank terminal. On a window too small for that — below 132 columns, the two caps plus the `Reasoning` column plus the rules Rich draws between them — the window itself is the limit and both listings simply shrink to fit. `ilan ls --concise` does not show notes — that view is one greppable line per task, and free-form prose would break its shape.

Use `ilan ls --concise` (or `ilan ls -c`) for a headerless, one-task-per-line view containing only the colored pin marker (when pinned), alias, task name, unread `!!` marker (when unread), status, and reasoning level: `→ (as) task-name !! AGENT_FINISHED {max}` (a maxed task's alias reads `[AS]`, as in the full table). The level is the task's own only, not the full ladder the `Reasoning` column draws, and the curly brackets are drawn in its colour along with it — green `{low}`, yellow `{medium}`, red `{max}`. Because [`ilan search`](#commands) matches against these lines, `ilan search {max}` lists every task at `max`. Tasks with an active `reply -t` cycle additionally show the highlighted `(responding every 1h)` suffix and the `AGENT_IN_LOOP` status, just like the full table. Pinned tasks remain at the top. Combine concise mode with `-a` to include `DONE` and `DISCARDED` tasks. An empty concise listing prints nothing.

### Listing order

Both listings are flat and ordered by **activation time**, least recently activated first — a branched child sits at its own place in that order rather than under its parent, and a `DONE` / `DISCARDED` task is hidden without `-a` even when it has active children. To see how a task relates to the ones it was branched from, use [`ilan info`](#task-info).

A task's activation time is the last moment it became something you were working on: when it was created, and again each time [`undone`](#commands) or [`undiscard`](#commands) brought it back. For a task that was never closed and revived the two are the same stamp, so this is plain creation order until you revive something. Reviving is where the two part, and that is the whole point of ordering on activation rather than creation: `ilan undone 12` puts task 12 at the **bottom** of the listing, beside the work you are actually holding, instead of back at the spot it occupied months ago where you would never scroll to it. That is a guarantee and not just a consequence of the clock — a revived task is stamped past every activation already on record, so it lands last even if the machine's clock has moved backwards or the store came over from a machine that was running ahead. Closing a task does **not** move it, so a `DONE` row seen with `-a` still sits where it did while it was open. Neither does renaming, replying, or anything else a task does while it is open: only creation and revival are activations. The listings show no timestamps; when a task was created and when its status last changed are reported by [`ilan info`](#task-info).

Pinned tasks (`ilan pin`) break that order: they lead the table as a block, each marked with a `→` before its `(Alias) Name`, and are ordered among themselves by activation time on the same rule. A pin is a standing instruction to keep a task on top, so it outranks activation: reviving a pinned task moves it to the bottom of the pinned block rather than to the bottom of the table. A pin also overrides the default filter — a pinned `DONE` / `DISCARDED` task keeps showing without `-a`, and unpinning it drops it back out of the listing. `done` automatically unpins a task before marking it `DONE`; you can explicitly pin it again afterward.

### Task info

```bash
ilan info oom-retry-a-fix   # or the task's alias, e.g. ilan info ff
```

One task's whole record, for when a name in a listing is no longer enough. `DONE` and `DISCARDED` tasks are included, so this works on a closed task as well as a live one.

```
(ff) oom-retry-a-fix

Name history  oom-fix → oom-retry-fix → oom-retry-a-fix
Status        WORKING (for 18h52m18s)
Summary       Reproduced the OOM and narrowed it to the tokenizer cache
Notes         check the CI matrix before closing this
Created       Yesterday 20:04:05 PDT
Last Changed  Yesterday 21:31:09 PDT

Branch tree
(aa) investigate-oom  NEEDS_ATTENTION
├── (ss) oom-retry-a  DONE
│   └── (ff) oom-retry-a-fix  WORKING  ← this task
└── (dd) oom-retry-b  DISCARDED
```

The heading is the task as the listings draw it — the pin marker, the number of a closed task, the alias in the shape that says whether it is [maxed](#max-models-ilan-max--ilan-unmax), the name linked to its [Gist](#gist-conversation-mirroring), the unread `!!` marker, and any `reply -t` suffix. The note is **not** repeated under it as it is in `ilan ls`, because here it has a field of its own.

**`Name history`** is the chain of names the task has worn, oldest first and the current one last. It is only shown when there is one: for a task that has never been renamed the row would restate the heading, which is not the same as saying the task has no former names. The chain is only ever appended to, so renaming a task back to something it used to be called records the round trip (`alpha → beta → alpha`) rather than hiding it. Tasks renamed before this was recorded show no history — the names they lost were never written down.

**`Status`** carries the same `(for 18h52m18s)` hint the listings show on a `WORKING` task, the same elapsed/total bar for a `SLEEPING` task, and reads `AGENT_IN_LOOP` on a task with a live [`reply -t`](#commands) cycle, exactly as in `ilan ls`. **`Summary`** is the agent's generated one-line summary — the line that normally sits under the status label in a listing — and **`Notes`** is what you wrote with [`ilan notes`](#commands). Either renders as `—` when the task has none. **`Created`** and **`Last Changed`** are in the configured `time-zone`, with seconds. This is the only place either stamp is shown — the listings have neither column.

**`Branch tree`** is the full tree the task belongs to, drawn from its outermost ancestor down with this task marked `← this task` — see [Branch tree](#branch-tree) for tombstones and the rest of the rules. A task that has never been branched, and was never branched from, is a tree of one; the section is still drawn, so the view has the same shape for every task.

### Branch tree

The `Branch tree` section of [`ilan info`](#task-info) draws the whole tree the task belongs to, starting from its outermost ancestor, with the task you asked about marked `← this task`. There is no command of its own: a tree read on its own always led to the same next question — what *is* that task, and what has it been doing — which is what the rest of that view answers. Terminal tasks are always included, so the tree doesn't fragment when a middle task is marked `DONE`:

```
(aa) investigate-oom  NEEDS_ATTENTION
├── (ss) oom-retry-a  DONE
│   ├── (ff) oom-retry-a-fix  WORKING  ← this task
│   └── (gg) oom-retry-a-alt  DISCARDED
└── (dd) oom-retry-b  WORKING
```

Permanently deleting a task with `ilan task rm` re-parents its children onto their grandparent, which on its own would make the surviving branches look like they had been branched off the grandparent directly. Instead the deleted name is remembered, and the tree draws a struck-through tombstone in its place:

```
(aa) investigate-oom  NEEDS_ATTENTION
├── (dd) oom-retry-b  WORKING
└── oom-retry-a (deleted)
    ├── (ff) oom-retry-a-fix  WORKING  ← this task
    └── (gg) oom-retry-a-alt  DISCARDED
```

Siblings orphaned by the same delete share one tombstone, chained deletes nest, and a tombstone can be the root of the tree if the outermost ancestor is the one that was deleted. A tombstone sorts among its siblings at the position of its earliest surviving descendant.

### Server

| Command | Description |
|---|---|
| `ilan server status` | Show whether the background server is running |
| `ilan server restart` | Restart the server (picks up code changes) |
| `ilan server stop` | Stop the background server |
| `ilan ping [-c N]` | Measure round-trip latency to the server. With `ILAN_SERVER_URL` set, sends `N` health requests (default 3) and prints the rounded average round-trip time in ms. Without it, just notes that the server is local. |

### Config

| Command | Description |
|---|---|
| `ilan config [show]` | Print separate server-side and client-side configuration tables; bare `ilan config` is the same as `ilan config show` |
| `ilan config set [-y] KEY VALUE` | Set a config value after confirming whether it changes the connected server or this client; `--yes` skips the prompt |
| `ilan agent [--claude\|--codex\|--gemini]` | Edit the agent instruction file in the **server's** [`workdir`](#configuration-keys): `--claude` opens `CLAUDE.md`, `--codex` opens `AGENTS.md`, `--gemini` opens `GEMINI.md`, and with no flag the server's `default-backend` decides. Before opening anything it prints the file's path on the server — followed by `(a link to …)` when it is a symlink, and by `on this machine` for a local server or `on the server at URL` with `ILAN_SERVER_URL` — and asks `Continue? [y/N]` on the same line, or on the next line when the path would not fit the terminal width (the path is never broken across lines); declining opens nothing, and **`-y`** (`--yes`) skips the question. The file is always the server's, also with `ILAN_SERVER_URL`: the CLI fetches its content, opens a local copy (named like the file, so the editor picks Markdown mode) in the client-side `editor`, and writes the copy back to the server on **every save** while the editor is open, plus once more when it exits. When the file is a symlink, the file it points at is written and the link is kept. A file missing on the server is an error before the editor opens, and nothing is created. Each write carries the hash of the content it started from; if the file changed on the server in the meantime the write is refused, nothing more is uploaded, and the CLI exits 1 naming the local copy that still holds your edit. Closing the editor without changing anything writes nothing |
| `ilan tap-message` | Edit the message `ilan tap` sends, in the client-side `editor`, prefilled with the current one. The message lives on the connected server (with `ILAN_SERVER_URL`, the remote one) as `tap-message`, so it applies to every client of that server and to the web app's Tap button. Saving a message that is empty, only whitespace and newlines, or shorter than 3 characters after trimming restores the default and prints a warning. An editor that exits non-zero (`:cq` in vim) changes nothing. The text is sent as written: `@N` is not expanded |
| `ilan tap-message restore` | Restore the default tap message on the connected server |
| `ilan clean DURATION` | Delete tasks whose last change is older than DURATION (e.g. `5h`, `3d`); never touches tasks that have children |
| `ilan clear-everything` | Delete all tasks, logs, and data (requires confirmation) |
| `ilan update` | Pull the latest ilan-tools from remote and reinstall |

### Branch editor and reasoning flags

Editor detection ignores executable-name case, including macOS application paths
such as `/Applications/Emacs.app/Contents/MacOS/Emacs -nw`, so Emacs opens at
the end of the reminder with the cursor ready for input.

Task reminder headers end with two newline characters, leaving a blank line for
your message. When composing with `add -e`, `reply -e`, or `branch -e`, Emacs
(including `emacsclient`), Vim/Neovim, and Nano/Pico open at the end of the
buffer. Vim also starts in insert mode so you can type immediately. Existing
editor arguments are preserved. Other editor commands open normally; configure
their own cursor-position option if needed. Editing existing notes or loop
messages keeps the editor's normal starting position.

`ilan branch OLD -e` (or `--editor`) opens a buffer in the configured
`editor` for the child's first assignment, with a `%%` reminder naming the parent
and its alias, when present. Lines starting with `%%` are removed before
leading and trailing whitespace is stripped. It combines with `-n NEW` and
`--level low|medium|max`, but cannot be combined with `-d`, `-f`, or a bare
instruction. Leading and trailing whitespace is stripped; an empty edit creates
no task, and an editor that exits unsuccessfully creates no task and exits 1.
The editor and parent task are checked before the buffer opens.

`--level` is case-insensitive and overrides the parent's reasoning level for
the child's first answer and later turns. Omit it to inherit the parent's level.
Use `-d`, `-f`, or `-e` when combining an assignment with `--level`; the bare
instruction form continues to take no flags. Both `ilan branch` and
`ilan task branch` accept these options.

`--gemini`, `--codex` and `--claude` choose the child's backend and are mutually exclusive.
They combine with `-n`, `-d`, `-f`, `-e`, and `--level`; omit all three to inherit
the parent's backend. For example, `ilan branch OLD -e --codex --level max`.
A child on a different backend starts a fresh native session seeded with the
inherited unified conversation log. The parent's backend and session stay unchanged.

### Configuration keys

Configuration is stored in `~/.config/ilan/config.json` on each machine
(created with defaults on first run). The connected server is the sole source
of truth for server-side keys; `ilan config show` fetches those values live and
never substitutes values from the client's config file. Client-side keys are
read and written only on the machine running the CLI.

The client-side keys are `dashboard-interval`, `editor`, `line-number`,
`markdown`, `one-line-summary`, and `time-zone`. All other keys are
server-side. `ilan config set` identifies the scope and asks for confirmation
before writing. Use `--yes` for non-interactive scripts.

| Key | Default | Description |
|---|---|---|
| `workdir` | `~/.ilan` | Where all ilan data is stored |
| `gemini-project` | _(empty)_ | Google Cloud project ID for Gemini. Required on the server. |
| `default-backend` | `claude` | Default agent backend for newly added tasks (`claude`, `codex` or `gemini`). Override per task with `ilan add --claude`/`--codex`/`--gemini`, or flip an existing task with `ilan task switch-backend` — see [Agent backends](#agent-backends) |
| `time-zone` | `US/Pacific` | Client-side: time zone for displayed timestamps; set it on each machine running the CLI. Accepts friendly aliases — see [Time-zone aliases](#time-zone-aliases) |
| `model-claude` | `claude-opus-5-5` | Model passed verbatim to `claude -p --model` for tasks on the `claude` backend. Must be an exact Claude model id (e.g. `claude-opus-5-5`, `claude-sonnet-4-6`); CLI aliases like `opus` are rejected by `ilan config set` — see [Exact model ids](#exact-model-ids) |
| `model-codex` | `gpt-6.2-sol` | Model passed verbatim to `codex exec --model` for tasks on the `codex` backend. Must be an exact model id (e.g. `gpt-6.2-sol`, `gpt-6-sol`, `gpt-5.1-codex-max`); bare aliases are rejected — see [Exact model ids](#exact-model-ids) |
| `model-gemini` | `gemini-4-neon` | Base model for tasks on the `gemini` backend (suffixed with the task's reasoning effort when passed to `agy --model`). Must be an exact Gemini model id (e.g. `gemini-4-neon`, `gemini-4-hydrogen`); bare aliases are rejected — see [Exact model ids](#exact-model-ids) |
| `editor` | `emacs` | Client-side: editor used by `ilan task log`, `ilan notes -e`, `ilan add -e`, `ilan reply -e`, and `ilan reply -u` |
| `api-key-mode-claude` | `false` | Server-side credential switch for Claude agent messages. When `true` and `api-key-claude` is non-empty, spawned Claude agents use that API key. When `false`, or when `api-key-claude` is empty, ilan removes inherited Anthropic API credentials and the CLI uses its stored team subscription login |
| `api-key-mode-codex` | `false` | Server-side credential switch for Codex agent messages. When `true` and `api-key-codex` is non-empty, spawned Codex agents use that API key. When `false`, or when `api-key-codex` is empty, ilan removes inherited `OPENAI_API_KEY` and the CLI uses its stored team subscription login |
| `api-key-mode-gemini` | `false` | Always `false`. The Gemini backend does not support API key mode; attempting to set it to `true` returns an error |
| `api-key-claude` | _(empty)_ | Anthropic API key passed as `ANTHROPIC_API_KEY` to spawned Claude agents only while `api-key-mode-claude` is `true`. Masked in `ilan config show` (only the last five characters are displayed, preceded by `**`) |
| `api-key-codex` | _(empty)_ | OpenAI API key passed as `OPENAI_API_KEY` to spawned Codex agents only while `api-key-mode-codex` is `true`; a non-empty value is still used to call `gpt-6-luna` for the one-line status summary in `ilan ls` and `ilan dashboard`. When empty, the one-line summary falls back to the server's local `codex` CLI. Masked in `ilan config show` (only the last five characters are displayed, preceded by `**`) |
| `github-token` | _(empty)_ | GitHub personal-access token (needs the `gist` scope). Setting it turns on [Gist conversation mirroring](#gist-conversation-mirroring); leaving it empty keeps the feature off. Masked in `ilan config show` (only the last five characters are displayed, preceded by `**`) |
| `push-contact-for-web-app` | `mailto:ilan@example.com` | Server-side: the VAPID contact sent with every web-app push notification. Apple rejects the token for a URL or a host without a dot, so a value that is not a `mailto:` falls back to the default |
| `tap-message` | _(empty)_ | Server-side: the message `ilan tap` and the web app's Tap button send. Empty means the built-in default. Usually edited with [`ilan tap-message`](#config) |
| `dashboard-interval` | `1` | Client-side: seconds between automatic refreshes in `ilan dashboard` |
| `line-number` | `true` | Client-side: when `true`, `ilan tail` prefixes each assistant line with a yellow `[N]` marker and `ilan reply` / `ilan task branch` expand `@N` into the Nth line as a Markdown blockquote on a line of its own |
| `markdown` | `true` | Client-side: render assistant output as Markdown in `ilan tail`, `ilan reply`, and their task-command equivalents; `-m`/`--md` and `--no-md` override it for one invocation |
| `one-line-summary` | `true` | Client-side: render the `gpt-6-luna`-generated one-line summary in the Status column of `ilan ls` and `ilan dashboard` (`ilan ls -a` never shows it, to keep the longer all-tasks listing compact). The summary is produced by the server: via OpenAI's API when `api-key-codex` is set, otherwise via the server's local `codex` CLI (`codex login` session). This flag only controls whether the client shows it. If on while the server has no `api-key-codex` set, the client prints a note about the CLI fallback. |

### Exact model ids

`model-claude`, `model-codex`, and `model-gemini` hold the exact model id handed to the
backend CLI (`claude --model` / `codex exec --model` / `agy --model`) — never a CLI alias
like `opus`. Aliases hide which model actually runs and silently change
meaning whenever the vendor re-points them, so `ilan config set` rejects
values that don't look like an exact id:

```bash
ilan config set model-claude claude-opus-5-5    # OK
ilan config set model-claude opus               # rejected
ilan config set model-codex gpt-6.2-sol         # OK
ilan config set model-codex sol                 # rejected
ilan config set model-gemini gemini-4-neon      # OK
ilan config set model-gemini neon               # rejected
```

The guardrail is a format check — the vendor prefix (`claude-` for
`model-claude`; `gpt-`/`o` for `model-codex`; `gemini-` for `model-gemini`) plus version digits. It
rejects bare aliases and typos, but cannot verify that a well-formed id
actually exists; the backend CLI reports that at spawn time. Config files
written before this rule that still hold an alias fall back to the default
on load.

### Paying account

The attribution lines in `ilan tail` and the Gist comments also name which
account paid for the message — `budget: Team` for a subscription plan, or
`budget: API` when the spawn authenticated with an API key:

```
The last assistant message is generated by claude-opus-5 (effort: xhigh, budget: Team)
```

Neither CLI records this in its session log, so ilan resolves it from the exact
credentials used at spawn time and caches it on the task, the same way it
caches the reasoning effort the task's level resolved to. With `api-key-mode-claude` or `api-key-mode-codex` enabled, a non-empty matching
`api-key-claude` or `api-key-codex` produces `budget: API`. Otherwise ilan
removes inherited `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and
`OPENAI_API_KEY` values before spawning, and the plan name comes from the OAuth
login that `claude` (`~/.claude/.credentials.json`, or the login keychain on
macOS) and `codex` (`~/.codex/auth.json`) already keep on disk. When no
subscription credential can be read, the line simply omits the budget rather
than guessing.

Each new assistant comment mirrored to a GitHub Gist also records the task alias
that was active when the message was generated:

```
*(message is generated by claude-opus-5, task alias: `ds`, effort: xhigh, budget: Team)*
```

The alias is stored with the message rather than looked up during the
asynchronous upload, so changing the task's alias later does not rewrite its
history. Comments created before alias tracking omit this field.

### Message cost

When the message was billed to an API key, the attribution lines close with what
that one message cost, rounded to cents:

```
The last assistant message is generated by claude-opus-5 (effort: xhigh, budget: API, cost: $1.23)
```

The figure covers a single turn, not the task's running total (`ilan ls` tracks
that separately). It is shown only for `budget: API`, where it is money actually
charged. On a subscription the backend still reports a price, but it is what the
tokens *would* have cost on the API rather than credits drawn from the plan, so
a `budget: Team` line omits it rather than quoting a bill nobody pays. `codex
exec` reports no cost at all, so its messages never carry one.

### Message token usage

For messages created after this feature is installed, `ilan tail` prints one
additional line directly below the model attribution:

```
The last assistant message is generated by claude-opus-5 (effort: xhigh, budget: Team)
Tokens: input 12,345, output 678, cached input 90,000
```

These are the counters for the final native assistant model message — not the
internal reasoning and tool-use calls that preceded it, and not the task's
running totals. Codex's native input counter includes cached input, so ilan
subtracts its cached count to keep `input` disjoint from `cached input`, matching
Claude's reporting. Older messages have no per-message counters and omit the
line. Token usage is shown only by `ilan tail`; it is not added to GitHub Gist
comments.

### Time-zone aliases

`time-zone` accepts friendly, case-insensitive aliases so you don't have to
remember IANA names. A raw IANA name (e.g. `Australia/Sydney`) still works.

```bash
ilan config set time-zone tokyo     # → Asia/Tokyo
ilan config set time-zone china     # → Asia/Shanghai
ilan config set time-zone pacific   # → US/Pacific
```

| Alias(es) | Resolves to |
|---|---|
| `china`, `beijing`, `shanghai`, `wuhan` | `Asia/Shanghai` |
| `japan`, `tokyo` | `Asia/Tokyo` |
| `korea`, `seoul` | `Asia/Seoul` |
| `uk`, `london` | `Europe/London` |
| `pacific`, `west`, `western` | `US/Pacific` |
| `atlantic`, `east`, `eastern` | `US/Eastern` |

### Line-number mode

Line numbers are enabled by default on first install. To re-enable them after
turning them off:

```bash
ilan config set line-number true
```

Then `ilan tail <task>` prints each line of every shown assistant message with
a yellow `[N]` prefix; numbering is continuous across all assistant messages
when `-n` surfaces more than one. `ilan reply` (and its `re` shorthand) then
looks up the most recent tail for that task and replaces every `@N` in your
reply with the Nth line as a Markdown blockquote on a line of its own — so
`ilan reply my-task "about @12, what did you mean?"` becomes

```text
about

> the 12th line ...

what did you mean?
```

before being sent. Because the quote is its own block, the words around it are
pushed onto their own lines, with a blank line at each seam; two `@N`
references in one message therefore give you two separate blockquotes. This is
the same shape the web app's "ask about this" button produces from a
selection. Out-of-range references pass through unchanged, and a message where
nothing was substituted is sent exactly as typed.

`ilan task branch` and `ilan task btw` (including their shorthands) do the same expansion on their
first assignment, looking up the cached tail of the parent task. Both accept a
positional instruction; `branch` also accepts `-d "..."` or `-f FILE`. Run
`ilan tail parent` and then `ilan btw parent "explain @12"`, or
`ilan task branch parent -n child -d "redo @12 differently"`, and the child task
starts with the parent's 12th line already quoted.

You can override the config for a single invocation with the
`--line-number` / `--no-line-number` flags on `ilan tail` (and on `ilan re` /
`ilan ls` when only a task name — no response message — is given):

```bash
ilan tail my-task --line-number       # force line numbers on
ilan re my-task --no-line-number      # tail without line numbers
```

`--no-line-number` also drops the Rich Panel border around each entry —
just a plain `Assistant` / `User` header followed by the message body —
so you can copy the content straight out of the terminal without
sweeping up any box-drawing characters. `--line-number` keeps the full
boxed rendering since the `[N]` prefixes need a panel-relative width to
not wrap.

Passing the flag together with a response message
(`ilan re my-task "some response" --no-line-number`) is rejected, since
the flag only affects how tail output is rendered.

`line-number` is a **client-side** config: `ilan config set line-number true`
writes to the local `~/.config/ilan/config.json` instead of going through the
server, so the toggle works the same way whether you're driving a local or
remote `ilan` server (set it on the machine you're running the CLI on).

### Max models (`ilan max` / `ilan unmax`)

```bash
ilan max my-task      # run my-task on its backend's max model
ilan unmax my-task    # back to the default model
ilan add -n my-task -d "…" --max   # create a task already maxed
ilan reply my-task "…" --max       # max the task, then post the reply
ilan reply my-task "…" --unmax     # back to the default model, then reply
```

Each backend has one **max model**: the strongest thing it can run, worth its
price on a hard turn. `ilan max` marks a single task as maxed, leaving every
other task on the configured default. The mark names no model: every spawn of
a maxed task runs whatever max model its backend has at that moment, so once
ilan is updated to a newer Fable or Astra, every maxed task moves to it on its
next reply, with nothing to re-max.

| Backend | Current max model | Tag |
| --- | --- | --- |
| `claude` | Anthropic's Fable (`claude-fable-5-2`) | `FABLE` |
| `codex` | OpenAI's GPT-6.3 Astra (`gpt-6.3-astra`) | `ASTRA` |
| `gemini` | Gemini 4 Carbon (`gemini-4-carbon`) | `CARBON` |

While a task is maxed, its alias is printed in capitals inside square brackets
in `ilan ls` and `ilan dashboard` — `[GK]` where an ordinary task shows `(gk)`
— and in red, the colour the tag itself was drawn in while it still appeared
in the listing and the colour `ilan max` still confirms it in; those two
things are the only mark the listing gives it, and the tag itself is not
printed there. Type the alias either way: `ilan notes GK` and `ilan notes gk`
name the same task. On the web
app the red tag is rendered beside the status on the task list, where it stays
visible on a collapsed card, and beside the status on the task's own page. The
mark is per task and persists across replies until you run `ilan unmax`, which
puts the task back on the regular model for its backend. A
change takes effect on the task's next agent spawn (the next reply), not on an
already-running agent.

Switching backends keeps a maxed task maxed: moved to Codex it runs Astra, moved to Gemini it runs Carbon, and
moved to Claude it runs Fable. The displayed tag changes immediately; the next
reply runs on the new backend's max model. Run `ilan unmax` to clear the mark;
subsequent backend switches keep the task on the configured defaults.

Older versions pinned a maxed task to the exact model id instead. On upgrade,
such a task is read as maxed and runs the current max model from its next
reply, including one still pinned to an earlier Fable. The one exception is a
stale pin of the *other* backend's, left by a switch from before switches
translated pins: that backend always ignored it and ran its default, so the
task stays unmaxed rather than waking up on the expensive model.

`ilan reply` (and its `re` / `ilan task reply` forms) accepts `--max` /
`--unmax` to combine the two steps: the model is switched first, then the
reply is posted, so the reply's own turn already runs on the new model and
the switch persists for every message after it. If the model is already in
the requested state (`--max` on a task already maxed, `--unmax` on a task
already on the default model), the switch is silently skipped and the reply is
posted as usual. Both flags require a reply message — `-e` counts as one — and
are mutually exclusive.

## Web app

The server also serves a phone-first web UI at **`/app`** (`/` redirects there). It ships
with the package, so a running server needs nothing extra:

```bash
open http://127.0.0.1:4526/app/
```

To use it from a phone, point the phone at the machine running the server — a LAN
address, a VPN hostname, an SSH tunnel, or a reverse proxy all work. The app only ever
requests relative URLs, so no server address is configured anywhere. On iOS,
**Share → Add to Home Screen** installs it as a standalone app with its own icon.

| Screen | Commands it covers |
|---|---|
| List | `ls`, `ls -a`, `search`; an expanded card shows the task's note, rendered as Markdown, between its status line and its buttons, and each card also offers `tap`, `done`, `notes` (its sheet has a Clear button to start the note over; saving it empty removes the note, as `notes -c` does), and — on a closed task — `undone` / `undiscard` |
| Task | `tail`, `logs`, `show`; replies render as Markdown, and TeX maths in them (not in notes) is typeset — `$x$` or `\(x\)` inline, `$$x$$` or `\[x\]` on a line of its own (KaTeX, fetched on demand; the TeX source shows when offline) |
| Composer | `reply`, `re`; an unsent reply is kept per task on the phone until it is sent or cleared, or the task is closed (done or discarded, from the app or the CLI) |
| Actions | `tap`, `cancel`, `sleep` (a fixed choice of 15m, 30m, 1h, 2h, 4h or 8h), `done`, `undone`, `undiscard`, `pin`, `unpin`, `max`, `unmax`, `level` (a fixed choice of `low`, `medium` or `max`), `switch-backend`, `rename`, `branch`, `notes`, `kill`, `rm` |
| New task | `add` |
| Settings | `config get`, `config set`, `server status`, `server restart` |

Commands that act on the host running the server stay CLI-only: `attach`, `open`, `log`,
`dashboard`, `update`, `clean`, `clear-everything`, `check-model`, and `ping`. So do
`reply -t`, `unread`, `alias` and `discard`, to keep the actions sheet short. `workdir` and the
credential keys are shown but not editable in Settings.

The list refreshes every 15 seconds while it is the frontmost tab and pauses when it is
not.

Every task shows its [reasoning level](#commands) on a line of its own right beneath
its status — `Reasoning: low ⋅ medium ⋅ max` — listing all three levels the way the
`Reasoning` column of `ilan dashboard` does: only the task's own level is coloured (green
`low`, yellow `medium`, red `max`), and the other two are grey. The line is on an expanded
card and on the task's conversation page; a collapsed card drops it, as it drops the
summary and the note. The level is changed from the task page's `•••` sheet: **Reasoning level…** names the
current level and opens a choice of the three, each drawn in its colour; for a Codex task
the confirmation says that `max` runs at `xhigh` there.

`SLEEPING` tasks use a darker blue than `WORKING` and show a native progress bar
with exact elapsed/total time beside the status. The same component appears on both
the task list and the task's conversation page and advances whenever the view refreshes.

Push notifications are opt-in per phone, from Settings, on a phone that has added the app
to its Home Screen (iOS 16.4 or later; Safari tabs cannot receive them). Once enabled the
phone is told when a task finishes: the task's name, how it finished (`Agent finished`,
`Needs attention` or `Error`) and the one-line summary — never the alias. The note waits for
the summary, so it arrives a few seconds after the finish; a finish inside a `reply -t`
cycle, or one you have already replied to by then, is not announced. Tapping a notification
opens the task. The app icon also
carries a badge with the number of tasks waiting on you. Enabling needs the server-side
support described under [Push notifications (server side)](#push-notifications-server-side).

Views slide or fade in, cards ease open and shut, and sheets rise and fade — all in well
under a quarter of a second, and none of it delays a tap. The whole set follows the
system's Reduce Motion setting: with it on, the app moves nothing.

The web app inherits the server's access model, which has no authentication: anyone who
can reach the server's port can drive your agents. Expose it only on a network you
trust, or put it behind a proxy that authenticates.

### Push notifications (server side)

The server can tell phones that have installed the web app when a task finishes. A
phone subscribes through `GET /push` (the server's public key and how many devices are
subscribed) and `POST /push/subscribe` with the subscription its browser produced;
`POST /push/unsubscribe` forgets it. Each notification carries the task name, how it
finished (`AGENT FINISHED`, `NEEDS ATTENTION` or `ERROR`, in bold capitals like the app's
status pills, so it stands out under the title) and the one-line summary; it is
sent once the summary has been written, a few seconds after the reap, and not at all for a
turn that was replied to or closed in the meantime. A task
on a `reply -t` cycle is never announced, errors included: the cycle re-prompts the agent on
its own, and a looping task that kept failing would otherwise ring the phone every cycle.
The signing key (`push/vapid.pem`, created on first use, never to be committed) and the
device list (`push/subscriptions.json`) live in the workdir; a device whose subscription
has expired (the push service answers 404 or 410) is dropped automatically. The contact
address sent with each push is the `push-contact-for-web-app` setting. Because the workdir is shared, every subscribed
phone hears about every task.

## Agent backends

Choose Claude Code (`claude -p`), Codex (`codex exec`) or Gemini
(Antigravity `agy --print`) independently for each task.

For Gemini, install Antigravity and authenticate on the server host with
[Google Cloud application default credentials](https://antigravity.google/docs/gemini-api/).
Use a billing-enabled project with the Gemini Platform API enabled.

```bash
gcloud auth application-default login --project PROJECT_ID
ilan config set gemini-project PROJECT_ID
ilan add --gemini -n example -d "Review the changes"
ilan switch-backend example codex
```

Gemini uses Neon by default. `ilan max` selects Carbon. The reasoning level
selects the model suffix (`low`, `medium`, or the highest available level).
Ilan requests Google Cloud billing in the global region; Gemini does not support API key mode (`api-key-mode-gemini` is always `false`). It removes inherited Google API keys and never retries on subscription
quota. Check the task stderr on authentication or quota errors. Reply after
fixing the problem to replay the pending messages. Antigravity runs unattended
with tool permissions auto-approved, so use a trusted workspace. Configure
tools for the server account with `agy mcp add` and check them with `agy mcp list`.

Antigravity resumes by conversation ID. A branch starts an independent
conversation seeded with the inherited log. Token totals count only this
invocation's completed steps. Antigravity reports no dollar cost.

```bash
ilan config set default-backend codex  # default backend for new tasks
ilan add -n fix-bug -d "…" --claude    # override the default for one task
ilan task switch-backend fix-bug   # flip an existing task's backend
```

- **Per-task selection.** New tasks use the `default-backend` config value unless `ilan add`
  is given `--claude`, `--codex` or `--gemini`. The task's name is tinted by its engine in `ilan ls` /
  `ilan dashboard` — orange for Claude, light blue for Codex, purple for Gemini — so the running
  backend is legible at a glance.
- **No lost context on switch.** Each backend keeps its *own* native session for
  the task, so switching away and back resumes that backend's conversation rather
  than starting over. On top of the native sessions, ilan keeps a unified
  conversation log (the user prompts + final assistant replies, spanning all
  backends).
- **Catch-up on switch.** `ilan task switch-backend` is *lazy* — it only
  rewires which backend the task uses on its next spawn. A running (`WORKING`
  or `SLEEPING`) task cannot be switched: the command warns and does nothing,
  so an in-flight
  turn is never interrupted (wait for the agent to finish, or `ilan task
  kill` it, then switch). On the incoming backend's next turn it is caught
  up on everything it missed: its native session is resumed and the interim
  turns are injected, or — if that backend has never run this task — a
  fresh session is seeded with the full transcript.
- **Catch-up prompts are size-capped.** A very long history is truncated to the
  newest ~500K characters when it is rendered into the catch-up prompt (Codex
  hard-rejects inputs over 1 MiB); the prompt notes how many earlier turns were
  omitted. The truncation only affects what the incoming backend is shown on the
  switch turn — the full history is always preserved in the task's unified log
  (`ilan log`) and its Gist mirror.

Codex tasks run on the `model-codex` config default (`gpt-6.2-sol`, GPT-6.2 Sol, out of the box) unless the task is
maxed, which runs it on Codex's max model, currently `gpt-6.3-astra` — see [Max models](#max-models-ilan-max--ilan-unmax).

Codex authenticates with the configured `api-key-codex`, passed as
`OPENAI_API_KEY`, only when `api-key-mode-codex` is `true` and the key is non-empty.
Otherwise ilan removes `OPENAI_API_KEY` from the spawn environment and Codex
uses its stored subscription login from `codex login`. Claude follows the same
rule with `api-key-mode-claude` and `api-key-claude`; ilan also removes inherited `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` values in subscription mode. See the `api-key-mode-*` notes
under [Configuration keys](#configuration-keys).

Claude Code reads `CLAUDE.md`, Codex reads `AGENTS.md` and Gemini reads `GEMINI.md`. To keep the same standing instructions
reaching whichever backend runs a task, see
[CLAUDE_VS_CODEX.md](../CLAUDE_VS_CODEX.md).

## Task lifecycle

```
WORKING ──▶ AGENT_FINISHED ──▶ DONE
   │               │
   │               ▼
   │         NEEDS_ATTENTION ◀── undone
   │               │
   ▼               ▼
 ERROR        (reply) ──▶ WORKING
   │
   ▼
(reply) ──▶ WORKING

             DISCARDED ◀── discard
                 │
                 ▼
           (undiscard) ──▶ NEEDS_ATTENTION
```

A task starts `WORKING` the moment it is created; a reply to a finished,
blocked, or errored task immediately re-spawns its agent. There is no cap on
the number of concurrently running agents.

`ilan sleep` moves a `NEEDS_ATTENTION` or `AGENT_FINISHED` task to `SLEEPING`
while its agent waits. When the wait ends, the agent reports back into
`AGENT_FINISHED` or `NEEDS_ATTENTION`; a human reply, tap, or cancel interrupts
the wait and resumes ordinary `WORKING`.

A [burnable](#burnable-tasks-xxx-) task (name starting with `xxx-`) never reaches
`DONE` or `DISCARDED`: those two commands delete it instead, so it leaves the
diagram above rather than moving down it.

Agents self-report their status via a `[STATUS: DONE]` or `[STATUS: NEEDS_ATTENTION]` marker injected into every prompt. The injected convention also requires the agent to provide a substantive answer before emitting the marker.

All `claude -p` processes are spawned with `cwd` set to the configured workdir so that Claude Code stores sessions under a consistent project directory. This ensures `--resume` can always locate prior sessions.

## Architecture

```
┌─────────────┐         HTTP/JSON           ┌──────────────────┐
│  ilan CLI   │ ◀─────────────────────────▶ │  ilan server     │
│  (client)   │    localhost:4526           │  (background)    │
└─────────────┘                             │                  │
                                            │  ┌────────────┐  │
                                            │  │ reaper     │  │ ── poll every 3s
                                            │  └────────────┘  │
                                            │        │         │
                                            │        ▼         │
                                            │  ┌────────────┐  │
                                            │  │ runner     │  │ ── spawns claude -p / codex exec
                                            │  └────────────┘  │
                                            │        │         │
                                            └────────┼─────────┘
                                                     ▼
                                            ┌────────────────┐
                                            │  ~/.ilan/      │
                                            │  tasks.json    │
                                            │  logs/*.jsonl  │
                                            │  output/*.json │
                                            └────────────────┘
```

The server auto-starts on the first CLI command and recovers gracefully on restart by reading task state and agent output files from the workdir. The runner drives each task through a pluggable backend adapter (`src/ilan/backends/`: `claude.py`, `codex.py`, `gemini.py`) selected by the task's engine — see [Agent backends](#agent-backends).

## Gist conversation mirroring

Set a `github-token` (a GitHub personal-access token with the `gist` scope) to mirror every task's conversation to a **secret GitHub Gist**, giving you a clean web view of the whole user ↔ agent exchange:

```bash
ilan config set github-token ghp_xxxxxxxxxxxxxxxxxxxx
```

- Each task gets **one** secret Gist. Its description uses the plain-text format `ilan task (task-name)`, so the task is identifiable in the browser-tab title; both the description and the landing-page heading are refreshed after `ilan rename`. For a root task the landing file is otherwise just a title card — the conversation itself is posted as Gist **comments**, one message per comment, so GitHub renders the `User` and `Assistant` turns as separate Markdown bubbles. Each comment's bold role header carries that message's own timestamp — `User (2026-07-24, 16:46:03 PDT)` — rendered in the `time-zone` configured on the host running the server, so a backfilled conversation still shows when each message was actually sent rather than when it was mirrored. Messages are already Markdown, so they are posted as-is — except that LaTeX math delimiters (`\(…\)` and `\[…\]`), which GitHub Markdown does not render, are rewritten to GitHub's math syntax (`` $`…`$ `` inline and ` ```math ` blocks; code blocks and inline code are left untouched). Assistant comments end with an italic attribution line naming the model that generated the message, the reasoning effort it ran at, the account that paid for it, and — when that account is an API key — what the message cost.
- **Branched tasks reuse parent history by reference**: the child's landing file links directly to the parent's final comment at the branch point. The inherited prefix remains available locally to the child agent and through `ilan log`, but it is not posted again to the child Gist; only messages added after branching become child comments. Nested branches use the same scheme, so every Gist contains just that task's divergent suffix.
- Mirroring is fully **asynchronous**: a background syncer thread does all GitHub I/O off the hot path, so it never blocks the reaper or a client reply. As soon as a message is appended to a task's log, the task is enqueued and mirrored shortly after.
- **Existing tasks are back-filled**: the first new message on any pre-existing task creates its Gist and posts the entire prior history in order. Existing mirrored tasks also upgrade their browser-tab title on their next Gist sync, including after `ilan rename`.
- **The task name is the link**: in `ilan ls` (including `--concise`), `ilan search`, and `ilan dashboard`, a mirrored task's name is underlined and hyperlinked to its Gist, so a click in any terminal that supports OSC 8 links opens the conversation. A task with no Gist yet is left plain, which is how the two are told apart at a glance.
- **Bookmarks point into the Gist**: `ilan bookmark NAME` saves the permalink to the comment holding the task's latest reply, `ilan bookmarks` lists what you saved, and `ilan bookmark-open HASH` opens one (see [Tasks](#tasks)). Bookmarking needs mirroring on.

Leaving `github-token` empty keeps the feature off; nothing is sent to GitHub. GitHub access uses the REST API directly over `urllib` (no `gh` dependency), so it works the same on a laptop or a remote server.
