# letapis-extract

Reads PDF, Microsoft Office, LibreOffice, Apple Pages, Numbers and Keynote files and EPUB books and
gives back markdown.

It is the part of [letapis](https://github.com/letapis-ai/letapis-core) that opens binary files. The
letapis engine sends it a file over HTTP, gets a folder with the text and the pictures, and indexes
that text. You can also run it on one file from the command line, without the engine.

| Format | Extensions | What it needs |
|---|---|---|
| Word, Excel, PowerPoint | `.docx` `.docm` `.xlsx` `.xlsm` `.xlsb` `.pptx` `.pptm` `.ppsx` | nothing more |
| LibreOffice | `.odt` `.ods` `.odp` | nothing more; LibreOffice need not be installed |
| EPUB books | `.epub` | nothing more; the chapters are those of the book's own contents; pictures are counted, not read. A protected book is not read |
| DjVu books | `.djvu` | the programs of DjVuLibre: `brew install djvulibre`, on Linux `djvulibre-bin`; in the container already. Windows: not read. Only the text layer: a scan without one is not read. A damaged page is named in `pages_unread`, a cut file is refused whole |
| Kindle books | `.mobi` `.azw3` | the program `mobitool` of libmobi: `brew install libmobi`, on Linux `libmobi-tools`; in the container already. Windows: not read. A protected book is not read |
| Old PowerPoint | `.ppt` | nothing more; slides, notes and comments; pictures are counted, not read. A protected one is not read |
| Apple Pages, Numbers, Keynote | `.pages` `.numbers` `.key` | nothing more; the Apple programs need not be installed. The search finds Keynote from letapis `26.1226.1` on, see [Limits](#limits) |
| Old Excel | `.xls` | nothing more |
| Old Word | `.doc` | nothing more on macOS and in the container. Windows: not read |
| CAD drawings | `.dwg` | nothing more; the `ezdwg` package reads it, already in the install. The text of every sheet — inscriptions, the content of the blocks inserted in it, attribute values, table text without cell splitting; geometry is not read. A drawing without text is refused. The search finds drawings from letapis `27.102.2` on, see [Limits](#limits) |
| PDF with text | `.pdf` | nothing more |
| Scans, pictures inside a PDF | `.pdf` | the `[pdf]` extra and a vision model |
| Pictures | `.png` `.jpg` and others | a vision model |

Any other format can be added as a separate package: see [Writing a reader](docs/writing-a-reader.md).

## Install

On macOS and Windows the extractor is a program. On Linux it runs [in a container](#linux-in-a-container).

### macOS and Windows

You need [uv](https://docs.astral.sh/uv/) and git.

```bash
git clone https://github.com/letapis-ai/letapis-extract
cd letapis-extract
uv tool install -c constraints.txt .
```

`constraints.txt` holds the versions the program was tested with.

If the shell does not find `letapis-extract` afterwards, run `uv tool update-shell` and open a new
terminal. Go on to [Try it on one file](#try-it-on-one-file).

### Linux: in a container

You need Docker and git; nothing else is installed on the machine. The image is built where it runs:

```bash
git clone https://github.com/letapis-ai/letapis-extract
cd letapis-extract
docker build -f docker/Dockerfile -t letapis-extract .
```

The engine runs in a container too, and the two meet in a Docker network. Name the network the engine
is in; `docker network ls` lists them all. Docker's own `bridge` will not do, because containers do not
find each other by name there: make a network with `docker network create` and put both into it.

```bash
NETWORK=name-of-that-network

docker run -d --name letapis_extract --hostname letapis_extract --network "$NETWORK" \
  --restart unless-stopped --stop-timeout 20 \
  --memory 3g -e LETAPIS_EXTRACT_WORKER__MAX_RSS_MB=1800 \
  -v letapis_extract_spool:/data/spool \
  letapis-extract
```

No port is open to the machine or to the outside. Keep `--hostname`: the service answers to its own
name, and refuses a name it does not know.

**Did it work?** Wait a quarter of a minute, then ask it from inside, and from the network the way the engine will:

```bash
docker exec letapis_extract letapis-extract check
docker run --rm --network "$NETWORK" curlimages/curl -s http://letapis_extract:8100/health
```

The first prints `ok, reads .azw3 .djvu .doc .docm .docx .dwg .epub .key .mobi .numbers .odp .ods .odt .pages .pdf .ppsx .ppt .pptm .pptx .xls .xlsb .xlsm .xlsx`,
the second a page of JSON that begins with `"state":"ok"`. Go on to [Connect the engine](#connect-the-engine).

**If the engine is not in a container,** add `-p 127.0.0.1:8100:8100` to `docker run`, and the engine
finds the extractor at `http://127.0.0.1:8100`. The network is then not needed.

To read one file without the service:

```bash
docker run --rm -v "$PWD:/in:ro" --entrypoint letapis-extract letapis-extract read /in/report.docx
```

The program can also be installed on Linux without a container, with the commands for macOS. Then
`.doc` needs `antiword` or `catdoc`.

## Try it on one file

```bash
letapis-extract read report.docx
```

This prints the text. It needs neither the service nor the engine. Pages and pictures that were not
read are named on stderr, and so are the pictures whose words the text does not hold: the service lays
them beside it as separate files, and this command does not. If the whole file cannot be read, the
reason goes there too, and the exit code is 1.

## Run it as a service

In the container it already runs. As a program:

```bash
letapis-extract run      # leave it running
letapis-extract check    # in another terminal
```

`check` names what the service reads and what is broken:

```
ok, reads .azw3 .djvu .doc .docm .docx .dwg .epub .key .mobi .numbers .odp .ods .odt .pages .pdf .ppsx .ppt .pptm .pptx .xls .xlsb .xlsm .xlsx
```

The exit code is 0 while the service reads at least something, and 1 when it reads nothing: the
worker is down, the disk is full, or there is no answer. The first start after an install takes ten seconds or a little more.

`run` starts a worker process, watches it, and starts it again if it dies or hangs. To stop the
service, press Ctrl+C or send SIGTERM. A file that was being read goes back to the queue.

To have the letapis panel start and watch it, save this as
`~/.config/letapis-app/services/letapis-extract.yaml`, and add the line
`- conf: <full path to that file>` to `~/.config/letapis-app/services.yaml`. The commands are for
macOS:

```yaml
id: letapis-extract
name: letapis extractor
health:
  kind: command
  command: $HOME/.local/bin/letapis-extract check
start: 'unsetopt BG_NICE; mkdir -p $HOME/.letapis/extract/logs; nohup $HOME/.local/bin/letapis-extract run >> $HOME/.letapis/extract/logs/extract.log 2>&1 &'
restart_policy: auto
stop:
  kind: port
  port: 8100
logs:
  kind: file
  path: /Users/<you>/.letapis/extract/logs/extract.log
```

## Connect the engine

**You need letapis 26.1224.1 or newer.** An earlier engine with an extractor connected can delete the
repositories cloned through it, `~/.letapis/workspace`. The panel shows the version on the engine's
row; `curl -s http://127.0.0.1:3131/api/v1/health` has it as `version`.

In the engine's `config.yaml`, `~/.config/letapis/config.yaml` on a Mac, add:

```yaml
reading:
  url: http://127.0.0.1:8100       # both in one Docker network: http://letapis_extract:8100
  parsers:
    ".pdf": extract
    ".docx": extract
```

Then restart the engine. It asks the extractor which formats it reads; only the ones the engine can
also read itself need a line here: with it the extractor reads them, and loses less of the text.

**Did it work?** The engine's `/api/v1/health` has a row `extractor` under `dependencies`, and its
`state` is `ok`. The engine then reads the documents in the folders it already watches, by itself. It
lays the text of each beside it, in `.letapis/<file name>/`, so it must be able to write there.

## Update

**In a container:** build the image again, remove the container and start it with the same `docker run`.
The files in work are in the volume and stay.

```bash
git pull
docker build -f docker/Dockerfile -t letapis-extract .
docker rm -f letapis_extract
```

**As a program:** run one of the two, and then restart the service.

**With readers of your own,** name each of them again. The other command removes them without a
warning, and their files are no longer read:

```bash
git pull
uv tool install -c constraints.txt --with ./my-reader .
```

Without them:

```bash
git pull
uv tool install -c constraints.txt .
```

If you installed it as `".[pdf]"`, write `".[pdf]"` instead of the dot here too: the plain dot takes the
reader of scans away.

Nothing changes in the engine: it asks the extractor again by itself, and reads the files of the formats
that are new.

## Configure

No config file is needed. To change something, copy
[`config.example/config.yaml`](config.example/config.yaml) to `~/.config/letapis/extract.yaml`, keep
the lines you change, and restart the service. Every setting is explained there. Another path is
named by `--config` or by `LETAPIS_EXTRACT_CONFIG`.

Any setting can also come from the environment: `LETAPIS_EXTRACT_SERVER__PORT=8101` is `server.port`.
The environment wins over the file, even with an empty value.

### The port is taken

```yaml
server:
  port: 8101
```

### The engine is on another machine

There is no login. By default the service listens on this machine only. It does not answer web pages,
and it answers programs only when they call it by an IP address, `localhost`, the machine's own name
or `host.docker.internal`. To let another machine in:

```yaml
server:
  host: 0.0.0.0
  names: [files.example.org]   # only if the engine calls it by a name
```

A name that is not listed gets `403 host_not_allowed`. **Anybody who can reach the port can read the
texts of your documents,** so close it to others with a firewall.

### Who reads a format

Several readers may know one extension, but only one acts. `pdf` and `pictures` are spare: they read
nothing until you name them. Restart after a change.

```yaml
readers:
  routing:
    ".pdf": [{reader: pdf}]        # scans and pictures too, through a model
    ".png": [{reader: pictures}]   # one line per extension
    ".xls": []                     # do not read this one
```

`http://127.0.0.1:8100/health` shows who acts (`readers`), who is ready but not named
(`spare_readers`), and who is broken and why (`unavailable_readers`).

### Scans and pictures

They need a vision model behind an OpenAI-compatible `/v1/chat/completions`. The default model is
[granite-docling-v2-500m](https://huggingface.co/ibm-granite/granite-docling-v2-500m), about 1.2 GB.
On a Mac with Apple silicon, run it like this:

```bash
uv venv ~/.venv-mlx-vlm && uv pip install --python ~/.venv-mlx-vlm "mlx-vlm>=0.8.3"
~/.venv-mlx-vlm/bin/python -c "
import runpy, sys, mlx.core as mx
mx.set_cache_limit(2 * 1024**3)  # without a limit the cache grows until the machine swaps
sys.argv = ['mlx_vlm.server', '--model', 'ibm-granite/granite-docling-v2-500m',
            '--host', '127.0.0.1', '--port', '8321']
runpy.run_module('mlx_vlm.server', run_name='__main__')"
```

Elsewhere, any server with that API will do, vLLM for one.

For scans, install the `[pdf]` extra. It brings torch and takes more than a gigabyte. The models run
on a server, so torch is the one for the processor; without that option Linux gets a CUDA build,
several gigabytes larger. There is no torch for Macs with Intel processors.

```bash
uv tool install --torch-backend cpu -c constraints.txt ".[pdf]"
```

Then name the readers as shown above, and give the address:

```yaml
model:
  url: http://127.0.0.1:8321/v1/chat/completions
  name: ibm-granite/granite-docling-v2-500m
```

`pdf` downloads its layout models from Hugging Face on first use.

A stronger model on a shared server can describe the pictures inside documents: see
`pictures_model` in the sample config. The text is then published at once, and the pictures follow in
a later revision of the result.

## What a result looks like

| File | What it holds |
|---|---|
| `index.md` | the text, with a link where each picture stands |
| `fig_1.png`, `fig_1.md` | a picture, and the words found on it |
| `meta.yaml` | the reader and its version, the chapters, and what was not read |

`fig_N.md` keeps two sources apart: `Labels in the document` are words the file itself carries, and
`Read by the model` is what a model saw.

`meta.yaml` names what it knows to be missing. The `chapters` of an EPUB are its table of contents, with
no page number. For a PDF, `pages_unread` says which pages gave no
text:

| Reason | The page |
|---|---|
| `no_text` | has something drawn on it but no words: a scan, a drawing |
| `empty` | has nothing on it, or its contents are lost |
| `corrupt_input` | did not open |
| `error` | the reader failed on it, details are in the log |

`pictures_not_taken` counts the large pictures left out, by page, and the pictures of `.epub`,
`.mobi`, `.azw3`, `.ppt` and `.xlsb`, which are not read. `chapters` are the bookmarks of the
PDF, each with its page and its line in `index.md`. When a PDF has no bookmarks, its chapters are taken
from the printed table of contents, or from the numbered headings if there is no such table. They stand
apart, in `chapters_found`, and `by` says how each was found: `contents` is a line of the table,
`letters` is a heading known by its size and font, and a book with a table may have such headings too.
When nothing is found, `chapters_found_quiet` says why. `page_lines` gives the line each page begins
on, and `text_sha256` is the checksum of `index.md` as it was laid.

Two things are left out without a word: pictures in `.doc` and `.xls`, of which only the text is
read, and small pictures in a PDF, under 1 or 2 % of the page.

## More on the container

The image holds all the readers, `antiword`, `catdoc` and fonts, but no model. To give it a config of
your own, add `-v /full/path/to/extract.yaml:/app/config.yaml:ro` to `docker run`.

When `pdf` acts, download its layout models first:

```bash
docker exec letapis_extract python /usr/local/bin/preload-weights
```

## Limits

- **Windows has not been tested on a live machine yet.** There `.doc` is not read, and reading a PDF
  is bounded by time but not by memory.
- A file over 100 MB is refused (`limits.max_file_bytes`).
- Each PDF is read by a process of its own, up to 120 seconds and 512 MB. The worker restarts itself
  above 2 GB.
- With less than 256 MB free on the disk, the service takes no new files and answers 507.
- Macros in `.docm`, `.pptm` and `.xlsm` are neither run nor shown.
- A LibreOffice or Apple file with a password is refused: save it without one.
- The search finds Keynote documents from letapis `26.1226.1` on: that engine tells a document from a
  private key, which has the same extension, `.key`, by its content, and sends only the document. With an
  older engine `letapis-extract read talk.key` prints the text of one.
- The search finds DWG drawings from letapis `27.102.2` on: that engine sends `.dwg` files to the
  extractor without a line in your config. With an older engine `letapis-extract read plan.dwg`
  prints the text of one.
- An Apple document kept as a folder is not read: the engine sees a folder and not a file. In Pages,
  Numbers or Keynote choose File → Advanced → Change File Type → Single File.
- An office document of any kind is refused when one of its parts unpacks to more than 128 MB, or all
  of them to more than 512 MB, 300 MB for Apple; no setting changes that. An `.ods` gets there at about
  a million cells, when the file itself may be only 8 MB.
- An `.odt` or `.odp` holding a picture that compresses more than 200 times, a blank one for instance,
  is refused as `corrupt_input`.
- The page headers and footers of a document are printed once, after its text. A number of up to four
  digits that stands alone or is set off by a tab is taken for the page number: alone it is left out,
  and headers that differ in it only are printed once.
- A hidden sheet of an `.ods` is read like the others.
- In an `.odt`, footnotes are printed even when they were deleted with change tracking on or lie in a
  hidden section. A text frame anchored to a page is not read.
- In an `.ods`, a comment stands inside its cell, before the value.
- Merged cells of Pages, Numbers and Keynote tables are not joined: the text stands in the first one.
- A `.xls` of Excel 5.0/95 that does not name its code page is read as Latin-1.
- Files and results stay in `~/.letapis/extract/spool`, closed to other users of the machine. The
  source of a refused file is deleted at once, the reason is kept for a week.
- A result is deleted a week after it was last needed: finished, fetched, asked for again, or
  completed with pictures. If the engine comes later than that, the file is read once more. The
  service cleans up once an hour, and waits an hour after a start, a sleep or a jump of the clock.
  If the clock jumps a week ahead while no engine is running, the results nobody fetched are deleted
  and those files are read again.
- While `pictures_model` is set, the last result of every file with pictures is kept, so that a new
  model can describe them. A model you connect later describes the files of the last week only.
- That folder is `spool.path` in the config. To move it, keep the file times: `cp -p` or `rsync -a`.
- One folder serves one copy of the program. A second copy waits 15 seconds, then names the first
  and exits.

## Work on the code

```bash
uv sync --extra dev                # everything, torch included
uv run pytest tests/unit
uv run pytest tests/integration
uv run pytest tests/e2e            # starts the real program
```

The parts depend on each other one way: `server`, `api` → `spool`, `tasks` → `readers` → libraries.
A reader never imports the service, and `tests/unit/test_dependency_direction.py` checks that.

After a change of `uv.lock`, write `constraints.txt` anew:

```bash
uv export --frozen --no-dev --extra pdf --no-emit-project --no-hashes --no-annotate --no-header -o constraints.txt
```

`benchmarks/` compares the readers with a reference set, see [its README](benchmarks/README.md).

## License

[MIT](LICENSE). The libraries it installs have licenses of their own. One to know about if you build
a bundle for others: on Apple silicon the `[pdf]` extra installs `opencv-python-headless`, whose
wheel carries a build of FFmpeg under GPL version 3. `antiword`, `catdoc` and the programs of DjVuLibre are GPL and
`mobitool` of libmobi is an LGPL one; they are not part of this repository and are called as separate
processes.
