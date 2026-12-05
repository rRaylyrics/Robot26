"""One request's execution source: an active run always wins.

2026-11-14 用户定调：控制台不再提供「下一任务执行设备」。唯一能改执行设备的
入口是 System0 面板的主从切换，因此空闲状态/相机读取一律走既有的、按从端解析
的历史路径；本访问器只负责在同一个请求内复用活动任务的冻结来源。
"""
from .run_source import active_run_source


def read_source(host, machine_id=None):
    return active_run_source(host, machine_id)
