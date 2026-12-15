# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Which model sha uses: one choice for the whole household, made in the app's Settings (SPEC §3.2).

Two model servers run in router mode, each with one model loaded at a time (`--models-max 1`): sha-llm (Prism ML's
llama.cpp) and sha-llm-upstream (upstream llama.cpp), each with its own presets of `models.ini`. A request goes to
the server that lists its preset; before a load, the other server's model is unloaded, so the two together hold one
model. The choice is kept encrypted in the data folder, and a model is
offered when the model server lists it and its files are here and checked. The files each model needs, their
hashes and sizes, and what each needs of the machine are here too: `sha models download` and the app's downloads
(`downloads.py`) share them.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import RELEASE_NUMBER
from .config import RENAMED
from .vault import Vault

log = logging.getLogger("sha.models")

FILE = "model.json"

# Model files at a fixed revision of their repository, never a moving branch, and checked against these hashes
# after download: the release that names them is signed, so the files are as good as signed too.
QWEN4 = "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/400b9113d44de8dfb8541a690aebbeaf8f597d3b"
QWEN4_PARTS = tuple(f"Qwen4-35B-A3B-UD-IQ2_XXS-{i:05d}-of-00002.gguf" for i in (1, 2))  # the model, its n-gram table
BONSAI25 = (
    "https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF/resolve/28a7093cc25bc151cc2b284c5570f12ce343fdcf"
)
BONSAI2 = "https://huggingface.co/prism-ml/Ternary-Bonsai-2-9B-gguf/resolve/82265ccc78ddaac4700286a35e9badcc32376dd9"
FILE_SHA256 = {
    "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf": "a3279790ac5ed52479275f9d7877f473f98261620541184d51a46d4414e2cc3b",
    "Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf": "419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4",
    "Qwen4-35B-A3B-mmproj-F16.gguf": "3805de49141d2695d7d399ec67766b9f9d9b5f7b00050c1f3e78b3793be77ac6",
    "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf": "929560ec9d37cf3cadd4b00cc87b51c570082a628dd830b4692dc0b2ed18dbbe",
    "Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf": "e287342d92332fa3577ed1d42e921dac9370c08da58ba9337fa450f6cc76cfd7",
    "Ternary-Bonsai-2-9B-PTQ1_0.gguf": "3561df7ac7d26a71ffa991ac2db740b10841c3a350aa2676ccd3ff5d428b4e8b",
    "Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf": "e0cb6f6988cea323ef798cd77d019bbb819af75582f034eaab0e7232314953db",
}
FILE_SIZE = {  # bytes, at the same revisions: progress, and the disk check before a download
    "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf": 11_876_524_128,
    "Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf": 11_520_258_240,
    "Qwen4-35B-A3B-mmproj-F16.gguf": 899_283_200,
    "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf": 5_993_834_848,
    "Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf": 931_145_856,
    "Ternary-Bonsai-2-9B-PTQ1_0.gguf": 1_997_486_976,
    "Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf": 624_229_664,
}
MODEL_FILES = {  # per model (the ids of MODELS): the model, then its vision projector (SPEC §3.2)
    "qwen4-35b": {  # a split file: llama.cpp reads the second part (the n-gram table) from beside the first
        **{name: f"{QWEN4}/UD-IQ2_XXS/{name}" for name in QWEN4_PARTS},
        "Qwen4-35B-A3B-mmproj-F16.gguf": f"{QWEN4}/mmproj-F16.gguf",
    },
    "bonsai-2.5-27b-ptq1": {  # ternary weights: a file type only Prism ML's llama.cpp reads (deploy/llm)
        "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf": f"{BONSAI25}/Ternary-Bonsai-2.5-27B-PTQ1_0.gguf",
        "Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf": f"{BONSAI25}/Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf",
    },
    "bonsai-2-9b-ptq1": {
        "Ternary-Bonsai-2-9B-PTQ1_0.gguf": f"{BONSAI2}/Ternary-Bonsai-2-9B-PTQ1_0.gguf",
        "Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf": f"{BONSAI2}/Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf",
    },
}


@dataclass(frozen=True)
class Needs:
    vram: int  # GB of graphics memory
    ram: int  # GB of RAM
    disk: int  # GB free for its files


# The least each model needs of the machine (SPEC §3.2, §3.9 `sha preflight`); `--fit` uses a bigger card. Worked
# out from the files' sizes: RAM holds the experts that don't fit on the card, the prompt cache and ~4 GB for the
# system, the browser and the agent.
MODEL_NEEDS = {
    # The n-gram table (11.5 GB) stays in RAM, read from the file on demand; the rest fits a 16 GB card.
    "qwen4-35b": Needs(16, 16, 26),
    # Fast all on the card: 9.95 GB once loaded, 12.3 GB at most while decoding (measured on a 16 GB card, 64k
    # context, 8-bit KV); `fit` leaves what a smaller card doesn't hold in RAM.
    "bonsai-2.5-27b-ptq1": Needs(12, 16, 8),
    "bonsai-2-9b-ptq1": Needs(8, 8, 3),
}
# What preflight and init pick: the first that fits. The others are offered in the app.
TIERS = ("bonsai-2.5-27b-ptq1",)


def fits(model: str, vram: int, ram: int) -> tuple[bool, bool]:
    """Whether the card and the RAM are big enough for the model. A card reports a little under its size, and RAM
    up to 2 GB under (firmware, an integrated GPU)."""
    need = MODEL_NEEDS[model]
    return vram >= (need.vram - 1) * 1024, ram >= need.ram - 2


SYSTEM_GIB = 4  # RAM the system, the browser and the agent keep (SPEC §3.2)
FIT_LABELS = ("fits", "slow", "wont_fit")  # the app says: -, "May be slow on this computer", "Probably won't fit"


def fit(model: str, vram: int, ram: int, device: str) -> str:
    """How the model suits this machine (SPEC §3.2), a label only: any model may be downloaded and tried, and one
    that doesn't load falls back. `wont_fit`: too little RAM, or its files outgrow card and RAM together; `slow`:
    a smaller card than it needs, or the CPU. `vram` in MiB, `ram` in GiB."""
    card_ok, ram_ok = fits(model, vram, ram)
    room = (vram / 1024 if device != "cpu" else 0) + ram - SYSTEM_GIB
    if not ram_ok or model_size(model) / 1024**3 > room:
        return "wont_fit"
    return "fits" if card_ok and device != "cpu" else "slow"


def model_size(model: str) -> int:
    return sum(FILE_SIZE[f] for f in MODEL_FILES[model])


CARD_KEPT_GIB = 3  # of the card, not for weights: the context's KV cache, compute buffers, the desktop
SERVER_GIB = 1  # RAM the model server uses besides weights and the prompt cache (compute buffers)
CACHE_RAM_MIB = (2048, 16384)  # the prompt cache in RAM: at least an entry's worth, at most this


def cache_ram(size: int, vram: int, ram: int, device: str, vision_in_ram: int = 0) -> int | None:
    """The model server's prompt cache in RAM for a model of `size` bytes on this machine (`--cache-ram`, MiB; SPEC
    §3.2.39): what the RAM has left after the system's share (SYSTEM_GIB), the server's own
    (SERVER_GIB), the weights that don't fit on the card and run from RAM, and the vision projector when it stays in
    RAM (`vision_in_ram`, bytes of `size`). The cache is what a topic, a person or
    a `for_each`'s parent comes back to instead of reading its prompt again, so it's as large as the machine allows,
    up to 16 GB; never under 2 GB, because an entry is 1.5-6 GB (its slot's state and context checkpoints) and one
    that doesn't fit the limit is skipped (seen: a 1 GB cache kept nothing). It's anonymous memory in the model
    server's cgroup, with the weights' page cache: together under MemoryMax (the RAM less 1 GB). `vram` in MiB,
    `ram` in GiB; None when the RAM isn't known (the server's own default then)."""
    if ram <= 0:
        return None
    card = max(vram / 1024 - CARD_KEPT_GIB, 0) if device != "cpu" else 0
    in_ram = max((size - vision_in_ram) / 1024**3 - card, 0) + vision_in_ram / 1024**3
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


CONTEXTS = {"64k": 65536, "128k": 131072}
SLOTS = ("1", "2", "3", "4")
VISION_RAM = "mmproj-offload = off"
OPTIONS = {
    "context": {c: "" if c == "64k" else f"-{c}" for c in CONTEXTS},
    "vision": {"card": "", "ram": "-vision-ram"},
    "slots": {s: "" if s == "1" else f"-{s}-slots" for s in SLOTS},
}
DEFAULTS = {key: next(iter(values)) for key, values in OPTIONS.items()}


def preset_settings(chosen: dict[str, str]) -> list[str]:
    slots = int(chosen["slots"])
    vision = [VISION_RAM] if chosen["vision"] == "ram" else []
    return [f"c = {CONTEXTS[chosen['context']] * slots}", f"parallel = {slots}", *vision]


def variants() -> list[dict[str, str]]:
    return [dict(zip(OPTIONS, values, strict=True)) for values in itertools.product(*OPTIONS.values())]


def preset_id(model: str, chosen: dict[str, str]) -> str:
    return model + "".join(OPTIONS[key][chosen.get(key, DEFAULTS[key])] for key in OPTIONS)


def projector_size(model: str) -> int:
    return sum(FILE_SIZE[f] for f in MODEL_FILES[model] if "mmproj" in f)


def stamp_mark(path: Path, digest: str) -> str:
    st = path.stat()
    return f"{digest} {st.st_size} {st.st_mtime_ns}"


def stamped(path: Path) -> bool:
    """The file was checked against FILE_SHA256 and hasn't changed since (its stamp: hash, size, change time)."""
    want = FILE_SHA256.get(path.name)
    stamp = path.with_name(path.name + ".sha256")
    try:
        return want is not None and stamp.read_text().strip() == stamp_mark(path, want)
    except OSError:
        return False


def write_stamp(path: Path) -> None:
    path.with_name(path.name + ".sha256").write_text(stamp_mark(path, FILE_SHA256[path.name]) + "\n")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 24):
            h.update(chunk)
    return h.hexdigest()


def file_ok(path: Path) -> bool:
    """The file is the one this release names (FILE_SHA256). Hashing 23 GB takes a minute, so a stamp beside it
    remembers a file already checked, by its size and change time."""
    if not path.exists():
        return False
    if stamped(path):
        return True
    if sha256_of(path) != FILE_SHA256[path.name]:
        return False
    write_stamp(path)
    return True


def files_ready(models_dir: Path, model: str) -> bool:
    """Every file of the model is here and checked (by its stamp only: never hashes, so it's quick)."""
    return all(stamped(models_dir / f) for f in MODEL_FILES[model])


@dataclass(frozen=True)
class Model:
    name: str
    note: str


# In the order the app shows them, most capable first; the ids are the presets of deploy/models.ini (SPEC §3.2).
# Each named after its model file.
MODELS: dict[str, Model] = {
    "qwen4-35b": Model(
        "Qwen4-35B-A3B-UD-IQ2_XXS",
        "You don't need it, unless you need an assistant that is a PhD, brain scientist, rocket engineer, sociologist,"
        " psychologist, economist, graphic artist and god at once, with Chinese characteristics. Needs 16 GB of video"
        " memory and is a bit slow.",
    ),
    "bonsai-2.5-27b-ptq1": Model(
        "Ternary-Bonsai-2.5-27B-PTQ1_0",
        "Good all-round model. sha is built around it. Needs 12 GB of video memory and is a bit slow there; fast"
        " with 16 GB.",
    ),
    "bonsai-2-9b-ptq1": Model(
        "Ternary-Bonsai-2-9B-PTQ1_0",
        "Small model. Needs 8 GB of video memory.",
    ),
}


LISTED_FOR = 5  # seconds a /models answer is reused: progress goes out every second, the listing with it
LOAD_TIMEOUT = 240  # seconds a model may take to load, by the model server's own status, before it counts as failed
LOAD_POLL = 2
RESTART_TIMEOUT = 60
UNLOAD_TIMEOUT = 60  # seconds the other server may take to stop its model before a load goes on anyway
HELD = ("loaded", "loading", "sleeping")  # states in which a preset's process holds memory
IDLE_POLL = 5
MODEL_LOGS = Path("/model-logs")
OFFLOADED = re.compile(r"offloaded (\d+)/(\d+) layers to GPU")
EXPERTS_IN_RAM = ("filling dense-only layers", "tensor overrides to CPU")
BUFFER = re.compile(r"(load_tensors|llama_kv_cache|llama_memory_recurrent): +(\S+) \w+ buffer size = +([\d.]+) MiB")
ON_CARD = re.compile(r"[A-Za-z]+\d+")
SLOT_CONTEXT = re.compile(r"n_slots = \d+, n_ctx_slot = (\d+)")


def _model_name(listed: dict) -> str:
    """A preset's model file, without its extension, from the model server's listing."""
    status = listed.get("status")
    args = status.get("args", []) if isinstance(status, dict) else []
    path = next((b for a, b in itertools.pairwise(args) if a == "--model"), None)
    return Path(str(path)).stem if path else listed["id"]


def _arg(args: list, name: str) -> str | None:
    return next((str(b) for a, b in itertools.pairwise(args) if a == name), None)


def _file_mib(models_dir: Path | None, path: str | None) -> int | None:
    """A model file's size in MiB, all its parts for a split one (`-00001-of-00002.gguf`); None when not here."""
    if not path or models_dir is None:
        return None
    name = Path(path).name
    split = re.fullmatch(r"(.+)-00001-of-(\d{5})\.gguf", name)
    names = [f"{split[1]}-{i:05d}-of-{split[2]}.gguf" for i in range(1, int(split[2]) + 1)] if split else [name]
    try:
        return round(sum((models_dir / n).stat().st_size for n in names) / 1024**2)
    except OSError:
        return None


def _state(listed: dict) -> str | None:
    status = listed.get("status")
    return status.get("value") if isinstance(status, dict) else None


def load_info(listed: dict, models_dir: Path | None, device: str) -> dict:
    """What the model server holds for one preset, for the tip of the computer's state (SPEC §7.4.129-135): from its
    listing (`/models`: the state and the preset's arguments) and the sizes of its files. The split of the weights
    between the card and RAM is `fit`'s, at load: `layers` adds it from the server's log. Sizes in MiB."""
    status = listed.get("status") if isinstance(listed.get("status"), dict) else {}
    args = status.get("args") if isinstance(status.get("args"), list) else []
    model = _arg(args, "--model")
    out: dict = {"id": str(listed.get("id", ""))[:80], "state": str(status.get("value", ""))[:20], "device": device}
    if model:
        out["name"] = re.sub(r"-\d{5}-of-\d{5}$", "", Path(model).name.removesuffix(".gguf"))[:80]
    ints = {"ctx": "--ctx-size", "slots": "--parallel", "cache_ram": "--cache-ram", "fit_target": "--fit-target"}
    for key, name in ints.items():
        value = _arg(args, name)
        if value is not None and value.isdigit():
            out[key] = int(value)
    out["kv"] = [(_arg(args, k) or "f16")[:12] for k in ("--cache-type-k", "--cache-type-v")]  # llama.cpp's default
    if (weights := _file_mib(models_dir, model)) is not None:
        out["weights"] = weights
    if (mmproj := _arg(args, "--mmproj")) is not None:
        out["vision"] = _file_mib(models_dir, mmproj) or 0
        if "--no-mmproj-offload" in args:
            out["vision_ram"] = True
    return out


def from_log(log: str, model: str) -> dict:
    _, loaded, load = log.rpartition(f"tensors from {model} (")
    if not loaded:
        return {}
    out: dict = {}
    found = OFFLOADED.findall(load)
    if found and not any(s in log for s in EXPERTS_IN_RAM):
        out["layers"] = {"card": int(found[-1][0]), "total": int(found[-1][1])}
    sizes: dict[str, dict[str, float]] = {}
    for stage, buffer, mib in BUFFER.findall(load):
        part = sizes.setdefault("weights_mem" if stage == "load_tensors" else "context_mem", {"card": 0, "ram": 0})
        part["card" if ON_CARD.fullmatch(buffer) else "ram"] += float(mib)
    out |= {key: {place: round(mib) for place, mib in part.items()} for key, part in sizes.items()}
    if slot := SLOT_CONTEXT.search(load):
        out["slot_ctx"] = int(slot[1])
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
    """The household's saved choice (model.json): {"model", "context", "vision", "slots"}; {} when there is none."""
    path = data_dir / FILE
    saved = vault.read_json(path, None) if path.exists() else None
    return saved if isinstance(saved, dict) else {}


def saved_model(saved: dict) -> str | None:
    """The saved model's id, under its new id when renamed (RENAMED)."""
    chosen = saved.get("model")
    return RENAMED.get(chosen, chosen) if isinstance(chosen, str) else None


def household_model(saved: dict, default: str) -> str:
    """The model the household runs on: the saved choice when this release has it, else `default` (the config's).
    The agent loads it at start; `sha install` needs its files."""
    chosen = saved_model(saved)
    return chosen if chosen in MODELS else default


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
        cap: int = CONTEXTS["128k"],
    ) -> None:
        self.vault = vault
        self.path = data_dir / FILE
        self.llm = llm
        self.default = default
        self.models_dir = models_dir  # None: files aren't checked (no models folder here)
        self.machine = machine  # (VRAM MiB, RAM GiB), stamped in the unit by `sha install`; None: unknown
        self.device = device
        self.cap = cap
        self.busy: Callable[[], bool] = lambda: False
        self.needed: Callable[[], bool] = lambda: True
        self.backends = None
        self.want: dict[str, str] = {}
        self.cache_want: int | None = None
        self.data_dir = data_dir
        self._changing: asyncio.Task | None = None
        self._caching: asyncio.Task | None = None
        self.downloads = None  # downloads.Downloads, set by the service
        self._listed: tuple[float, set[str]] = (0.0, set())
        self.listed_by: dict[str, list[dict]] = {}  # each model server's listing (`/models`), by its address
        self.trying: str | None = None  # the model being loaded on trial
        self.notice: dict | None = None  # the last trial that failed: {"model", "back"}, until the next one
        self._trial: asyncio.Task | None = None
        # Hot-staging only: presets the model server lists that no release names (`models.local.ini`), {id: name}.
        self.local: dict[str, str] = {}
        saved = saved_choice(vault, data_dir)
        chosen = saved_model(saved)
        self.llm.model = household_model(saved, default)
        self.options = {
            key: saved[key] if saved.get(key) in values else DEFAULTS[key] for key, values in OPTIONS.items()
        }
        self.llm.preset = None
        # Hot-staging: a saved local preset, tried by start() if the model server lists it.
        self._saved_local = chosen if RELEASE_NUMBER is None and chosen and chosen not in MODELS else None

    @property
    def models(self) -> dict[str, Model]:
        return {
            **MODELS,
            **{k: Model(name, "Local preset (hot-staging); files not checked.") for k, name in self.local.items()},
        }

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

    def fit(self, model: str) -> str:
        if self.machine is None or model in self.local:
            return "fits"
        return fit(model, *self.machine, self.device)

    def files_here(self, model: str) -> bool:
        if model in self.local:
            return True  # the model server lists it; a load that fails falls back
        return self.models_dir is None or files_ready(self.models_dir, model)

    async def listing(self, fresh: bool = True) -> dict:
        listed = await self.available(fresh)
        choices = [
            {
                "id": k,
                "name": m.name,
                "note": m.note,
                "ready": k in listed and self.files_here(k),
                "size": 0 if k in self.local else model_size(k),
                "fits": True,  # older apps show Download only when true: any model may be tried
                "fit": self.fit(k),
            }
            for k, m in self.models.items()
        ]
        out = {"t": "model", "current": self.current, "choices": choices}
        for key, values in OPTIONS.items():
            if preset_id(self.current, {key: list(values)[1]}) not in listed:
                continue
            out[key] = {"value": self.options[key]}
            if key == "context":
                tokens = await self.llm.context_tokens(self.cap)
                out[key]["tokens"] = tokens if self.llm.served in listed else 0
            if key in self.want:
                out[key]["want"] = self.want[key]
        if (live := self.live_cache()) is not None and (most := self.cache_max()) is not None:
            out["cache"] = {"value": live, "max": most}
            if self.cache_want is not None:
                out["cache"]["want"] = self.cache_want
        if self.backends is not None:
            out["remote"] = self.backends.listing()
        if self.downloads is not None and (state := self.downloads.status()):
            out["download"] = state
        if self.trying:
            out["load"] = {"model": self.trying, "state": "loading"}
        elif self.notice:
            out["load"] = {**self.notice, "state": "failed"}
        return out

    async def choosable(self, model: str) -> bool:
        return model in self.models and model in await self.available() and self.files_here(model)

    async def trial(self, model: str) -> str:
        """Load the model, and make it the household's only once it loaded (SPEC §3.2.23-27): `loaded`,
        or `failed`/`timeout` (back on the model before), `cancelled`, or `busy` while another is tried."""
        if self._trial is not None:
            return "busy"
        self.trying, self.notice = model, None
        self._trial = asyncio.create_task(self._try(model))
        try:
            await asyncio.wait([self._trial])
            return self._trial.result()
        finally:
            self._trial, self.trying = None, None

    async def cancel(self) -> bool:
        """Stop the trial: the model before stays."""
        if self._trial is None:
            return False
        self._trial.cancel()
        return True

    async def _try(self, model: str) -> str:
        previous, before = self.llm.model, self.llm.served
        preset = await self._preset(model, self.options)
        try:
            async with self.llm.lock:  # no request swaps the model meanwhile
                try:
                    failed = await self.load(preset)
                except asyncio.CancelledError:
                    await self._back(preset, before)
                    log.info("trying %s cancelled; back on %s", model, previous)
                    return "cancelled"
                if failed:
                    await self._back(preset, before)
                    self.notice = {"model": model, "back": previous}
                    log.warning("model %s didn't load (%s); back on %s", model, failed, previous)
                    return failed
                self._use(model, preset)
                return "loaded"
        except asyncio.CancelledError:  # still waiting for a task to end
            return "cancelled"

    async def _preset(self, model: str, options: dict[str, str]) -> str:
        preset = preset_id(model, options)
        return preset if preset in await self.available() else model

    def _use(self, model: str, preset: str | None = None, save: bool = True) -> None:
        preset = preset or model
        self.llm.model, self.llm.preset = model, preset
        if save:
            self.vault.write_json(self.path, {"model": model, **self.options})
        log.info("model set to %s (%s)", model, preset)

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
                if self.busy() or self._trial is not None:
                    await asyncio.sleep(IDLE_POLL)
                    continue
                async with self.llm.lock:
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
                if self.busy() or self._trial is not None:
                    await asyncio.sleep(IDLE_POLL)
                    continue
                async with self.llm.lock:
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
        out = load_info(found, self.models_dir, self.device)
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
        if before is None:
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
        async with self.llm.lock:
            await self._clear(None)

    async def start(self) -> None:
        """At start, the household's model is loaded at its context: a model server loads nothing on its own. A
        choice saved by an older sha (one that couldn't load here was saved all the same) is tried once; if it
        doesn't load, the household is back on the default with the default options and the choice is forgotten,
        so no loop."""
        if self._saved_local and self._saved_local in await self.available() and self._saved_local in self.local:
            self.llm.model = self._saved_local
        chosen = self.llm.model
        self.llm.preset = preset = await self._preset(chosen, self.options)
        async with self.llm.lock:
            failed = await self.load(preset)
            if not failed:
                return
            if preset == self.default:
                log.warning("model %s didn't load (%s)", preset, failed)
                return
            await self._back(preset, self.default)
            self.options = dict(DEFAULTS)
            self._use(self.default, save=False)
            self.path.unlink(missing_ok=True)
            self.notice = {"model": chosen, "back": self.default}
            log.warning("saved model %s didn't load (%s); back on %s", preset, failed, self.default)
