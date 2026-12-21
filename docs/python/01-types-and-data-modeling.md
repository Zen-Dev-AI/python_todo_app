# 1. Types and data modelling

Modern typed Python looks different from the Python most tutorials teach: data
in dataclasses rather than dicts, behaviour behind `Protocol`s, generics without
`TypeVar`. This chapter covers the tools this codebase uses, and why each one
was picked.

## Dataclasses: `frozen=True, slots=True, kw_only=True`

Every domain entity is a dataclass with the same three flags
([models.py](../../src/todo_app/domain/models.py)):

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class Task:
    id: UUID = field(default_factory=new_id)
    owner_id: str
    title: str
    description: str | None = None
    status: TaskStatus = TaskStatus.TODO
```

What each flag buys:

| Flag | Effect | Why it matters on the job |
| --- | --- | --- |
| `frozen=True` | Assigning to a field raises `FrozenInstanceError`; instances are hashable. | A value passed to a function can't be changed behind your back. Safe to share between coroutines and threads. |
| `slots=True` | Generates `__slots__`: no per-instance `__dict__`. | Less memory per object, faster attribute access, and `task.titel = "x"` raises `AttributeError` instead of quietly adding a new attribute. |
| `kw_only=True` | Every field must be passed by name. | `Task(owner_id="a", title="b")` can't get mixed up when fields are reordered. It also lifts the rule that fields with defaults must come after fields without one: `id` has a default but comes first. |

`field(default_factory=new_id)` matters. A default is evaluated **once**, when
the class is defined, so `id: UUID = new_id()` would give every task the same
ID. The same trap catches `stats: dict = {}`. Dataclasses refuse a mutable
default like that and make you write `field(default_factory=dict)`.

### Changing a frozen object: `dataclasses.replace`

```python
def with_changes(self, **changes: Any) -> Self:
    """Return a copy with ``changes`` applied, a bumped version and timestamp."""
    return dataclasses.replace(
        self, **changes, version=self.version + 1, updated_at=utcnow()
    )
```

`replace` builds a new instance through `__init__`, so the copy goes through
the same construction path as the original. The method returns `Self` (from
`typing`, 3.11+). A subclass calling it gets its own type back, not `Task`.

### When to choose dataclasses, Pydantic, or SQLAlchemy models

This repo keeps **three** separate model layers on purpose:

| Layer | Type | File | Job |
| --- | --- | --- | --- |
| Domain | `@dataclass` | `domain/models.py` | Business data. No framework imports. |
| Wire | Pydantic `BaseModel` | `entrypoints/api/schemas.py` | Validate untrusted input; define the JSON contract. |
| Persistence | SQLAlchemy `Mapped[...]` | `adapters/db/tables.py` | Columns, indexes, constraints. |

The repositories convert between them with small functions like `_task(row)`
in [repositories.py](../../src/todo_app/adapters/db/repositories.py). That is
some duplication. In return the API's JSON can stay stable while the schema
changes, and the domain never imports Pydantic or SQLAlchemy. Interviewers
often ask "why not one model for everything?". The answer is that the three
change for different reasons and at different speeds.

## `StrEnum`

```python
class JobStatus(StrEnum):
    PENDING = "pending"  # committed; not (yet) on the queue
    QUEUED = "queued"  # published to the broker
    RUNNING = "running"  # claimed by a worker
    SUCCEEDED = "succeeded"
    DEAD = "dead"  # gave up: non-retryable error or out of attempts
```

A `StrEnum` member *is* a `str`, so `JobStatus.DEAD == "dead"` is true, it
serialises to JSON as `"dead"`, and it compares with database values without
any conversion. Before 3.11 people wrote `class X(str, Enum)`, which behaves
slightly differently in `format()` and `str()`.

Compare enum members with `is`, as `_requeue_lost` does (`j.kind is kind`).
Every member is a singleton, so identity is exact and cheap.

An enum can also carry behaviour:

```python
    @property
    def is_active(self) -> bool:
        return self in ACTIVE_JOB_STATUSES


ACTIVE_JOB_STATUSES = frozenset(
    {JobStatus.PENDING, JobStatus.QUEUED, JobStatus.RUNNING}
)
```

The property refers to `ACTIVE_JOB_STATUSES` before that name is defined. That
works because the name is looked up when the property *runs*, not when the
class is defined. A `frozenset` is an immutable, hashable set: the right type
for a constant.

## `Protocol`: structural typing (duck typing that the checker verifies)

The services never name a concrete class. They depend on protocols
([ports.py](../../src/todo_app/services/ports.py)):

```python
class JobPublisher(Protocol):
    async def publish(self, job: ImportJob) -> None:
        """Put the job on its queue. Raises ``DependencyUnavailableError``."""
        ...

    async def queue_depth(self, kind: JobKind) -> int:
        """Messages waiting in ``kind``'s queue. Raises ``DependencyUnavailableError``."""
        ...
```

`CeleryJobPublisher` (production) and `FakePublisher` (tests) both satisfy it
**without inheriting from it**. They just have the right methods. The type
checker (ty) checks the fit wherever one is passed in as a `JobPublisher`.

`Protocol` versus `abc.ABC`, a classic interview question:

- **ABC (nominal):** a class must say `class X(Base)`. Instantiating one that
  doesn't implement every abstract method fails at runtime. Use it when you own
  the hierarchy and want the runtime check.
- **Protocol (structural):** anything with the right shape fits, including
  classes from libraries you don't control. It is checked statically. Add
  `@runtime_checkable` for `isinstance` support (which checks only that the
  methods exist, not their signatures).

### A subtle one: read-only protocol members

```python
    # Read-only properties, not plain attributes: a plain ``tasks:
    # TaskRepository`` would also promise that *any* TaskRepository can be
    # assigned to it, which an implementation holding a SqlTaskRepository can't
    # honour. Read-only members are covariant, so a narrower type is fine.
    @property
    def tasks(self) -> TaskRepository: ...
```

This is **variance**. A mutable attribute is both read and written, which
makes it *invariant*: `SqlUnitOfWork.tasks: SqlTaskRepository` doesn't match
`tasks: TaskRepository`, because a caller could assign some other
`TaskRepository` to it. A read-only property is only read, which makes it
*covariant*, so a narrower type is fine. You don't need the theory every day.
But "why does the type checker reject my subclass?" is very often a variance
question.

### Callable protocols

```python
class UnitOfWorkFactory(Protocol):
    def __call__(self) -> UnitOfWork: ...
```

A protocol with only `__call__` describes a callable. It reads better than
`Callable[[], UnitOfWork]` when the callable is a concept with a name, and both
a class with `__call__` and a plain function fit it.

## Modern generics (PEP 695, Python 3.12+)

No `TypeVar` declarations needed:

```python
@dataclass(frozen=True, slots=True)
class Created[T]:
    """A created resource, or the replayed response of an earlier identical request.

    ``class Created[T]`` is Python 3.12+ generic syntax: no ``TypeVar`` needed.
    """

    value: T
    replayed: StoredResponse | None = None
```

The same syntax works for functions and methods:

```python
    def run[T](self, coro: Coroutine[Any, Any, T]) -> T:
```

The type of `run`'s return value follows from the coroutine passed in:
`rt.run(sweep(...))` is a `SweepResult`. Pydantic models take it too:
`class Page[T](BaseModel)` in `schemas.py` makes `Page[TaskOut]` a real,
validated response type in the OpenAPI schema.

### `type` aliases

```python
type Completion = Callable[[UnitOfWork], Awaitable[dict[str, int]]]
"""Writes an attempt's results inside the transaction that marks it succeeded."""

type AttemptBody = Callable[[ImportJob], Awaitable[Completion]]
"""Loads what the job needs and does the work; returns how to save the result."""
```

The `type X = ...` statement (3.12+) evaluates lazily, so an alias may refer to
names defined later. It is also clearly an alias rather than a variable that
happens to hold a type. The string below each alias is a convention, not a
language feature: editors show it as the alias's documentation.

## `ClassVar`: per-class constants that subclasses override

```python
class DomainError(Exception):
    code: ClassVar[str] = "domain_error"
    retryable: ClassVar[bool] = False
```

```python
class UpstreamRejectedError(UpstreamError):
    """The external API refused the request (bad credentials, forbidden)."""

    code: ClassVar[str] = "upstream_rejected"
    retryable: ClassVar[bool] = False
```

`ClassVar` tells the checker, and `dataclasses`, that this belongs to the
class, not to each instance. Each subclass just overrides the value, so the
error's policy is declared where the error is. There is more on this in
[02-errors.md](02-errors.md).

## Annotations are lazy in Python 3.14 (PEP 649)

[runtime.py](../../src/todo_app/entrypoints/worker/runtime.py) annotates a field
with a class that is defined *further down the file*, without quotes:

```python
@dataclass(slots=True)
class WorkerRuntime:
    settings: Settings
    runner: asyncio.Runner = field(init=False)
    _resources: Resources | None = field(default=None, init=False)
```

Before 3.14 that raised `NameError`, unless you quoted it (`"Resources | None"`)
or added `from __future__ import annotations`. Since 3.14, annotations are
evaluated only when something asks for them (`typing.get_type_hints`,
`annotationlib`). Older code is full of `from __future__ import annotations`
and string annotations. In 3.14 code you can drop both.

## `TYPE_CHECKING`: imports for the checker only

```python
from typing import TYPE_CHECKING

from todo_app.domain.errors import DocumentParseError

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter
```

`TYPE_CHECKING` is `False` at runtime and `True` for the type checker. Here it
keeps Docling, which pulls in torch, out of every process that merely imports
the module. The real import happens inside `__init__`, only in the parse
worker. The same pattern breaks import cycles.

## `Annotated`: metadata attached to a type

```python
# ``Annotated`` attaches validation to a type, so it can be reused across models.
Title = Annotated[str, AfterValidator(_strip), Field(min_length=1, max_length=500)]
Description = Annotated[str | None, Field(max_length=10_000)]
AwareDatetime = Annotated[datetime | None, AfterValidator(_aware)]
```

To a type checker, `Annotated[str, ...]` is just `str`. Libraries read the
extra metadata: Pydantic reads validators, FastAPI reads `Depends(...)`
(see [04-architecture.md](04-architecture.md)). The payoff is reuse: declare a
rule once, then use `title: Title` everywhere.

## `cast` and `Literal`

```python
def _affected(result: Result[Any]) -> int:
    """Rows matched by an UPDATE or DELETE.

    ``execute()`` is typed as returning ``Result``, but for DML it is a
    ``CursorResult``, which carries ``rowcount``.
    """
    return cast(CursorResult[Any], result).rowcount
```

`cast` does nothing at runtime. It is you telling the checker "I know more than
the stubs do". Keep each one in a small, documented helper like this, so the
claim is made once and explained.

`Literal` limits a value to a fixed set, and Pydantic enforces it at runtime
too:

```python
    env: Literal["dev", "test", "prod"] = "dev"
```

## `uuid.uuid7()` (new in 3.14)

```python
def new_id() -> UUID:
    """A UUIDv7: random, but ordered by creation time (new in Python 3.14).

    Time ordering keeps B-tree inserts at the end of the index, and lets us
    paginate by ID alone.
    """
    return uuid.uuid7()
```

A UUIDv4 is fully random, so inserts land all over the primary key's B-tree.
That splits pages and wastes cache. A UUIDv7 starts with a millisecond
timestamp, so new rows go at the end of the index, as with an auto-increment
integer, but the IDs still can't be guessed and can be made anywhere without
asking the database. It is also why `ORDER BY id DESC` here means "newest
first". This comes up in system-design interviews more often than you'd think.

## Timezone-aware datetimes only

```python
def utcnow() -> datetime:
    return datetime.now(UTC)
```

`datetime.utcnow()` is deprecated (since 3.12) because it returns a *naive*
datetime that only claims to be UTC by convention. Mixing naive and aware
datetimes raises `TypeError` at comparison time, usually in production.
Ruff's `DTZ` rules (enabled in `pyproject.toml`) flag naive datetime calls. The
API refuses naive input too (`_aware` in `schemas.py`), and the columns are
`DateTime(timezone=True)`.

## Takeaways

- Data in frozen, slotted, keyword-only dataclasses. Change one with `replace`.
- Behaviour behind `Protocol`s, so fakes and real adapters fit the same type.
- Separate domain, wire and persistence models when they change for different
  reasons.
- Use 3.12+ generics and `type` aliases; on 3.14 drop string annotations.
- Aware datetimes everywhere; UUIDv7 for keys you sort by.
