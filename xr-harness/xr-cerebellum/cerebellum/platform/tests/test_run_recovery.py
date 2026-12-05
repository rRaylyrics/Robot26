import json
from pathlib import Path
from data_sources.run_recovery import recover_runs


def test_recent_and_old_running_tasks_are_interrupted_without_resuming(tmp_path):
    now=1000000
    for name,status,started in [('recent','running',now-1),('old','running',1),('done','finished',1)]:
        path=tmp_path/name/'run.json';path.parent.mkdir()
        path.write_text(json.dumps({'status':status,'started_at':started,'loop_rc':None}))
    reconciled=[]
    def sentinel(kind,task):return tmp_path/task/(kind+'.flag')
    def patch(task,changes):
        path=tmp_path/task/'run.json';meta=json.loads(path.read_text())
        meta.update(changes);path.write_text(json.dumps(meta))
    def reconcile(task,create):
        assert not create
        assert sentinel('stop',task).exists()
        assert json.loads((tmp_path/task/'run.json').read_text())['status']=='finished'
        reconciled.append(task)
    args=dict(read=lambda path:json.loads(Path(path).read_text()),patch=patch,
              sentinel=sentinel,reconcile=reconcile,now=now)
    assert set(recover_runs(tmp_path,**args))=={'recent','old'}
    assert set(reconciled)=={'recent','old'}
    for task in reconciled:
        meta=json.loads((tmp_path/task/'run.json').read_text())
        assert meta['interrupted'] and meta['ended_at']==now
        assert meta['end_time_source']=='restart_reconciliation'
        assert meta['loop_rc'] is None  # never invent a successful exit
    assert not sentinel('stop','done').exists()
    assert recover_runs(tmp_path,**args)==[]
