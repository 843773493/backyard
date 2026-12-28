"""活动选集、帧及其摘要的不可变前缀。整页沿用，分支只替换末页和目录路径。"""

from __future__ import annotations

import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import chain
from typing import TypeVar

from immutables import Map

_T = TypeVar("_T")
_PAGE = 64
_SLOT_BYTES = sys.getsizeof((None,)) - sys.getsizeof(())


def trie_bytes(index: Map) -> int:
    # Map 只报告容器头。按每项 128 B 预留共享路径和节点，键和值由调用方另计。
    return sys.getsizeof(index) + len(index) * 128


@dataclass(frozen=True, slots=True, eq=False)
class HistoryPages(Sequence[_T]):
    _pages: Map[int, tuple[_T, ...]]
    _length: int

    def __len__(self) -> int:
        return self._length

    def __sizeof__(self) -> int:
        # 页内只存引用。不同在途快照共享的页也保守地分别计入容量。
        return (object.__sizeof__(self) + trie_bytes(self._pages)
                + len(self._pages) * sys.getsizeof(()) + len(self) * _SLOT_BYTES)

    def __iter__(self) -> Iterator[_T]:
        return chain.from_iterable(self._pages[i] for i in range(len(self._pages)))

    def __getitem__(self, index):
        position = range(self._length)[index]
        if isinstance(position, range):
            return tuple(self[i] for i in position)
        page, offset = divmod(position, _PAGE)
        return self._pages[page][offset]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (tuple, HistoryPages)):
            return NotImplemented
        return self is other or len(self) == len(other) and all(a == b for a, b in zip(self, other, strict=True))

    @classmethod
    def extend(cls, prefix: tuple[_T, ...] | HistoryPages[_T], tail: tuple[_T, ...]) -> tuple[_T, ...] | HistoryPages[_T]:
        if type(prefix) is tuple and type(tail) is tuple and len(prefix) + len(tail) <= _PAGE:
            return prefix + tail
        if type(prefix) is cls and type(tail) is tuple and not tail:
            return prefix
        return cls(prefix, tail)

    def __init__(self, prefix: tuple[_T, ...] | HistoryPages[_T], tail: tuple[_T, ...]) -> None:
        if type(tail) is not tuple or type(prefix) not in (tuple, HistoryPages):
            raise TypeError("历史页只能由不可变前缀和尾部组成")
        object.__setattr__(self, "_length", len(prefix) + len(tail))
        if isinstance(prefix, tuple):
            pages = Map()
            start = 0
            # 冷建时一次分段，不能等到首次暖追加才复制整份输入。
            tail = prefix + tail
        else:
            pages = prefix._pages
            start, offset = divmod(len(prefix), _PAGE)
            if offset:
                tail = pages[start] + tail
        for number, pos in enumerate(range(0, len(tail), _PAGE), start):
            pages = pages.set(number, tail[pos:pos + _PAGE])
        object.__setattr__(self, "_pages", pages)
