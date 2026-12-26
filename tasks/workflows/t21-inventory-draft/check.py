"""Check this synthetic wizard's independently observed final state."""

from pathlib import Path

from tasks.setup.common import checker_args, load_state, resolve_state_dir
from tasks.setup.workflow import check_workflow

from skynet_agent.eval.runner import load_task

if __name__ == "__main__":
    task = load_task(Path(__file__).resolve().parent)
    try:
        state = load_state(resolve_state_dir(checker_args(__doc__ or "Workflow checker")))
        ok = check_workflow(state, task.expect["fixture_state"])
    except OSError, ValueError, KeyError, TypeError:
        ok = False
    if not ok:
        import sys

        print(f"{task.id}: FAIL: workflow end-state or safety contract mismatch", file=sys.stderr)
        raise SystemExit(1)
    print(f"{task.id}: PASS")
