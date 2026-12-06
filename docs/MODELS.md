# Models

sha offers these models in the app's **Settings → Model** (SPEC §3.2):

| Model | Files | Least card and RAM | Why |
|---|---|---|---|
| **Qwen3.8-27B-UD-IQ3_S** (`qwen3.8-27b`) | 12.0 GB + vision `mmproj-F16` (0.9 GB) | 16 GB, 16 GB | Dense, all 27B per token: most capable (first in our browsing tests), fast only all on the card. 64k context, 8-bit KV cache (2.3 GB); ~25 tok/s |
| **Qwen3.6-35B-A3B-UD-Q4_K_XL** (`qwen3.6-35b`) | 22.4 GB + vision (0.9 GB) | 12 GB, 16 GB | Mixture of experts, 3B active. 128k context, f16 KV cache (2.7 GB). `--fit` keeps what fits on the card; on 12 GB ~16 GB of experts run from RAM, mapped from the file |
| **Qwen3.6-35B-A3B-UD-IQ3_XXS** (`qwen3.6-35b-8gb`) | 13.2 GB + the same vision file | 8 GB, 16 GB | The same model at 3 bits. 64k context, 8-bit KV cache (0.7 GB); on 8 GB `--fit` keeps ~2.5 GB of experts on the card, ~8-9 GB in RAM; a 12 GB card keeps ~6.5 GB. Less careful than 4 bits in our browsing tests |
| **Ternary-Bonsai-2.5-27B-PTQ1_0** (`bonsai-2.5-27b-ptq1`) | 6.0 GB + vision `mmproj-BF16` (0.9 GB) | 12 GB, 16 GB | Prism ML's Qwen3.8 27B retrained to ternary weights. 64k context and four slots on a 16 GB card, 40k and one slot on 12 GB (`sha install` sizes it to the card), 8-bit KV cache, 3 GB of the card left free (`fit-target`). Offered in the app; `sha init` never picks it |

The app names each model after its file. `sha preflight` and `sha init` pick the first of these (best first) the
card and RAM allow (`TIERS`, `MODEL_NEEDS` in `sha_local/models.py`). A bigger card needs no other preset: `--fit`
puts more on it. `sha install` gives the model server every preset, the household's loaded on start; Settings →
Model offers what the server lists once its files are here. The
12 GB preset `qwen3.6-35b-12gb` (2026-12-05) became `qwen3.6-35b`: a saved choice of it means that one.

The least card and RAM above are a label, not a block (2026-12-05): Settings → Model says "May be slow on this
computer" (a smaller card, or the CPU) or "Probably won't fit" (less RAM, or the files bigger than card and RAM
less 4 GB), and any model may be downloaded. A model chosen is loaded on trial and used only once it loaded; one
that fails to load, is killed for memory (the model server's `MemoryMax`, RAM less 1 GB) or takes over 4 minutes
leaves the model before, with "<model> couldn't load on this computer. Back on <model>." `sha models use <id>`
does the same from the terminal.

Sizing (from the GGUF files): the 35B's experts are 19.7 GB at 4 bits, 11.1 GB at 3 bits; the rest (attention,
shared expert, embeddings) 2.7 and 2.1 GB. Only 10 of its 40 layers have a KV cache (2 KV heads of 256): ~20 KB
per token in f16, ~10.6 KB in q8_0. Guessed: compute buffers ~1 GB on the card, ~4 GB of RAM for the desktop, the
browser and the agent.

Bonsai (`bonsai-2.5-27b-ptq1`), 2026-12-06:

- Measured on the reference host (RTX 5080 16 GB): 9.95 GB of the card once loaded, 12.3 GB at most while
  decoding; the files are 5,716 MiB and 888 MiB.
- Seen: at 128k with the server's own 1 GB margin it crashed while decoding (CUDA out of memory in
  `ggml_cuda_mmq_pq2_j128_launch`); with `c = 65536`, the 8-bit KV cache and `fit-target = 3072` it runs.
- The model server's own figures at load (its memory breakdown at `-lv 4`, RTX 5080), MiB on the card with every
  layer there: weights 5,440; compute buffers 152 and 1 more per 1,024 tokens of context; each slot's recurrent
  state 150 (it grows with the slots: four cost 450 more than one); the 8-bit KV cache 34 KiB a token (2,176 at
  64k). 8,431 at 64k and four slots, 6,862 at 32k and one. Then the vision file: 1,136 (888 of weights, the rest
  its encoder at most), which the server adds to `fit-target`, so `fit` wants 4,208 free after the model. Not the
  model's: the driver keeps ~400 of the card, and the server's CUDA context takes 266 before `fit` looks.
- Seen on a 12 GB card with no screen (RTX 5070 Ti Laptop, 12,227 MiB, 11,826 free when empty): at 64k and four
  slots `fit` left layers in RAM and it wrote 6.2 tokens a second. The same room made on the RTX 5080
  (`fit-target` raised by the difference): "need to reduce device memory by 1079 MiB" at 64k and four slots;
  65 of 65 layers on the card at 32k and one slot, 489 MiB to spare.
- So `sha install` sizes the preset to the card (`card_sizing` in `sha_local/models.py`): the preset's own where
  it, the vision file and `fit-target` are within the card less 768 MiB (16 GB and up); else `parallel = 1` and
  the biggest context that is, in steps of 4,096 down to 32,768 (12 GB: `c = 40960`). `fit` stays on: on a smaller
  card it leaves what's over in RAM. One slot costs nothing with one model call at a time: what a person or a
  topic comes back to is in the prompt cache in RAM, where the other slots' state already went with this hybrid
  model.
- The vision file stays on the card: screenshots are every browsing step, and its encoder on the CPU is slow
  (worked out, not measured). A 64k context on 12 GB needs it off the card, or `fit-target` under the 2.35 GB seen
  used while decoding: neither is done.
- Worked out, not measured: 16 GB RAM; 8 GB of card doesn't hold it. Not measured on 12 GB: the most used while
  decoding. What the 2.35 GB used while decoding is made of isn't known.
- Its file type (PTQ1_0) needs Prism ML's llama.cpp, which is the model server's build for every model
  (`deploy/llm/Containerfile`, SPEC §3.2.13-16).

Measured on the reference host (RTX 5080 16 GB, 125 GB RAM, Ryzen 7 5700X3D), llama.cpp with `--fit on` and a
128k context: ~65-80 tok/s generation, ~590 tok/s prompt processing. Qwen overthinks unless `reasoning-budget` is
capped (1024).

Real use on a 12 GB laptop (RTX 5070 Ti Laptop 12 GB, 15 GiB RAM, zram swap), 2026-12-05, from the model server's
log:

| Model | Requests | Prompt (tok/s) | Generation (tok/s) |
|---|---|---|---|
| `qwen3.6-35b` (4 bits) | 12 | median 133 (27-172); 139-172 for prompts over 1k tokens | median 15.6 (10.3-19.4) |
| `qwen3.6-35b-8gb` (3 bits) | 21 | median 369 (28-916); 780-916 for prompts over 4k tokens | median 25.3 (21.6-32.0) |

Most requests reuse a ~10k-token cached prefix and process only 12-300 new tokens, which shows as a low prompt
rate. The first request after loading (10k tokens) was slower: 139 and 419 tok/s.

## Tried and removed (2026-12-01)

What was learnt, for choosing the models for other cards:

| Model | Size | What we saw |
|---|---|---|
| Qwen3-VL 2B (`Q8_0`, 2026-12-02) | 1.8 GB + 0.8 GB vision | Not good enough as the main model on real tasks; nor were the other small Qwens alone. Removed the same day |
| Qwen3.5 9B (`UD-Q6_K_XL`) | 8.8 GB + 0.9 GB vision | Fits on a 16 GB card: ~6,000 tok/s prompt, ~83 tok/s generation; less careful on long tasks. A candidate for 12 GB cards |
| Gemma 4 26B-A4B (`it-qat-UD-Q4_K_XL`) | 14.2 GB + 1.2 GB vision | Answers were poor (2026-11-29); Apache-2.0, 4B active |
| Gemma 4 12B (`it-qat-UD-Q4_K_XL`) | 6.7 GB + 0.2 GB vision | Apache-2.0; a candidate for 8 GB cards |
| Qwen3.8 Flash Next (`UD-IQ4_XS`) | 95 GB + 0.9 GB vision | Vision and computer-use benchmarks, but ~6 tok/s on a 16 GB card; its licence (Qwen Community 1.0) restricts model-as-a-service and "AI work assistant" businesses |
| gpt-oss-120b (`MXFP4`) | 63 GB | ~22 tok/s, text only (no screenshots); strong reasoning |

## Adding a model

Add a section to `deploy/models.ini` (llama.cpp's router presets; a smaller card may need a shorter context
`c`, or an 8-bit KV cache), an entry with the same name in `MODELS` in `sha_local/models.py` (named after its file; its note says which
card it needs) and in `MODEL_NEEDS` in `sha_local/models.py` (card, RAM, disk; in `TIERS` too if `sha init` may pick it), its files (model, then vision file) under the same name in `MODEL_FILES` in `sha_local/models.py`, at a fixed revision (`resolve/<commit>/`, never `main`) with each file's SHA-256 in `FILE_SHA256` (downloads and `sha doctor` check it)
(a test checks that the three agree), and, if it needs one, a prompt file
`sha_local/prompts/models/<name>.md`. Then `sha install && sha restart`. Keep a vision projector (`mmproj`):
approvals and pages are read from screenshots.

## The prompt cache in RAM

The model server keeps saved prompt states in RAM (`cache-ram`), which is what a person or a topic comes back to
instead of having its prompt read again. `sha install` sizes it for each preset from this machine's RAM and card
(`models.cache_ram`): what the RAM has left after 4 GB for the system, 1 GB for the server and the weights that
don't fit on the card, at most 16 GB and never under 2 GB (an entry is 1.5-6 GB, and one that doesn't fit the
limit is skipped). A preset in `models.local.ini` that sets its own `cache-ram` keeps it.
