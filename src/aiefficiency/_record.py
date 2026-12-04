"""A frozen record class without importing `dataclasses` (1.5.6, hook cost).

`dataclasses` imports `inspect`: about 12 ms in every hook process (python -X importtime, 02.12.2026). The records on the hook path
(classify.RunChecksInvocation, attribution.Actor, config.CheckInputs) need only what this decorator gives:
__init__ with positional, keyword and default arguments, equality with the same class, hashing, repr,
immutability and __match_args__. It does not support dataclasses.fields/replace/asdict, field() options,
__post_init__ or inheritance of fields.
"""

from __future__ import annotations

_MISSING = object()


def frozen_record(cls):
    # The class's own annotations in definition order; inspect.get_annotations would import inspect. Python 3.14+
    # may keep them behind __annotate__ instead of the class dict.
    own = cls.__dict__.get("__annotations__")  # noqa: RUF063
    names = tuple(own if own is not None else cls.__annotations__)
    if not names:
        raise TypeError(f"{cls.__name__}: a frozen record needs annotated fields")
    defaults = {n: cls.__dict__[n] for n in names if n in cls.__dict__}

    def __init__(self, *args, **kwargs):
        if len(args) > len(names):
            raise TypeError(f"{cls.__name__}() takes {len(names)} positional arguments but {len(args)} were given")
        values = dict(zip(names, args))
        for key, value in kwargs.items():
            if key not in names:
                raise TypeError(f"{cls.__name__}() got an unexpected keyword argument '{key}'")
            if key in values:
                raise TypeError(f"{cls.__name__}() got multiple values for argument '{key}'")
            values[key] = value
        for n in names:
            value = values.get(n, defaults.get(n, _MISSING))
            if value is _MISSING:
                raise TypeError(f"{cls.__name__}() missing required argument: '{n}'")
            object.__setattr__(self, n, value)

    def __setattr__(self, name, value):
        raise AttributeError(f"cannot assign to field '{name}'")

    def __delattr__(self, name):
        raise AttributeError(f"cannot delete field '{name}'")

    def _key(self):
        return tuple(getattr(self, n) for n in names)

    def __eq__(self, other):
        return self._key() == other._key() if other.__class__ is self.__class__ else NotImplemented

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return f"{cls.__qualname__}(" + ", ".join(f"{n}={getattr(self, n)!r}" for n in names) + ")"

    for name, fn in (("__init__", __init__), ("__setattr__", __setattr__), ("__delattr__", __delattr__),
                     ("_key", _key), ("__eq__", __eq__), ("__hash__", __hash__), ("__repr__", __repr__)):
        fn.__qualname__ = f"{cls.__qualname__}.{name}"
        setattr(cls, name, fn)
    cls.__match_args__ = names
    return cls
