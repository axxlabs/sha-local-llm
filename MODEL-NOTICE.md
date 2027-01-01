# The models

`sha models download` gets one file, the reader's model, and the files of the Audio Model while it is on
(Settings → Extra Models).

## sha reader 2B v2

`sha-reader-2B-v2-Q4_K_M.gguf`, 1,312,164,928 bytes, SHA-256
`ecbda7c5ba1afdcaf08d8806c2a217a3e89c8a598a69f0d8f0fb8b03f344a6b2`.

A modified copy of Qwen 3.5 2B.

- Original: [Qwen/Qwen3.5-2B](https://huggingface.co/Qwen/Qwen3.5-2B), revision
  `15852e8c16360a2fea060d615a32b45270f8a8fc`. Copyright 2026 Alibaba Cloud. Licensed under the Apache License,
  Version 2.0: [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt).
- Changes, by Axxlabs Limited, December 2026: the weights were fine-tuned, then converted to GGUF and quantised to
  Q4_K_M. The tokenizer and the chat template are the original's.
- Licence: Axxlabs offers the tuned weights under the
  [PolyForm Noncommercial License 1.0.0](LICENSE). The original, and each part of this file that is the original's,
  stays under the Apache License, Version 2.0.

## sha reader 2B v1

The reader of earlier releases: `sha-reader-2B-v1-Q4_K_M.gguf`, 1,312,164,928 bytes, SHA-256
`31b34efcb643b3ad1e710ed201639e1d24880d7deb04fa6c2f6a900c06f7b79a`. The same original, changes and licence as v2.

## sha reader 4B v2

Not the reader of a release: `sha-reader-4B-v2-Q4_K_M.gguf`, 2,783,447,008 bytes, SHA-256
`ddec183c6773e49aceda99565a456c3a896b191333dd8f2eb37f1b69c78ef126`.

A modified copy of Qwen 3.5 4B.

- Original: [Qwen/Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B), revision
  `851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a`. Copyright 2026 Alibaba Cloud. Licensed under the Apache License,
  Version 2.0: [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt).
- Changes, by Axxlabs Limited, December 2026: the weights were fine-tuned, then converted to GGUF and quantised to
  Q4_K_M. The tokenizer and the chat template are the original's.
- Licence: Axxlabs offers the tuned weights under the
  [PolyForm Noncommercial License 1.0.0](LICENSE). The original, and each part of this file that is the original's,
  stays under the Apache License, Version 2.0.

## sha reader 4B v1

The reader of earlier releases: `sha-reader-4B-v1-Q4_K_M.gguf`, 2,783,446,912 bytes, SHA-256
`05a67a1ec8bc41e9fb01b00ab34ee521bdcb69660bae1892b37e6497c56a2209`. The same original, changes and licence as v2.

## Audio Model

Off until the household switches it on. Each file comes from its pinned address and is checked against its SHA-256.
None is changed by Axxlabs.

| File | Bytes | SHA-256 | Origin and licence |
|---|---|---|---|
| `ggml-large-v3-turbo-q8_0.bin` | 874,188,075 | `317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1` | Whisper large-v3-turbo ([openai/whisper-large-v3-turbo](https://huggingface.co/openai/whisper-large-v3-turbo), MIT), converted and quantised for whisper.cpp: [ggerganov/whisper.cpp](https://huggingface.co/ggerganov/whisper.cpp), revision `5359861c739e955e79d9a303bcbc70fb988958b1`, MIT |
| `ggml-silero-v6.2.0.bin` | 885,098 | `2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987` | Silero VAD 6.2.0, converted for whisper.cpp: [ggml-org/whisper-vad](https://huggingface.co/ggml-org/whisper-vad), revision `9ffd54a1e1ee413ddf265af9913beaf518d1639b`, MIT. It tells speech from silence and noise |
| `en_GB-alba-medium.onnx` | 63,221,984 | `1f9da809b6da1ef4190bb5dd6cce4f4af803274539e9cf9e0693085150bac3d7` | Piper voice alba: [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices), revision `8d2c956a41f53fda9e69322732b123196795ab29`. Dataset: <https://datashare.ed.ac.uk/handle/10283/3270>, CC BY 4.0. Fine-tuned from the base voice hifi_tts_92 |
| `en_GB-alba-medium.onnx.json` | 6,295 | `ed4b1f015a8aae5eb26d4bdeed7b712c660f5698a0dd954aa6df9c8be60b900b` | the same |
| `pt_BR-faber-medium.onnx` | 63,221,984 | `75e913eb463db0b6ac7ddf68d3e4c9ac19ace36dc3b710a81039b448352b8ffc` | Piper voice faber: the same repository and revision. Dataset: <https://github.com/OHF-Voice/voice-datasets>, CC0. Fine-tuned from the base voice hifi_tts_92 |
| `pt_BR-faber-medium.onnx.json` | 6,257 | `6b6801319e5a70aa4d75c63343515f55d1cd671ecd1ac511586bc16216812261` | the same |

The servers are programs of their own that sha calls and does not ship: whisper.cpp (MIT), in its own image pinned
by digest, and Piper (GPL-3.0-or-later), built by the install from `deploy/tts/`.
