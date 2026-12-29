---
name: worki
description: Work in an isolated worktree that spans several git repos at once, with the `worki` command (WorktreeInspector). Use in a workspace that has a `Main` repo with submodules beside a `Worktrees` folder, when asked to work in a worktree, in parallel with other agents, or without touching Main; when creating, building, previewing, merging or deleting a worktree; when a path is under `Worktrees/`; or when one of Main's repos is on a `preview/…` branch.
---

# Worktrees across several repos

`<workspace>/Main` is a local git repo whose submodules are the product's repos. The user has `Main` open and works in it. A worktree, `<workspace>/Worktrees/<name>`, is a complete second copy of all of them, on a branch called `<name>` in every repo.

Always use `worki`. Plain git gets these wrong: `git worktree add` leaves every repo empty, and `git worktree remove --force` deletes commits that exist nowhere else.

```bash
worki create <name>
```

It finds the workspace around the current folder, so it also works from inside a repo or a worktree. From anywhere else, add `--in <workspace>` right after the command's name. If the command is missing, run `"$(readlink -f ~/.claude/skills/worki)/../../install"`.

## What you may do on your own

| Command | Effect |
|---|---|
| `create <name>` | New worktree from the commits `Main` records. Prints its path. |
| `build <name> <xcodebuild arguments>` | Runs `xcodebuild` on the worktree's Xcode workspace with its own DerivedData and the shared compilation cache. |

## What needs the user's word first

These change `Main`, where the user may have uncommitted work open, or throw something away. Run one only when the user asked for that step.

| Command | Effect |
|---|---|
| `create <name> --snapshot "<message>"` | Also brings `Main`'s uncommitted files, as one commit per repo. When you merge, those files get committed in `Main` under that message. |
| `merge <name>` | Merges every repo's commits into `Main`, nested repos first, then records the new commits. `--squash` lands one commit per repo. `--delete` deletes the worktree afterwards. |
| `attach <name>` | Preview: shows the worktree on `Main`, uncommitted files included, so the user can test it there. `--aside` puts `Main`'s own uncommitted files away meanwhile. |
| `update` | Shows the attached worktree as it is now. |
| `detach` | Ends the preview and restores `Main` exactly. |
| `remove <name>` | Deletes the worktree. Refuses uncommitted or stashed work, and saves unmerged commits in `Main`'s repos under `refs/worktrees/<name>/`. `--discard` throws uncommitted work away. |

The user can do all of this on the page, which `worki` alone opens, so handing over a finished worktree is often enough.

## Working in one

1. Pick a short name for the task that no branch in those repos uses, and create the worktree.
2. If `Main` has uncommitted files your task builds on, say so and ask whether to bring them along. They are not in the worktree otherwise: `git -C Main/<repo> status --short`.
3. Edit only under `Worktrees/<name>/`. Check every absolute path, because the same file exists under `Main/`.
4. Commit in the repo you changed: `git -C Worktrees/<name>/<repo> commit`. Each repo has its own history, and its hooks run as they do in `Main`. Follow the commit style in its log.
5. Build, then tell the user the worktree's name, which repos have commits, and what you built or tested.

Leave these alone inside a worktree:

- **Branches:** stay on `<name>` in every repo. Commits on other branches are not merged.
- **Moved pointers:** a parent repo shows a nested repo as modified after you commit in it. That is expected, and `merge` records it. Don't commit it yourself, and never run `git submodule update`, which would move the repo off your commits.
- **Pushing:** never push from a worktree.

## Building

```bash
worki build <name> -scheme <scheme> -destination 'platform=macOS,arch=arm64' build
```

- `test` works in place of `build`. Shared schemes are the `.xcscheme` files in the repos.
- The first build in a fresh worktree takes minutes and several GB of disk. Run it in the background, one build per worktree at a time.
- Tools that act on what Xcode has open, such as Xcode's MCP server, act on `Main` and not on your worktree.
- For a simulator, use `-destination 'platform=iOS Simulator,id=<UDID>'` with a device no other agent is using.
- Don't launch the app you built: it has the same identity as the user's running copy. Testing it by hand is what `attach` is for.
- Files listed in `Main/.worktreeinclude` are copied in ready-made when the worktree is created. If your change affects how one of them is built, rebuild it.

## While a preview is attached

`Main/.git/preview.json` exists and names the worktree. The affected repos in `Main` are on the temporary branch `preview/<name>`, and the user's own uncommitted work in them is stored until `detach`.

- Don't commit, switch branches or start other work in `Main`. Anything edited there counts as an edit to the preview.
- `create` still works, and starts from `Main` as it is without the preview. `--snapshot` brings the user's own stored files, not the preview or edits made to it.
- `merge`, `remove` and `attach` refuse to run. Keep working in the worktree; the page offers the user an update.
- If the user edited files while testing, `detach` and `update` stop and ask. `--message "<message>"` commits those edits to the worktree, `--discard` throws them away. Let the user choose.

## While something is running

Only one operation runs at a time. `Main/.git/ongoing.json` names it, such as `{"action": "delete", "name": "fix-login"}`. A command says `Main is busy: …; waiting` and then takes its turn, so leave it running and don't start it again. HTTP requests are dropped instead.

## When it refuses

A refusal changes nothing, with two exceptions: repos merged before a `merge` stops stay merged, and an `update` that says `detached, but not attached again` has already restored `Main`.

| It says | Do this |
|---|---|
| `uncommitted changes in …` | Commit them in that repo, or ask before discarding. |
| `Main has not recorded these checkouts` during `create` | Only a warning: the listed repos have newer commits in `Main` that the worktree lacks. If the task needs them, ask the user to record them in `Main` first, then create it again. |
| `already has commits under the name …` | Choose another name. |
| `CONFLICT …` during `merge` | Resolve and commit in the `Main` repo it names, then run the same `merge` again. |
| `local changes … would be overwritten` during `merge` | The user is editing the same file in `Main`. Tell them; don't stash or discard their work. |
| `change the same lines in …` during `attach` | Offer `--aside`. |
| `partly staged files in …` | The user has a half-staged file in `Main`. Ask them to finish staging. |

## HTTP

The page's server takes the same operations as JSON, and listens on this Mac only unless the user starts it with `--host <address>`. Never add `--host` yourself, and never start or stop `worki serve`, which carries every project's page. `worki` prints the project's address, such as `http://127.0.0.1:5190/Example/`, and every path below starts there: `http://127.0.0.1:5190/Example/worktrees`. `GET /projects`, at the root, lists the projects open on that port.

```text
GET  worktrees                      every repo's version, per worktree, the attached preview and the ongoing action
GET  changes                        a WebSocket, described below
GET  history?repo=<path>            one repo's history with every worktree and branch marked
GET  diff?worktree=<name>&repo=<path>&file=<path>
POST worktrees  {"name", "snapshot"?}
POST merge      {"name", "squash"?, "delete"?}
POST delete     {"name"}
POST attach     {"name", "aside"?}
POST update     {"message"? or "discard"?}
POST detach     {"message"? or "discard"?}
```

While an operation runs, every `POST` is dropped at once with status 409 and `{"error", "ongoing": {"action", "name"}}`. Nothing is queued: send it again after the operation has ended. The actions are `create`, `merge`, `delete`, `attach`, `update` and `detach`.

`changes` sends:

- `{"ongoing": {"action", "name"}}` when an operation starts. Nothing else follows until it ends, so don't read in between.
- `{"ongoing": null}` when it ends. Read `worktrees` again.
- An empty message whenever else `worktrees` may have changed.

`GET worktrees` is the quickest overview: a worktree with `"finished": true` has nothing that `Main` lacks.
