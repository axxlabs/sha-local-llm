# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Which model sha uses: the reader's model that the release names (`READER`), with the household's requests at once.

The model server, sha-llm (llama.cpp), runs in router mode with the presets of `models.ini` and one model loaded at a
time (`--models-max 1`). Only the requests at once are saved, encrypted in the data folder: no saved value names a
model. A model is ready when the model server lists it and its file is here and checked. The model list (`MODELS`)
has each model's name, version, file, address, size, hash, what it needs of the machine and what it holds of the
card, from which the most requests at once come (`max_slots`): `sha models download`
and the app's downloads (`downloads.py`) share it. After the reader's model answered, a release install deletes the
model files that the release no longer uses (`sweep`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import RELEASE_NUMBER
from .vault import Vault

log = logging.getLogger("sha.models")

FILE = "model.json"

APP_FILES = "https://app.sha.axxlabs.ai/files/8988f4d0de183a654f894c768ca8e390db175820"


@dataclass(frozen=True)
class Model:
    name: str
    version: int
    file: str
    url: str
    size: int  # bytes
    sha256: str
    vram: int  # GB of the card of the supported computer
    ram: int  # GB of RAM
    card: int  # MiB of the card that it holds besides its slots, measured
    card_slot: int  # MiB of the card that each slot holds, measured

    @property
    def label(self) -> str:
        return f"{self.name} v{self.version}"

    @property
    def shown(self) -> dict:
        return {"name": self.name, "version": self.version}

    @property
    def note(self) -> str:
        return f"The local model of the reader. {self.vram} GB of VRAM."

    @property
    def disk(self) -> int:
        return -(-self.size // 10**9)


QUANTISATION = "Q4_K_M"


def fine_tuned(base: str, version: int, size: int, sha256: str, *needs: int) -> tuple[str, Model]:
    """A reader model of ours, by the size of its base model (`2B`) and the version of its fine-tuning: its preset,
    its name, its file and its address all come from the two."""
    file = f"sha-reader-{base}-v{version}-{QUANTISATION}.gguf"
    model = Model(f"sha reader {base}", version, file, f"{APP_FILES}/{file}", size, sha256, *needs)
    return f"sha-reader-{base.lower()}", model


# The model list: each preset of deploy/models.ini with its one file at a fixed address, never a moving branch,
# checked against its hash after download. The release that names them is signed, so the files are as good as signed.
MODELS: dict[str, Model] = dict(
    [
        fine_tuned(
            "2B", 2, 1_312_164_928, "ecbda7c5ba1afdcaf08d8806c2a217a3e89c8a598a69f0d8f0fb8b03f344a6b2", 8, 16, 1600, 556
        ),
    ]
)
# The reader's model of this release: the one line that a release changes to change the model.
READER = "sha-reader-2b"


@dataclass(frozen=True)
class File:
    name: str
    url: str
    size: int  # bytes
    sha256: str
    licence: str


@dataclass(frozen=True)
class Extra:
    """A model beside the reader's, which the household switches on: its files, what it holds of the card, and the
    health address of each server that runs it, by its unit."""

    name: str
    files: tuple[File, ...]
    card: int  # MiB of the card that it holds, measured
    servers: tuple[tuple[str, str], ...]

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)


WHISPER_FILES = "https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1"
PIPER_VOICES = "https://huggingface.co/rhasspy/piper-voices/resolve/8d2c956a41f53fda9e69322732b123196795ab29"
WHISPER_VAD = "https://huggingface.co/ggml-org/whisper-vad/resolve/9ffd54a1e1ee413ddf265af9913beaf518d1639b"
SPEECH_TO_TEXT = "ggml-large-v3-turbo.bin"
SPEECH_DETECTION = "ggml-silero-v6.2.0.bin"
SPEECH_TO_TEXT_URL = os.environ.get("SHA_STT_URL", "http://sha-stt:8082")
TEXT_TO_SPEECH_URL = os.environ.get("SHA_TTS_URL", "http://sha-tts:8083")
VOICES = {"en": "en_GB-alba-medium", "pt": "pt_BR-faber-medium"}
HEARD_LANGUAGES = ("en", "zh", "es", "fr", "ar", "pt", "ru", "id", "de", "ja")

EXTRAS: dict[str, Extra] = {
    "audio": Extra(
        "Audio Model",
        (
            File(
                SPEECH_TO_TEXT,
                f"{WHISPER_FILES}/{SPEECH_TO_TEXT}",
                1_624_555_275,
                "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69",
                "MIT",
            ),
            File(
                SPEECH_DETECTION,
                f"{WHISPER_VAD}/{SPEECH_DETECTION}",
                885_098,
                "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987",
                "MIT",
            ),
            File(
                "en_GB-alba-medium.onnx",
                f"{PIPER_VOICES}/en/en_GB/alba/medium/en_GB-alba-medium.onnx",
                63_221_984,
                "1f9da809b6da1ef4190bb5dd6cce4f4af803274539e9cf9e0693085150bac3d7",
                "CC-BY-4.0",
            ),
            File(
                "en_GB-alba-medium.onnx.json",
                f"{PIPER_VOICES}/en/en_GB/alba/medium/en_GB-alba-medium.onnx.json",
                6_295,
                "ed4b1f015a8aae5eb26d4bdeed7b712c660f5698a0dd954aa6df9c8be60b900b",
                "CC-BY-4.0",
            ),
            File(
                "pt_BR-faber-medium.onnx",
                f"{PIPER_VOICES}/pt/pt_BR/faber/medium/pt_BR-faber-medium.onnx",
                63_221_984,
                "75e913eb463db0b6ac7ddf68d3e4c9ac19ace36dc3b710a81039b448352b8ffc",
                "CC0-1.0",
            ),
            File(
                "pt_BR-faber-medium.onnx.json",
                f"{PIPER_VOICES}/pt/pt_BR/faber/medium/pt_BR-faber-medium.onnx.json",
                6_257,
                "6b6801319e5a70aa4d75c63343515f55d1cd671ecd1ac511586bc16216812261",
                "CC0-1.0",
            ),
        ),
        2150,
        (("sha-stt", f"{SPEECH_TO_TEXT_URL}/health"), ("sha-tts", f"{TEXT_TO_SPEECH_URL}/health")),
    ),
}
FILES = [
    *(File(m.file, m.url, m.size, m.sha256, "") for m in MODELS.values()),
    *(f for e in EXTRAS.values() for f in e.files),
]
FILE_SHA256 = {f.name: f.sha256 for f in FILES}
FILE_SIZE = {f.name: f.size for f in FILES}
MODEL_FILES = {preset: {m.file: m.url} for preset, m in MODELS.items()} | {
    key: {f.name: f.url for f in extra.files} for key, extra in EXTRAS.items()
}
EXTRAS_FILE = "extra-models"


def extras_on(data_dir: Path) -> set[str]:
    """The extra models that the household switched on: the lines of EXTRAS_FILE, a plain file, because the units
    of their servers read it on the host."""
    try:
        lines = (data_dir / EXTRAS_FILE).read_text().split()
    except OSError:
        return set()
    return {line for line in lines if line in EXTRAS}


def write_extras(data_dir: Path, on: set[str]) -> None:
    tmp = data_dir / (EXTRAS_FILE + ".tmp")
    tmp.write_text("".join(f"{key}\n" for key in sorted(on)))
    tmp.replace(data_dir / EXTRAS_FILE)


def used_files(data_dir: Path) -> set[str]:
    """The files that this computer uses: the reader's, and those of each extra model that is on."""
    return {MODELS[READER].file, *(f.name for key in extras_on(data_dir) for f in EXTRAS[key].files)}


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
DEFAULT_SLOTS = 8
CARD_SPARE = 1024  # MiB of the card left to the desktop and to other programs
SLOT_COPY = re.compile(r"-[1-9][0-9]*-slots$")


def max_slots(vram: int, device: str, extras: Iterable[str] = ()) -> int:
    """The most requests at once on this machine: the slots of the reader's model that the whole card holds
    (`card` and `card_slot` of the model list) with CARD_SPARE and the share of each of `extras` left, at least 1.
    The card's size, not what is free of it now: the number then stays the same from day to day, and the model
    server's own share is not counted against it; when other programs hold the card, `fit` moves layers to RAM.
    Without a card the model is in RAM, where nothing was measured: DEFAULT_SLOTS. `vram` in MiB."""
    if device == "cpu" or vram <= 0:
        return DEFAULT_SLOTS
    reader = MODELS[READER]
    held = sum(EXTRAS[key].card for key in extras)
    return max((vram - CARD_SPARE - reader.card - held) // reader.card_slot, 1)


def saved_slots(saved: object, most: int) -> int:
    """The slots that run for the saved number: the number itself up to `most`; DEFAULT_SLOTS for no number."""
    text = str(saved)
    return min(int(text) if re.fullmatch(r"[1-9][0-9]{0,7}", text) else DEFAULT_SLOTS, most)


def preset_settings(slots: int) -> list[str]:
    return [f"c = {SLOT_TOKENS * slots}", f"parallel = {slots}"]


def preset_id(model: str, slots: int) -> str:
    return model if slots == 1 else f"{model}-{slots}-slots"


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
    model = SLOT_COPY.sub("", preset)
    return model if model in MODELS else None


LISTED_FOR = 5  # seconds a /models answer is reused: progress goes out every second, the listing with it
LOAD_TIMEOUT = 240  # seconds a model may take to load, by the model server's own status, before it counts as failed
LOAD_POLL = 2
RESTART_TIMEOUT = 60
UNLOAD_TIMEOUT = 60  # seconds the model server may take to stop a model that nothing needs
HELD = ("loaded", "loading", "sleeping")  # states in which a preset's process holds memory
BUSY_POLL = 5  # seconds between looks at the model's requests while a change of slots or cache waits for none
EXTRA_START = 1800  # seconds the servers of an extra model may take to answer: the first start fetches their images
EXTRA_STOP = 60
EXTRA_POLL = 2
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


def read_log(listed: dict) -> dict:
    args = listed["status"].get("args") or []
    log_file, model = _arg(args, "--log-file"), _arg(args, "--model")
    if not log_file or not model:
        return {}
    try:
        log = (MODEL_LOGS / Path(log_file).name).read_text(errors="replace")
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


async def _nothing() -> bool:
    return True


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
        self.presets: list[dict] = []  # the model server's listing (`/models`), as last read
        self.notice: dict | None = None  # the model that did not load at start: {"model"}
        # Hot-staging only: presets the model server lists that no release names (`models.local.ini`), {id: name}.
        self.local: dict[str, str] = {}
        self.max_slots = max_slots(machine[0] if machine else 0, device)
        self.extras = extras_on(data_dir)
        self.held = set(self.extras)  # the extra models whose share of the card is taken
        self.extra_want: dict[str, bool] = {}
        self.extra_failed: dict[str, str] = {}
        self.extra_warm: dict[
            str, Callable[[], Awaitable[bool]]
        ] = {}  # by extra model: its first call, set by the service
        self.warmed: set[str] = set()
        self._extras: asyncio.Task | None = None
        self.llm.model = default
        self.options = {"slots": str(saved_slots(saved_choice(vault, data_dir).get("slots"), self.max_slots))}
        self.llm.preset = self.preset(self.options)
        self.llm.seats.size = self.slots
        self.llm.ready = self.ready

    @property
    def most(self) -> int:
        """The most requests at once now: what the card holds beside the extra models that are on."""
        return max_slots(self.machine[0] if self.machine else 0, self.device, self.held)

    def running(self, options: dict[str, str]) -> int:
        return min(int(options["slots"]), self.most)

    def preset(self, options: dict[str, str]) -> str:
        return preset_id(self.llm.model, self.running(options))

    def slots(self) -> int:
        return self.running(self.options) if self.llm.preset == self.preset(self.options) else 1

    @property
    def current(self) -> str:
        return self.llm.model

    async def _list(self) -> list[dict] | None:
        """The model server's listing (`/models`); None when it doesn't answer."""
        try:
            r = await self.llm.client.get(f"{self.llm.url}/models", timeout=10)
            return [m for m in r.json().get("data", []) if isinstance(m, dict) and "id" in m]
        except (httpx.HTTPError, ValueError, AttributeError):
            return None

    async def available(self, fresh: bool = True) -> set[str]:
        """The presets the model server lists (those of models.ini). A server that doesn't answer lists nothing."""
        at, listed = self._listed
        if not fresh and time.monotonic() - at < LISTED_FOR:
            return listed
        self.presets = await self._list() or []
        listed = {m["id"] for m in self.presets}
        if RELEASE_NUMBER is None and listed:
            self.local = {
                m["id"]: _model_name(m)
                for m in self.presets
                if m["id"] not in MODELS and SLOT_COPY.sub("", m["id"]) not in listed - {m["id"]}
            }
        self._listed = (time.monotonic(), listed)
        return listed

    def sweep(self) -> int:
        """On a release install whose reader model loaded: delete the model files that the release no longer uses. A
        hot-staging computer deletes nothing: its models folder is the developer's."""
        if RELEASE_NUMBER is None or self.models_dir is None or self.notice or self.llm.model != READER:
            return 0
        wanted = {f.name for key, on in self.extra_want.items() if on for f in EXTRAS[key].files}
        return sweep(self.models_dir, used_files(self.data_dir) | wanted, self.data_dir)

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
        if preset_id(self.current, 2) in listed:
            out["slots"] = {"value": str(self.running(self.options)), "max": self.most}
            if "slots" in self.want:
                out["slots"]["want"] = self.want["slots"]
        if self.extras_possible():
            out["extra"] = [await self.extra_listing(key) for key in EXTRAS]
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
        return any(task is not None for task in (self._changing, self._caching, self._extras))

    def _use(self, model: str, preset: str) -> None:
        self.llm.model, self.llm.preset = model, preset
        self._save()
        log.info("model set to %s (%s)", model, preset)

    def _save(self) -> None:
        self.vault.write_json(self.path, self.options)

    def choose(self, key: str, value: str) -> bool:
        if key != "slots" or not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > self.most:
            return False
        self.want.pop(key, None)
        if int(value) != self.running(self.options):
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
                    preset = self.preset(want)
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

    def extras_possible(self) -> bool:
        return self.device != "cpu" and bool(self.machine and self.machine[0] > 0) and self.models_dir is not None

    async def _answers(self, key: str) -> list[bool]:
        async def one(url: str) -> bool:
            try:
                return (await self.llm.client.get(url, timeout=EXTRA_POLL)).status_code == 200
            except (httpx.HTTPError, AttributeError):
                return False

        return list(await asyncio.gather(*(one(url) for _, url in EXTRAS[key].servers)))

    async def _servers(self, key: str, up: bool, seconds: int) -> bool:
        """Wait until each server of the extra model answers (`up`), or until none does."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            answers = await self._answers(key)
            if all(answers) if up else not any(answers):
                return True
            if self.extra_want.get(key, up) != up:
                return False
            await asyncio.sleep(EXTRA_POLL)
        return False

    async def extra_ready(self, key: str) -> bool:
        return key in self.extras and key in self.warmed and all(await self._answers(key))

    async def _warm(self, key: str) -> bool:
        if key not in self.warmed and await self.extra_warm.get(key, _nothing)():
            self.warmed.add(key)
        return key in self.warmed

    async def warm_extras(self) -> None:
        """At start: each extra model that is on is ready once its servers answer and its first call is done."""
        for key in sorted(self.extras):
            while key in self.extras and not (all(await self._answers(key)) and await self._warm(key)):
                await asyncio.sleep(BUSY_POLL)

    async def extra_listing(self, key: str) -> dict:
        extra, want = EXTRAS[key], self.extra_want.get(key)
        fetching = self.downloads is not None and self.downloads.running() and self.downloads.state["model"] == key
        if want is True:
            state = "downloading" if fetching else "starting"
        elif want is False:
            state = "stopping"
        elif key in self.extra_failed:
            state = "failed"
        elif key in self.extras:
            state = "ready" if await self.extra_ready(key) else "starting"
        else:
            state = "off"
        out = {"id": key, "name": extra.name, "on": key in self.extras, "state": state, "size": extra.size}
        out["card"] = extra.card
        out["slots"] = max_slots(self.machine[0] if self.machine else 0, self.device, self.held | {key})
        if want is not None:
            out["want"] = want
        if state == "downloading":
            out |= {k: self.downloads.state[k] for k in ("done", "total") if k in self.downloads.state}
        if state == "failed":
            out["why"] = self.extra_failed[key]
        return out

    def choose_extra(self, key: object, on: object) -> bool:
        if key not in EXTRAS or not isinstance(on, bool) or not self.extras_possible():
            return False
        self.extra_failed.pop(key, None)
        self.extra_want.pop(key, None)
        if on != (key in self.extras):
            self.extra_want[key] = on
        return True

    async def _fetch(self, key: str) -> str | None:
        """The files of the extra model, downloaded when they are not here: why not, or None."""
        if files_ready(self.models_dir, key, self.data_dir):
            return None
        if self.downloads is None:
            return "download_failed"
        if code := await self.downloads.start(key):
            return code
        while self.downloads.running():
            if self.extra_want.get(key) is not True:
                await self.downloads.cancel()
                return None
            await asyncio.sleep(1)
        state = self.downloads.state or {}
        return state.get("code", "download_failed") if state.get("model") == key else None

    async def _fit_reader(self) -> bool:
        """The reader's preset for the requests at once that the card holds now; the one before when it fails."""
        preset, before = self.preset(self.options), self.llm.served
        if preset == before or not self.needed():
            self.llm.preset = preset
            return True
        failed = "failed" if preset not in await self.available() else await self.load(preset)
        if failed:
            await self._back(preset, before)
            log.warning("%s didn't load (%s); back on %s", preset, failed, before)
            return False
        self._use(self.llm.model, preset)
        return True

    async def _extra_on(self, key: str) -> str | None:
        self.held.add(key)
        if not await self._fit_reader():
            self.held.discard(key)
            return "reader"
        self.extras.add(key)
        write_extras(self.data_dir, self.extras)
        if await self._servers(key, True, EXTRA_START) and await self._warm(key):
            return None
        stopped = self.extra_want.get(key) is not True
        await self._extra_off(key)
        return None if stopped else "start"

    async def _extra_off(self, key: str) -> str | None:
        self.warmed.discard(key)
        self.extras.discard(key)
        write_extras(self.data_dir, self.extras)
        if not await self._servers(key, False, EXTRA_STOP):
            log.warning("the servers of %s still answer; its share of the card stays taken", key)
            return "stop"
        self.held.discard(key)
        await self._fit_reader()
        return None

    async def change_extras(self) -> list[tuple[str, bool]]:
        """Each switch of an extra model that waits, done when no task runs: its files first, then the reader on the
        requests at once that fit beside it, then the switch, which starts or stops its servers. What changed."""
        if self._extras is not None:
            return []
        self._extras = asyncio.current_task()
        changed: list[tuple[str, bool]] = []
        try:
            while self.extra_want:
                key, on = next(iter(self.extra_want.items()))
                failed = await self._fetch(key) if on else None
                if not failed and self.extra_want.get(key) != on:
                    continue
                if not failed and self.busy():
                    await asyncio.sleep(BUSY_POLL)
                    continue
                if not failed:
                    async with self.llm.seats.exclusive():
                        if self.busy():
                            continue
                        failed = await (self._extra_on(key) if on else self._extra_off(key))
                if self.extra_want.get(key) == on:
                    del self.extra_want[key]
                    if failed:
                        self.extra_failed[key] = failed
                        log.warning("extra model %s didn't switch %s (%s)", key, "on" if on else "off", failed)
                    else:
                        changed.append((key, on))
            return changed
        finally:
            self._extras = None

    def cache_max(self) -> int | None:
        return cache_max(*self.machine, self.device) if self.machine else None

    def live_cache(self) -> int | None:
        m = next((m for m in self.presets if m["id"] == self.llm.served and _state(m) in HELD), None)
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
            listed = await self.available()
            if (live := self.live_cache()) == mib:
                return await self.load(preset) is None
            if live is None and preset in listed and await self.load(preset) is not None:
                return False
        return False

    async def status(self, model: str) -> dict | None:
        """The model server's status of one preset: `value` (loading, loaded, unloaded), `failed`, `exit_code`; None
        when it doesn't list the preset."""
        r = await self.llm.client.get(f"{self.llm.url}/models", timeout=10)
        for m in r.json().get("data", []):
            if isinstance(m, dict) and m.get("id") == model:
                st = m.get("status")
                return st if isinstance(st, dict) else None
        return None

    async def load_info(self) -> dict | None:
        """The preset the model server has loaded, else the household's (`load_info`); None when it doesn't answer
        or lists neither."""
        data = await self._list()
        if data is None:
            return None
        held = [m for m in data if _state(m) in HELD]
        found = held[0] if held else next((m for m in data if m["id"] == self.llm.served), None)
        if not found:
            return None
        out = load_info(found, self.device)
        if model := model_of(out["id"]):
            out |= MODELS[model].shown
        if len(held) == 1 and _state(found) in ("loaded", "sleeping"):
            out |= read_log(found)
        return out

    async def _unload(self) -> None:
        """Unload each model the model server holds, and wait until it stopped, at most UNLOAD_TIMEOUT. A server that
        doesn't answer holds nothing."""
        base = self.llm.url.removesuffix("/v1")
        deadline = time.monotonic() + UNLOAD_TIMEOUT
        asked: set[str] = set()
        while time.monotonic() < deadline:
            held = [m["id"] for m in await self._list() or [] if _state(m) in HELD]
            if not held:
                return
            for name in held:
                if name not in asked:
                    asked.add(name)
                    log.info("unloading %s", name)
                    with contextlib.suppress(httpx.HTTPError):
                        await self.llm.client.post(f"{base}/models/unload", json={"model": name}, timeout=30)
            await asyncio.sleep(LOAD_POLL)
        log.warning("the model server didn't unload its model in %d s", UNLOAD_TIMEOUT)

    async def load(self, model: str) -> str | None:
        """Ask the model server to load the preset and wait for it, by its status (not a chat request): None once
        loaded, `failed` when its process ended or the server doesn't list it, `timeout` after LOAD_TIMEOUT."""
        if not self.ready(model):
            log.warning("%s isn't loaded: its model files aren't here or don't match this release", model)
            return "failed"
        if model not in await self.available():
            return "failed"
        base = self.llm.url.removesuffix("/v1")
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
        """Stop the model tried (a load still going is killed) and load the one before again."""
        base = self.llm.url.removesuffix("/v1")
        with contextlib.suppress(httpx.HTTPError):
            await self.llm.client.post(f"{base}/models/unload", json={"model": model}, timeout=30)
        if previous not in await self.available() or not self.ready(previous):
            return
        with contextlib.suppress(httpx.HTTPError):
            await self.llm.client.post(f"{base}/models/load", json={"model": previous}, timeout=30)

    async def follow(self) -> None:
        if self.needed():
            await self.start()
            return
        async with self.llm.seats.exclusive():
            await self._unload()

    async def _server_up(self) -> None:
        deadline = time.monotonic() + RESTART_TIMEOUT
        while time.monotonic() < deadline:
            if await self.available():
                return
            await asyncio.sleep(LOAD_POLL)
        log.warning("the model server listed nothing in %d s", RESTART_TIMEOUT)

    async def start(self) -> None:
        """At start, the release's reader model is loaded with the household's slots once the model server lists
        its presets: it loads nothing on its own. On a hot-staging computer the local preset that
        `[models] reader` names is loaded in its place. A model that doesn't load is told, and no other is loaded."""
        await self._server_up()
        if self.reader in self.local:
            self.llm.model = self.reader
        chosen = self.llm.model
        self.llm.preset = preset = self.preset(self.options)
        async with self.llm.seats.exclusive():
            failed = await self.load(preset)
        if failed:
            self.notice = {"model": chosen}
            log.warning("model %s didn't load (%s); the household picks another", preset, failed)
        else:
            self.notice = None
