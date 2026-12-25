"""Reader registry: named modules, discovery via entry points.

Discovery is one way: entry points of the group letapis_extract.readers. Directory scan
and path list in config are rejected: both are a second carrier of knowledge
about composition.

Discovery is tolerant: one broken reader — an unimportable module, a missing
require, a duplicate name, a foreign protocol version, a bad extension list —
never fails the loop. It lands in the unavailable list with its reason, /health
shows it, and tasks routed to it are refused with needs_runtime_unavailable.
"""

from __future__ import annotations

import importlib.util
import inspect
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from importlib.metadata import entry_points

from letapis_extract.readers.base import ReaderManifest

ENTRY_POINT_GROUP = "letapis_extract.readers"
PROTOCOL_VERSION = 1
NOT_INSTALLED = "requires module not installed"
_EXT_RE = re.compile(r"^\.[a-z0-9]+$")


class RegistrationError(Exception):
    """A manifest failed registration: duplicate name, bad extension, protocol mismatch."""


@dataclass(frozen=True)
class UnavailableReader:
    """A declared reader the service cannot use, with the reason it cannot.

    ``extensions``, ``content_rule`` and ``spare`` travel when the manifest loaded (missing
    require, duplicate, protocol mismatch, bad extensions): the map still knows
    the reader's extensions and its declared rule, so a task gets
    needs_runtime_unavailable instead of «no reader covers», and routing does not
    let an unavailable reader jump a declared-conditional available one. Empty
    extensions when the module itself never loaded.
    """

    name: str
    reason: str
    extensions: tuple[str, ...] = ()
    content_rule: str = "any"
    spare: bool = False


def set_aside(manifest: ReaderManifest, reason: str) -> UnavailableReader:
    """The record of a loaded reader the service cannot use."""
    return UnavailableReader(
        name=manifest.name, reason=reason, extensions=tuple(manifest.extensions),
        content_rule=manifest.content_rule, spare=manifest.spare,
    )


def _missing_requires(manifest: ReaderManifest) -> str | None:
    """The first required module that is not installed; None when all are there."""
    for module_name in manifest.requires:
        try:
            found = importlib.util.find_spec(module_name) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            return module_name
    return None


def _bad_extensions(manifest: ReaderManifest) -> str | None:
    """Why the extension list is unusable, or None when it covers something.

    A reader that declares no extension covers nothing; an extension without a
    leading dot matches no file. Both are declaration errors caught here, at
    discovery, so build_routing never has to raise them into a process start.
    """
    if not manifest.extensions:
        return f"reader {manifest.name!r} declares no extensions — it covers nothing"
    for ext in manifest.extensions:
        if not _EXT_RE.match(ext):
            return f"invalid extension {ext!r} declared by {manifest.name!r}"
    return None


def discover_readers() -> tuple[list[ReaderManifest], list[UnavailableReader]]:
    """Every declared reader, split into usable manifests and unavailable ones."""
    manifests: list[ReaderManifest] = []
    unavailable: list[UnavailableReader] = []
    seen_names: set[str] = set()
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        try:
            factory = entry_point.load()
        except Exception as exc:
            unavailable.append(UnavailableReader(
                name=entry_point.name,
                reason=f"module not importable: {type(exc).__name__}: {exc}",
            ))
            continue
        try:
            manifest = factory()
        except Exception as exc:
            unavailable.append(UnavailableReader(
                name=entry_point.name,
                reason=f"manifest factory failed: {type(exc).__name__}: {exc}",
            ))
            continue
        if not isinstance(manifest, ReaderManifest):
            unavailable.append(UnavailableReader(
                name=entry_point.name,
                reason=(f"manifest factory returned {type(manifest).__name__}, "
                        f"expected ReaderManifest"),
            ))
            continue
        if manifest.protocol_version != PROTOCOL_VERSION:
            unavailable.append(set_aside(manifest, (f"protocol mismatch: {manifest.name} declares "
                f"{manifest.protocol_version}, service speaks {PROTOCOL_VERSION}")))
            continue
        if manifest.name in seen_names:
            unavailable.append(set_aside(manifest, f"duplicate reader name: {manifest.name}"))
            continue
        bad_ext = _bad_extensions(manifest)
        if bad_ext is not None:
            unavailable.append(set_aside(manifest, bad_ext))
            continue
        missing = _missing_requires(manifest)
        if missing is not None:
            unavailable.append(set_aside(manifest, f"{NOT_INSTALLED}: {missing}"))
            continue
        seen_names.add(manifest.name)
        manifests.append(manifest)
    return manifests, unavailable


def build_with(manifest: ReaderManifest, given: Mapping[str, object], limits: Mapping[str, object]) -> object:
    """The reader of the declaration; `limits` go only to a factory that names them."""
    named = inspect.signature(manifest.build).parameters
    return manifest.build(**given, **{key: value for key, value in limits.items() if key in named})


def discover_manifests() -> list[ReaderManifest]:
    """The usable manifests; the unavailable ones are discover_readers()[1]."""
    return discover_readers()[0]


def build_routing(
    manifests: list[ReaderManifest],
    overrides: Mapping[str, Iterable] | None = None,
    unavailable: Iterable[UnavailableReader] = (),
) -> dict[str, list[dict]]:
    """Build the ext→reader map: ordered {reader, when} pairs per extension.

    An unavailable reader keeps its extensions: their files are refused with its reason
    instead of going to another reader unasked. Of several that work the first by name acts, so
    that the order in which packages were installed decides nothing. A spare reader is a candidate only by an
    override. Config overrides replace the entry for an extension wholesale; an empty one
    switches the extension off.
    """
    seen_names: set[str] = set()
    for manifest in manifests:
        if manifest.name in seen_names:
            raise RegistrationError(f"duplicate reader name: {manifest.name}")
        if manifest.protocol_version != PROTOCOL_VERSION:
            raise RegistrationError(
                f"protocol mismatch: {manifest.name} declares "
                f"{manifest.protocol_version}, service speaks {PROTOCOL_VERSION}"
            )
        if not manifest.extensions:
            raise RegistrationError(
                f"reader {manifest.name} declares no extensions — it covers nothing"
            )
        for ext in manifest.extensions:
            if not _EXT_RE.match(ext):
                raise RegistrationError(
                    f"invalid extension {ext!r} declared by {manifest.name}"
                )
        seen_names.add(manifest.name)
    # A duplicate record routes nothing: its name was won by an available reader.
    idle = [item for item in unavailable if item.name not in seen_names]
    declared = [reader for group in (manifests, idle) for reader in sorted(group, key=lambda r: r.name)]
    routing: dict[str, list[dict]] = {}
    for reader in declared:
        if reader.spare:
            continue
        for ext in reader.extensions:
            routing.setdefault(ext, []).append(
                {"reader": reader.name, "when": reader.content_rule}
            )
    for ext, pairs in (overrides or {}).items():
        routing[ext] = [dict(pair) for pair in pairs]
    return routing


def wrong_names(
    overrides: Mapping[str, Iterable] | None,
    manifests: Iterable[ReaderManifest],
    unavailable: Iterable[UnavailableReader],
) -> list[UnavailableReader]:
    """Names in the config that cannot be the reader meant, each with its extension and the reason."""
    declared: dict[str, set[str]] = {}
    for reader in (*manifests, *unavailable):
        declared.setdefault(reader.name, set()).update(reader.extensions)
    wrong = []
    for ext, pairs in (overrides or {}).items():
        for pair in map(dict, pairs):
            name = pair["reader"]
            if name not in declared:
                reason = f"named in readers.routing for {ext}, not installed"
            elif declared[name] and ext not in declared[name]:
                reason = f"named in readers.routing for {ext}, does not declare it"
            else:
                continue
            wrong.append(UnavailableReader(name=name, reason=reason, extensions=(ext,)))
    return wrong


def resolve_reader(routing: dict[str, list[dict]], ext: str) -> list[dict]:
    """Candidates for an extension, in order; empty when nothing declares it."""
    return list(routing.get(ext, []))


def pick_candidate(candidates: list[dict]) -> dict | None:
    """The choice among candidates: an "any" rule wins, else the first declared.

    Asked through `acting_reader` alone.
    """
    for candidate in candidates:
        if candidate.get("when") == "any":
            return candidate
    return candidates[0] if candidates else None


def acting_reader(routing: dict[str, list[dict]], ext: str, asked: str = "auto") -> str | None:
    """The reader that acts for an extension; None when nobody does.

    `asked` is the reader a task names, which must be a candidate for the extension.
    """
    candidates = resolve_reader(routing, ext)
    if asked != "auto":
        candidates = [pair for pair in candidates if pair["reader"] == asked]
    chosen = pick_candidate(candidates)
    return None if chosen is None else chosen["reader"]


@dataclass(frozen=True)
class ReaderRoles:
    """Every known reader once, by what it does now, with the extensions it does it for."""

    acting: list[ReaderManifest]
    spare: list[ReaderManifest]
    unavailable: list[UnavailableReader]


def reader_roles(
    routing: dict[str, list[dict]],
    manifests: Iterable[ReaderManifest],
    unavailable: Iterable[UnavailableReader],
    wrong: Mapping[str, UnavailableReader],
) -> ReaderRoles:
    manifests = list(manifests)
    acts: dict[str, set[str]] = {}
    for ext in routing:
        if ext not in wrong:
            acts.setdefault(acting_reader(routing, ext) or "", set()).add(ext)
    switched_off = {ext for ext, candidates in routing.items() if not candidates}
    acting, spare = [], []
    for manifest in manifests:
        mine = acts.get(manifest.name, set())
        rest = set(manifest.extensions) - switched_off - mine
        if mine:
            acting.append(manifest.model_copy(update={"extensions": sorted(mine)}))
        if rest or not mine:  # switched off for all it reads, it is still installed
            spare.append(manifest.model_copy(update={"extensions": sorted(rest)}))
    available = {manifest.name for manifest in manifests}
    broken = [
        replace(item, extensions=() if item.name in available
                else tuple(sorted(acts.get(item.name, ()))))
        for item in unavailable
    ]
    return ReaderRoles(acting, spare, [*broken, *wrong.values()])


@dataclass(frozen=True)
class Picture:
    """Who reads what, in the words of /health. The worker writes it beside its beat, and the rest
    of the service repeats it: only the process that reads knows which code it runs and what warmed up."""

    readers: list[dict]
    spare_readers: list[dict]
    unavailable_readers: list[dict]

    def takes(self, ext: str) -> bool:
        """Whether a file of the extension is the service's: a broken reader refuses it for now, with its reason."""
        return any(ext in entry["extensions"] for entry in (*self.readers, *self.unavailable_readers))

    def version_of(self, ext: str, asked: str = "auto") -> dict[str, int]:
        """The reader a file goes to with its version; nothing when nobody would read it."""
        for entry in self.readers if asked == "auto" else (*self.readers, *self.spare_readers):
            if entry["name"] == asked or asked == "auto" and ext in entry["extensions"]:
                return {entry["name"]: entry["version"]}
        return {}


def readers_payload(manifests: Iterable[ReaderManifest]) -> list[dict]:
    """Name, extensions and version of the readers, by name. In `readers` an engine takes the
    first entry with the extension it asks about, so only the acting reader may stand there."""
    return [
        {"name": manifest.name, "extensions": sorted(manifest.extensions), "version": manifest.version}
        for manifest in sorted(manifests, key=lambda item: item.name)
    ]


def picture_of(roles: ReaderRoles) -> Picture:
    broken = [
        {"name": item.name, "reason": item.reason, "extensions": sorted(item.extensions)}
        for item in sorted(roles.unavailable, key=lambda item: item.name)
    ]
    return Picture(readers_payload(roles.acting), readers_payload(roles.spare), broken)
