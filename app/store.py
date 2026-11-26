"""内存存储：试排方案与逐拍试走会话（进程内字典，重启清空）。

并发约定：每个试走会话自带一把可重入锁。逐拍进拍（step）的
“检查-推进-落历史”整段临界区，以及会话查询的快照读取，都在该锁内完成，
保证同一会话的并发请求串行化、不同会话互不阻塞。
"""
from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager

from .engine import initial_state
from .models import RehearsalCreate
from .planner import plan_rehearsal

_rehearsals: dict[str, dict] = {}
_sessions: dict[str, dict] = {}
# 保护 _sessions / _rehearsals 字典本身的增删查
_store_lock = threading.RLock()


def create_rehearsal(payload: RehearsalCreate) -> str:
    plan = plan_rehearsal(payload)
    rid = uuid.uuid4().hex[:12]
    with _store_lock:
        _rehearsals[rid] = {
            "id": rid,
            "payload": payload,
            "plan": plan,
        }
    return rid


def get_rehearsal(rid: str) -> dict:
    with _store_lock:
        if rid not in _rehearsals:
            raise KeyError(rid)
        return _rehearsals[rid]


def list_rehearsals() -> list[dict]:
    with _store_lock:
        return [
            {"rehearsal_id": rid, "fork_beat": r["plan"]["fork_beat"]}
            for rid, r in _rehearsals.items()
        ]


def create_session(rid: str) -> str:
    with _store_lock:
        rec = get_rehearsal(rid)
        sid = uuid.uuid4().hex[:12]
        plan = rec["plan"]
        payload = rec["payload"]
        durations = {int(p): d for p, d in payload.durations.items()}
        _sessions[sid] = {
            "id": sid,
            "rehearsal_id": rid,
            "beat": 0,  # 下一拍要走到的全局拍号
            "state": initial_state(payload.start_page_a, payload.start_page_b),
            "command": None,
            "finished": False,
            "durations": durations,
            "plan": plan,
            "payload": payload,
            "history": [],
            # 会话级锁：同一试走的进拍/查询串行化，不同会话互不影响
            "lock": threading.RLock(),
        }
    return sid


def get_session(sid: str) -> dict:
    with _store_lock:
        if sid not in _sessions:
            raise KeyError(sid)
        return _sessions[sid]


@contextmanager
def session_lock(sid: str):
    """取得某个试走会话的会话级锁（不存在则抛 KeyError）。"""
    sess = get_session(sid)
    with sess["lock"]:
        yield sess
