# 11. Idioms worth recognising

Small things that tell an experienced Python reader you know the language.
Each is taken from this codebase, with what it replaces.

## Assignment expressions (the walrus, `:=`)

```python
    while chunk := await upload.read(CHUNK):
        yield chunk
```

```python
    if retry_after := response.headers.get("retry-after"):
```

```python
                if (issue := _parse_issue(item)) and (
                    issue.id not in issues
                    or issue.updated_at >= issues[issue.id].updated_at
                ):
                    issues[issue.id] = issue
```

Bind and test in one step: a read loop with no duplicated first read,
"get and use if present", and a comprehension-style filter that needs the
computed value. Don't use it just to save a line where a plain assignment
reads better.

## Structural pattern matching with guards

```python
    match expected:
        case DocumentType.PDF if head.startswith(b"%PDF-"):
            return expected
        case DocumentType.DOCX if head.startswith(b"PK\x03\x04"):  # a ZIP archive
            return expected
        case DocumentType.MARKDOWN if head and b"\x00" not in head:
            return expected
        case _:
            raise UnsupportedDocumentError(
                f"{filename!r} doesn't look like {expected.name}"
            )
```

Dotted names (`DocumentType.PDF`) are **value patterns**: they compare with
`==`. A bare name (`case pdf:`) would be a *capture pattern* that matches
anything and binds it, the classic `match` trap. Guards (`if ...`) add
conditions. If a guard fails, matching moves on to the next case.

## Generator pipelines

The extraction library is written as stages that pull one item at a time
([_extract.py](../../packages/action_items/src/action_items/_extract.py)):

```python
def _lines(text: str) -> Iterator[_Line]:
    for number, raw in enumerate(text.splitlines(), start=1):
        if stripped := raw.rstrip():
            for piece in _split_flattened(stripped):
                yield _Line(number, piece)
```

```python
def _candidates(text: str) -> Iterator[tuple[_Line, str, str | None]]:
    """Yield (line, item text, assignee hint) for each line matching a rule."""
    in_section = False
    for line in _lines(text):
```

Each stage is small and testable on its own, and memory stays flat. State
that spans lines (`in_section`) lives naturally in the generator's local
variables, where a class would otherwise be needed.

## Comprehensions, including nested ones

Flattening, with the loops in the same order as nested `for` statements:

```python
        parts = [
            piece for part in parts for piece in pattern.split(part) if piece.strip()
        ]
```

A dict comprehension over a product of two enums:

```python
        counts = {
            (kind, JobStatus(status)): 0 for kind in JobKind for status in counted
        }
```

`dict.fromkeys` for the simple case of the same value for every key:

```python
        counts = dict.fromkeys(JobKind, 0)
```

(It is safe with `0`. With a mutable value, every key shares *one* object:
`dict.fromkeys(keys, [])` is a bug.)

A generator expression inside `sum` and `any`, with no list built:

```python
        created = sum(1 for inserted in flags if inserted)
```

```python
        return sum(job.kind is kind for job in self.published)
```

The second relies on `bool` being a subclass of `int` (`True == 1`).

## Dict merge operators (3.9+)

```python
_MONTHS |= {
    name.lower(): number for number, name in enumerate(calendar.month_abbr) if name
}
```

`a | b` makes a new dict, and `a |= b` updates in place. Keys from the right
side win. The literal form `{**params, "page": page}` is the same idea as a
copy-and-override:

```python
    query = {**params, "page": page}
```

## `max(..., default=)` and sort keys

```python
        cursor = max((i.updated_at for i in visible), default=since)
```

Without `default`, `max` of an empty iterable raises `ValueError`.

```python
        ordered = sorted(issues.values(), key=lambda i: (i.updated_at, i.id))
```

Tuple keys sort by the first item, then use the second to break ties, which
makes the order deterministic when timestamps collide.

## String methods that mean what they say

```python
    value = if_match.strip().removeprefix("W/").strip('"')
```

`removeprefix` and `removesuffix` (3.9+) remove an exact string.
`lstrip("W/")` would remove any run of `W` and `/` *characters*, a frequent
bug.

```python
        if (key := title.casefold()) in seen:
```

`casefold()` is `lower()` done properly for case-insensitive comparison in
every language (German `ß` casefolds to `ss`).

## f-string format specs

```python
            detail=f"the attempt took longer than its {time_limit_s:g}s limit",
```

```python
            f"Idempotency-Key {key!r} was already used for a different request"
```

```python
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
```

- `:g` prints `115.0` as `115`.
- `!r` uses `repr()`, which quotes strings and shows hidden whitespace. Use it
  for user values in error messages.
- `032x`: lowercase hex, zero-padded to 32 characters.

## Readable regular expressions

```python
DUE_PATTERN = re.compile(
    rf"""
    \b(?:by|due|before|until|on)\s+(?:(?:next|this)\s+)?
    (?P<when>
        (?P<iso>\d{{4}}-\d{{2}}-\d{{2}})
      | (?P<rel>today|tomorrow|end\s+of\s+(?:the\s+)?week|eow)
```

- `re.VERBOSE`: whitespace and comments are ignored, so a long pattern can be
  laid out like code.
- `(?P<name>...)` named groups, read with `match.group("iso")` or
  `match.groupdict()`.
- `rf"..."`: a raw f-string. Literal braces must be doubled (`\d{{4}}`).
- Compile once at module level. `re` caches recently used patterns, but an
  explicit constant states the intent.

The alternatives are built **longest first**, so "sept" matches before "sep":

```python
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
```

## `nonlocal` in closures

```python
        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
```

Assigning to a name inside a nested function makes it local to that function,
unless it is declared `nonlocal` (an enclosing function's variable) or
`global` (a module variable). Mutating an object (`list.append`) needs neither.

## Exact unpacking

```python
    (record,) = flat.records
```

Raises if there isn't exactly one item, which is clearer than `assert
len(x) == 1; record = x[0]`.

## Context-manager helpers from `contextlib`

```python
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(task)
```

`suppress` is a `try/except: pass` that states its intent. Also worth knowing:
`ExitStack` and `AsyncExitStack` (a variable number of context managers),
`asynccontextmanager` (see [03-async.md](03-async.md)), and `closing`.

## `functools.partial` and `lru_cache`

```python
        send = partial(
            self._app.send_task,
            _TASK_FOR_KIND[job.kind],
            args=[str(job.id)],
```

```python
@lru_cache(maxsize=1)
def get_settings() -> Settings:
```

`partial` fixes some arguments now and passes the rest later: the usual way to
hand a configured call to `to_thread`, `run_in_executor` or a callback.
`lru_cache(maxsize=1)` on a function with no arguments makes a lazy
singleton. Be careful with `lru_cache` on methods: the cache holds `self`, so
instances are never garbage-collected.

## Safe paths

```python
    def _path(self, key: str) -> Path:
        # Keys come from our own code, but refuse anything that could escape
        # the root ("../../etc/passwd") anyway.
        relative = PurePosixPath(key)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"invalid storage key {key!r}")
        return self._root / relative
```

`PurePath` objects do path arithmetic without touching the disk. Checking
`.parts` for `..` and refusing absolute paths blocks path traversal.
`Path.resolve()` combined with `is_relative_to(root)` (3.9+) is the other
common check, and it also follows symlinks. The original filename is cut down
with `PurePath(filename).name`, which drops any directory part the client
sent (`"a/b.pdf"` becomes `"b.pdf"`). A backslash counts as a separator only
on Windows.

## Modulo for wrap-around

```python
    days = (weekday - reference.weekday()) % 7 or 7
```

Python's `%` takes the sign of the divisor, so `(-3) % 7 == 4`, which is the
days until a weekday. `or 7` turns "today" (0) into "next week", because
`0` is falsy. Two idioms in one line.

## Enum-driven iteration

```python
        for kind in JobKind:
```

Iterating an enum class yields its members in order of definition. Adding a
member automatically extends every loop, comprehension and CHECK constraint
built from the enum, so there is no list to forget to update.
