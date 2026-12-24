# Types and data

Typed Python today puts data in dataclasses instead of dicts, and describes behaviour with protocols instead of base classes. The type checker then finds mistakes that tests would have to be lucky to hit.

## Data that doesn't change

A frozen dataclass can't be modified after it's built; changing it means making a copy. That sounds wasteful and pays off quickly: a value you pass to a function, or share between coroutines, is still the same afterwards.

One trap applies to every default value in Python: it's evaluated **once**, when the function or class is defined.

```python
# illustration: every call shares the same list
def add(item, items=[]):
    items.append(item)
    return items
```

The second call still has the first one's item. In a dataclass, use a default *factory*, a function that runs for each new object.

## Three models for one thing

A task exists here as a dataclass (business data), a Pydantic model (the JSON contract) and a SQLAlchemy model (columns and indexes). It looks like duplication, but the three change for different reasons: the API must stay stable while the schema evolves, and business code should need neither library. In a small CRUD app, one model is often enough.

## Protocol or ABC

Both describe "something that can publish a job".

|                  | Abstract base class              | Protocol                                     |
| ---------------- | -------------------------------- | -------------------------------------------- |
| A class fits if  | it inherits from it              | it has the right methods                     |
| Checked          | when you create an instance      | by the type checker, before running          |
| Good for         | a hierarchy you own              | your own needs, met by anyone's class        |

With protocols, a test fake needs no base class and neither does a class from a library. A protocol that only has `__call__` describes a function, and gives it a name. `@runtime_checkable` allows `isinstance`, but that checks only that the methods exist, not their signatures.

## Variance

"Why does the checker reject my subclass?" is usually this. If a protocol has a plain attribute of type `Animal`, callers may also *assign* any animal to it, so an object that insists on a `Dog` doesn't fit. If the attribute is read-only, nobody can assign, and `Dog` is fine. Writable means the exact type; read-only means that type or a narrower one.

## Generics and aliases

Since Python 3.12, `class Page[T]` and `def run[T](...)` need no `TypeVar`. The checker follows the type through: run a coroutine that returns a `Task`, get a `Task`. `type Name = ...` creates an alias, evaluated only when used, so it may mention things defined later.

## Notes to the checker

- **`ClassVar`** marks a value that belongs to the class. Subclasses override it.
- **`Annotated`** attaches extra information to a type. The checker ignores it; Pydantic reads validation rules from it, FastAPI reads dependencies. A rule is written once and reused.
- **`Literal`** allows only the listed values.
- **`cast`** does nothing when the program runs. It means "trust me", so keep each one in a small, explained helper.
- **`TYPE_CHECKING`** is true only for the checker. It makes an import free at runtime, and breaks import cycles.
- **Annotations are lazy since 3.14.** They're evaluated when something asks for them, so quotes and `from __future__ import annotations` are no longer needed.

## IDs and times

A random UUID (v4) lands anywhere in an index, which makes inserts slow as a table grows. A UUIDv7 starts with a timestamp: new rows go at the end, sorting by ID is sorting by time, and any process can create one that's still impossible to guess.

A datetime without a time zone is a guess. Comparing one with a zoned datetime raises an error, usually in production. Create them with a zone, refuse input without one, and store them that way.

## See it in the code

[`domain/`](../src/todo_app/domain/README.md) for entities and enums, [`services/ports.py`](../src/todo_app/services/ports.py) for the protocols, [`entrypoints/api/`](../src/todo_app/entrypoints/api/README.md) for Pydantic.

## Questions

<details>
<summary>What do <code>frozen</code>, <code>slots</code> and <code>kw_only</code> do?</summary>

Frozen: fields can't be assigned again, and instances can be hashed if their fields can. Slots: no per-object dict, so less memory, and a misspelt attribute is an error. Keyword-only: arguments can't be swapped by accident, and a field with a default may come first.

</details>

<details>
<summary>When would you choose an ABC over a protocol?</summary>

When you own the whole hierarchy and want Python itself to refuse an incomplete class, or want to share code through the base.

</details>

<details>
<summary>Why not use one model for the API, the domain and the database?</summary>

They change for different reasons. With one model, adding a column can change the public API or leak a private field.

</details>

<details>
<summary>What's the advantage of UUIDv7 over an auto-increment integer?</summary>

Any process can create it before the row is saved, and it doesn't reveal how many rows exist. It does show when it was created.

</details>
