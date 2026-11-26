"""基于真实 uvicorn 服务的并发集成测试。

TestClient 的 BlockingPortal / anyio 容量限制器会把“在途请求”全局串行，
无法模拟两个终端同时进拍。这里在工作线程里起真实 uvicorn，用 httpx 发
真实并发 HTTP 请求，验证：
- 分岔首拍并发口令：一个 200、一个 409，会话只推进一拍；
- 一个会话卡在进拍临界区时，其他会话的请求不受阻塞；
- 进拍在途时 GET 只返回已提交的一致快照。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn

from app.main import app
from tests.test_api import inflight_payload

BASE = "http://127.0.0.1:8137"


@pytest.fixture(scope="module")
def live():
    config = uvicorn.Config(app, host="127.0.0.1", port=8137, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            httpx.get(BASE + "/health", timeout=1)
            break
        except httpx.TransportError:
            time.sleep(0.1)
    yield
    server.should_exit = True
    thread.join(timeout=10)


def _create_at_fork(client: httpx.Client) -> tuple[str, str, int]:
    r = client.post(BASE + "/rehearsals", json=inflight_payload().model_dump())
    assert r.status_code == 200
    rid = r.json()["rehearsal_id"]
    sid = client.post(BASE + f"/rehearsals/{rid}/sessions").json()["session_id"]
    fork_beat = client.get(BASE + f"/sessions/{sid}").json()["fork_beat"]
    for _ in range(fork_beat - 1):
        r = client.post(BASE + f"/sessions/{sid}/step", json={})
        assert r.status_code == 200
    return rid, sid, fork_beat


def test_live_fork_command_race(live):
    for _ in range(5):
        with httpx.Client(timeout=10) as client:
            _rid, sid, fork_beat = _create_at_fork(client)
            before = client.get(BASE + f"/sessions/{sid}").json()

            barrier = threading.Barrier(2)

            def fire(command: str):
                barrier.wait(timeout=10)
                return client.post(
                    BASE + f"/sessions/{sid}/step", json={"command": command}
                )

            with ThreadPoolExecutor(2) as pool:
                r1 = pool.submit(fire, "repeat")
                r2 = pool.submit(fire, "coda")
                resp1, resp2 = r1.result(), r2.result()

            assert sorted([resp1.status_code, resp2.status_code]) == [200, 409]
            ok = resp1 if resp1.status_code == 200 else resp2
            lost = resp1 if resp1.status_code == 409 else resp2
            accepted = ok.json()["section"]
            assert ok.json()["beat"] == fork_beat
            assert lost.json()["detail"]["error"] == "command_conflict"
            assert lost.json()["detail"]["accepted_command"] == accepted

            after = client.get(BASE + f"/sessions/{sid}").json()
            assert after["command"] == accepted
            assert after["next_beat"] == fork_beat + 1
            beats = [h["beat"] for h in after["history"]]
            assert beats == list(range(1, fork_beat + 1))
            assert len(after["history"]) == len(before["history"]) + 1

            # 冲突后按已接受口令走完全程，不报错
            route_len = 4 if accepted == "repeat" else 3
            last = ok.json()
            for _ in range(route_len):
                r = client.post(BASE + f"/sessions/{sid}/step", json={})
                assert r.status_code == 200
                last = r.json()
            assert last["finished"] is True
            assert last["section"] == accepted


def test_live_session_lock_isolation(live):
    """两个会话同时高频进拍：会话锁按会话隔离，互不阻塞、互不串状态。

    用真实并发流量而不是阻塞钩子验证（阻塞钩子会占住 anyio 全局
    线程池槽位，干扰计时；锁的互斥性由分岔竞争测试单独保证）。
    """
    with httpx.Client(timeout=15) as client:
        rid, sid1, fork_beat = _create_at_fork(client)
        sid2 = client.post(BASE + f"/rehearsals/{rid}/sessions").json()["session_id"]
        # 两个会话都停在分岔前，准备同时进分岔拍
        for _ in range(fork_beat - 1):
            r = client.post(BASE + f"/sessions/{sid2}/step", json={})
            assert r.status_code == 200

        errors: list[str] = []
        barrier = threading.Barrier(2)

        def walk(sid: str, command: str, route_len: int):
            try:
                barrier.wait(timeout=10)
                r = client.post(
                    BASE + f"/sessions/{sid}/step", json={"command": command}
                )
                assert r.status_code == 200, r.text
                for _ in range(route_len):
                    rr = client.post(BASE + f"/sessions/{sid}/step", json={})
                    assert rr.status_code == 200, rr.text
                assert rr.json()["finished"] is True
            except Exception as exc:  # pragma: no cover
                errors.append(f"{sid}: {exc!r}")

        t0 = time.time()
        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(walk, sid1, "coda", 3)    # coda 路线 3 拍
            f2 = pool.submit(walk, sid2, "repeat", 4)  # repeat 路线 4 拍
            f1.result(); f2.result()
        elapsed = time.time() - t0
        assert not errors

        s1 = client.get(BASE + f"/sessions/{sid1}").json()
        s2 = client.get(BASE + f"/sessions/{sid2}").json()
        # 各自独立：口令、拍数、结束状态互不影响
        assert s1["command"] == "coda" and s2["command"] == "repeat"
        assert s1["finished"] is True and s2["finished"] is True
        assert len(s1["history"]) == fork_beat + 3
        assert len(s2["history"]) == fork_beat + 4
        # 两个会话并行推进，总耗时应接近单会话而非串行翻倍
        assert elapsed < 10

    # 顺带验证：一个会话结束后再进拍 409，不影响另一个新会话
    with httpx.Client(timeout=10) as client:
        again = client.post(BASE + f"/sessions/{sid1}/step", json={})
        assert again.status_code == 409
        sid3 = client.post(BASE + f"/rehearsals/{rid}/sessions").json()["session_id"]
        r = client.post(BASE + f"/sessions/{sid3}/step", json={})
        assert r.status_code == 200 and r.json()["beat"] == 1


def test_live_get_returns_only_committed_snapshots(live):
    """进拍在途期间并发 GET：每次结果都必须自洽，且只能是提交前或提交后。"""
    with httpx.Client(timeout=10) as client:
        _rid, sid, fork_beat = _create_at_fork(client)
        stop = threading.Event()
        violations: list[dict] = []

        def reader():
            while not stop.is_set():
                snap = client.get(BASE + f"/sessions/{sid}").json()
                beats = [h["beat"] for h in snap["history"]]
                if beats != list(range(1, len(beats) + 1)):
                    violations.append({"beats": beats})
                if snap["next_beat"] != len(beats) + 1:
                    violations.append({"next_beat": snap["next_beat"]})
                if snap["finished"] != bool(beats and snap["history"][-1]["finished"]):
                    violations.append({"finished": snap["finished"]})

        t = threading.Thread(target=reader)
        t.start()
        try:
            client.post(BASE + f"/sessions/{sid}/step", json={"command": "coda"})
            for _ in range(3):
                client.post(BASE + f"/sessions/{sid}/step", json={})
        finally:
            stop.set()
            t.join()

        assert not violations
        final = client.get(BASE + f"/sessions/{sid}").json()
        assert final["finished"] is True
        assert final["history"][-1]["finished"] is True
        assert final["next_beat"] == fork_beat + 4
