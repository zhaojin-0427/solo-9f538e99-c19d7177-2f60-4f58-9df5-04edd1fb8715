"""逐拍试走并发与一致性测试（TestClient 进程内确定性用例）。

覆盖修复点：
- 分岔首拍并发口令：恰好一个 200，另一个 409，会话不被改动；
- 冲突后按已接受口令继续走，换页照常换完；
- 未走任何拍时查询返回开场状态；
- 末拍响应 / 会话查询 / 末拍历史三处 finished 一致，结束后再进拍 409；
- 进拍临界区的读一致性不变量。

真实“两个终端同时发请求”的在途并发、会话锁隔离由
test_live_concurrency.py 起真实 uvicorn 验证（TestClient 的
BlockingPortal / anyio 容量限制器会把在途请求全局串行，无法模拟）。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import app
from tests.test_api import inflight_payload

client = TestClient(app)


def _new_session_at_fork() -> tuple[str, str, int]:
    """创建试排并走到分岔前一拍，返回 (rid, sid, fork_beat)。"""
    resp = client.post("/rehearsals", json=inflight_payload().model_dump())
    assert resp.status_code == 200
    rid = resp.json()["rehearsal_id"]
    sid = client.post(f"/rehearsals/{rid}/sessions").json()["session_id"]
    fork_beat = client.get(f"/sessions/{sid}").json()["fork_beat"]
    for _ in range(fork_beat - 1):
        r = client.post(f"/sessions/{sid}/step", json={})
        assert r.status_code == 200
    return rid, sid, fork_beat


def _fire_fork_command(sid: str, command: str):
    return client.post(f"/sessions/{sid}/step", json={"command": command})


# --------------------------------------------------------------------------- #
# 分岔口令竞争
# --------------------------------------------------------------------------- #
def test_concurrent_fork_commands_only_one_accepted():
    # 多轮压测：不强制同时刻，只让两个口令请求并发竞争；
    # 锁保证临界区串行，无论线程怎么调度结果都必须确定。
    for _ in range(8):
        _rid, sid, fork_beat = _new_session_at_fork()
        before = client.get(f"/sessions/{sid}").json()

        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(_fire_fork_command, sid, "repeat")
            f2 = pool.submit(_fire_fork_command, sid, "coda")
            r1, r2 = f1.result(), f2.result()

        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 409], (r1.text, r2.text)
        ok = r1 if r1.status_code == 200 else r2
        conflict = r1 if r1.status_code == 409 else r2
        body_ok, body_conflict = ok.json(), conflict.json()

        # 成功的请求恰好推进一拍
        assert body_ok["beat"] == fork_beat
        assert body_ok["is_fork_beat"] is True
        accepted = body_ok["section"]
        assert accepted in ("repeat", "coda")

        # 失败的请求一定是 409 口令冲突且不改动会话：
        # 第一请求已在锁内接受口令，第二请求无论何时拿到锁都被拒。
        detail = body_conflict["detail"]
        assert detail["error"] == "command_conflict"
        assert detail["accepted_command"] == accepted

        after = client.get(f"/sessions/{sid}").json()
        assert after["command"] == accepted
        assert after["next_beat"] == fork_beat + 1
        assert [h["beat"] for h in after["history"]] == list(range(1, fork_beat + 1))
        assert len(after["history"]) == len(before["history"]) + 1
        # 冲突请求没有留下第二条分岔拍记录
        assert sum(1 for h in after["history"] if h["beat"] == fork_beat) == 1


def test_loser_request_can_repeat_without_side_effects():
    """被 409 拒绝的请求再发一次仍是 409，会话状态保持不变。"""
    _rid, sid, fork_beat = _new_session_at_fork()
    r1 = client.post(f"/sessions/{sid}/step", json={"command": "coda"})
    assert r1.status_code == 200

    # 已接受口令后再发口令：一律 command_conflict，且不改动会话
    for _ in range(2):
        r = client.post(f"/sessions/{sid}/step", json={"command": "repeat"})
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "command_conflict"
        assert r.json()["detail"]["accepted_command"] == "coda"

    sess = client.get(f"/sessions/{sid}").json()
    assert sess["command"] == "coda"
    assert sess["next_beat"] == fork_beat + 1
    assert len(sess["history"]) == fork_beat

    # 不带口令的正常进拍不受影响
    r_ok = client.post(f"/sessions/{sid}/step", json={})
    assert r_ok.status_code == 200
    assert r_ok.json()["beat"] == fork_beat + 1


def test_accepted_command_drives_rest_of_route_and_turn_finishes():
    """冲突后按已接受口令继续走；分岔拍正在换的页照常换完、不可中断。"""
    _rid, sid, fork_beat = _new_session_at_fork()
    with ThreadPoolExecutor(2) as pool:
        f1 = pool.submit(_fire_fork_command, sid, "repeat")
        f2 = pool.submit(_fire_fork_command, sid, "coda")
        results = [f1.result(), f2.result()]
    accepted = next(r.json()["section"] for r in results if r.status_code == 200)

    # 分岔拍 B 屏换页仍在进行（inflight 场景：3->5 跨分岔点）
    fork_view = next(r.json() for r in results if r.status_code == 200)
    assert fork_view["turning"] == ["B"]
    assert fork_view["screen_b"]["target"] == 5

    # 后续按已接受口令走完全程
    route_len = 4 if accepted == "repeat" else 3
    last = fork_view
    for _ in range(route_len):
        r = client.post(f"/sessions/{sid}/step", json={})
        assert r.status_code == 200, (accepted, r.text)
        last = r.json()
    assert last["finished"] is True
    assert last["section"] == accepted

    history = client.get(f"/sessions/{sid}").json()["history"]
    assert len(history) == fork_beat + route_len
    assert all(h["requirement_satisfied"] for h in history)
    assert all(len(h["turning"]) <= 1 for h in history)


def test_command_conflict_branch_deterministic():
    """确定性覆盖 command_conflict：第一口令已接受并提交后，同场再来
    一个口令必须 409，且会话完全不变（无论当前拍是否还是分岔拍）。"""
    _rid, sid, fork_beat = _new_session_at_fork()
    r1 = client.post(f"/sessions/{sid}/step", json={"command": "coda"})
    assert r1.status_code == 200
    history_len = fork_beat  # 已落 4 拍

    r = client.post(f"/sessions/{sid}/step", json={"command": "repeat"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "command_conflict"
    assert detail["accepted_command"] == "coda"
    assert detail["fork_beat"] == fork_beat

    after = client.get(f"/sessions/{sid}").json()
    assert after["command"] == "coda"
    assert after["next_beat"] == fork_beat + 1
    assert len(after["history"]) == history_len


def test_failed_step_never_mutates_session():
    """所有 409 失败路径（缺口令/冲突/误发口令）都不写任何状态。"""
    _rid, sid, fork_beat = _new_session_at_fork()
    baseline = client.get(f"/sessions/{sid}").json()

    # 分岔拍缺口令
    r = client.post(f"/sessions/{sid}/step", json={})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "command_required"
    assert client.get(f"/sessions/{sid}").json() == baseline

    # 分岔前误发口令（用新会话）
    sid2 = client.post(f"/rehearsals/{_rid}/sessions").json()["session_id"]
    base2 = client.get(f"/sessions/{sid2}").json()
    r = client.post(f"/sessions/{sid2}/step", json={"command": "repeat"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "unexpected_command"
    assert client.get(f"/sessions/{sid2}").json() == base2


def test_missing_command_still_409_under_serialization():
    """分岔拍不给口令依旧 409 command_required，且不推进、不占口令。"""
    _rid, sid, fork_beat = _new_session_at_fork()
    r = client.post(f"/sessions/{sid}/step", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "command_required"

    sess = client.get(f"/sessions/{sid}").json()
    assert sess["next_beat"] == fork_beat
    assert sess["command"] is None
    # 之后补口令仍能正常进拍
    r2 = client.post(f"/sessions/{sid}/step", json={"command": "coda"})
    assert r2.status_code == 200
    assert r2.json()["beat"] == fork_beat


# --------------------------------------------------------------------------- #
# 查询一致性：开场状态、进拍中的快照
# --------------------------------------------------------------------------- #
def test_fresh_session_returns_opening_state():
    _rid, sid, fork_beat = _new_session_at_fork()
    fresh_sid = client.post(f"/rehearsals/{_rid}/sessions").json()["session_id"]
    view = client.get(f"/sessions/{fresh_sid}").json()
    assert view["next_beat"] == 1            # 还没走过任何一拍
    assert view["fork_beat"] == fork_beat
    assert view["command"] is None
    assert view["finished"] is False
    assert view["history"] == []


def test_get_never_observes_partial_step():
    """进拍临界区期间并发 GET：每次查询都必须是自洽的已提交快照。

    用大量并发读 + 写校验不变量：next_beat == len(history)+1，
    历史拍号连续无重复，finished 与末拍记录一致。
    """
    _rid, sid, fork_beat = _new_session_at_fork()
    stop = threading.Event()
    bad: list[dict] = []

    def reader():
        while not stop.is_set():
            snap = client.get(f"/sessions/{sid}").json()
            beats = [h["beat"] for h in snap["history"]]
            if beats != list(range(1, len(beats) + 1)):
                bad.append({"beats": beats})
            if snap["next_beat"] != len(beats) + 1:
                bad.append({"next_beat": snap["next_beat"], "len": len(beats)})
            if snap["finished"] != bool(beats and snap["history"][-1]["finished"]):
                bad.append({"finished_mismatch": snap})

    t = threading.Thread(target=reader)
    t.start()
    try:
        client.post(f"/sessions/{sid}/step", json={"command": "coda"})
        for _ in range(3):
            client.post(f"/sessions/{sid}/step", json={})
    finally:
        stop.set()
        t.join()
    assert not bad

    final = client.get(f"/sessions/{sid}").json()
    assert final["finished"] is True
    assert final["next_beat"] == fork_beat + 4  # 共用 4 拍 + coda 3 拍


def test_last_beat_finished_consistent_everywhere():
    """末拍响应、会话查询、末拍历史三处 finished 必须一致。"""
    _rid, sid, _fork = _new_session_at_fork()
    client.post(f"/sessions/{sid}/step", json={"command": "coda"})
    for _ in range(2):
        client.post(f"/sessions/{sid}/step", json={})
    last_resp = client.post(f"/sessions/{sid}/step", json={})
    assert last_resp.status_code == 200
    assert last_resp.json()["finished"] is True
    assert "结束" in last_resp.json()["note"]

    sess = client.get(f"/sessions/{sid}").json()
    assert sess["finished"] is True
    assert sess["history"][-1]["beat"] == last_resp.json()["beat"]
    assert sess["history"][-1]["finished"] is True

    # 结束后再进拍 -> 409，且历史不变
    again = client.post(f"/sessions/{sid}/step", json={})
    assert again.status_code == 409
    sess2 = client.get(f"/sessions/{sid}").json()
    assert len(sess2["history"]) == len(sess["history"])
    assert sess2["finished"] is True
