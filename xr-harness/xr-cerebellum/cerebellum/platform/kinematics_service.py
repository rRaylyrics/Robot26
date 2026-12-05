"""Bounded computation worker for optional Pinocchio, isolated from media I/O."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

_slots = threading.BoundedSemaphore(2)


def convert(request):
    if not isinstance(request,dict) or set(request) != {'model','operation','input'}:
        return dict(ok=False,code='invalid_conversion',error='需要 model、operation、input',motion_executed=False),400
    try:
        payload=json.dumps(request,allow_nan=False).encode()
        if len(payload)>5*1024*1024: raise ValueError('计算输入超过容量')
    except (TypeError,ValueError) as exc:
        return dict(ok=False,code='invalid_conversion',error=str(exc),motion_executed=False),400
    if not _slots.acquire(blocking=False):
        return dict(ok=False,code='conversion_busy',error='运动学计算繁忙',motion_executed=False),503
    try:
        python=os.environ.get('CEREBELLUM_KINEMATICS_PYTHON') or sys.executable
        robot_src=Path(__file__).resolve().parents[1]/'robot/src'
        env={key:os.environ[key] for key in ('PATH','LANG','LC_ALL') if key in os.environ}
        env['PYTHONPATH']=str(robot_src)
        process=subprocess.run([python,'-m','cerebellum_robot.kinematics'],input=payload,
            capture_output=True,timeout=20,env=env)
        result=json.loads(process.stdout)
        if process.returncode or not isinstance(result,dict): raise ValueError('invalid solver response')
        return result,200 if result.get('ok') else 422
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        return dict(ok=False,code='solver_unavailable' if isinstance(exc,OSError) else 'conversion_failed',
                    error=str(exc),motion_executed=False),503
    finally: _slots.release()
