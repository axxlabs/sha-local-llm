# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Which model sha uses: the reader's model that the release names (`READER`), with the household's requests at once.

Two model servers run in router mode, each with one model loaded at a time (`--models-max 1`): sha-llm (Prism ML's
llama.cpp) and sha-llm-upstream (upstream llama.cpp), each with its own presets of `models.ini`. A request goes to
the server that lists its preset; before a load, the other server's model is unloaded, so the two together hold one
model. Only the requests at once are saved, encrypted in the data folder: no saved value names a model. A model is
ready when the model server lists it and its file is here and checked. The model list (`MODELS`) has each model's
name, version, file, address, size, hash and what it needs of the machine: `sha models download` and the app's
downloads (`downloads.py`) share it. After the reader's model answered, a release install deletes the model files
that the release no longer uses (`sweep`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import RELEASE_NUMBER
from .vault import Vault

log = logging.getLogger("sha.models")

FILE = "model.json"

APP_FILES = "https://app.sha.axxlabs.ai/files/8988f4d0de183a654f894c768ca8e390db175820"
BONSAI2 = "https://huggingface.co/prism-ml/Ternary-Bonsai-2-9B-gguf/resolve/82265ccc78ddaac4700286a35e9badcc32376dd9"


@dataclass(frozen=True)
class Model:
    name: str
    version: int | None
    file: str
    url: str
    size: int  # bytes
    sha256: str
    vram: int  # GB of graphics memory, with the default requests at once
    ram: int  # GB of RAM

    @property
    def label(self) -> str:
        return self.name if self.version is None else f"{self.name} v{self.version}"

    @property
    def shown(self) -> dict:
        return {"name": self.name} if self.version is None else {"name": self.name, "version": self.version}

    @property
    def note(self) -> str:
        return f"The local model of the reader. {self.vram} GB of VRAM."

    @property
    def disk(self) -> int:
        return -(-self.size // 10**9)


QUANTISATION = "Q4_K_M"


def fine_tuned(base: str, version: int, size: int, sha256: str, vram: int, ram: int) -> tuple[str, Model]:
    """A reader model of ours, by the size of its base model (`2B`) and the version of its fine-tuning: its preset,
    its name, its file and its address all come from the two."""
    file = f"sha-reader-{base}-v{version}-{QUANTISATION}.gguf"
    model = Model(f"sha reader {base}", version, file, f"{APP_FILES}/{file}", size, sha256, vram, ram)
    return f"sha-reader-{base.lower()}", model


# The model list: each preset of deploy/models.ini with its one file at a fixed address, never a moving branch,
# checked against its hash after download. The release that names them is signed, so the files are as good as signed.
MODELS: dict[str, Model] = dict(
    [
        fine_tuned("2B", 2, 1_312_164_928, "ecbda7c5ba1afdcaf08d8806c2a217a3e89c8a598a69f0d8f0fb8b03f344a6b2", 8, 16),
        fine_tuned("4B", 2, 2_783_447_008, "ddec183c6773e49aceda99565a456c3a896b191333dd8f2eb37f1b69c78ef126", 16, 16),
        (
            "bonsai-2-9b-ptq1",
            Model(
                "Bonsai 2 9B",
                None,
                "Ternary-Bonsai-2-9B-PTQ1_0.gguf",
                f"{BONSAI2}/Ternary-Bonsai-2-9B-PTQ1_0.gguf",
                1_997_486_976,
                "3561df7ac7d26a71ffa991ac2db740b10841c3a350aa2676ccd3ff5d428b4e8b",
                16,
                16,
            ),
        ),
    ]
)
# The reader's model of this release: the one line that a release changes to change the model.
READER = "sha-reader-2b"

FILE_SHA256 = {m.file: m.sha256 for m in MODELS.values()}
FILE_SIZE = {m.file: m.size for m in MODELS.values()}
MODEL_FILES = {preset: {m.file: m.url} for preset, m in MODELS.items()}


def fits(model: str, vram: int, ram: int) -> tuple[bool, bool]:
    """Whether the card and the RAM are big enough for the model. A card reports a little under its size, and RAM
    up to 2 GB under (firmware, an integrated GPU)."""
    need = MODELS[model]
    return vram >= (need.vram - 1) * 1024, ram >= need.ram - 2


SYSTEM_GIB = 4  # RAM the system, the browser and the agent keep


def fit(model: str, vram: int, ram: int, device: str) -> str:
    """How the model suits this machine, a label only: any model may be downloaded and tried, and one
    that doesn't load falls back. `wont_fit`: too little RAM, or its files outgrow card and RAM together; `slow`:
    a smaller card than it needs, or the CPU. `vram` in MiB, `ram` in GiB."""
    card_ok, ram_ok = fits(model, vram, ram)
    room = (vram / 1024 if device != "cpu" else 0) + ram - SYSTEM_GIB
    if not ram_ok or model_size(model) / 1024**3 > room:
        return "wont_fit"
    return "fits" if card_ok and device != "cpu" else "slow"


def model_size(model: str) -> int:
    return sum(FILE_SIZE[f] for f in MODEL_FILES[model])


DOWNLOAD_SPARE = 2 * 10**9  # bytes of disk left free after a download


CARD_KEPT_GIB = 3  # of the card, not for weights: the context's KV cache, compute buffers, the desktop
SERVER_GIB = 1  # RAM the model server uses besides weights and the prompt cache (compute buffers)
CACHE_RAM_MIB = (2048, 16384)  # the prompt cache in RAM: at least an entry's worth, at most this


def cache_ram(size: int, vram: int, ram: int, device: str) -> int | None:
    """The model server's prompt cache in RAM for a model of `size` bytes on this machine (`--cache-ram`, MiB):
    what the RAM has left after the system's share (SYSTEM_GIB), the server's own
    (SERVER_GIB) and the weights that don't fit on the card and run from RAM. The cache is what a topic, a person or
    a `for_each`'s parent comes back to instead of reading its prompt again, so it's as large as the machine allows,
    up to 16 GB; never under 2 GB, because an entry is 1.5-6 GB (its slot's state and context checkpoints) and one
    that doesn't fit the limit is skipped (seen: a 1 GB cache kept nothing). It's anonymous memory in the model
    server's cgroup, with the weights' page cache: together under MemoryMax (the RAM less 1 GB). `vram` in MiB,
    `ram` in GiB; None when the RAM isn't known (the server's own default then)."""
    if ram <= 0:
        return None
    card = max(vram / 1024 - CARD_KEPT_GIB, 0) if device != "cpu" else 0
    in_ram = max(size / 1024**3 - card, 0)
    left = int((ram - SYSTEM_GIB - SERVER_GIB - in_ram) * 1024)
    return min(max(left, CACHE_RAM_MIB[0]), CACHE_RAM_MIB[1])


CACHE_FILE = "cache-ram"


def cache_max(vram: int, ram: int, device: str) -> int | None:
    return cache_ram(0, vram, ram, device)


def household_cache(data_dir: Path, most: int | None) -> int | None:
    try:
        text = (data_dir / CACHE_FILE).read_text().strip()
    except OSError:
        return None
    return min(int(text), most) if most is not None and re.fullmatch(r"[0-9]{1,6}", text) else None


SLOT_TOKENS = 65536
MAX_SLOTS = 10
SLOTS = tuple(str(n) for n in range(1, MAX_SLOTS + 1))
OPTIONS = {"slots": {s: "" if s == "1" else f"-{s}-slots" for s in SLOTS}}
DEFAULTS = {"slots": "8"}


def preset_settings(model: str, chosen: dict[str, str]) -> list[str]:
    slots = int(chosen["slots"])
    return [f"c = {SLOT_TOKENS * slots}", f"parallel = {slots}"]


def variants() -> list[dict[str, str]]:
    return [dict(zip(OPTIONS, values, strict=True)) for values in itertools.product(*OPTIONS.values())]


def preset_id(model: str, chosen: dict[str, str]) -> str:
    return model + "".join(OPTIONS[key][chosen.get(key, DEFAULTS[key])] for key in OPTIONS)


STAMPS = "model-stamps.json"


def _identity(path: Path) -> dict:
    st = path.stat()
    return {"inode": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


def _stamps(data_dir: Path) -> dict:
    try:
        found = json.loads((data_dir / STAMPS).read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def stamped(path: Path, data_dir: Path) -> bool:
    """The file was checked against FILE_SHA256 and hasn't changed since: its stamp, kept in sha's own data folder
    (the models folder may be another login's), has its hash, inode, size and change times."""
    want = FILE_SHA256.get(path.name)
    try:
        return want is not None and _stamps(data_dir).get(path.name) == {**_identity(path), "sha256": want}
    except OSError:
        return False


def _save_stamps(data_dir: Path, stamps: dict) -> None:
    tmp = data_dir / (STAMPS + ".tmp")
    tmp.write_text(json.dumps(stamps, indent=1) + "\n")
    tmp.replace(data_dir / STAMPS)


def write_stamp(path: Path, data_dir: Path) -> None:
    _save_stamps(data_dir, _stamps(data_dir) | {path.name: {**_identity(path), "sha256": FILE_SHA256[path.name]}})


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 24):
            h.update(chunk)
    return h.hexdigest()


def file_ok(path: Path, data_dir: Path) -> bool:
    """The file is the one this release names (FILE_SHA256). Hashing a few GB takes a while, so a stamp remembers a
    file already checked."""
    if not path.exists():
        return False
    if stamped(path, data_dir):
        return True
    if sha256_of(path) != FILE_SHA256[path.name]:
        return False
    with contextlib.suppress(OSError):
        write_stamp(path, data_dir)
    return True


def files_ready(models_dir: Path, model: str, data_dir: Path) -> bool:
    """Every file of the model is here and checked (by its stamp only: never hashes, so it's quick)."""
    return all(stamped(models_dir / f, data_dir) for f in MODEL_FILES[model])


def model_of(preset: str) -> str | None:
    """The model of the list (MODELS) that a preset runs; None for a preset no release names."""
    return next((m for m in MODELS for v in variants() if preset_id(m, v) == preset), None)


LISTED_FOR = 5  # seconds a /models answer is reused: progress goes out every second, the listing with it
LOAD_TIMEOUT = 240  # seconds a model may take to load, by the model server's own status, before it counts as failed
LOAD_POLL = 2
RESTART_TIMEOUT = 60
UNLOAD_TIMEOUT = 60  # seconds the other server may take to stop its model before a load goes on anyway
HELD = ("loaded", "loading", "sleeping")  # states in which a preset's process holds memory
BUSY_POLL = 5  # seconds between looks at the model's requests while a change of slots or cache waits for none
MODEL_LOGS = Path("/model-logs")
OFFLOADED = re.compile(r"offloaded (\d+)/(\d+) layers to GPU")
FIT_LINE = re.compile(r"common_params_fit_impl: +- (\S+) \(.*?\): +(\d+) layers(?: \((\d+) overflowing\))?")
LAZY = re.compile(r"tensor \S+ \(size = (\d+) MiB\) lazy read enabled")
BUFFER = re.compile(
    r"(load_tensors|llama_kv_cache|llama_memory_recurrent|sched_reserve): +(\S+) \w+ buffer size = +([\d.]+) MiB"
)
BUFFERS = {"load_tensors": "weights_mem", "sched_reserve": "compute_mem"}
ON_CARD = re.compile(r"[A-Za-z]+\d+")


def _model_name(listed: dict) -> str:
    """A preset's model file, without its extension, from the model server's listing."""
    status = listed.get("status")
    args = status.get("args", []) if isinstance(status, dict) else []
    path = next((b for a, b in itertools.pairwise(args) if a == "--model"), None)
    return Path(str(path)).stem if path else listed["id"]


def _arg(args: list, name: str) -> str | None:
    return next((str(b) for a, b in itertools.pairwise(args) if a == name), None)


def _state(listed: dict) -> str | None:
    status = listed.get("status")
    return status.get("value") if isinstance(status, dict) else None


def load_info(listed: dict, device: str) -> dict:
    status = listed.get("status") if isinstance(listed.get("status"), dict) else {}
    args = status.get("args") if isinstance(status.get("args"), list) else []
    out: dict = {"id": str(listed.get("id", ""))[:80], "state": str(status.get("value", ""))[:20], "device": device}
    slots = _arg(args, "--parallel")
    if slots is not None and slots.isdigit():
        out["slots"] = int(slots)
    return out


def from_log(log: str, model: str) -> dict:
    _, loaded, load = log.rpartition(f"tensors from {model} (")
    if not loaded:
        return {}
    out: dict = {}
    offloaded = list(OFFLOADED.finditer(load))
    over = {device: int(m or 0) for device, _, m in FIT_LINE.findall(log)}
    if offloaded:
        card, total = int(offloaded[-1][1]), int(offloaded[-1][2])
        out["layers"] = {"ram": total - card + sum(over.values()), "total": total}
    lazy = sum(int(mib) for mib in LAZY.findall(load))
    if lazy:
        out["ngram"] = lazy
    sizes: dict[str, dict[str, float]] = {}
    for stage, buffer, mib in BUFFER.findall(load):
        part = sizes.setdefault(BUFFERS.get(stage, "context_mem"), {"card": 0, "ram": 0})
        part["card" if ON_CARD.fullmatch(buffer) else "ram"] += float(mib)
    if "weights_mem" in sizes:
        sizes["weights_mem"]["ram"] -= lazy
    out |= {key: {place: round(mib) for place, mib in part.items()} for key, part in sizes.items()}
    return out


def read_log(url: str, listed: dict) -> dict:
    args = listed["status"].get("args") or []
    log_file, model = _arg(args, "--log-file"), _arg(args, "--model")
    if not log_file or not model:
        return {}
    try:
        log = (MODEL_LOGS / str(urlsplit(url).hostname) / Path(log_file).name).read_text(errors="replace")
    except OSError:
        return {}
    return from_log(log, model)


def saved_choice(vault: Vault, data_dir: Path) -> dict:
    """The household's saved settings of the local model (model.json): {"slots"}; {} when there is none."""
    path = data_dir / FILE
    saved = vault.read_json(path, None) if path.exists() else None
    return saved if isinstance(saved, dict) else {}


def unused(models_dir: Path, keep: set[str], data_dir: Path) -> list[Path]:
    """sha's files in the models folder that nothing uses: each file that sha checked (it has a stamp) and an old
    stamp file beside it, and each partial download. Never a file of `keep`, a folder or a link."""
    files = {f.name: f for f in sorted(models_dir.iterdir()) if f.is_file() and not f.is_symlink()}
    checked = set(_stamps(data_dir)) | {name.removesuffix(".sha256") for name in files if name.endswith(".sha256")}

    def gone(name: str) -> bool:
        return (name in checked and name not in keep) or name.endswith((".gguf.sha256", ".gguf.part"))

    return [f for name, f in files.items() if gone(name)]


def sweep(models_dir: Path, keep: set[str], data_dir: Path) -> int:
    """Delete the unused files, each one logged with its size, and the stamps of files gone; the bytes freed. One
    that doesn't delete is logged and stays for the next start."""
    freed = 0
    for f in unused(models_dir, keep, data_dir):
        try:
            size = f.stat().st_size
            f.unlink()
        except OSError as e:
            log.warning("unused model file %s wasn't deleted (%s); tried again at the next start", f.name, e)
            continue
        freed += size
        log.info("deleted unused model file %s (%d bytes)", f.name, size)
    stamps = _stamps(data_dir)
    if (kept := {name: v for name, v in stamps.items() if (models_dir / name).exists()}) != stamps:
        _save_stamps(data_dir, kept)
    return freed


class ModelChoice:
    def __init__(
        self,
        vault: Vault,
        data_dir: Path,
        llm,
        default: str,
        models_dir: Path | None = None,
        machine: tuple[int, int] | None = None,
        device: str = "gpu",
        reader: str = "",
    ) -> None:
        self.vault = vault
        self.reader = reader
        self.path = data_dir / FILE
        self.llm = llm
        self.models_dir = models_dir  # None: files aren't checked (no models folder here)
        self.machine = machine  # (VRAM MiB, RAM GiB), stamped in the unit by `sha install`; None: unknown
        self.device = device
        self.busy: Callable[[], bool] = lambda: False
        self.needed: Callable[[], bool] = lambda: True
        self.backends = None
        self.short_days: Callable[[], int] = lambda: 0
        self.want: dict[str, str] = {}
        self.cache_want: int | None = None
        self.data_dir = data_dir
        self._changing: asyncio.Task | None = None
        self._caching: asyncio.Task | None = None
        self.downloads = None  # downloads.Downloads, set by the service
        self._listed: tuple[float, set[str]] = (0.0, set())
        self.listed_by: dict[str, list[dict]] = {}  # each model server's listing (`/models`), by its address
        self.notice: dict | None = None  # the model that did not load at start: {"model"}
        # Hot-staging only: presets the model server lists that no release names (`models.local.ini`), {id: name}.
        self.local: dict[str, str] = {}
        saved = saved_choice(vault, data_dir)
        self.llm.model = default
        self.options = {
            key: str(saved.get(key)) if str(saved.get(key)) in values else DEFAULTS[key]
            for key, values in OPTIONS.items()
        }
        self.llm.preset = preset_id(self.llm.model, self.options)
        self.llm.seats.size = self.slots
        self.llm.ready = self.ready

    def slots(self) -> int:
        return int(self.options["slots"]) if self.llm.preset == preset_id(self.llm.model, self.options) else 1

    @property
    def current(self) -> str:
        return self.llm.model

    async def _list(self, url: str) -> list[dict] | None:
        """One model server's listing (`/models`); None when it doesn't answer."""
        try:
            r = await self.llm.client.get(f"{url}/models", timeout=10)
            return [m for m in r.json().get("data", []) if isinstance(m, dict) and "id" in m]
        except (httpx.HTTPError, ValueError, AttributeError):
            return None

    async def available(self, fresh: bool = True) -> set[str]:
        """The models the model servers list (each lists its presets of models.ini). Each preset's server is kept
        (`llm.where`): its requests go there. A server that doesn't answer lists nothing."""
        at, listed = self._listed
        if not fresh and time.monotonic() - at < LISTED_FOR:
            return listed
        where: dict[str, str] = {}
        data: list[dict] = []
        for url in self.llm.urls:
            got = await self._list(url) or []
            self.listed_by[url] = got
            for m in got:
                if m["id"] not in where:
                    where[m["id"]] = url
                    data.append(m)
        listed = set(where)
        self.llm.where = where
        if RELEASE_NUMBER is None and data:
            self.local = {
                m["id"]: _model_name(m)
                for m in data
                if m["id"] not in MODELS
                and not any(m["id"] == preset_id(k, v) != k for k in listed for v in variants())
            }
        self._listed = (time.monotonic(), listed)
        return listed

    def sweep(self) -> int:
        """On a release install whose reader model loaded: delete the model files that the release no longer uses. A
        hot-staging computer deletes nothing: its models folder is the developer's."""
        if RELEASE_NUMBER is None or self.models_dir is None or self.notice or self.llm.model != READER:
            return 0
        return sweep(self.models_dir, {MODELS[READER].file}, self.data_dir)

    def fit(self, model: str) -> str:
        if self.machine is None or model in self.local:
            return "fits"
        return fit(model, *self.machine, self.device)

    def files_here(self, model: str) -> bool:
        if model in self.local:
            return True  # the model server lists it; a load that fails falls back
        return self.models_dir is None or files_ready(self.models_dir, model, self.data_dir)

    def ready(self, preset: str) -> bool:
        """A preset of a listed model runs only once its files are here and checked."""
        model = model_of(preset)
        return model is None or self.files_here(model)

    async def listing(self, fresh: bool = True) -> dict:
        listed = await self.available(fresh)
        reader = MODELS[READER]
        named = {READER: (reader.shown, reader.note, reader.size)} | {
            k: ({"name": name}, "Local preset (hot-staging); files not checked.", 0) for k, name in self.local.items()
        }
        choices = [
            {
                "id": k,
                **shown,
                "note": note,
                "ready": k in listed and self.files_here(k),
                "size": size,
                "fit": self.fit(k),
            }
            for k, (shown, note, size) in named.items()
        ]
        out = {"t": "model", "current": self.current, "choices": choices}
        for key, values in OPTIONS.items():
            if preset_id(self.current, {key: list(values)[1]}) not in listed:
                continue
            out[key] = {"value": self.options[key]}
            if key in self.want:
                out[key]["want"] = self.want[key]
        if "slots" in out:
            out["slots"]["max"] = MAX_SLOTS
        if (live := self.live_cache()) is not None and (most := self.cache_max()) is not None:
            out["cache"] = {"value": live, "max": most}
            if self.cache_want is not None:
                out["cache"]["want"] = self.cache_want
            if short := self.short_days():
                out["cache"]["short_days"] = short
        if self.backends is not None:
            out["remote"] = self.backends.listing()
        if self.downloads is not None and (state := self.downloads.status()):
            out["download"] = state
        if self.notice:
            out["load"] = {**self.notice, "state": "failed"}
        return out

    def changing(self) -> bool:
        return any(task is not None for task in (self._changing, self._caching))

    def _use(self, model: str, preset: str) -> None:
        self.llm.model, self.llm.preset = model, preset
        self._save()
        log.info("model set to %s (%s)", model, preset)

    def _save(self) -> None:
        self.vault.write_json(self.path, self.options)

    def choose(self, key: str, value: str) -> bool:
        if value not in OPTIONS.get(key, {}):
            return False
        self.want.pop(key, None)
        if value != self.options[key]:
            self.want[key] = value
        return True

    async def change_options(self) -> list[str]:
        if self._changing is not None:
            return []
        self._changing = asyncio.current_task()
        changed: list[str] = []
        try:
            while self.want:
                if self.busy():
                    await asyncio.sleep(BUSY_POLL)
                    continue
                async with self.llm.seats.exclusive():
                    if self.busy():
                        continue
                    want, before = {**self.options, **self.want}, self.llm.served
                    preset = preset_id(self.llm.model, want)
                    failed = "failed" if preset not in await self.available() else await self.load(preset)
                    if failed:
                        await self._back(preset, before)
                        log.warning("%s didn't load (%s); back on %s", preset, failed, before)
                        self.want = {}
                        return changed
                    changed += [key for key in want if want[key] != self.options[key]]
                    self.options = want
                    self._use(self.llm.model, preset)
                    self.want = {key: value for key, value in self.want.items() if value != want[key]}
            return changed
        finally:
            self._changing = None

    def cache_max(self) -> int | None:
        return cache_max(*self.machine, self.device) if self.machine else None

    def live_cache(self) -> int | None:
        listed = self.listed_by.get(self.llm.where.get(self.llm.served, ""), [])
        m = next((m for m in listed if m["id"] == self.llm.served and _state(m) in HELD), None)
        value = _arg(m["status"].get("args") or [], "--cache-ram") if m else None
        return int(value) if value and value.isdigit() else None

    def choose_cache(self, mib: object) -> bool:
        most = self.cache_max()
        if type(mib) is not int or most is None or not 0 <= mib <= most:
            return False
        self.cache_want = None if mib == self.live_cache() else mib
        return True

    async def change_cache(self) -> int | None:
        if self._caching is not None:
            return None
        self._caching = asyncio.current_task()
        applied = None
        try:
            while self.cache_want is not None:
                if self.busy():
                    await asyncio.sleep(BUSY_POLL)
                    continue
                async with self.llm.seats.exclusive():
                    if self.busy():
                        continue
                    mib = self.cache_want
                    (self.data_dir / CACHE_FILE).write_text(f"{mib}\n")
                    ok = await self._reload_with_cache(mib)
                    if self.cache_want == mib:
                        self.cache_want = None
                    if ok:
                        applied = mib
                    else:
                        log.warning("the model server didn't come back with a prompt cache of %d MiB", mib)
            return applied
        finally:
            self._caching = None

    async def _reload_with_cache(self, mib: int) -> bool:
        preset = self.llm.served
        deadline = time.monotonic() + RESTART_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(LOAD_POLL)
            await self.available()
            if (live := self.live_cache()) == mib:
                return await self.load(preset) is None
            if live is None and preset in self.llm.where and await self.load(preset) is not None:
                return False
        return False

    async def server(self, preset: str) -> str | None:
        """The address of the model server that lists the preset; None when none does."""
        if preset not in self.llm.where:
            await self.available()
        return self.llm.where.get(preset)

    async def status(self, model: str) -> dict | None:
        """Its model server's status of one preset: `value` (loading, loaded, unloaded), `failed`, `exit_code`."""
        url = await self.server(model)
        if url is None:
            return None
        r = await self.llm.client.get(f"{url}/models", timeout=10)
        for m in r.json().get("data", []):
            if isinstance(m, dict) and m.get("id") == model:
                st = m.get("status")
                return st if isinstance(st, dict) else None
        return None

    async def load_info(self) -> dict | None:
        """The preset a model server has loaded, else the household's (`load_info`); None when none answers."""
        found = household = None
        alone_at = None
        answered = False
        for url in self.llm.urls:
            data = await self._list(url)
            if data is None:
                continue
            answered = True
            held = [m for m in data if _state(m) in HELD]
            if found is None and held:
                found, alone_at = held[0], url if len(held) == 1 else None
            household = household or next((m for m in data if m["id"] == self.llm.served), None)
        if not answered:
            return None
        found = found or household
        if not found:
            return None
        out = load_info(found, self.device)
        if model := model_of(out["id"]):
            out |= MODELS[model].shown
        if alone_at and _state(found) in ("loaded", "sleeping"):
            out |= read_log(alone_at, found)
        return out

    async def _clear(self, keep: str | None) -> None:
        """Unload the model of every model server but `keep` (an address), and wait until they stopped, at most
        UNLOAD_TIMEOUT: the two servers together hold one model. A server that doesn't answer holds nothing."""
        others = [url for url in self.llm.urls if url != keep]
        deadline = time.monotonic() + UNLOAD_TIMEOUT
        asked: set[tuple[str, str]] = set()
        while others and time.monotonic() < deadline:
            held = [(url, m["id"]) for url in others for m in await self._list(url) or [] if _state(m) in HELD]
            if not held:
                return
            for url, name in held:
                if (url, name) not in asked:
                    asked.add((url, name))
                    log.info("unloading %s from the other model server", name)
                    with contextlib.suppress(httpx.HTTPError):
                        await self.llm.client.post(
                            f"{url.removesuffix('/v1')}/models/unload", json={"model": name}, timeout=30
                        )
            await asyncio.sleep(LOAD_POLL)
        if others:
            log.warning("the other model server didn't unload its model in %d s", UNLOAD_TIMEOUT)

    async def load(self, model: str) -> str | None:
        """Ask the preset's model server to load it and wait for it, by its status (not a chat request), once the
        other server unloaded its model: None once loaded, `failed` when its process ended or no server lists it,
        `timeout` after LOAD_TIMEOUT."""
        if not self.ready(model):
            log.warning("%s isn't loaded: its model files aren't here or don't match this release", model)
            return "failed"
        url = await self.server(model)
        if url is None:
            return "failed"
        await self._clear(url)
        base = url.removesuffix("/v1")
        deadline = time.monotonic() + LOAD_TIMEOUT
        asked = False
        while time.monotonic() < deadline:
            try:
                if not asked:
                    r = await self.llm.client.post(f"{base}/models/load", json={"model": model}, timeout=30)
                    if r.status_code == 404:
                        return "failed"
                    asked = r.status_code < 300 or "already running" in r.text
                if asked:
                    st = await self.status(model)
                    if st is None:
                        return "failed"
                    if st.get("value") in ("loaded", "sleeping"):
                        return None
                    if st.get("failed") or st.get("value") == "unloaded":
                        return "failed"
            except (httpx.HTTPError, ValueError, AttributeError):
                pass  # the server may be restarting: ask again until the deadline
            await asyncio.sleep(LOAD_POLL)
        return "timeout"

    async def _back(self, model: str, previous: str) -> None:
        """Stop the model tried (a load still going is killed) and load the one before again, on its own server
        once the other one stopped."""
        tried, before = await self.server(model), await self.server(previous)
        if tried is not None:
            with contextlib.suppress(httpx.HTTPError):
                await self.llm.client.post(
                    f"{tried.removesuffix('/v1')}/models/unload", json={"model": model}, timeout=30
                )
        if before is None or not self.ready(previous):
            return
        await self._clear(before)
        with contextlib.suppress(httpx.HTTPError):
            await self.llm.client.post(
                f"{before.removesuffix('/v1')}/models/load", json={"model": previous}, timeout=30
            )

    async def follow(self) -> None:
        if self.needed():
            await self.start()
            return
        async with self.llm.seats.exclusive():
            await self._clear(None)

    async def _servers_up(self) -> None:
        deadline = time.monotonic() + RESTART_TIMEOUT
        while time.monotonic() < deadline:
            listed = await self.available()
            if self.llm.preset in listed or all(self.listed_by.get(url) for url in self.llm.urls):
                return
            await asyncio.sleep(LOAD_POLL)
        log.warning("the model servers listed nothing in %d s", RESTART_TIMEOUT)

    async def start(self) -> None:
        """At start, the release's reader model is loaded with the household's slots once the model servers list
        their presets: a model server loads nothing on its own. On a hot-staging computer the local preset that
        `[models] reader` names is loaded in its place. A model that doesn't load is told, and no other is loaded."""
        await self._servers_up()
        if self.reader in self.local:
            self.llm.model = self.reader
        chosen = self.llm.model
        self.llm.preset = preset = preset_id(chosen, self.options)
        async with self.llm.seats.exclusive():
            failed = await self.load(preset)
        if failed:
            self.notice = {"model": chosen}
            log.warning("model %s didn't load (%s); the household picks another", preset, failed)
        else:
            self.notice = None
