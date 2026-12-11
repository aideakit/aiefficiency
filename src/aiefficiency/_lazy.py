"""A module name bound now and imported on its first use (1.5.6, hook cost).

checkrun and fingerprint need subprocess, shutil and procwin (ctypes) only to start or stop a process or to call
git; the hook's post path for an ordinary command never does, and importing them (with uuid) cost about 15 ms
per hook process.

Reading an attribute of the proxy reads the real module. Setting one (monkeypatch in tests) stores it on the proxy
only: it replaces the attribute for code that calls through the proxy, such as checkrun's `procwin.alive(...)`, while
the real module's own functions keep the original. Forwarding the write instead deletes the real attribute: pytest's
monkeypatch undoes a patch of an attribute that was not in the object's own __dict__ with delattr.
"""

from __future__ import annotations

import importlib


class _LazyModule:
    def __init__(self, name: str):
        object.__setattr__(self, "_lazy_name", name)

    def _module(self):
        return importlib.import_module(object.__getattribute__(self, "_lazy_name"))

    def __getattr__(self, attr):  # called only for names not set on the proxy itself
        return getattr(self._module(), attr)

    def __repr__(self):
        return f"<lazy module {object.__getattribute__(self, '_lazy_name')!r}>"


def lazy_module(name: str) -> _LazyModule:
    return _LazyModule(name)


class _LazyPattern:
    """A module-level regular expression compiled on its first use (1.9.8, hook cost).

    A hook process imported about 130 patterns (classify, detectors, verdict, redact, ...) and compiled every one of
    them, about 35 ms of a 50 ms call, although a call touches a handful. The first use of any attribute compiles the
    pattern once per process and copies the bound methods of the compiled pattern into this object's own dict, so every
    later PAT.search(...) is the compiled pattern's own method. 'pattern' is known without compiling (an f-string that
    builds a larger pattern from it does not force a compile). Not for a pattern that is handed as the object to
    re.sub(PAT, ...), compared with 'is' against a match's .re, or checked with isinstance(x, re.Pattern): those keep
    re.compile.
    """

    def __init__(self, pattern: str, flags: int = 0):
        self.pattern = pattern
        self._flags = flags

    def __getattr__(self, name):  # called only while 'name' is not in the instance dict
        if name[:1] == "_":  # dunder or private probes (copy, pickle, hasattr) must not compile or recurse
            raise AttributeError(name)
        import re

        compiled = re.compile(self.pattern, self._flags)
        self.__dict__.update(
            search=compiled.search, match=compiled.match, fullmatch=compiled.fullmatch, finditer=compiled.finditer,
            findall=compiled.findall, sub=compiled.sub, subn=compiled.subn, split=compiled.split,
            flags=compiled.flags, groups=compiled.groups, groupindex=compiled.groupindex,
        )
        return getattr(compiled, name)

    def __repr__(self):
        return f"lazy_pattern({self.pattern!r}, {self._flags})"


def lazy_pattern(pattern: str, flags: int = 0) -> _LazyPattern:
    return _LazyPattern(pattern, flags)
