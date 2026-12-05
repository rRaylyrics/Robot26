"""直播收发件箱（Watcher 监控三栏的邮件两栏）。

一个信封在本机只留下两处**真实投递事实**，本模块把这两处如实投影成前端卡片：

- **发件箱（out）**：outbox spool（``MAIL_OUTBOX``）——``Mailer.send`` 每次必写
  的一行一封装（主通道底账，可观测的对话记录）。切片是本机**全局** outbox，
  混着同机其它 run 的邮件，按关联键过（``_mail_belongs_to_run``）。
- **收件箱（in）**：两条真实投递路径的并集——
  * **节点信箱** ``<MAILBOX_ROOT>/{new,cur}``：外部（大脑/其它模块）POST
    ``/mail`` 落盘的件（``mail_store.Mailbox`` 的 maildir 两 folder 语义）；
  * **自留信箱** ``<RUNS_ROOT>/<task_id>/monitor_inbox.jsonl``：抄送地址命中
    本机哨兵 ``self`` 时 ``Mailer`` 就地落盘的件——Monitor 抄送自己、watcher
    组织中期上下文那条链。

节点形状与回放 F12 Mails 轨道**同源**（``replay_timeline._mail_node``）：前端
一张邮件卡片组件、一套等级/类别词表、一个详情面板，直播与回放两侧复用，不养
第二份信封投影（等级推导/类别映射各有第三份拷贝是这套协议最容易烂掉的地方）。

投影只做「读 + 过滤 + 排序」，**绝不合成不存在的投递**：in 箱里的件必定来自
上面两条路径之一，out 箱里的件必定来自 spool。范围内的件数与被 wire 上限截掉
的件数分别外露（``matched`` / ``listed`` / ``omitted``），前端照实说明「本栏只列
最近 N 封」，不假装全量。
"""
from __future__ import annotations

import json
import os

# 回放与直播共用同一份「信封 → 轨道节点」投影：_mail_node 建节点、_mail_belongs_
# to_run 判归属、MAIL_DELIVERIES 定投递词表序。跨模块取私有名在本仓有先例
# （watcher/__init__.py 对 core 的转发），这里为的是**唯一事实源**——两处各写一份
# 等级/类别推导才是真的坏事。顶层 import（非相对）与 recordings.py 同款：
# platform/ 目录本身在 sys.path 上（server 与单测都这么进来）。
import replay_timeline  # noqa: E402

MAIL_DELIVERIES = replay_timeline.MAIL_DELIVERIES
_mail_belongs_to_run = replay_timeline._mail_belongs_to_run
_mail_node = replay_timeline._mail_node

#: 单栏 wire 上限：一栏是滚动列表，最近 N 封足够看直播；再多的件由 matched /
#: omitted 如实外露，前端写明「更早的 N 封未加载」而不是静默截断。
LANE_CAP = 120

#: 进程内解析行上限（append-only 账本的内存护栏）：超出丢最旧并记 dropped。
_ROW_CAP = 4000

#: 邮件类别/等级词表在 replay_timeline（MAIL_CATEGORY_BY_EVENT / mail_level），
#: 本模块只用节点投影，不重复登记。
__all__ = ["LANE_CAP", "JsonlCache", "mail_boxes_payload"]


class JsonlCache:
    """按路径增量解析 append-only JSONL（outbox 是 1MB 级、只追加的账本）。

    每轮全量读+解析 1.3MB 是纯浪费：缓存「stat 指纹 + 已消费偏移 + 已解析行 +
    残留半行」后每轮只读新增尾部。文件被截断/轮转（偏移超出当前 size，或
    dev/ino 变了）即整段重来——**绝不错位续读**。行数超 _ROW_CAP 丢最旧并记
    dropped，调用侧如实外露。

    单测隔离：直接建新实例，或 reset() 清账。
    """

    def __init__(self, row_cap: int = _ROW_CAP):
        self.row_cap = int(row_cap)
        self._state: dict = {}

    def reset(self) -> None:
        self._state.clear()

    def rows(self, path):
        """该文件当前全部完整行 → (rows, dropped)；文件不存在 = 空账（不是错误）。"""
        try:
            st = os.stat(path)
        except OSError:
            return [], 0
        fingerprint = (st.st_dev, st.st_ino)
        state = self._state.get(path)
        if state is None or state["fingerprint"] != fingerprint or st.st_size < state["offset"]:
            state = {"fingerprint": fingerprint, "offset": 0, "partial": b"",
                     "rows": [], "dropped": 0}
            self._state[path] = state
        if st.st_size > state["offset"]:
            try:
                with open(path, "rb") as f:
                    f.seek(state["offset"])
                    raw = f.read()
            except OSError:
                return list(state["rows"]), state["dropped"]
            # 读多少就消费多少（offset 只跟文件字节走）；未收尾的半行另存在
            # partial 里等下次追加补齐——两者不能重叠，否则下次会把同一段
            # 半行读两遍（拼出 {"b":{"b":2} 这种畸形行）。
            state["offset"] += len(raw)
            buf = state["partial"] + raw
            if buf.endswith(b"\n"):
                state["partial"] = b""
                complete = buf
            else:
                cut = buf.rfind(b"\n")
                if cut < 0:
                    state["partial"] = buf
                    complete = b""
                else:
                    state["partial"] = buf[cut + 1:]
                    complete = buf[:cut + 1]
            for line in complete.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                state["rows"].append(row)
            over = len(state["rows"]) - self.row_cap
            if over > 0:
                del state["rows"][:over]
                state["dropped"] += over
        return list(state["rows"]), state["dropped"]


def _read_json(path):
    """单一小 JSON 文件（节点信箱的一件）→ dict；坏件/读失败 → None。

    与 mail_store._read_folder 同口径：撕裂的件不让审计视图失明，跳过即可——
    发件方的 spool 才是权威副本。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            row = json.load(f)
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) else None


def _folder_entries(root, folder):
    """节点信箱一个 folder 下的 (文件名, 信封)——按文件名（投递序）排。"""
    directory = os.path.join(root, folder)
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    out = []
    for name in names:
        if not name.endswith(".json"):
            continue
        row = _read_json(os.path.join(directory, name))
        if row is not None:
            out.append((name, row))
    return out


class _Lane:
    """一栏的累积器：按 message_id 归并（同一封的多条投递事实合成一个节点）。

    ``task_id`` 非空时给每个节点盖 ``in_view_run``：``scope="all"`` 下两栏混着
    同机其它 run 的邮件，前端要能一眼分出「这封不是本 run 的」——归属判定复用
    ``_mail_belongs_to_run``（与回放按同一组关联键过滤，不在前端重写一份）。
    """

    def __init__(self, direction, task_id=""):
        self.direction = direction
        self.task_id = task_id or ""
        self.nodes: dict = {}
        self.order: list = []

    def add(self, ev, deliveries, belongs=True):
        message_id = ev.get("message_id")
        if not isinstance(message_id, str) or not message_id.strip():
            return
        message_id = message_id.strip()
        node = self.nodes.get(message_id)
        if node is None:
            if not belongs:
                return
            node = _mail_node(ev, message_id, direction=self.direction)
            if node is None:
                return
            if self.task_id:
                node["in_view_run"] = _mail_belongs_to_run(ev, self.task_id)
            self.nodes[message_id] = node
            self.order.append(message_id)
        for delivery in deliveries:
            if delivery not in node["deliveries"]:
                node["deliveries"].append(delivery)

    def items(self):
        items = [self.nodes[message_id] for message_id in self.order]
        for node in items:
            node["deliveries"].sort(key=MAIL_DELIVERIES.index)
        items.sort(key=lambda node: (node["at_ms"], node["message_id"]))
        return items


def _listed(items, cap=LANE_CAP):
    """wire 投影：件数如实分账（matched / listed / omitted），只发最近 cap 封。"""
    matched = len(items)
    listed = items[-cap:] if matched > cap else items
    return {
        "nodes": listed,
        "matched": matched,
        "listed": len(listed),
        "omitted": matched - len(listed),
    }


def mail_boxes_payload(task_id, scope="run", *, outbox_path, mailbox_root,
                       runs_root, cache=None):
    """收发两箱 → wire 载荷（``GET /mails``）。

    - ``scope="run"``：只收关联键命中 task_id 的件（自留信箱本身按 run 分文件，
      节点信箱按 ``_mail_belongs_to_run`` 过）。
    - ``scope="all"``：本机全部——outbox 全账、节点信箱两个 folder、以及
      ``<runs_root>/*/monitor_inbox.jsonl`` 全部自留信箱（逐文件增量缓存，
      稳态下每轮只 stat，不重复读）。

    task_id 为空时「run」作用域退化为不设限（没有 run 可归属 = 全部），与
    ``_mail_belongs_to_run`` 的既有语义一致。
    """
    scope = "all" if str(scope or "").strip().lower() in ("all", "node", "every") else "run"
    task_id = str(task_id or "").strip()
    cache = cache if cache is not None else JsonlCache()

    # ── 发件箱：outbox spool（主通道底账）────────────────────────────────
    out_rows, out_dropped = cache.rows(outbox_path)
    out = _Lane("out", task_id)
    for ev in out_rows:
        if scope == "run" and not _mail_belongs_to_run(ev, task_id):
            continue
        out.add(ev, ("primary",))
    out_items = out.items()

    # ── 收件箱：节点信箱（投递给本机）+ 自留信箱（抄送本机）──────────────
    inn = _Lane("in", task_id)
    for folder in ("new", "cur"):
        for _name, ev in _folder_entries(mailbox_root, folder):
            if scope == "run" and not _mail_belongs_to_run(ev, task_id):
                continue
            inn.add(ev, ("node_in",))
    if scope == "run":
        self_paths = ([os.path.join(runs_root, task_id, "monitor_inbox.jsonl")]
                      if task_id else [])
    else:
        try:
            names = sorted(os.listdir(runs_root))
        except OSError:
            names = []
        self_paths = [os.path.join(runs_root, name, "monitor_inbox.jsonl")
                      for name in names]
    for path in self_paths:
        rows, _dropped = cache.rows(path)
        for ev in rows:
            if scope == "run" and not _mail_belongs_to_run(ev, task_id):
                continue
            inn.add(ev, ("cc_self",))
    in_items = inn.items()

    out_wire = _listed(out_items)
    in_wire = _listed(in_items)
    return {
        "ok": True,
        "task_id": task_id or None,
        "scope": scope,
        "out": out_wire["nodes"],
        "in": in_wire["nodes"],
        "sources": {
            "out": {"path": outbox_path, "rows": len(out_rows),
                    "rows_dropped": out_dropped,
                    "matched": out_wire["matched"], "listed": out_wire["listed"],
                    "omitted": out_wire["omitted"]},
            "in": {"node_root": mailbox_root,
                   "self_inboxes": [p for p in self_paths],
                   "matched": in_wire["matched"], "listed": in_wire["listed"],
                   "omitted": in_wire["omitted"]},
        },
    }
