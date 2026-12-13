"""Line maps.

A :class:`LineMap` describes the correspondence "line N of the new code -> line M of the old code":

* key / index: a line number in the new code (the editor's output), 1-based;
* value: a line number in the old code (the editor's input), 1-based, or ``None`` when the line
  was synthesized and has no direct counterpart (lookups then fall back to the nearest preceding
  mapped line).

A ``text_editor`` may return any of the following forms; the framework normalizes them with
:meth:`LineMap.coerce`:

* ``None``                                   -- identity map (line structure unchanged);
* ``dict``  ``{new_lineno: old_lineno or None}`` -- unlisted lines count as ``None``;
* ``list`` / ``tuple``                       -- ``seq[i]`` is the old line of new line ``i + 1``;
* ``LineMap``                                -- used as is.
"""

import bisect
from typing import Dict, Iterable, List, Optional, Union

__all__ = ["LineMap", "LineMapLike"]


class LineMap:
    """Immutable line map: new line number -> old line number (or ``None``)."""

    __slots__ = ("_map", "_identity", "_keys")

    def __init__(self, mapping: Optional[Dict[int, Optional[int]]] = None, *, identity: bool = False):
        if identity:
            self._identity = True
            self._map: Dict[int, Optional[int]] = {}
            self._keys: Optional[List[int]] = None
            return
        self._keys = None
        self._identity = False
        self._map = {}
        for k, v in (mapping or {}).items():
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                raise TypeError("line_map keys must be integers >= 1 (new line numbers), got %r" % (k,))
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
                raise TypeError("line_map values must be integers >= 1 or None (old line numbers), got %r" % (v,))
            self._map[k] = v

    # ------------------------------------------------------------------ construction
    @classmethod
    def identity(cls) -> "LineMap":
        """Identity map: line N -> line N."""
        return cls(identity=True)

    @classmethod
    def from_list(cls, seq: Iterable[Optional[int]]) -> "LineMap":
        """``seq[i]`` is the old line number of new line ``i + 1``."""
        return cls({i + 1: v for i, v in enumerate(seq)})

    @classmethod
    def coerce(cls, obj: "LineMapLike") -> "LineMap":
        """Normalize any form an editor may return into a ``LineMap``."""
        if obj is None:
            return cls.identity()
        if isinstance(obj, LineMap):
            return obj
        if isinstance(obj, dict):
            return cls(obj)
        if isinstance(obj, (list, tuple)):
            return cls.from_list(obj)
        raise TypeError(
            "line_map must be None, a dict {new_lineno: old_lineno}, a list/tuple or a LineMap, got %s"
            % type(obj).__name__
        )

    # ------------------------------------------------------------------ queries
    @property
    def is_identity(self) -> bool:
        return self._identity

    def get(self, new_lineno: int) -> Optional[int]:
        """Exact lookup; returns ``None`` when the line has no counterpart."""
        if self._identity:
            return new_lineno
        return self._map.get(new_lineno)

    def __getitem__(self, new_lineno: int) -> Optional[int]:
        return self.get(new_lineno)

    def resolve(self, new_lineno: int) -> int:
        """Best-effort lookup: exact match > nearest preceding mapped line > nearest following mapped line > 1.

        Synthesized lines (value ``None``) therefore point at (or near) the line that produced them.
        """
        if self._identity:
            return new_lineno
        v = self._map.get(new_lineno)
        if v is not None:
            return v
        if self._keys is None:
            self._keys = sorted(k for k, val in self._map.items() if val is not None)
        keys = self._keys
        if not keys:
            return 1
        i = bisect.bisect_left(keys, new_lineno)
        if i > 0:
            return self._map[keys[i - 1]]  # type: ignore[return-value]
        return self._map[keys[0]]  # type: ignore[return-value]

    def compose(self, inner: "LineMapLike") -> "LineMap":
        """Compose two maps.

        ``self`` : C -> B, ``inner`` : B -> A; returns C -> A.
        Typical use: ``step_map.compose(previous_cumulative_map)``.
        """
        inner = LineMap.coerce(inner)
        if self._identity:
            return inner
        if inner._identity:
            return self
        return LineMap({k: (None if v is None else inner.get(v)) for k, v in self._map.items()})

    def to_dict(self) -> Dict[int, Optional[int]]:
        """Return a plain dict (an identity map returns an empty dict; check ``is_identity``)."""
        return dict(self._map)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, LineMap):
            return NotImplemented
        return self._identity == other._identity and self._map == other._map

    def __repr__(self) -> str:
        if self._identity:
            return "LineMap.identity()"
        return "LineMap(%r)" % (self._map,)


LineMapLike = Union[None, LineMap, Dict[int, Optional[int]], list, tuple]
