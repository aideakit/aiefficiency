"""A module name bound now and imported on its first use (1.5.6, hook cost).

checkrun and fingerprint need subprocess, shutil and procwin (ctypes) only to start or stop a process or to call
git; the hook's post path for an ordinary command never does, and importing them (with uuid) cost about 15 ms
per hook process (python -X importtime, 02.12.2026).

Reading an attribute of the proxy reads the real module. Setting one (monkeypatch in tests) stores it on the proxy
only: it replaces the attribute for code that calls through the proxy, such as checkrun's `procwin.alive(...)`, while
the real module's own functions keep the original. Forwarding the write instead deletes the real attribute: pytest's
monkeypatch undoes a patch of an attribute that was not in the object's own __dict__ with delattr (1.5.6 full suite,
receipt #1752: 29 tests failed on a deleted procwin.IS_WIN).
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
