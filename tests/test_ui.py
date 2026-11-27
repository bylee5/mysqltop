"""화면 렌더링 테스트 (터미널 없이 Buffer에 그린다)."""

from mysqltop.app import App, Help, Normal
from mysqltop.collector import Snapshot, SnapshotMsg
from mysqltop.model import Mode
from mysqltop.ui import Buffer, UiState, draw, map_key

from test_app import sess, status


def screen(app, w, h):
    buf = Buffer(w, h)
    draw(app, buf, UiState())
    return buf.text()


def test_renders_every_mode_and_popups():
    app = App(["db1"], Mode.QUERIES, 1.0, False)
    ss = [sess(55, 12, STATE="Waiting for table metadata lock", INFO="UPDATE t SET a = 1")]
    for ts in (1000, 1002):
        app.on_message(SnapshotMsg(0, Snapshot(Mode.QUERIES, status(ts, ts), sessions=list(ss))))
    s = screen(app, 220, 30)
    assert "[Q] Query List" in s, s
    assert "Waiting for table meta" in s and "UPDATE t SET a = 1" in s
    assert "qps" in s and "MySQL 8.0.36" in s
    assert "Time▼" in s
    for m in Mode:
        app.mode = m
        assert m.title in screen(app, 220, 30), m
        # 아주 작은 터미널에서도 예외가 나면 안 된다
        screen(app, 20, 5)
        screen(app, 1, 1)
        screen(app, 0, 0)
    app.mode = Mode.QUERIES
    app.input = Help()
    assert "mysqltop help" in screen(app, 120, 40)
    app.input = Normal()
    app.handle_key("ENTER")
    s = screen(app, 120, 40)
    assert "thread 55" in s and "Waiting for table metadata lock" in s


def test_buffer_wide_chars():
    b = Buffer(6, 1)
    b.put(0, 0, "한글ab")
    assert b.text() == "한글ab"
    b.put(0, 1, "x")  # 전각 문자의 반쪽을 덮어쓴다
    assert b.text() == " x글ab"
    b2 = Buffer(3, 1)
    b2.put(0, 0, "가나")
    assert b2.text() == "가 "


def test_map_key():
    assert map_key("\n") == "ENTER" and map_key("\x1b") == "ESC" and map_key("Q") == "Q"
    assert map_key("\x01") is None
