# WorktreeInspector

Worktrees for several git repos at once, so each agent can work in its own complete copy. A local page shows what every worktree changed, and creates, previews, merges and deletes them.

![A worktree with changes in two repos, and the diff of one file](docs/worktree.png)

## Install

```bash
./install
```

This adds the `worki` command to your PATH and links the skill for Claude Code. It needs macOS, git and Python 3.12 or newer, and installs nothing else.

## Start

In a workspace:

```bash
worki
```

Opens the page, starting it in the background if needed. `worki stop` stops it. `worki --help` lists the other commands.

### Several projects on one port

```bash
worki serve
```

Runs a small coordinator in this terminal. Every project then opens on its port, each under its own name, such as `http://127.0.0.1:5190/Example/`, and the page can switch between them:

```text
                       worki serve, port 5190
                       hands each connection to its project
                          │                    │
              /Example/ ──┘                    └── /Other/
              worki run                        worki run
```

`worki` and `worki run` look for the coordinator and join it. Without one, each project takes a port of its own from 5190 to 5199. Projects that are already open move over when the coordinator starts, and back to their own ports when it ends. Two folders with the same name need `--name <name>` on one of them.

`worki run` is `worki` in the foreground, without opening the page.

### From other devices

The page has no login and listens on `127.0.0.1` only. To open it from your other devices, put a private proxy such as Tailscale in front:

```bash
tailscale serve --bg 5190
```

`worki open --host <address>`, or `worki serve --host <address>` for every project, also listens on another of this Mac's addresses, or on all of them with `0.0.0.0`. Anyone who can reach that address can then read, merge and delete.

Every command works on the workspace around the current folder, so it also runs from inside a repo or a worktree. To name another, use `worki open <folder>`, and the same for `stop` and `run`. The other commands take `--in <folder>`.

## Workspace

A workspace is a folder that holds a git repo called `Main`, with your repos as its submodules:

```text
workspace/
├─ Main/                what you have open in Xcode
│  ├─ App.xcworkspace
│  ├─ app/              submodule
│  └─ library/          submodule
└─ Worktrees/
   └─ fix-login/        the same, on the branch fix-login in every repo
```

`worki --base <name>` uses a repo other than `Main`.

Ignored files that each worktree needs, such as built frameworks, are listed one per line in `Main/.worktreeinclude`.

## Test

```bash
./test
```

## License

[MIT](LICENSE)
