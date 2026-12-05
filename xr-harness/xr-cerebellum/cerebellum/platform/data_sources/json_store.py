"""文件级 JSON 持久化原语（原子写 + 尽力读）。

职责边界（Step 1/4 从 server.py 平移拆出，行为零变化）：
- 只提供「把一个 Python 对象按既定序列化参数落到 JSON 文件」与「把 JSON 文件
  尽力读回」两个方向的通用原语；本模块不认识任何业务 schema（settings/
  system0/vla registry/run.json/manifest 的字段约束全部留在 server.py 侧）。
- 写路径统一原子化：同目录 tmp 文件 + os.replace，读者永远看到完整旧文件或
  完整新文件，不会读到半截 JSON（与 plan.rewrite / 旧 _write_vla_registry_
  document / _write_settings / _system0_save_payload 的既有原子写先例同款）。
- 不 import server（严禁循环依赖）；本模块仅依赖 stdlib。

迁移来源（server.py 2026-08 拆分盘点，符号 → 去向）：
- _read_json / _load_json / _load_recording_manifest 三个逐字同体的
  「dict 或 None」读取器 → read_dict；
- _load_settings / _load_system0 / _read_vla_backends_file
  内嵌的 open+json.load → read_dict/read_json；
- _write_vla_registry_document / _write_settings / _system0_save_payload
  三处复制的 tmp+os.replace 原子写块 → write_json（fsync=True 保住前两者
  /后两者的 flush+fsync 落盘强度差异）；
- _write_json 本体（run.json/manifest/哨兵等的热写路径）→ server.py 保留
  一行薄壳（它额外承担人工辅助哨兵负缓存的写侧打穿，缓存语义留在 server），
  序列化与原子性转调本模块；vla_profile.json 与 exit.json 两处零散
  json.dump 亦改调本模块，序列化参数逐点对齐、字节不变。

并发与命名约定：tmp 名为 "{path}.tmp-{pid}-{自增序号}"——沿用旧原子写者的
".tmp-" 前缀族（目录扫描按 *.json 匹配不会误收），pid+序号保证同进程多线程
并发写同一路径时互不共用 tmp 文件（末次 replace 胜出，无交错、无撕裂）。
刻意不用 tempfile.mkstemp：它建出的文件是 0600，而 open("w") 按 umask 落
0644——vla_profile.json 等会被其他容器/进程读取，权限面必须与既往逐字一致。
"""

import itertools
import json
import os

# 同进程内 tmp 文件名的唯一化序号：itertools.count() 取号无锁且线程安全
# （CPython 的 C 级 next 是原子的），配合 pid 足以避免任何两条并发写共用 tmp。
_TMP_SEQUENCE = itertools.count()


def write_json(path, data, *, indent=2, ensure_ascii=False, newline=True,
               fsync=False):
    """原子写 JSON：同目录 tmp 文件 + os.replace 整体替换 ``path``。

    序列化参数默认对齐 server 侧主流写点（旧 _write_json / vla registry /
    settings / system0）：ensure_ascii=False、indent=2、末尾补一个换行；
    个别写点按原样覆写——vla_profile.json 不带末尾换行（newline=False），
    exit.json 是紧凑单行（indent=None, newline=False）。
    fsync=True 复刻 settings/system0 旧写点的 flush+os.fsync 落盘强度
    （vla registry / 哨兵等其余写点历来不 fsync，保持默认 False 不加戏）。

    异常面与既往一致：目录不存在 / 磁盘满 / 不可序列化对象等按原样抛出
    （OSError / TypeError 由调用方自行捕获）；任何失败都会尽力清掉 tmp
    残留（进程级崩溃残留与旧写点行为相同，不额外承诺）。
    """
    tmp = f"{path}.tmp-{os.getpid()}-{next(_TMP_SEQUENCE)}"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=ensure_ascii, indent=indent)
            if newline:
                handle.write("\n")
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        # 失败清理：replace 之前抛出的任何异常都把 tmp 拉走，不在目标目录
        # 留垃圾（对齐 plan.rewrite 的清理先例）；清理本身的失败不可遮蔽
        # 原始异常，吞成 OSError 静默即可。
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    """尽力读 JSON 文件：文件不存在 / 打不开 / 坏 JSON 一律返回 ``default``。

    异常口径与 server 旧读取器逐字一致：(OSError, ValueError, TypeError)
    ——覆盖缺文件/权限类、JSON 解析错（含 UnicodeDecodeError）、个别
    传入类型错；不吞 KeyboardInterrupt/SystemExit 等控制流异常。
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return default


def read_dict(path):
    """「dict 或 None」读取器：读出的顶层不是对象（列表/标量/坏 JSON/缺文件）
    一律 None。server 旧 _read_json/_load_json/_load_recording_manifest 的
    逐字收编，热读路径（哨兵 mtime 缓存、plan 快照）沿用同一语义。"""
    value = read_json(path)
    return value if isinstance(value, dict) else None
