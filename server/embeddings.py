import asyncio

import numpy as np
import torch
from sentence_transformers import SentenceTransformer

from server.config import settings

_model: SentenceTransformer | None = None

# One shared model, and its forward pass is NOT thread-safe. nomic-bert caches
# the rotary sin/cos tables ON THE MODULE and rebuilds them during forward, so
# two concurrent encodes race on that cache and one of them reads it mid-swap:
#
#   File "modeling_hf_nomic_bert.py", in apply_rotary_emb
#       sin[offset : offset + x.shape[1]],
#   TypeError: 'NoneType' object is not subscriptable
#
# Observed on prod 2026-07-25 with 8 concurrent writers: 2 of 8 returned 500.
# It reaches searches too — every search embeds its query — so any two agents
# working at once could trip it. Serialising encode is the honest fix: the
# alternative is a model instance per worker, which multiplies a ~270MB model
# to buy throughput this service does not need. Failure here is loud (500) and
# was never silent corruption, but a memory service that randomly refuses
# concurrent writes is still broken.
_encode_lock = asyncio.Lock()


def _encode(inputs):
    """Encode, then hand the GPU's cached blocks back when running on MPS.

    Prod runs on CPU now (``embed_device``, 2026-09-24). This guard stays
    for anyone who opts back into MPS: there, PyTorch's MPS allocator keeps
    every block it frees for reuse. Input lengths vary per call, so the cache
    keeps finding no block the right size and grows: prod reached a 29 GB
    footprint in 28h (26 GB of it GPU memory) and pushed the host 24 GB into
    swap, while the model itself needed ~0.5 GB. Measured on 600 random-length
    encodes: driver memory 6.2 GB without the release, ~2 GB with it; the
    allocated tensors stayed at ~540 MB either way. Runs inside the encode lock,
    so no other encode can be holding a block while the cache is emptied.
    """
    result = _model.encode(inputs, show_progress_bar=False)
    if _model.device.type == "mps":
        torch.mps.empty_cache()
    return result


def _load_transformer(*, device: str | None, local_files_only: bool) -> SentenceTransformer:
    """Load the pinned model and apply the encode window (normal and standby)."""
    model = SentenceTransformer(
        settings.embed_model,
        trust_remote_code=True,
        revision=settings.embed_model_revision or None,
        device=device,
        local_files_only=local_files_only,
    )
    model.max_seq_length = settings.embed_max_seq_length
    return model


def _load_standby_model() -> SentenceTransformer:
    torch.set_num_threads(settings.standby_torch_threads)
    return _load_transformer(device="cpu", local_files_only=True)


async def init_client() -> None:
    global _model
    if settings.standby_mode:
        try:
            _model = await asyncio.to_thread(_load_standby_model)
        except Exception as exc:
            raise RuntimeError(
                "Standby requires a loadable embedding model already on disk"
            ) from exc
        return
    _model = await asyncio.to_thread(
        lambda: _load_transformer(
            device=settings.embed_device or None,
            local_files_only=False,
        )
    )


async def close_client() -> None:
    global _model
    _model = None


async def _encode_standby(text: str):
    """Keep the shared model locked until a timed-out request's worker exits."""
    lock = _encode_lock
    await lock.acquire()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _encode, text)
    except BaseException:
        lock.release()
        raise

    def release(done):
        lock.release()
        if not done.cancelled():
            done.exception()

    future.add_done_callback(release)
    return await asyncio.shield(future)


async def embed(text: str) -> np.ndarray:
    """Get embedding vector for a text string. Returns 768-dim numpy array.

    The forward pass truncates at ``embed_max_seq_length`` (default 2048 tokens,
    about the first 11k characters). Content past that window is not in the
    vector, so search will not find a memory by text that only appears later.
    """
    if _model is None:
        raise RuntimeError("Embedding client not initialized")
    if not text or not text.strip():
        raise ValueError("Cannot embed empty text")
    if settings.standby_mode:
        return np.array(await _encode_standby(text), dtype=np.float32)
    async with _encode_lock:
        # show_progress_bar=False, and it is not cosmetic. sentence-transformers
        # defaults tqdm ON, so EVERY embed wrote a progress bar to stderr —
        # 15,226 of engram.err's 47,751 lines, for single-item encodes where the
        # bar conveys nothing. It buried the uvicorn lifecycle lines badly enough
        # that finding a restart's shutdown/startup pair took a targeted grep.
        # A log nobody can read is a log nobody reads.
        result = await asyncio.to_thread(_encode, text)
    return np.array(result, dtype=np.float32)


async def embed_batch(texts: list[str]) -> list[np.ndarray]:
    """Get embeddings for multiple texts in a single call."""
    if _model is None:
        raise RuntimeError("Embedding client not initialized")
    async with _encode_lock:
        # Batch keeps the bar suppressed too: this runs in a server process
        # whose stderr is a log file, never a terminal, so there is no reader
        # for whom a progress bar is the useful form.
        results = await asyncio.to_thread(_encode, texts)
    return [np.array(v, dtype=np.float32) for v in results]


async def check_health() -> bool:
    """Check if the embedding model is loaded and ready."""
    return _model is not None
