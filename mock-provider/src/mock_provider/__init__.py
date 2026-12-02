"""OpenAI-compatible mock LLM provider of the stand (spec.md §3, §6.2, §6.3).

It knows nothing about the gateway or the application (spec.md §2): it
answers chat completions from its answer table and obeys its control API.
"""
