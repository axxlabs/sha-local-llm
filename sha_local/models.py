# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Which model sha uses: one choice for the whole household, made in the app's Settings (SPEC §3.2).

The model server runs in router mode with one model loaded at a time (`--models-max 1`); a request naming
another preset of `models.ini` makes it swap. The choice is kept encrypted in the data folder, and a model is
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

import httpx

from . import RELEASE_NUMBER
from .config import RENAMED
from .vault import Vault

log = logging.getLogger("sha.models")

FILE = "model.json"

# Model files at a fixed revision of their repository, never a moving branch, and checked against these hashes
# after download: the release that names them is signed, so the files are as good as signed too.
QWEN36 = "https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF/resolve/a483e9e6cbd595906af30beda3187c2663a1118c"
QWEN38 = "https://huggingface.co/unsloth/Qwen3.8-27B-GGUF/resolve/4af51b3542f775b0a8e4b310bfb3f17e01c306c9"
BONSAI25 = (
    "https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF/resolve/28a7093cc25bc151cc2b284c5570f12ce343fdcf"
)
QWEN35 = "https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/resolve/e87f176479d0855a907a41277aca2f8ee7a09523"
FILE_SHA256 = {
    "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf": "707a55a8a4397ecde44de0c499d3e68c1ad1d240d1da65826b4949d1043f4450",
    "Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf": "9c964e657212fea1f24905dd7b0a89b82fd807d19fab0b41da14251b07b88fbe",
    "Qwen3.6-35B-A3B-mmproj-F16.gguf": "8971ee4f331ff0a4c609374f32984b3d4e6dc086c0aa35f1d637fad1829e887f",
    "Qwen3.8-27B-UD-IQ3_S.gguf": "d847e2c1e4aa276e4b7b8e9ad7628050e61e165d49ab995407bc36677a6f3864",
    "Qwen3.8-27B-mmproj-F16.gguf": "cbb841a9ee0636b2ec172f5bb8df2ea8dfeb01e90fe7c6126581d662a0b4e43e",
    "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf": "929560ec9d37cf3cadd4b00cc87b51c570082a628dd830b4692dc0b2ed18dbbe",
    "Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf": "e287342d92332fa3577ed1d42e921dac9370c08da58ba9337fa450f6cc76cfd7",
    "Qwen3.5-4B-Q4_K_M.gguf": "00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4",
    "Qwen3.5-4B-mmproj-F16.gguf": "cd88edcf8d031894960bb0c9c5b9b7e1fea6ebee02b9f7ce925a00d12891f864",
}
FILE_SIZE = {  # bytes, at the same revisions: progress, and the disk check before a download
    "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf": 22_360_456_160,
    "Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf": 13_211_155_424,
    "Qwen3.6-35B-A3B-mmproj-F16.gguf": 899_283_680,
    "Qwen3.8-27B-UD-IQ3_S.gguf": 12_040_883_104,
    "Qwen3.8-27B-mmproj-F16.gguf": 927_607_488,
    "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf": 5_993_834_848,
    "Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf": 931_145_856,
    "Qwen3.5-4B-Q4_K_M.gguf": 2_740_937_888,
    "Qwen3.5-4B-mmproj-F16.gguf": 672_423_616,
}
MODEL_FILES = {  # per model (the ids of MODELS): the model, then its vision projector (SPEC §3.2)
    "qwen3.8-27b": {
        "Qwen3.8-27B-UD-IQ3_S.gguf": f"{QWEN38}/Qwen3.8-27B-UD-IQ3_S.gguf",
        "Qwen3.8-27B-mmproj-F16.gguf": f"{QWEN38}/mmproj-F16.gguf",
    },
    "qwen3.6-35b": {
        "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf": f"{QWEN36}/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
        "Qwen3.6-35B-A3B-mmproj-F16.gguf": f"{QWEN36}/mmproj-F16.gguf",
    },
    "qwen3.6-35b-8gb": {  # the same model at 3 bits
        "Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf": f"{QWEN36}/Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf",
        "Qwen3.6-35B-A3B-mmproj-F16.gguf": f"{QWEN36}/mmproj-F16.gguf",
    },
    "bonsai-2.5-27b-ptq1": {  # ternary weights: a file type only Prism ML's llama.cpp reads (deploy/llm)
        "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf": f"{BONSAI25}/Ternary-Bonsai-2.5-27B-PTQ1_0.gguf",
        "Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf": f"{BONSAI25}/Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf",
    },
    "qwen3.5-4b": {
        "Qwen3.5-4B-Q4_K_M.gguf": f"{QWEN35}/Qwen3.5-4B-Q4_K_M.gguf",
        "Qwen3.5-4B-mmproj-F16.gguf": f"{QWEN35}/mmproj-F16.gguf",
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
    "qwen3.8-27b": Needs(16, 16, 15),  # all on the card; RAM for the prompt cache
    "qwen3.6-35b": Needs(12, 16, 30),  # on 12 GB: ~16 GB of experts mapped from the file; runs on 12 GB + 16 GB
    "qwen3.6-35b-8gb": Needs(8, 16, 16),  # on 8 GB: ~9 GB of experts in RAM, the rest for the prompt cache
    # Fast all on the card: 9.95 GB once loaded, 12.3 GB at most while decoding (measured on a 16 GB card, 64k
    # context, 8-bit KV); `fit` leaves what a smaller card doesn't hold in RAM.
    "bonsai-2.5-27b-ptq1": Needs(12, 16, 8),
    # All on an 8 GB card at 128k (`llama-fit-params`: 7.2 GB with the vision file and fit-target); RAM for the
    # system, the server and the smallest prompt cache.
    "qwen3.5-4b": Needs(8, 8, 4),
}
# What preflight and init pick: the first that fits, best first. Bonsai and Qwen3.5 4B are offered in the app, never
# picked.
TIERS = ("qwen3.8-27b", "qwen3.6-35b", "qwen3.6-35b-8gb")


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


def cache_ram(size: int, vram: int, ram: int, device: str) -> int | None:
    """The model server's prompt cache in RAM for a model of `size` bytes on this machine (`--cache-ram`, MiB; SPEC
    §3.2.39): what the RAM has left after the system's share (SYSTEM_GIB), the server's own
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


# The context of every request (SPEC §3.2): a setting of the household, the same for every model; each preset is in
# models.ini once for each (`sha install`), one slot each, so a request holds the whole of it. `fit` then decides
# what of the model stays on the card.
CONTEXTS = {"64k": 65536, "128k": 131072}
CONTEXT_DEFAULT = "64k"


def preset_id(model: str, context: str) -> str:
    """The model server's preset of a model at a context: the model's id at 64k, `<id>-128k` at 128k."""
    return model if context == CONTEXT_DEFAULT else f"{model}-{context}"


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


# In the order the app shows them (TIERS first); the ids are the presets of deploy/models.ini (SPEC §3.2).
# Each named after its model file.
MODELS: dict[str, Model] = {
    "qwen3.8-27b": Model("Qwen3.8-27B-UD-IQ3_S", "Dense, all 27B used per token. Most capable. Needs 16 GB VRAM."),
    "qwen3.6-35b": Model(
        "Qwen3.6-35B-A3B-UD-Q4_K_XL",
        "Mixture of experts, 3B active per token. Fits from 12 GB VRAM + 16 GB RAM up; experts that don't fit run from"
        " RAM.",
    ),
    "qwen3.6-35b-8gb": Model(
        "Qwen3.6-35B-A3B-UD-IQ3_XXS",
        "Smaller quant of the same model. Fits from 8 GB VRAM + 16 GB RAM up; experts that don't fit run from RAM.",
    ),
    "bonsai-2.5-27b-ptq1": Model(
        "Ternary-Bonsai-2.5-27B-PTQ1_0",
        "Qwen3.8 27B retrained to ternary weights: 6 GB. Needs 12 GB VRAM + 16 GB RAM.",
    ),
    "qwen3.5-4b": Model("Qwen3.5-4B-Q4_K_M", "Small dense model, 4B: 3.4 GB. Fits 8 GB VRAM + 8 GB RAM."),
}


LISTED_FOR = 5  # seconds a /models answer is reused: progress goes out every second, the listing with it
LOAD_TIMEOUT = 240  # seconds a model may take to load, by the model server's own status, before it counts as failed
LOAD_POLL = 2
IDLE_POLL = 5  # seconds between looks for no task running, before a context change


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
    between the card and RAM is `fit`'s, at load: the server doesn't report it at its log level. Sizes in MiB."""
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
    return out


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
        self.cap = cap  # the most the agent puts in one request (SHA_CONTEXT_TOKENS)
        self.busy: Callable[[], bool] = lambda: False  # a task runs (the service sets it): a context change waits
        self.want: str | None = None  # a context chosen and not in use yet: it waits until nothing runs
        self._changing: asyncio.Task | None = None
        self.downloads = None  # downloads.Downloads, set by the service
        self._listed: tuple[float, set[str]] = (0.0, set())
        self.trying: str | None = None  # the model being loaded on trial
        self.notice: dict | None = None  # the last trial that failed: {"model", "back"}, until the next one
        self._trial: asyncio.Task | None = None
        # Hot-staging only: presets the model server lists that no release names (`models.local.ini`), {id: name}.
        self.local: dict[str, str] = {}
        saved = vault.read_json(self.path, None) if self.path.exists() else None
        chosen = saved.get("model") if isinstance(saved, dict) else None
        chosen = RENAMED.get(chosen, chosen) if isinstance(chosen, str) else None
        self.llm.model = chosen if chosen in MODELS else default
        context = saved.get("context") if isinstance(saved, dict) else None
        self.context = context if context in CONTEXTS else CONTEXT_DEFAULT
        self.llm.preset = None  # the model at 64k, as the server loads it on start, until start() has the context's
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

    @property
    def base(self) -> str:
        return self.llm.url.removesuffix("/v1")

    async def available(self, fresh: bool = True) -> set[str]:
        """The models the model server lists (it lists the presets of models.ini)."""
        at, listed = self._listed
        if not fresh and time.monotonic() - at < LISTED_FOR:
            return listed
        try:
            r = await self.llm.client.get(f"{self.llm.url}/models", timeout=10)
            data = [m for m in r.json().get("data", []) if isinstance(m, dict) and "id" in m]
            listed = {m["id"] for m in data}
        except (httpx.HTTPError, ValueError, AttributeError):
            data, listed = [], set()
        if RELEASE_NUMBER is None and data:
            self.local = {
                m["id"]: _model_name(m)
                for m in data
                if m["id"] not in MODELS and not any(m["id"] == preset_id(k, c) != k for k in listed for c in CONTEXTS)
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
        if preset_id(self.current, "128k") in listed:  # this models.ini has the contexts (`sha install`)
            tokens = await self.llm.context_tokens(self.cap)
            out["context"] = {"value": self.context, "tokens": tokens if self.llm.served in listed else 0}
            if self.want and self.want != self.context:
                out["context"]["want"] = self.want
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
        preset = await self._preset(model, self.context)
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

    async def _preset(self, model: str, context: str) -> str:
        """The model's preset at this context; its own at 64k where models.ini has no contexts (an older install)."""
        preset = preset_id(model, context)
        return preset if preset in await self.available() else model

    def _use(self, model: str, preset: str | None = None, save: bool = True) -> None:
        preset = preset or model
        if preset != self.llm.served and hasattr(self.llm, "forget_slots"):
            self.llm.forget_slots()
        self.llm.model, self.llm.preset = model, preset
        if save:
            self.vault.write_json(self.path, {"model": model, "context": self.context})
        log.info("model set to %s (%s)", model, preset)

    def choose_context(self, context: str) -> bool:
        """Settings → Model → Context (SPEC §3.2): the household's context, kept as `want` until nothing runs
        (`change_context`). False: no such context."""
        if context not in CONTEXTS:
            return False
        self.want = context if context != self.context else None
        return True

    async def change_context(self) -> bool:
        """Load the model at the context wanted once no task runs (a request, a check, or one waiting on a card), so
        no run's window changes under it; the model server starts the preset again. True when it changed. One that
        doesn't load leaves the context before, loaded again. One change at a time: a later choice joins it."""
        if self._changing is not None:
            return False
        self._changing = asyncio.current_task()
        try:
            while self.want and self.want != self.context:
                if self.busy() or self._trial is not None:
                    await asyncio.sleep(IDLE_POLL)
                    continue
                async with self.llm.lock:
                    if self.busy():
                        continue
                    want, before = self.want, self.llm.served
                    preset = preset_id(self.llm.model, want)
                    failed = "failed" if preset not in await self.available() else await self.load(preset)
                    if failed:
                        await self._back(preset, before)
                        log.warning("context %s didn't load (%s); back on %s", want, failed, before)
                        self.want = None
                        return False
                    self.context = want
                    self._use(self.llm.model, preset)
                    if self.want == want:
                        self.want = None
                    return True
            return False
        finally:
            self._changing = None

    async def status(self, model: str) -> dict | None:
        """The model server's status of one preset: `value` (loading, loaded, unloaded), `failed`, `exit_code`."""
        r = await self.llm.client.get(f"{self.llm.url}/models", timeout=10)
        for m in r.json().get("data", []):
            if isinstance(m, dict) and m.get("id") == model:
                st = m.get("status")
                return st if isinstance(st, dict) else None
        return None

    async def load_info(self) -> dict | None:
        """The preset the model server has loaded, else the household's (`load_info`); None when it doesn't answer."""
        try:
            r = await self.llm.client.get(f"{self.llm.url}/models", timeout=10)
            data = [m for m in r.json().get("data", []) if isinstance(m, dict) and "id" in m]
        except (httpx.HTTPError, ValueError, AttributeError):
            return None
        found = next((m for m in data if _state(m) in ("loaded", "loading", "sleeping")), None)
        found = found or next((m for m in data if m["id"] == self.llm.served), None)
        return load_info(found, self.models_dir, self.device) if found else None

    async def load(self, model: str) -> str | None:
        """Ask the model server to load the model and wait for it, by its status (not a chat request): None once
        loaded, `failed` when its process ended or the server doesn't know it, `timeout` after LOAD_TIMEOUT."""
        deadline = time.monotonic() + LOAD_TIMEOUT
        asked = False
        while time.monotonic() < deadline:
            try:
                if not asked:
                    r = await self.llm.client.post(f"{self.base}/models/load", json={"model": model}, timeout=30)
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
        for path, name in (("unload", model), ("load", previous)):
            with contextlib.suppress(httpx.HTTPError):
                await self.llm.client.post(f"{self.base}/models/{path}", json={"model": name}, timeout=30)

    async def start(self) -> None:
        """At start: a choice saved by an older sha (one that couldn't load here was saved all the same) is tried
        once, at the household's context; if it doesn't load, the household is back on the default at 64k and the
        choice is forgotten, so no loop. The model server loads the default at 64k on its own."""
        if self._saved_local and self._saved_local in await self.available() and self._saved_local in self.local:
            self.llm.model = self._saved_local
        chosen = self.llm.model
        self.llm.preset = preset = await self._preset(chosen, self.context)
        if preset == self.default:
            return
        async with self.llm.lock:
            failed = await self.load(preset)
            if not failed:
                return
            await self._back(preset, self.default)
            self.context = CONTEXT_DEFAULT
            self._use(self.default, save=False)
            self.path.unlink(missing_ok=True)
            self.notice = {"model": chosen, "back": self.default}
            log.warning("saved model %s didn't load (%s); back on %s", preset, failed, self.default)
