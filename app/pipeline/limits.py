"""Process-wide concurrency limits for the PR job (plan: Load, speed, and safety).

shortcut: per-process semaphores; move to env/shared limits when more than one API process runs.
"""

import asyncio

JOBS = asyncio.Semaphore(2)  # whole jobs: bounds peak memory (school server has ~4.8 GB free)
FILLS = asyncio.Semaphore(4)  # concurrent Claude calls
EMBEDS = asyncio.Semaphore(1)  # one GPU embedder, shared with the LLM
BLOBS = asyncio.Semaphore(8)  # concurrent GitHub blob uploads
