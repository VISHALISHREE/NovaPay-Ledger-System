# Git history cleanup - retired development database password (K2)

## Problem
The project's default development database password was committed in the initial commit (`backend/app/database.py`,
`docker-compose.yml`) and removed from the code in the next commit, but stayed in history. A later documentation commit
of this project also quoted it. The repository has **no remote**, so it was never pushed; the live database password has
since been rotated (`docs/credential-rotation.md`), which is the real mitigation. The history was then cleaned so the
string cannot leak through a future push or clone.

## Procedure that was used (reproducible)
1. Inspect: 14 commits, one branch (`main`), no tags/stashes/notes/remotes; secret present in 2 revisions only; no `.env`,
   key or dump file ever committed; no other credential-like strings in any revision.
2. Back up **before** rewriting, outside the (OneDrive-synced) project folder:
   `git bundle create ~/NovaPay-backups/novapay-pre-rewrite-<stamp>.bundle --all`, `git bundle verify ...`, and a raw copy
   of `.git` (`~/NovaPay-backups/dot-git-pre-rewrite-<stamp>`). The backups still contain the retired password - once you
   have confirmed the cleaned repository is good, delete them.
3. Rewrite (git-filter-repo was not installed; `git filter-branch` is built in and sufficient for 14 commits):
   `git filter-branch -f --tree-filter 'grep -rIl "<old password>" . | xargs -r sed -i "s/<old password>/REDACTED_DEV_PASSWORD/g"' -- --all`
   Only that literal is replaced; authors, dates, messages and parents are preserved.
4. Purge old objects: `rm -rf .git/refs/original; git reflog expire --expire=now --all; git gc --prune=now --aggressive`.
5. Never push the old objects: nothing was pushed; there is no remote. If you later add a remote, push only this cleaned
   history (and never the backups).

## Evidence (run on 2026-12-05 after the rewrite)
| Check | Result |
|---|---|
| `git log --all -S<old password>` | 0 commits |
| `git grep` in every revision | 0 of 14 revisions contain it |
| commit messages | 0 occurrences |
| byte scan of **every object** in the object database (reachable or not) | 382 objects scanned, 0 hits |
| `git fsck --full --unreachable` | clean (no dangling/unreachable objects) |
| per-commit comparison old vs new (old trees read from the backup) | authors/dates/messages/parents identical for all 14; 12 trees byte-identical; the other 2 differ in 3 files **only** by the substitution (`backend/app/database.py`, `docker-compose.yml`, `docs/release/final-release-report.md`) |
| HEAD tree before / after | identical (`2a67ae9c9f72eb9bf64a4bb188a249ab337663e4`) - the tested source is exactly the source in the cleaned history |
| `.env` | git-ignored (`.gitignore`: `.env`, `.env.*`, except `.env.example`) |
| `.env.example` | placeholders only (checked by `tests/test_credentials_release.py`) |
| current tracked files | no secrets (same test) |

Commit hashes changed for every commit (history rewrite). The old-to-new mapping is the order of `git log`; the new
history starts at `38f07db Initial commit - NovaPay ledger foundation`.

## Residual exposure (honest)
* The project folder lives under OneDrive: OneDrive may retain file versions of the *old* `.git` contents and keeps your
  current `.env` (new password) synced to the cloud. The retired password no longer works, so old copies are harmless; for
  the live password consider moving the project outside synced folders or using a secret manager.
* Anyone who copied the repository before the rewrite still has the retired (now invalid) password.
* The history test `tests/test_credentials_release.py::test_old_default_password_absent_from_all_git_history` guards
  against re-introduction.
