# Python idioms

Small habits that experienced Python readers recognise at once. This page is an index: what each one is for, its trap, and a README that shows it in real code.

## Reading and choosing

| Idiom                                   | Good for                                   | The trap                                                       | See it in |
| --------------------------------------- | ------------------------------------------ | -------------------------------------------------------------- | --------- |
| `:=` (walrus)                           | Read a value and test it in one step       | Using it only to save a line                                   | [sources](../src/todo_app/adapters/sources/README.md#when-the-rate-limit-resets) |
| `match` with `if`                       | Cases with extra conditions                | A bare name matches everything; a dotted one is compared       | [services](../src/todo_app/services/README.md#checking-an-upload-while-it-streams) |
| `for ... else`                          | "Nothing was found"                        | `else` runs when there was **no** `break`                      | [scripts](../scripts/README.md#snippets-that-cant-go-stale) |
| `(item,) = items`                       | Exactly one item, or an error              | Without the comma it's no unpacking at all                     | [tests](../tests/README.md#not-obvious-from-the-code) |

## Building collections

| Idiom                                   | Good for                                   | The trap                                                       | See it in |
| --------------------------------------- | ------------------------------------------ | -------------------------------------------------------------- | --------- |
| Generators that feed each other         | Long input, little memory                  | They can be read only once                                     | [action_items](../packages/action_items/README.md#a-pipeline-of-generators) |
| Nested comprehension                    | Flattening lists of lists                  | The loops read left to right, like nested `for`s               | [action_items](../packages/action_items/README.md#a-pipeline-of-generators) |
| Dict merge: `a \| b`, `{**a, "k": v}`   | A copy with changes                        | The right side wins                                            | [action_items](../packages/action_items/README.md#not-obvious-from-the-code) |
| `dict.fromkeys(keys, 0)`                | The same start value for every key         | A list as the value would be shared by all keys                | [db](../src/todo_app/adapters/db/README.md#not-obvious-from-the-code) |

## Functions and scope

| Idiom                                   | Good for                                   | The trap                                                       | See it in |
| --------------------------------------- | ------------------------------------------ | -------------------------------------------------------------- | --------- |
| `nonlocal`                              | Assigning to an outer function's variable  | Not needed just to change an object, such as appending to a list | [api](../src/todo_app/entrypoints/api/README.md#stopping-an-upload-while-it-arrives) |
| `functools.partial`                     | A call prepared now, made later            | The arguments are fixed at that moment                         | [adapters](../src/todo_app/adapters/README.md#a-blocking-call-with-a-deadline) |
| `lru_cache(maxsize=1)`                  | Create once, on first use                  | On a method, it keeps every instance alive                     | [todo_app](../src/todo_app/README.md#settings-that-refuse-to-load) |
| `contextlib.suppress(X)`                | "Ignore this one error"                    | Everything after the error in the block is skipped too         | [worker](../src/todo_app/entrypoints/worker/README.md#after-something-interrupts-the-loop) |

## Text and numbers

| Idiom                                   | Good for                                   | The trap                                                       | See it in |
| --------------------------------------- | ------------------------------------------ | -------------------------------------------------------------- | --------- |
| `removeprefix("ab")`                    | Removing exactly that text                 | `lstrip("ab")` removes any mix of those letters                | [action_items](../packages/action_items/README.md#not-obvious-from-the-code) |
| `casefold()`                            | Comparing text regardless of case          | `lower()` misses some languages                                | [action_items](../packages/action_items/README.md#not-obvious-from-the-code) |
| `f"{x!r}"`, `f"{n:032x}"`               | Quoted values; padded hex                  | Without `!r`, an empty string is invisible in a message        | [domain](../src/todo_app/domain/README.md#not-obvious-from-the-code) |
| `re.VERBOSE` and named groups           | Patterns people can read                   | A space in the pattern no longer matches a space               | [action_items](../packages/action_items/README.md#a-pattern-you-can-read) |
| `(a - b) % 7`                           | Counting forward around a week             | Other languages may return a negative number                   | [action_items](../packages/action_items/README.md#days-until-a-weekday) |

## Three worth trying

```python
# illustration: a default avoids an error on empty input
newest = max((task.updated_at for task in tasks), default=None)

# illustration: sort by time, then by ID so equal times keep a fixed order
ordered = sorted(tasks, key=lambda task: (task.updated_at, task.id))

# illustration: True counts as 1, and no list is built
done = sum(task.done for task in tasks)
```

## Questions

<details>
<summary>What does <code>"www.web.com".lstrip("w.")</code> return?</summary>

`eb.com`. It removes any `w` and `.` from the left, including the one that starts `web`.

</details>

<details>
<summary>What does <code>dict.fromkeys(["a", "b"], [])</code> get wrong?</summary>

Both keys hold the *same* list, so appending to one changes the other. Use a dict comprehension.

</details>

<details>
<summary>In <code>case NAME:</code>, what is compared with <code>NAME</code>?</summary>

Nothing. It matches anything and stores it in a new variable called `NAME`.

</details>
