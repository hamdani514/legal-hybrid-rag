"""
Use the AI models already on this machine without asking Hugging Face first.

Loading a model the normal way first asks huggingface.co whether a newer
version exists. Where the network cannot reach it (a phone hotspot whose DNS
fails, a firewall, no internet), the library does not fall back to the copy on
disk: it fails ("Cannot send a request, as the client has been closed"), and
the server starts with search "NOT ready". So `uvicorn main:app` broke on some
networks unless HF_HUB_OFFLINE=1 was typed in front of it.

prefer_local_models() sets that switch itself, but only when every model the
app needs is already downloaded: a fresh machine still downloads them the
first time. It must run before anything imports huggingface_hub or
transformers (they read the switch once, at import), so main.py calls it first.
A value set by hand (HF_HUB_OFFLINE=0 to force an update check, or the
Dockerfile's 1) is never overridden.
"""

from __future__ import annotations

import os
from pathlib import Path


def _hub_cache() -> Path:
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"])
    home = os.environ.get("HF_HOME") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface")
    return Path(home) / "hub"


def is_downloaded(model: str, cache: Path | None = None) -> bool:
    """Is `model` ("BAAI/bge-base-en-v1.5") in the Hugging Face cache, with its
    config and weights?"""
    folder = (cache or _hub_cache()) / f"models--{model.replace('/', '--')}" / "snapshots"
    for snapshot in folder.glob("*") if folder.is_dir() else []:
        has_weights = any((snapshot / w).exists() for w in ("model.safetensors", "pytorch_model.bin"))
        if (snapshot / "config.json").exists() and has_weights:
            return True
    return False


def preload_native_libraries(attempts: int = 4, pause_s: float = 1.5) -> str:
    """Load torchvision's native operator library (_C.pyd / _C.so) before
    anything imports torchvision, retrying if Windows refuses it.

    torchvision loads _C silently: when the load fails it carries on without
    its operators and then dies one step later with "operator torchvision::nms
    does not exist", which reaches the app as "Could not import module
    'PreTrainedModel'" (transformers imports torchvision) and stops the server
    starting. On the development PC this happened intermittently, the same
    command working on the next try: the pattern of a large library file being
    briefly locked (antivirus scanning it as it loads) or short of memory. A
    few spaced retries get past that; the real error is logged, and
    TORCHVISION_WARN_WHEN_EXTENSION_LOADING_FAILS makes torchvision say it too.
    Returns what happened, for the startup log.
    """
    import glob
    import importlib.util
    import time

    os.environ.setdefault("TORCHVISION_WARN_WHEN_EXTENSION_LOADING_FAILS", "1")
    spec = importlib.util.find_spec("torchvision")
    if spec is None or not spec.submodule_search_locations:
        return "torchvision not installed"
    folder = list(spec.submodule_search_locations)[0]
    found = [p for p in glob.glob(os.path.join(folder, "_C.*")) if p.endswith((".pyd", ".so"))]
    if not found:
        return "torchvision native library not found"
    errors: list[str] = []
    for attempt in range(1, attempts + 1):
        try:
            import torch

            torch.ops.load_library(found[0])
            return "loaded" if attempt == 1 else f"loaded on attempt {attempt} (before: {errors[-1]})"
        except (OSError, ImportError, RuntimeError) as e:
            errors.append(f"{type(e).__name__}: {e}")
            time.sleep(pause_s)
    return f"FAILED after {attempts} attempts: {errors[-1]}"


def prefer_local_models() -> str:
    """Switch Hugging Face to offline when the app's models are on disk.
    Returns what it did, for the startup log."""
    if os.environ.get("HF_HUB_OFFLINE") not in (None, ""):
        return f"HF_HUB_OFFLINE={os.environ['HF_HUB_OFFLINE']} (set outside the app)"
    from app.config import settings
    models = [m for m in (settings.EMBEDDING_MODEL, settings.RERANKER_MODEL) if m]
    missing = [m for m in models if not is_downloaded(m)]
    if missing:
        return f"online: not downloaded yet, will download {', '.join(missing)}"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    return "offline: using the models already on this machine"
