The chat templates of the shipped models, as their GGUF files carry them (`tokenizer.chat_template`): Qwen3.8 27B
(`Qwen3.8-27B-UD-IQ3_S.gguf`) and Qwen3.6 35B-A3B (`Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf`), both Apache-2.0, with
Unsloth's fixes. `tests/test_prompt_log.py` renders sha's requests with them to check that every request of a run
starts with the same text as the one before, the side calls (title, notes) included: what the model server's
prompt cache needs.
