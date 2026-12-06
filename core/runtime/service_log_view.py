"""读取受管服务日志，保留读取位置以衔接历史输出与实时跟随。"""

from __future__ import annotations

import os
import stat
from threading import Event
import time
from pathlib import Path
from typing import BinaryIO, Iterator

TAIL_BLOCK = 65_536
_MAX_LINE = 65_536
_MAX_TAIL_BYTES = 8 * 1024 * 1024
_MAX_ROTATED_BACKUPS = 5  # 与写入侧 service_logs 的默认轮转份数一致。
_TRUNCATED = "…［日志行过长，已截断］\n".encode()


def _open(path: Path) -> BinaryIO | None:
    # 日志应为当前工作区的普通文件。忽略符号链接和可能阻塞的管道。
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if path.is_symlink():
            return None
        raise exc
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            return os.fdopen(fd, 'rb', buffering=0)
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def _identity(file: BinaryIO) -> tuple[int, int]:
    info = os.fstat(file.fileno())
    return info.st_dev, info.st_ino


def _format_line(line: bytes) -> bytes:
    if len(line) > _MAX_LINE:
        return line[:_MAX_LINE] + _TRUNCATED
    return line + b'\n'


def _tail_bytes(
    source: BinaryIO, end: int, count: int, *, block: int, max_bytes: int,
) -> tuple[bytes, bool]:
    """向前扫描，最多读取预算内的字节；返回窗口是否从行中间开始。"""
    chunks = []
    pos = end
    newline_count = 0
    while pos > max(0, end - max_bytes) and newline_count <= count:
        size = min(block, pos, max_bytes - (end - pos))
        pos -= size
        source.seek(pos)
        chunk = source.read(size)
        chunks.append(chunk)
        newline_count += chunk.count(b'\n')
    if not pos:
        return b''.join(reversed(chunks)), False
    source.seek(pos - 1)
    return b''.join(reversed(chunks)), source.read(1) != b'\n'


def _split_tail(raw: bytes, incomplete_first: bool) -> tuple[list[bytes], bytes]:
    parts = raw.split(b'\n')
    pending = parts.pop()
    if incomplete_first and parts:
        # 扫描窗口从某一行中间开始时，不把残片伪装成完整旧日志。
        parts.pop(0)
    return parts, pending


def tail_lines(
    path: Path, n: int, *, block: int = TAIL_BLOCK, max_bytes: int = _MAX_TAIL_BYTES,
) -> list[bytes]:
    """在最多 max_bytes 的窗口内取单个文件最后 n 行。"""
    if n <= 0 or block <= 0 or max_bytes <= 0:
        return []
    if (source := _open(path)) is None:
        return []
    with source:
        end = source.seek(0, os.SEEK_END)
        lines, pending = _split_tail(*_tail_bytes(source, end, n, block=block, max_bytes=max_bytes))
        if pending:
            lines.append(pending)
        return [_format_line(line) for line in lines[-n:]]


def _snapshot(
    path: Path, source: BinaryIO | None, end: int, count: int,
) -> tuple[list[bytes], bytes]:
    """由新向旧读取同一日志流，跨轮转边界按原始字节拼接。"""
    chunks = []
    incomplete_first = False
    remaining_lines = count
    budget = _MAX_TAIL_BYTES if count else _MAX_LINE + 1
    seen = set()

    def collect(file: BinaryIO, file_end: int) -> None:
        nonlocal incomplete_first, remaining_lines, budget
        identity = _identity(file)
        if identity in seen:
            return  # 活动文件或归档可能在读期间重新编号。
        seen.add(identity)
        raw, incomplete = _tail_bytes(file, file_end, remaining_lines,
                                      block=TAIL_BLOCK, max_bytes=budget)
        if raw:
            chunks.append(raw)
            remaining_lines -= raw.count(b'\n')
            budget -= len(raw)
            incomplete_first = incomplete

    if source is not None:
        collect(source, end)
    for index in range(1, _MAX_ROTATED_BACKUPS + 1):
        if remaining_lines < 0 or budget <= 0:
            break
        older = _open(path.with_name(f'{path.name}.{index}'))
        if older is not None:
            with older:
                collect(older, older.seek(0, os.SEEK_END))
    return _split_tail(b''.join(reversed(chunks)), incomplete_first)


def historical_tail(path: Path, n: int) -> list[bytes]:
    """取活动日志和最近轮转档案中的最后 n 行。"""
    if n <= 0:
        return []
    source = _open(path)
    if source is None:
        lines, pending = _snapshot(path, None, 0, n)
    else:
        with source:
            lines, pending = _snapshot(path, source, source.seek(0, os.SEEK_END), n)
    if pending:
        lines.append(pending)
    return [_format_line(line) for line in lines[-n:]]


class _Follower:
    def __init__(self, label: str, path: Path) -> None:
        self.label = label
        self.path = path
        self.source = _open(path)
        self.pending = b''
        self.discarding = False

    def history(self, n: int) -> list[bytes]:
        end = self.source.seek(0, os.SEEK_END) if self.source is not None else 0
        lines, pending = _snapshot(self.path, self.source, end, n)
        if self.source is not None:
            # 使用同一文件描述符和读点。输出历史时新增的日志不会被跳过。
            self.source.seek(end)
        self.pending = pending[:_MAX_LINE + 1]
        return [_format_line(line) for line in lines[-n:]] if n else []

    def _fill(self, data: bytes) -> Iterator[bytes]:
        parts = data.split(b'\n')
        for part in parts[:-1]:
            if not self.discarding:
                yield _format_line(self.pending + part)
            self.pending = b''
            self.discarding = False
        if not self.discarding:
            self.pending += parts[-1]
            if len(self.pending) > _MAX_LINE:
                yield _format_line(self.pending)
                self.pending = b''
                self.discarding = True

    def poll(self) -> tuple[bool, Iterator[bytes]]:
        if self.source is None:
            self.source = _open(self.path)
        if self.source is None:
            return False, iter(())
        if os.fstat(self.source.fileno()).st_size < self.source.tell():
            # 外部截断不是本项目的轮转协议，旧残行不应拼接到新内容。
            self.source.seek(0)
            self.pending = b''
            self.discarding = False
        chunk = self.source.read(TAIL_BLOCK)
        if chunk:
            return True, self._fill(chunk)
        replacement = _open(self.path)
        if replacement is None:
            return False, iter(())
        if _identity(replacement) == _identity(self.source):
            replacement.close()
            return False, iter(())
        # 确认切换后再读一次旧句柄，防止旧文件末尾在上次读到 EOF 后追加。
        try:
            chunk = self.source.read(TAIL_BLOCK)
        except BaseException:
            replacement.close()
            raise
        if chunk:
            replacement.close()
            return True, self._fill(chunk)
        self.source.close()
        self.source = replacement
        # 写入器按字节轮转：一行或一个 UTF-8 字符可以横跨两个文件。
        return True, iter(())

    def close(self) -> None:
        if self.source is not None:
            self.source.close()


def follow_logs(
    targets: list[tuple[str, Path]], *, tail: int = 20, stop_event: Event | None = None,
    poll_interval: float = 0.2,
) -> Iterator[tuple[str, bytes]]:
    """先打印历史，再轮询活动日志，每次对每个服务只读取一块。"""
    readers = []
    try:
        for label, path in targets:
            readers.append(_Follower(label, path))
        history = [reader.history(tail) for reader in readers]
        for reader, lines in zip(readers, history, strict=True):
            for line in lines:
                yield reader.label, line
        while stop_event is None or not stop_event.is_set():
            progress = False
            for reader in readers:
                changed, lines = reader.poll()
                progress |= changed
                for line in lines:
                    yield reader.label, line
            if not progress:
                if stop_event is None:
                    time.sleep(poll_interval)
                else:
                    stop_event.wait(poll_interval)
    finally:
        for reader in readers:
            reader.close()
