# `adapters/storage/`

Where uploaded files live: a local directory by default, or an S3 bucket. Both satisfy the `FileStorage` port and pass the same tests, so the rest of the app doesn't know which one it has.

## Files

| File         | What it holds                                                                  |
| ------------ | ------------------------------------------------------------------------------ |
| `factory.py` | Picks the backend from `TODO_STORAGE_BACKEND`                                  |
| `keys.py`    | The rule for storage keys, shared by both                                      |
| `local.py`   | Files in a directory. Every process must see it, so one machine only.          |
| `s3.py`      | Objects in a bucket (AWS, or a compatible server)                              |

## Data flow

```text
upload ─► save tmp/<id> ─► check type, hash ─► move to documents/<id> ─► worker: read
               │ fails                              │ fails
               ▼                                    ▼
        nothing is left                     the caller deletes both
```

|          | `local.py`                    | `s3.py`                                                        |
| -------- | ----------------------------- | -------------------------------------------------------------- |
| `save`   | Write the file                | One request if small, else parts that appear only when completed |
| `move`   | An atomic rename              | Copy, then delete: a crash in between leaves both              |
| Failures | A missing file                | Also outages, throttling, denied access, bad configuration     |

## Key code

### Keys can't leave the folder

From `keys.py`:

```python
    relative = PurePosixPath(key)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid storage key {key!r}")
    return relative
```

`PurePosixPath` works on the text of a path and never touches the disk.

### Nothing left after a failure

From `local.py`:

```python
        except BaseException:  # cancellation too: leave no partial file
            with anyio.CancelScope(shield=True):
                await path.unlink(missing_ok=True)
            raise
```

When the client disconnects, this code is being cancelled, and any `await` would be cancelled too. The shield lets the cleanup finish first.

### S3's errors in our words

From `s3.py`:

```python
    if code in {"NoSuchKey", "NoSuchUpload"}:
        return StoredFileMissingError(key)
    if status >= 500 or status == 429 or code in _THROTTLED:
        return DependencyUnavailableError(f"file storage unavailable: {code}")
    # Denied, or no such bucket: someone has to fix the configuration.
    return UpstreamRejectedError(f"file storage refused the request: {code}")
```

The three results mean three things to a job: give up, retry later, or give up and tell an operator.

### Steps that must not be cut short

From `s3.py`:

```python
                    if upload_id is None:
                        # Cancelled halfway, this could leave an upload on S3
                        # whose ID we never learn: always wait for the answer.
                        await _uninterrupted(start())
```

An unfinished upload is invisible but billed. Without its ID it can't be aborted, so this step finishes even when the request is cancelled.

## Not obvious from the code

- **There are no access-key settings.** The AWS SDK finds credentials itself (environment, profile, IAM role).
- **The S3 client opens on first use.** Its connections belong to the running event loop, and the worker builds this object before its loop runs. `AsyncExitStack` keeps the open client until `aclose`.
- **A deadline covers all retries together.** It also limits how long a `move` can hold a database transaction open.
- **A failed cleanup never hides the cause.** It's logged, and the first error is the one raised.
- **Moving a file onto itself does nothing.** Copy then delete would lose it.
- **If only the delete fails, the move succeeded.** The file is where it should be.
- **A killed process can't clean up.** The bucket needs lifecycle rules; see [design, section 6](../../../../docs/design.md#6-background-jobs).
- **`replace`, not `rename`.** On Windows, `rename` fails if the target exists.

## Try it

In `local.py`, replace the `unlink` line with `pass`. Which failures leave a file behind? (Needs Docker, for the S3 half.)

```sh
uv run pytest -q tests/integration/test_storage_contract.py
```

Four cases fail, all `local`: two failed saves and two cancelled ones. The S3 cases of the same tests still pass, because S3 shows an object only once it's complete.

## Related

- [Async](../../../../concepts/async.md#cancellation): cancellation and shielding. [Errors](../../../../concepts/errors.md): translating at the boundary.
- [Scaling and cost](../../../../docs/scaling-and-cost.md).
