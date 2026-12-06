"""覆盖历史与实时交接，以及轮转时仍属于同一日志流的字节。"""

from core.runtime.service_log_view import follow_logs, historical_tail


class StopAtIdle:
    """在一次无数据轮询后退出，让日志夹具不依赖线程或超时。"""

    stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, timeout):
        self.stopped = True


def test_follow_reads_append_between_history_and_first_poll(tmp_path):
    path = tmp_path / "web.log"
    path.write_bytes(b"history\n")
    lines = follow_logs([("web", path)], stop_event=StopAtIdle())
    assert next(lines) == ("web", b"history\n")
    with path.open("ab") as writer:
        writer.write(b"during history output\n")
    assert list(lines) == [("web", b"during history output\n")]


def test_follow_drains_rotated_file_and_completes_split_utf8_line(tmp_path):
    path = tmp_path / "auth.log"
    path.write_bytes(b"history\n")
    lines = follow_logs([("auth", path)], stop_event=StopAtIdle())
    assert next(lines) == ("auth", b"history\n")
    event = "服务启动成功\n".encode()
    with path.open("ab") as writer:
        writer.write(b"before rotation\n" + event[:2])
    path.rename(tmp_path / "auth.log.1")
    path.write_bytes(event[2:] + b"after rotation\n")
    assert list(lines) == [
        ("auth", b"before rotation\n"),
        ("auth", event),
        ("auth", b"after rotation\n"),
    ]


def test_follow_bounds_overlong_line_then_reads_next_event(tmp_path):
    path = tmp_path / "web.log"
    path.write_bytes(b"history\n")
    lines = follow_logs([("web", path)], stop_event=StopAtIdle())
    assert next(lines) == ("web", b"history\n")
    with path.open("ab") as writer:
        writer.write(b"x" * (256 * 1024) + b"\nnext event\n")
    warning, next_event = list(lines)
    assert warning[0] == "web"
    assert warning[1].endswith("…［日志行过长，已截断］\n".encode())
    assert len(warning[1]) < 70 * 1024
    assert next_event == ("web", b"next event\n")


def test_historical_tail_reconstructs_line_split_by_previous_rotation(tmp_path):
    path = tmp_path / "auth.log"
    archive = tmp_path / "auth.log.1"
    event = "认证代理已运行\n".encode()
    archive.write_bytes(b"before\n" + event[:2])
    path.write_bytes(event[2:] + b"after\n")
    assert historical_tail(path, 3) == [b"before\n", event, b"after\n"]
    assert list(follow_logs([("auth", path)], tail=2, stop_event=StopAtIdle())) == [
        ("auth", event), ("auth", b"after\n"),
    ]
