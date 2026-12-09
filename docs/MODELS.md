# Models

sha offers these models in the app's **Settings → Model** (SPEC §3.2):

| Model | Files | Least card and RAM | Why |
|---|---|---|---|
| **Qwen4-35B-A3B-UD-IQ2_XXS** (`qwen4-35b`) | 11.9 GB + n-gram table (11.5 GB, the `-00002` file) + vision `mmproj-F16` (0.9 GB) | 16 GB, 16 GB | The largest; a bit slow. MoE, 3B active, unsloth 2-bit, Apache-2.0. Runs on `sha-llm-upstream` (arch qwen4exp: Prism ML's build doesn't read it). Flash attention off and an f16 KV cache (llama.cpp #33871). The n-gram table stays in RAM, read on demand |
| **Ternary-Bonsai-2.5-27B-PTQ1_0** (`bonsai-2.5-27b-ptq1`) | 6.0 GB + vision `mmproj-BF16` (0.9 GB) | 12 GB, 16 GB | Best for very long tasks and coding; most people won't need it. A bit slow on 12 GB, fast with 16 GB. Prism ML's 27B Qwen retrained to ternary weights. 4-bit KV cache (`q4_0` K and V), 3 GB of the card left free (`fit-target`); on 12 GB all on the card at 64k, 55 of 65 layers at 128k. Offered in the app |
| **Ternary-Bonsai-2-9B-PTQ1_0** (`bonsai-2-9b-ptq1`) | 2.0 GB + vision `mmproj-Q8_0` (0.6 GB) | 8 GB, 8 GB | Good all-round model that fits almost any computer; sha is built around it; fast on strong hardware. Prism ML's Qwen3.5 9B retrained to ternary weights (`prism-ml/Ternary-Bonsai-2-9B-gguf`, Apache-2.0); the Q8_0 vision file is the model card's pick (BF16 can crash the server). 4-bit KV cache (`q4_0` K and V), `fit-target` 3,072 as the 27B (not measured for the 9B); on 8 GB at 128k `llama-fit-params` gives 1,682 MiB weights + 645 compute + 1,202 KV, all on the card with the vision file (estimated). Runs on `sha-llm` (Prism ML's build; loaded there in the staging trial). Replaced Qwen3.5 4B. What `sha preflight` and `sha init` pick, on every card |

The context is the household's (Settings → Model → Context, SPEC §3.2.40-47): 64k or 128k for every model,
one slot, so one request holds all of it. `sha install` writes each preset at both (`<id>` and `<id>-128k`); a
change loads the other preset when no task runs. `fit` decides what stays on the card: at 128k a smaller card
keeps fewer layers, and those in RAM are slow.

The app names each model after its file. `sha preflight` and `sha init` pick Bonsai 2 9B (`TIERS` in
`sha_local/models.py`); a household with a bigger card picks another in Settings. Settings → Model offers what
the model servers list once its files are here. A saved choice of a removed preset (`qwen3.6-35b`,
`qwen3.6-35b-8gb`, `qwen3.6-35b-12gb`, `qwen3.8-27b`, `qwen3.5-4b`) means `bonsai-2-9b-ptq1` (`RENAMED` in
`sha_local/config.py`).

Two model servers (2026-12-08): `sha-llm`, Prism ML's llama.cpp (`deploy/llm/Containerfile`), for the Bonsai
models; `sha-llm-upstream`, upstream llama.cpp b13024 (`deploy/llm-upstream/Containerfile`), for Qwen4. Each reads
a file type the other doesn't (PTQ1_0; qwen4exp), and the router can't start a second binary for one preset. A
preset with `server = upstream` in `deploy/models.ini` is the second server's; `sha install` gives each server only
its presets. No preset loads on start: the agent loads the household's. Before it loads a preset, it unloads the
other server's model, so the two hold one model. A server that doesn't answer has its presets not ready.

The least card and RAM above are a label, not a block (2026-12-05): Settings → Model says "May be slow on this
computer" (a smaller card, or the CPU) or "Probably won't fit" (less RAM, or the files bigger than card and RAM
less 4 GB), and any model may be downloaded. A model chosen is loaded on trial and used only once it loaded; one
that fails to load, is killed for memory (the model server's `MemoryMax`, RAM less 1 GB) or takes over 4 minutes
leaves the model before, with "<model> couldn't load on this computer. Back on <model>." `sha models use <id>`
does the same from the terminal.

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
- `sha install` sized the preset to the card from these (`card_sizing`, 2026-12-07 to 12-08: 40k and one slot on
  12 GB). Removed 2026-12-08: the context is the household's setting (64k or 128k) and `fit` decides the rest.
- 4-bit KV cache (2026-12-08): 18 KiB a token against 34 at 8 bits (`llama-fit-params`: 1,301 MiB of context at
  64k and one slot, 2,453 at 128k, the slot's 150 in each). `q4_0` for K and V is a pair this build's CUDA flash
  attention compiles, with its own kernel for head size 256; a mixed pair (`q8_0` K, `q4_0` V) converts to f16
  each step. Quality at 4 bits over long prompts: not measured.
- `llama-fit-params` dry runs for a 12,227 MiB card (11,826 free when empty, less the server's 266; `fit-target`
  3,072 plus the vision file's 1,136), one slot: `q4_0` at 64k all 65 layers on the card; at 128k 55 of 65 (1.2 GB
  in RAM). `q8_0` would keep 56 at 64k and 42 at 128k.
- The vision file stays on the card. Images reach the model only from tool results that carry one
  (`browser_take_screenshot`, Drive files) and the person's photos (`agent.py`); a page read is text.
- Worked out, not measured: 16 GB RAM; 8 GB of card doesn't hold it. Not measured on 12 GB: the most used while
  decoding. What the 2.35 GB used while decoding is made of isn't known.
- Its file type (PTQ1_0) needs Prism ML's llama.cpp (`sha-llm`, `deploy/llm/Containerfile`); upstream's build
  fails with `invalid ggml type 143`.

Measured on the reference host (RTX 5080 16 GB, 125 GB RAM, Ryzen 7 5700X3D), llama.cpp with `--fit on` and a
128k context: ~65-80 tok/s generation, ~590 tok/s prompt processing. Qwen overthinks unless `reasoning-budget` is
capped (1024).

## Qwen3.8 27B, removed (2026-12-08)

`qwen3.8-27b` (UD-IQ3_S, 12.0 GB + 0.9 GB vision file): dense, 16 GB card. Replaced by Qwen4 35B-A3B.

## Qwen3.6 35B-A3B, removed (2026-12-08)

`qwen3.6-35b` (UD-Q4_K_XL, 22.4 GB) and `qwen3.6-35b-8gb` (UD-IQ3_XXS, 13.2 GB), each with a 0.9 GB vision file:
mixture of experts, 3B active, from 12 GB and 8 GB cards with 16 GB RAM. Removed; Qwen3.5 4B took their place as the
pick.

Sizing (from the GGUF files): the 35B's experts are 19.7 GB at 4 bits, 11.1 GB at 3 bits; the rest (attention,
shared expert, embeddings) 2.7 and 2.1 GB. Only 10 of its 40 layers have a KV cache (2 KV heads of 256): ~20 KB
per token in f16, ~10.6 KB in q8_0. Guessed: compute buffers ~1 GB on the card, ~4 GB of RAM for the desktop, the
browser and the agent.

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
