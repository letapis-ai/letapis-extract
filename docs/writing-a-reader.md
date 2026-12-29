# Writing a reader

A reader teaches the program one more format. It is a small Python package of its own: you do not
change this repository, and the program finds the package by itself.

[`examples/letapis-read-eml`](../examples/letapis-read-eml) is a complete one. It reads mail messages
(`.eml`) in about thirty lines. The steps below build the same thing under another name; replace the
parts about mail with your format.

You need the program installed from a clone of this repository, as the
[README](../README.md#install) shows. Run the commands from the root of the clone.

## 1. Make the package

```
my-reader/
  pyproject.toml
  src/my_reader/__init__.py
```

The folder may lie anywhere, inside the clone or not: `--with` in step 2 takes any path to it.

`my-reader/pyproject.toml`:

```toml
[project]
name = "my-reader"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["letapis-extract"]      # and the libraries your format needs

[project.entry-points."letapis_extract.readers"]
eml = "my_reader:manifest"              # this line is how the program finds you

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
```

`my-reader/src/my_reader/__init__.py`:

```python
from email import message_from_bytes, policy

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder


def manifest():
    return ReaderManifest(
        name="eml", extensions=[".eml"], version=1, resource_class="light", build=build
    )


def build(*, max_file_bytes, model_url="", model_name=""):
    return EmlReader(max_file_bytes)


class EmlReader:
    def __init__(self, max_file_bytes):
        self.max_file_bytes = max_file_bytes

    def read(self, path, workdir):
        if path.stat().st_size > self.max_file_bytes:
            return Refusal(code="too_big")
        mail = message_from_bytes(path.read_bytes(), policy=policy.default)
        body = mail.get_body(preferencelist=("plain",))
        if body is None:
            return Refusal(code="no_text", message="the message has no plain text part")
        return ResultFolder(markdown=f"# {mail['Subject']}\n\n{body.get_content()}")
```

There are three parts:

- `manifest()` says who you are and what you read. Keep it cheap: it is called at every start.
- `build(...)` makes the reader. Take the three arguments above, even those you do not use.
- `read(path, workdir)` reads one file. `path` is a `pathlib.Path`, `workdir` is a folder for your
  temporary files. Two files may be read at once, in two threads.

## 2. Install it

```bash
uv tool install -c constraints.txt --with ./my-reader .
```

The reader goes into the environment of the program, so `pip install` elsewhere does not help. Run
the same command after each change of your code.

**Keep `--with ./my-reader` when you update the program.** Without it `uv` removes your reader and
says so only in its own output.

## 3. Try it

```bash
letapis-extract read message.eml
```

The text goes to the screen. No service is needed. If something is wrong, you see one of these:

| What you see | What it means |
|---|---|
| `unsupported_ext: no reader acts for '.eml'`, and `not loaded: eml: ...` | the reader is installed but did not load; the reason follows |
| the same without `not loaded` | the reader is not installed: look at step 2 and at the entry point |
| `needs_runtime_unavailable: ...` | it is known but cannot work: a module is missing or `build` failed |
| another code | your own `Refusal` |
| a Python traceback | an error in `read` |

## 4. Use it

Restart the service and ask:

```bash
letapis-extract check
```

`.eml` must be among the formats it reads. A reader that did not load is named here as well. Then tell
the engine to send such files, in its `config.yaml`:

```yaml
reading:
  parsers:
    ".eml": extract
```

## The manifest

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | unique; the config and the results call the reader by it |
| `extensions` | yes | lower case with the dot: `[".eml"]` |
| `version` | yes | a whole number. Raise it when the same file would give another text: files read before are then read again |
| `resource_class` | yes | `"light"`, or `"heavy_vlm"` for a reader that calls a model server. Heavy files are read one at a time |
| `build` | yes | the function that makes the reader |
| `requires` | no | names of modules to look for at the start, `["extract_msg"]`. If one is missing, the reader is reported as unavailable with its name |
| `spare` | no | `True`: read nothing until the config names the reader. For a second reader of a format that already has one |
| `warm` | no | a function without arguments, called once before the first file. Import heavy libraries there |

If two readers that are not spare declare one extension, the first by name acts. The config decides
otherwise:

```yaml
readers:
  routing:
    ".eml": [{reader: eml}]
```

## What `read` returns

**`ResultFolder(markdown=...)`** when there is text. What else it can carry:

| Field | Meaning |
|---|---|
| `figures` | pictures: `[Figure(index=1, png=b"...", md="")]`. Link them from the markdown as `![](fig_1.png)`. An empty `md` is filled later by the reader named for `.png` |
| `pages` | how many pages the file has |
| `pages_unread` | pages that gave no text: `{3: "no_text"}` |
| `chapters` | `[{"title": ..., "level": 1, "page": 1, "line": 1}]`, `line` being the line of `markdown` |
| `chapters_found` | chapters the reader worked out for a file that has none of its own: the same keys and `by`, how; `level` may be `None`. When there are none, `chapters_found_quiet` says why |
| `page_lines` | the line of `markdown` each page begins on: `{1: 1, 3: 14}` |

**`Refusal(code=..., message=...)`** when there is none:

| Code | When | Will the file come again |
|---|---|---|
| `too_big` | over `max_file_bytes` | no, until it changes |
| `corrupt_input` | the file is broken | no, until it changes |
| `no_text` | it is fine, but has no text | no, until it changes |
| `needs_runtime_unavailable` | something you need is away: a program, a server | yes |

An exception does not stop the service. The file is marked as failed, and the error is in its status.
Still, refuse a broken file yourself: a refusal says what is wrong with the file.

## When a file can hang

A light read has 300 seconds (`limits.light_read_timeout_s`). A Python thread cannot be killed, so
after a hang the worker has to restart. If the library you call may hang or take all the memory, run
it in a process of your own, as [`pdf_text.py`](../src/letapis_extract/readers/pdf_text.py) does. If
`build` names the arguments `deadline_s` and `memory_mb`, it gets the limits from the config.

If you start your own code in another process, check there that its version is still the one the
worker knows, and raise `ReaderReplaced` if it is not. The file goes back to the queue, and the worker
restarts with the new code.
