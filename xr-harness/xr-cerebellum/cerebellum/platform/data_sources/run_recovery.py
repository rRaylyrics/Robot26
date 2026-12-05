"""Reconcile interrupted runs before the new platform accepts requests."""
import time
from pathlib import Path


def recover_runs(root, *, read, patch, sentinel, reconcile, now=None):
    now=time.time() if now is None else now
    recovered=[]
    for path in Path(root).glob('*/run.json'):
        meta=read(str(path))
        if not isinstance(meta,dict) or meta.get('status')!='running':
            continue
        task_id=path.parent.name
        # Old workers may still exist after their parent was killed. This is
        # a cooperative stop for those workers, never an authorization to resume.
        stop=Path(sentinel('stop',task_id))
        stop.parent.mkdir(parents=True,exist_ok=True)
        stop.touch()
        patch(task_id,{
            'status':'finished','watcher_state':'finished','interrupted':True,
            'ended_at':now,'end_time_source':'restart_reconciliation',
            'restart_note':'platform restarted while run was active; execution interrupted, explicit restart required',
        })
        # Publish the durable coordinator terminal state too, rather than wait
        # for a later UI read to discover a stale phase=running snapshot.
        reconcile(task_id,create=False)
        recovered.append(task_id)
    return recovered
