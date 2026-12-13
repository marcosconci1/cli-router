# The sandbox

Workers execute locally under sandbox controls. This page explains what the sandbox contains and what a worker can and cannot do.

## What the sandbox does

* The bubblewrap (`bwrap`) launcher mounts the host root read only, then adds writable mounts for a change task's repository, selected Git metadata, CLI state, and shared `/tmp`. Analysis mounts the repository read only. Workers receive memory limits through `systemd-run`.
* Host files are readable except for paths explicitly masked by the launcher. Secret masking covers matching files under the user's home directory outside the target repository; it is not a guarantee that all host secrets are hidden. Repository secrets remain accessible. The scan skips `.git`, `.venv`, `venv`, `node_modules`, `.cache`, and `__pycache__`, and does not follow directory symlinks. Nested `.env`, `.env.*`, and `credentials*` files elsewhere under the home directory are masked.
* In bubblewrap attempts, network access is open. The sandbox does not prevent a worker from transmitting readable data.
* Codex implementation attempts use Codex's native sandbox rather than this outer bubblewrap launcher; the launcher's secret masks do not apply to those attempts. Codex review attempts use the outer sandbox.

## What a worker can do

* Edit files in the target repository in change mode.
* Read host files that are not masked, access the network, and write to the permitted CLI state and temporary paths.
* Commit its own result on the checkout's current branch. An optional `branch` on a change submission lets the router create and select a branch before the worker starts.

## What a worker cannot do

* Plant Git hooks that would run outside the sandbox.
* Switch or detach the checkout of a branch shared with other sessions.
* Escape through Git configuration.

## How Git stays safe

The sandbox binds the task's Git metadata through Git itself:

* A task below its work tree root, or a linked worktree, gets its common Git directory bound writable.
* Hooks, including a `core.hooksPath` inside the work tree, stay read only.
* Git `config` and `HEAD` stay read only.

These controls permit commits while protecting the checkout's hooks and branch pointer. CLI state and temporary files can persist outside the repository.

Branch setup runs under the repository task lock with networking and Git hooks disabled. The router starts the branch at current HEAD in the submitted checkout and preserves staged, unstaged, and untracked content. It reuses an existing branch when it is already checked out there. If the branch exists elsewhere or Git cannot select it, the task blocks before launching a worker. The branch stays checked out so the caller can inspect the result or partial changes.

## The review gate

A commit alone does not finish a task. Two distinct models in fresh contexts and separate disposable snapshots review the change independently by default. Both must pass. The review can be switched off in `cli-router.yaml`; see [Configuration](configuration.md). Reviewers may share a provider, and the implementer's model remains eligible in a fresh context. A failed review sends the task back with the reviewers' required changes, and the router picks a route again. Review-failure repair handoffs require managed `ai-memory` and allow up to one review-repair cycle (`external_repairs`); standalone runs stop after the first attempt with partial changes preserved on disk.

Both reviewers receive the starting commit and the requested task ref when available. A worker can write a commit to another ref while the snapshot still shows the starting branch and a dirty tree. If the task requires a commit, reviewers inspect the ref, its commit range, and the snapshot contents before issuing a verdict.
