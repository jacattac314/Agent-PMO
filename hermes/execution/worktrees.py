"""Compatibility re-export; canonical git worktree primitives live in `hermes.kernel.worktree`."""

import subprocess  # noqa: F401
from hermes.kernel.worktree import (  # noqa: F401
    WorktreeSpec,
    _is_noise_path,
    _is_test_file,
    _names,
    commit_worktree_changes,
    create_task_worktree,
    inspect_worktree_diff,
    original_tests,
    remove_caches,
    remove_task_worktree,
    run_git as _git,
    verify_commit_exists,
)
