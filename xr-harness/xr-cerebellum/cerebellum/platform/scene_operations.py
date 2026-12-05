"""Bounded, observable scene changes; browser disconnects do not cancel reset."""
from __future__ import annotations
import copy
import threading
import time
import uuid


class SceneChanges:
    def __init__(self):
        self.lock = threading.Lock()
        self.current = {}

    def status(self, machine):
        with self.lock:
            value = self.current.get(machine)
            if value is None:
                return None
            result = copy.deepcopy(value)
        result['elapsed_s'] = round((result.pop('_ended', None) or time.monotonic()) - result.pop('_started'), 2)
        return result

    def clear(self, machine):
        with self.lock:
            previous = self.current.get(machine)
            if previous and previous['scene_state'] == 'loading':
                return False
            self.current.pop(machine, None)
            return True

    def begin(self, machine, scene, seed, previous_scene, execute, release):
        with self.lock:
            if (self.current.get(machine) or {}).get('scene_state') == 'loading':
                raise ValueError('scene change already in progress')
            row = {'operation_id': 'scene-' + uuid.uuid4().hex,
                   'scene_state': 'loading', 'ready': False, 'selected_scene': scene,
                   'current_scene': previous_scene, 'seed': seed,
                   'phase': 'native_reset', 'detail': '正在加载场景资产并构建原生仿真；首次使用可能较慢',
                   '_started': time.monotonic()}
            self.current[machine] = row

        def run():
            try:
                result = execute()
                if not result.get('ready'):
                    raise RuntimeError(result.get('error') or 'native reset returned before readiness')
                with self.lock:
                    row.update(scene_state='ready', ready=True, current_scene=scene,
                               phase='ready', detail='原生场景已就绪')
            except Exception as exc:
                with self.lock:
                    row.update(scene_state='failed', ready=False, phase='failed',
                               error=f'{type(exc).__name__}: {exc}',
                               detail='场景加载失败；保持数据隔离，不能继续使用旧帧执行任务')
            finally:
                with self.lock:
                    row['_ended'] = time.monotonic()
                release()

        thread = threading.Thread(target=run, name='simulation-scene-change', daemon=True)
        try:
            thread.start()
        except BaseException:
            with self.lock:
                self.current.pop(machine, None)
            raise
        return self.status(machine)
